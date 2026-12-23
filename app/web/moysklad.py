"""Director-only preview of shipments and their positions from MoySklad."""
import asyncio
import os
import re
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query

API_ROOT = "https://api.moysklad.ru/api/remap/1.2/"
ACCESS_ERROR = "Проверьте токен и права на чтение отгрузок в МойСклад"


def _configured_token() -> str:
    for name in ("MOYSKLAD_TOKEN", "MOYSKLAD_API_TOKEN", "MOYSKLAD_ACCESS_TOKEN", "MOY_SKLAD_TOKEN"):
        if token := os.environ.get(name, "").strip():
            return token
    return ""


async def connection_status() -> tuple[str, str]:
    if not _configured_token():
        return "unconfigured", "unknown"
    try:
        payload = await demand_collection({"limit": 10, "order": "moment,desc"})
        if not any(channel_name(item) for item in payload["rows"]):
            try:
                await asyncio.wait_for(shipment_details(payload["rows"][:3]), timeout=2)
            except TimeoutError:
                pass
    except HTTPException as error:
        if error.detail == ACCESS_ERROR:
            return "access-denied", "unknown"
        if error.status_code == 504:
            return "timeout", "unknown"
        return "unavailable", "unknown"
    return "connected", ("detected" if any(channel_name(item) for item in payload["rows"]) else "unknown")


async def _read_json(path: str, params: dict) -> dict:
    token = _configured_token()
    if not token:
        raise HTTPException(503, "МойСклад ещё не подключён")
    try:
        async with httpx.AsyncClient(
            base_url=API_ROOT,
            headers={"Authorization": f"Bearer {token}", "Accept-Encoding": "gzip"},
            timeout=httpx.Timeout(8, connect=3),
            follow_redirects=False,
        ) as client:
            response = await client.get(path, params=params)
            response.raise_for_status()
            payload = response.json()
    except httpx.TimeoutException:
        raise HTTPException(504, "МойСклад не ответил вовремя") from None
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 429:
            raise HTTPException(503, "МойСклад ограничил число запросов. Попробуйте позже.") from None
        if exc.response.status_code in (401, 403):
            raise HTTPException(502, ACCESS_ERROR) from None
        raise HTTPException(502, "МойСклад не смог вернуть данные отгрузки") from None
    except (httpx.RequestError, ValueError):
        raise HTTPException(502, "Не удалось получить данные из МойСклад") from None
    if not isinstance(payload, dict):
        raise HTTPException(502, "МойСклад вернул неизвестный формат данных")
    return payload


async def _read_collection(path: str, params: dict) -> dict:
    payload = await _read_json(path, params)
    if not isinstance(payload.get("rows"), list):
        raise HTTPException(502, "МойСклад вернул неизвестный формат данных")
    if any(not isinstance(row, dict) for row in payload["rows"]):
        raise HTTPException(502, "МойСклад вернул неизвестный формат строки")
    return payload


def _reference_id(value) -> str | None:
    if not isinstance(value, dict):
        return None
    meta = value.get("meta")
    href = meta.get("href") if isinstance(meta, dict) else None
    raw_id = value.get("id")
    if not raw_id and isinstance(href, str):
        raw_id = href.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    try:
        return str(UUID(str(raw_id)))
    except ValueError:
        return None


def _page(payload: dict, rows: list, limit: int, offset: int) -> dict:
    meta = payload.get("meta")
    total = meta.get("size") if isinstance(meta, dict) else None
    has_more = offset + len(rows) < total if isinstance(total, int) else len(rows) == limit
    return {"rows": rows, "limit": limit, "offset": offset, "has_more": has_more}


def shipment_amount(value) -> int:
    amount = Decimal(str(value))
    if not amount.is_finite() or amount < 0:
        raise ValueError("Invalid shipment amount")
    return int(amount.to_integral_value(rounding=ROUND_HALF_UP))


def shipment_points(kopecks: int | float) -> float:
    if kopecks < 200_000:
        return 0.25
    if kopecks < 400_000:
        return 0.5
    if kopecks < 1_000_000:
        return 1
    if kopecks < 2_000_000:
        return 2
    return kopecks // 1_000_000


def estimated_minutes(kopecks: int) -> int:
    """Assembly norm from the whole shipment total after discounts."""
    if kopecks <= 200_000:
        return 15
    if kopecks <= 650_000:
        return 30
    if kopecks <= 1_000_000:
        return 45
    if kopecks <= 2_000_000:
        return 60
    return (kopecks // 1_000_000) * 30


def channel_name(item: dict) -> str | None:
    order = item.get("customerOrder") or {}
    for source in (item, order):
        channel = source.get("salesChannel") or {}
        if isinstance(channel, dict) and channel.get("name"):
            return channel["name"]
        for attr in source.get("attributes") or []:
            if str(attr.get("name", "")).strip().casefold() == "канал продаж":
                value = attr.get("value")
                return value.get("name") if isinstance(value, dict) else value if isinstance(value, str) else None
    return None


async def demand_collection(params: dict) -> dict:
    try:
        return await _read_collection("entity/demand", {**params, "expand": "salesChannel"})
    except HTTPException as error:
        if error.detail != "МойСклад не смог вернуть данные отгрузки":
            raise
        return await _read_collection("entity/demand", params)


async def shipment_details(rows: list[dict]) -> None:
    orders = {}
    channels = {}
    states = None
    gate = asyncio.Semaphore(4)

    async def lookup(collection, ref, params):
        async with gate:
            try:
                return await _read_json(f"entity/{collection}/{ref}", params)
            except HTTPException:
                return {}

    async def enrich(item):
        nonlocal states
        state = item.get("state") or {}
        if (state_id := _reference_id(state)) and not state.get("name"):
            if states is None:
                states = asyncio.create_task(lookup("demand", "metadata", {}))
            metadata = await states
            match = next((value for value in metadata.get("states", [])
                          if _reference_id(value) == state_id), None)
            if match:
                item["state"] = {**state, **match}
        order = item.get("customerOrder") or {}
        if (order_id := _reference_id(order)) and not order.get("name"):
            if order_id not in orders:
                orders[order_id] = asyncio.create_task(lookup("customerorder", order_id, {"expand": "salesChannel"}))
            item["customerOrder"] = {**order, **await orders[order_id]}
        if not channel_name(item):
            order = item.get("customerOrder") or {}
            ref = _reference_id(item.get("salesChannel")) or _reference_id(order.get("salesChannel"))
            if ref:
                if ref not in channels:
                    channels[ref] = asyncio.create_task(lookup("saleschannel", ref, {}))
                if (channel := await channels[ref]).get("name"):
                    item["salesChannel"] = channel

    await asyncio.gather(*(enrich(item) for item in rows))


async def shipment_day(day: date, include_summary: bool, limit: int, offset: int) -> dict:
    next_day = day + timedelta(days=1)
    query = {"filter": f"moment>={day} 00:00:00;moment<{next_day} 00:00:00", "order": "moment,asc"}
    params = {**query, "limit": 1000 if include_summary else limit,
              "offset": 0 if include_summary else offset}
    payload = await demand_collection(params)

    all_rows = list(payload["rows"])
    if include_summary:
        while _page(payload, payload["rows"], params["limit"], params["offset"])["has_more"]:
            params["offset"] += len(payload["rows"])
            if not payload["rows"]:
                break
            payload = await demand_collection(params)
            all_rows.extend(payload["rows"])

    selected = all_rows[offset:offset + limit] if include_summary else all_rows
    await shipment_details(selected)
    rows = []
    for item in selected:
        order = item.get("customerOrder") or {}
        amount = shipment_amount(item.get("sum") or 0)
        rows.append({
            "id": item.get("id"), "number": item.get("name"), "document_time": item.get("moment"),
            "created_at": item.get("created"), "conducted": item.get("applicable"),
            "owner_id": _reference_id(item.get("owner")),
            "customer_order_id": _reference_id(order), "order_number": order.get("name"),
            "channel": channel_name(item), "sum_kopecks": amount,
            "shipment_type": showcase_label(item),
            "points": shipment_points(amount) if item.get("applicable") and amount > 0 else 0,
            "minutes": estimated_minutes(amount) if item.get("applicable") and amount > 0 else 0,
        })
    page = _page(payload, rows, limit, offset)
    if include_summary:
        page["has_more"] = offset + len(rows) < len(all_rows)
        conducted = [item for item in all_rows if item.get("applicable")]
        page["conducted_count"] = len(conducted)
        page["total_kopecks"] = sum(shipment_amount(item.get("sum") or 0) for item in conducted)
    return page


def _norm_state_name(value: str) -> str:
    cleaned = re.sub(r"[-_]+", " ", str(value or "").casefold())
    return " ".join(cleaned.split())


def showcase_label(item: dict) -> str | None:
    state = _norm_state_name((item.get("state") or {}).get("name"))
    if state in {"букет витрина", "букет витирина"}:
        return "Готовый букет"
    if state in {"композиция витрина", "композиция витирина"}:
        return "Готовая композиция"
    return None


async def showcase_shipments():
    categories = {
        "bouquet": os.environ.get("MOYSKLAD_SHOWCASE_BOUQUET_STATE", "").strip(),
        "composition": os.environ.get("MOYSKLAD_SHOWCASE_COMPOSITION_STATE", "").strip(),
    }
    names = {
        "bouquet": {"букет витирина", "букет витрина"},
        "composition": {"композиция витрина", "композиция витирина"},
    }
    missing = [kind for kind, value in categories.items() if not value]
    if missing:
        metadata = await _read_json("entity/demand/metadata", {})
        states = metadata.get("states") or []
        for kind in missing:
            matches = [
                _reference_id(state) for state in states if isinstance(state, dict)
                and _norm_state_name(state.get("name", "")) in names[kind]
            ]
            matches = [m for m in matches if m]
            if len(matches) != 1:
                labels = " / ".join(sorted(names[kind]))
                raise HTTPException(503, f"Нужен один статус отгрузки МойСклад: {labels}")
            categories[kind] = matches[0]
    try:
        categories = {key: str(UUID(value)) for key, value in categories.items()}
    except ValueError:
        raise HTTPException(503, "Неверный ID статуса «Витрины» в настройках МойСклад") from None
    if len(set(categories.values())) != len(categories):
        raise HTTPException(503, "Для букетов и композиций нужны разные статусы МойСклад")
    cost_field = os.environ.get("MOYSKLAD_SHOWCASE_COST_ATTRIBUTE", "Себестоимость").strip().casefold()

    async def list_category(kind, state):
        rows = []
        offset = 0
        limit = 100
        while True:
            result = await _read_collection("entity/demand", {
                "filter": f"state={API_ROOT}entity/demand/metadata/states/{state}",
                "limit": limit, "offset": offset, "order": "created,desc",
            })
            for shipment in result["rows"]:
                raw_cost = next((attribute.get("value") for attribute in shipment.get("attributes", [])
                                 if cost_field and attribute.get("name", "").casefold() == cost_field), None)
                rows.append({
                    "id": shipment.get("id"), "number": shipment.get("name"),
                    "created_at": shipment.get("created"), "category": kind,
                    "price_kopecks": shipment.get("sum"),
                    "cost_kopecks": int(Decimal(str(raw_cost)) * 100)
                    if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool) else None,
                    "_shipment": shipment,
                })
            if len(result["rows"]) < limit:
                return rows
            offset += limit

    groups = await asyncio.gather(*(list_category(*item) for item in categories.items()))
    rows = [item for group in groups for item in group]
    from app.moysklad_costs import shipment_cost

    async def fill_cost(row):
        shipment = row.pop('_shipment')
        if row['cost_kopecks'] is None:
            row['cost_kopecks'] = await shipment_cost(shipment)
    await asyncio.gather(*(fill_cost(row) for row in rows))
    return rows


def shipment_router(current_user, registered_user) -> APIRouter:
    router = APIRouter(prefix="/api/integrations/moysklad")

    async def require_director(user=Depends(current_user)):
        employee = await registered_user(user)
        from app.access import is_manager
        if not await is_manager(employee):
            raise HTTPException(403, "Этот раздел доступен только директору")

    @router.get("/shipments")
    async def shipments(
        day: date,
        limit: int = Query(25, ge=1, le=100),
        offset: int = Query(0, ge=0),
        include_summary: bool = False,
        florist_id: int | None = None,
        user=Depends(current_user),
    ):
        await registered_user(user)
        if day == date.max:
            raise HTTPException(422, "Выберите дату в рабочем диапазоне")
        if florist_id is not None:
            from app import db
            staff = await db.get_scheduled_florists(day.isoformat())
            if len(staff) != 1 or staff[0]["id"] != florist_id:
                return {"rows": [], "limit": limit, "offset": offset, "has_more": False, "total_kopecks": 0, "conducted_count": 0}
        return await shipment_day(day, include_summary, limit, offset)

    @router.get("/shipments/{shipment_id}/positions")
    async def positions(
        shipment_id: UUID,
        user=Depends(current_user),
        limit: int = Query(50, ge=1, le=100),
        offset: int = Query(0, ge=0),
    ):
        await registered_user(user)
        payload = await _read_collection(f"entity/demand/{shipment_id}/positions", {
            "limit": limit, "offset": offset, "expand": "assortment",
        })
        rows = [{
            "id": item.get("id"),
            "assortment_id": _reference_id(item.get("assortment")),
            "name": item["assortment"].get("name") if isinstance(item.get("assortment"), dict) else None,
            "quantity": item.get("quantity"),
            "unit_price_kopecks": item.get("price"),
            "discount_pct": item.get("discount"),
        } for item in payload["rows"]]
        return _page(payload, rows, limit, offset)

    @router.get("/showcase")
    async def showcase(month: str | None = None, user=Depends(current_user)):
        await registered_user(user)
        from app.showcase import inventory
        return await inventory(month)

    @router.post("/showcase/{shipment_id}/action")
    async def showcase_action(shipment_id: UUID, payload: dict, user=Depends(current_user)):
        employee = await registered_user(user)
        from app.showcase import apply_action
        await apply_action(shipment_id, payload, employee["id"])
        return {"ok": True}

    @router.get("/inventory/{section}", dependencies=[Depends(require_director)])
    async def inventory(section: str, offset: int = Query(0, ge=0)):
        if section == "low":
            filter_value = "stockMode=underMinimum;quantityMode=all"
        elif section == "display":
            folder = os.environ.get("MOYSKLAD_DISPLAY_FOLDER_ID", "").strip()
            try:
                folder = str(UUID(folder))
            except ValueError:
                raise HTTPException(503, "Нужно указать группу готовых товаров в МойСклад")
            filter_value = f"productFolder={API_ROOT}entity/productfolder/{folder};quantityMode=positiveOnly"
        else:
            raise HTTPException(404, "Раздел остатков не найден")
        limit = 30
        result = await _read_collection("report/stock/all", {
            "filter": filter_value, "offset": offset, "limit": limit,
        })
        rows = [{
            "name": item.get("name"), "stock": item.get("stock"),
            "available": item.get("quantity"), "reserved": item.get("reserve"),
        } for item in result["rows"]]
        return _page(result, rows, limit, offset)

    return router
