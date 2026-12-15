"""Director-only preview of shipments and their positions from MoySklad."""
import os
from datetime import date, timedelta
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


async def connection_status() -> str:
    if not _configured_token():
        return "unconfigured"
    try:
        await _read_collection("entity/demand", {"limit": 1})
    except HTTPException as error:
        if error.detail == ACCESS_ERROR:
            return "access-denied"
        if error.status_code == 504:
            return "timeout"
        return "unavailable"
    return "connected"


async def _read_collection(path: str, params: dict) -> dict:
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
    if not isinstance(payload, dict) or not isinstance(payload.get("rows"), list):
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


def shipment_router(current_user, registered_user) -> APIRouter:
    router = APIRouter(prefix="/api/integrations/moysklad")

    async def require_director(user=Depends(current_user)):
        employee = await registered_user(user)
        if employee["role"] != "director":
            raise HTTPException(403, "Этот раздел доступен только директору")

    @router.get("/shipments", dependencies=[Depends(require_director)])
    async def shipments(
        day: date,
        limit: int = Query(25, ge=1, le=100),
        offset: int = Query(0, ge=0),
    ):
        if day == date.max:
            raise HTTPException(422, "Выберите дату в рабочем диапазоне")
        next_day = day + timedelta(days=1)
        payload = await _read_collection("entity/demand", {
            "filter": f"moment>={day} 00:00:00;moment<{next_day} 00:00:00",
            "order": "moment,asc",
            "limit": limit,
            "offset": offset,
        })
        rows = [{
            "id": item.get("id"),
            "number": item.get("name"),
            "document_time": item.get("moment"),
            "created_at": item.get("created"),
            "conducted": item.get("applicable"),
            "owner_id": _reference_id(item.get("owner")),
            "customer_order_id": _reference_id(item.get("customerOrder")),
            "sum_kopecks": item.get("sum"),
        } for item in payload["rows"]]
        return _page(payload, rows, limit, offset)

    @router.get("/shipments/{shipment_id}/positions", dependencies=[Depends(require_director)])
    async def positions(
        shipment_id: UUID,
        limit: int = Query(50, ge=1, le=100),
        offset: int = Query(0, ge=0),
    ):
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

    return router
