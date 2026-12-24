"""Синхронизация заказов Flowwow в Mini App и автоматическая отгрузка в МойСклад."""
import asyncio
import json
import logging
import os
from datetime import date, datetime, timedelta, timezone

import httpx

from app import db
from app.flowwow_composition import demand_positions
from app.utils import MSK, today
from app.web.moysklad import API_ROOT, _configured_token
from app.moysklad_http import ReadRetryClient

log = logging.getLogger(__name__)

FLOWWOW_BASE = "https://apis.flowwow.com/apiseller"

ORDER_STATUSES = {
    1: "Новый",
    2: "Принят",
    3: "Выполнен",
    4: "На доставке",
    5: "Собран (фото загружено)",
    6: "Отменён",
    7: "Ожидает самовывоза",
    9: "Отменён",
    10: "Собран",
    11: "В пути (почта)",
    12: "В почтовом отделении",
}
CANCELLED_STATUSES = {6, 9}
SCORED_STATUSES = {3, 4, 5, 7, 10}
# Shipment creation starts on receipt, independently of sales/KPI eligibility.
DEMAND_STATUSES = set(ORDER_STATUSES) - CANCELLED_STATUSES
DELIVERY_TYPES = {
    0: "Способ не выбран", 1: "Курьер продавца", 2: "Доставка продавца",
    4: "Самовывоз", 5: "Доставка Flowwow", 20: "Флорист пешком", 21: "Флорист на авто",
    23: "Яндекс Доставка", 26: "Gett", 32: "Сбермаркет", 33: "Магнит",
}

_sync_lock = asyncio.Lock()


def configured() -> bool:
    return bool(os.environ.get("FLOWWOW_TOKEN", "").strip() and os.environ.get("FLOWWOW_SHOP_ID", "").strip())


def _headers() -> dict:
    return {"Authorization": f"Bearer {os.environ.get('FLOWWOW_TOKEN', '').strip()}"}


def _shop_id() -> int:
    return int(os.environ.get("FLOWWOW_SHOP_ID", "0"))


def map_status(code) -> str:
    return ORDER_STATUSES.get(code, f"Статус {code}")


def _ts(value) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromtimestamp(int(value), timezone.utc).astimezone(MSK)
    except (ValueError, TypeError, OSError):
        return None


def normalize_order(raw: dict) -> dict:
    start = _ts(raw.get("deliveryDateFrom")) or _ts(raw.get("createdDate")) or datetime.now(MSK)
    end = _ts(raw.get("deliveryDateTo"))
    client = (raw.get("user") or {}).get("name") or (raw.get("recipient") or {}).get("name") or "Покупатель Flowwow"
    phone = (raw.get("user") or {}).get("phone") or (raw.get("recipient") or {}).get("phone") or ""
    price_rub = float(raw.get("price") or 0)
    products = [{
        "name": p.get("name", "Товар"),
        "offer_id": p.get("offerId"),
        "product_id": p.get("productId"),
        "count": p.get("count", 1),
        "price": float(p.get("price") or 0) * (1 - float(p.get("discount") or 0) / 100),
        "image": (p.get("images") or [None])[0],
        "images": [url for url in (p.get("images") or []) if isinstance(url, str)],
    } for p in (raw.get("products") or [])]
    return {
        "id": int(raw["id"]),
        "shop_id": raw.get("shopId"),
        "status": int(raw.get("status") or 1),
        "delivery_date": start.date().isoformat(),
        "time_from": start.strftime("%H:%M") if raw.get("deliveryDateFrom") else "",
        "time_to": end.strftime("%H:%M") if end else "",
        "delivery_type": DELIVERY_TYPES.get(raw.get("deliveryType"), "Доставка Flowwow"),
        "address": (raw.get("address") or "").split(";")[0],
        "client_name": client,
        "phone": phone,
        "comment": raw.get("shopAdditionalInfo") or raw.get("comment") or "",
        "card_text": raw.get("message") or "",
        "photo_url": raw.get("photoBeforeUrl") or None,
        "price_kopecks": int(round(price_rub * 100)),
        "items_json": json.dumps(products, ensure_ascii=False),
    }


async def _get_json(client: httpx.AsyncClient, path: str, params: dict, retries: int = 3) -> dict:
    for attempt in range(retries + 1):
        response = await client.get(path, params=params)
        if response.status_code in (429, 423) and attempt < retries:
            retry_after = float(response.headers.get("Retry-After") or 2 ** attempt)
            await asyncio.sleep(min(retry_after, 30))
            continue
        if response.status_code >= 400:
            raise RuntimeError(f"Flowwow {response.status_code}: {response.text[:400]}")
        return response.json()
    return {}


async def fetch_orders(client: httpx.AsyncClient, date_from: date, date_to: date) -> list[dict]:
    """Последние заказы: диапазон доставки и все активные будущие заказы из ответа."""
    items, page = [], 1
    while page < 4:
        payload = await _get_json(client, "/orders/list", {
            "shopId": _shop_id(), "limit": 100, "page": page,
        })
        batch = payload.get("items") or []
        items.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    result = []
    for raw in items:
        when = _ts(raw.get("deliveryDateFrom")) or _ts(raw.get("createdDate"))
        # A newly received order can be scheduled months ahead. Do not wait
        # until it enters the calendar window before creating its shipment.
        active_future = when and when.date() > date_to and int(raw.get("status") or 1) in DEMAND_STATUSES
        if when and (date_from <= when.date() <= date_to or active_future):
            result.append(raw)
    return result


async def _ms_get(client: httpx.AsyncClient, path: str, params: dict, headers: dict) -> dict:
    response = await client.get(f"{API_ROOT}{path}", params=params, headers=headers)
    if response.status_code in (401, 403):
        raise RuntimeError(f"MoySklad {response.status_code} на {path}: проверьте права токена или задайте ID явно")
    if response.status_code >= 400:
        raise RuntimeError(f"MoySklad {response.status_code}: {response.text[:200]}")
    data = response.json()
    if not data.get("rows"):
        raise RuntimeError(f"MoySklad: пустой список для {path}")
    return data


def _ref_meta(ref: dict | None) -> dict | None:
    meta = (ref or {}).get("meta")
    return {"meta": meta} if isinstance(meta, dict) and meta.get("href") else None


async def _moysklad_defaults(client: httpx.AsyncClient, headers: dict) -> dict:
    org_id = os.environ.get("MOYSKLAD_ORGANIZATION_ID", "").strip()
    agent_id = os.environ.get("MOYSKLAD_AGENT_ID", "").strip()
    store_id = os.environ.get("MOYSKLAD_STORE_ID", "").strip()
    org_ref = _ref_meta(org_id and {"meta": {"href": f"{API_ROOT}entity/organization/{org_id}"}})
    agent_ref = _ref_meta(agent_id and {"meta": {"href": f"{API_ROOT}entity/counterparty/{agent_id}"}})
    store_ref = _ref_meta(store_id and {"meta": {"href": f"{API_ROOT}entity/store/{store_id}"}})

    if not (org_ref and agent_ref and store_ref):
        recent = await _ms_get(client, "entity/demand", {"limit": 1, "order": "created,desc"}, headers)
        sample = recent["rows"][0]
        org_ref = org_ref or _ref_meta(sample.get("organization"))
        agent_ref = agent_ref or _ref_meta(sample.get("agent"))
        store_ref = store_ref or _ref_meta(sample.get("store"))

    channel_ref = _ref_meta(None)
    channel_id = os.environ.get("MOYSKLAD_FLOWWOW_CHANNEL_ID", "").strip()
    if channel_id:
        channel_ref = _ref_meta({"meta": {"href": f"{API_ROOT}entity/saleschannel/{channel_id}"}})
    else:
        data = await client.get(f"{API_ROOT}entity/saleschannel",
                                params={"filter": "name~Flowwow", "limit": 1}, headers=headers)
        data.raise_for_status()
        rows = data.json().get("rows") or []
        if rows:
            channel_ref = _ref_meta(rows[0])
    if not (org_ref and agent_ref and store_ref):
        raise RuntimeError("MoySklad: не удалось определить организацию, склад или контрагента из существующих документов")
    return dict(organization=org_ref, agent=agent_ref, store=store_ref,
                sales_channel=channel_ref)


def _meta(collection: str, obj_id: str) -> dict:
    return {"meta": {"href": f"{API_ROOT}entity/{collection}/{obj_id}", "mediaType": "application/json"}}


async def ensure_moysklad_demand(order: dict) -> str | None:
    """Создаёт проведённую отгрузку Flowwow в МойСклад один раз (idempotent по externalCode)."""
    if order.get("ms_demand_id") or order["status"] not in DEMAND_STATUSES or not _configured_token():
        return None
    if os.environ.get("MOYSKLAD_FLOWWOW_AUTO_DEMAND", "1") != "1":
        return None
    headers = {"Authorization": f"Bearer {_configured_token()}", "Content-Type": "application/json"}
    external_code = f"flowwow:{order['id']}"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(12, connect=4)) as client:
            client = ReadRetryClient(client)
            existing = await client.get(f"{API_ROOT}entity/demand",
                                        params={"filter": f"externalCode={external_code}", "limit": 2}, headers=headers)
            existing.raise_for_status()
            existing_rows = existing.json().get("rows") or []
            current = existing_rows[0] if existing_rows else None
            if len(existing_rows) > 1:
                raise RuntimeError("Несколько отгрузок для одного заказа Flowwow")
            if current:
                # Manual edits and deletion are owned by the user. Never repair
                # an existing document during background order synchronization.
                return current["id"]
            defaults = await _moysklad_defaults(client, headers)
            moment = f"{order['delivery_date']} {order['time_from'] or '12:00'}:00"
            unresolved = []
            document_amount = (order["settlement"]["net_kopecks"] if order.get("settlement")
                               else order["price_kopecks"])
            priced_order = {**order, "price_kopecks": int(document_amount)}
            positions = await demand_positions(client, priced_order, shop_id=_shop_id(),
                                               flowwow_headers=_headers(), moysklad_headers=headers,
                                               unresolved=unresolved)
            description = f"Заказ Flowwow №{order['id']} · {order['client_name']} · {order['delivery_type']}"
            if priced_order.get("saved_recipe"):
                description += "\nСостав из сохранённого каталога мини-бота; актуальность требует сверки."
            if order.get("settlement"):
                finance = order["settlement"]
                description += (f"\nОплачено клиентом {finance['paid_kopecks']/100:.2f} ₽; "
                                f"удержания {finance['deductions_kopecks']/100:.2f} ₽; "
                                f"к выплате {finance['net_kopecks']/100:.2f} ₽.")
            else:
                description += "\nУдержания Flowwow не подтверждены: сумма требует сверки."
            if unresolved:
                description += "\nНеполный состав: не сопоставлены и не списаны: " + ", ".join(unresolved)
                description += "\nСумма отгрузки отражает только найденные товары по исходным ценам; выплата Flowwow указана отдельно."
            body = {
                "externalCode": external_code,
                "moment": moment,
                "applicable": True,
                "organization": defaults["organization"],
                "agent": defaults["agent"],
                "store": defaults["store"],
                "positions": positions,
                "description": description,
            }
            if defaults["sales_channel"]:
                body["salesChannel"] = defaults["sales_channel"]
            created = await client.post(f"{API_ROOT}entity/demand", json=body, headers=headers)
            if created.status_code not in (200, 201):
                log.warning("MoySklad demand for Flowwow %s failed: %s %s", order["id"], created.status_code, created.text[:300])
                return None
            log.info("Flowwow order %s demand created id=%s number=%s sum_kopecks=%s; unmatched=%s",
                     order["id"], created.json().get('id'), created.json().get('name'),
                     created.json().get('sum'), len(unresolved))
            return created.json().get("id")
    except httpx.HTTPStatusError as error:
        try:
            errors = [{"code": entry.get("code"), "error": entry.get("error")}
                      for entry in error.response.json().get("errors", [])]
        except (ValueError, AttributeError, TypeError):
            errors = []
        log.warning("MoySklad document update for Flowwow %s rejected: status=%s errors=%s",
                    order["id"], error.response.status_code, errors)
        return None
    except RuntimeError as error:
        log.warning("MoySklad sync for Flowwow %s: %s", order["id"], error)
        return None
    except Exception:
        log.exception("Could not create MoySklad demand for Flowwow %s", order["id"])
        return None


_audited_past_demands = set()


async def audit_past_demand(order):
    """Read-only audit for linked past/today orders, once per document per start."""
    demand_id = order.get("ms_demand_id")
    if not demand_id or order["delivery_date"] > today() or demand_id in _audited_past_demands or not _configured_token():
        return
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(f"{API_ROOT}entity/demand/{demand_id}",
                                        headers={"Authorization": f"Bearer {_configured_token()}"})
            if response.status_code == 404:
                log.info("Flowwow demand audit order=%s delivery=%s demand=%s deleted=true",
                         order["id"], order["delivery_date"], demand_id)
            else:
                response.raise_for_status()
                document = response.json()
                log.info("Flowwow demand audit order=%s delivery=%s demand=%s name=%s moment=%s created=%s",
                         order["id"], order["delivery_date"], demand_id, document.get("name"), document.get("moment"), document.get("created"))
            _audited_past_demands.add(demand_id)
    except Exception:
        log.warning("Flowwow demand audit unavailable for order %s", order["id"])


async def sync_flowwow_orders(days_back: int = 2, days_ahead: int = 14) -> int:
    if not configured():
        return 0
    async with _sync_lock:
        base = date.fromisoformat(today())
        try:
            async with httpx.AsyncClient(base_url=FLOWWOW_BASE, headers=_headers(),
                                         timeout=httpx.Timeout(15, connect=5)) as client:
                raw_orders = await fetch_orders(client, base - timedelta(days=days_back), base + timedelta(days=days_ahead))
        except Exception:
            log.exception("Flowwow orders fetch failed")
            return 0
        # normalize_order does not contain local integration state. Restore
        # durable links before deciding whether creation is allowed. Keep links
        # even when the user has deleted the corresponding MoySklad document.
        demand_links = await db.get_flowwow_demand_ids([int(raw["id"]) for raw in raw_orders])
        log.info("Flowwow sync retained %s existing demand links; automatic repair disabled", len(demand_links))
        saved = 0
        for raw in raw_orders:
            finance = None
            status = int(raw.get("status") or 1)
            needs_demand = status in DEMAND_STATUSES and not demand_links.get(int(raw["id"]))
            if status in SCORED_STATUSES or needs_demand:
                try:
                    async with httpx.AsyncClient(base_url=FLOWWOW_BASE, headers=_headers(), timeout=15) as details_client:
                        detail = await _get_json(details_client, "/orders/view", {"shopId": _shop_id(), "orderId": int(raw["id"])})
                    from app.flowwow_finance import settlement
                    finance = settlement(detail)
                    if finance:
                        log.info("Flowwow order %s settlement paid=%s deductions=%s net=%s",
                                 raw["id"], finance["paid_kopecks"], finance["deductions_kopecks"], finance["net_kopecks"])
                except Exception:
                    log.warning("Flowwow order %s settlement could not be verified", raw["id"])
            order = normalize_order(raw)
            order["ms_demand_id"] = demand_links.get(order["id"])
            order["settlement"] = finance
            if needs_demand or order['delivery_date'] == today():
                log.info("Flowwow order snapshot order=%s delivery=%s status=%s linked=%s",
                         order['id'], order['delivery_date'], order['status'], bool(order.get('ms_demand_id')))
            await audit_past_demand(order)
            scheduled = await db.get_scheduled_florists(order["delivery_date"])
            order["assigned_to"] = scheduled[0]["id"] if scheduled else None
            is_new_or_changed = await db.upsert_flowwow_order(order)
            saved += int(is_new_or_changed)
            if order["status"] in DEMAND_STATUSES and not order.get("ms_demand_id"):
                demand_id = await ensure_moysklad_demand(order)
                if demand_id:
                    await db.set_flowwow_demand_id(order["id"], demand_id)
                    order['ms_demand_id'] = demand_id
                    await audit_past_demand(order)
        return saved


def to_api_order(row: dict) -> dict:
    items = json.loads(row.get("items_json") or "[]")
    photos = [row["photo_url"]] if row.get("photo_url") else []
    # Keep provider URLs intact: the viewer resolves a larger copy on demand.
    # Product references used to be discarded completely, leaving only the
    # usually small pre-delivery photo.
    for item in items:
        for url in item.get("images") or [item.get("image")]:
            if isinstance(url, str) and url and url not in photos:
                photos.append(url)
    composition = ", ".join(f"{p['name']} ×{p['count']}" for p in items)
    return {
        "id": f"fw-{row['id']}",
        "flowwow_id": row["id"],
        "source": "flowwow",
        "date": row["delivery_date"],
        "time": row.get("time_from") or "",
        "end_time": row.get("time_to") or "",
        "type": "flowwow",
        "type_label": "Flowwow",
        "status": "done" if row["status"] in (3, 4, 7) else "assembled" if row["status"] in (5, 10) else "confirmed" if row["status"] == 2 else "new",
        "flowwow_status": row["status"],
        "flowwow_status_label": map_status(row["status"]),
        "client": row["client_name"],
        "phone": row.get("phone") or "",
        "delivery": row.get("delivery_type") or "",
        "address": row.get("address") or "",
        "composition": composition,
        "refs": photos,
        "comment": row.get("comment") or "",
        "card_text": row.get("card_text") or "",
        "has_card": bool(row.get("card_text")),
        "amount": row["price_kopecks"] // 100,
        "prepaid": row["price_kopecks"] // 100,
        "ms_demand_id": row.get("ms_demand_id"),
        "assigned_to": row.get("assigned_to"),
    }
