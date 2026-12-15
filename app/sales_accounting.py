"""Reconcile conducted MoySklad shipments with the employee scheduled on their date."""
import asyncio
import logging
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

from app import db
from app.roster import studio_team
from app.utils import MSK, today
from app.web.moysklad import _configured_token, channel_name, demand_collection, estimated_minutes, shipment_amount, shipment_points

log = logging.getLogger(__name__)
_sync_lock = asyncio.Lock()
_refresh_age = timedelta(minutes=1)
_failed_at: dict[date, datetime] = {}


async def _conducted_shipments(start: date, end: date) -> list[dict]:
    result = {}
    offset = 0
    while True:
        page = await demand_collection({
            "filter": f"moment>={start} 00:00:00;moment<{end} 00:00:00;applicable=true",
            "order": "moment,asc", "limit": 1000, "offset": offset,
        })
        rows = page["rows"]
        total = (page.get("meta") or {}).get("size")
        for row in rows:
            key = UUID(row["id"])
            if key in result:
                raise ValueError("Duplicate document during shipment pagination")
            result[key] = row
        offset += len(rows)
        if isinstance(total, int) and offset < total:
            if not rows:
                raise ValueError("Incomplete shipment pagination")
        elif isinstance(total, int) or len(rows) < 1000:
            return list(result.values())


async def refresh_sales(day: date) -> str:
    """Keep the last complete snapshot when MoySklad is unavailable."""
    if not _configured_token():
        return "unconfigured"
    month = day.replace(day=1)
    today_d = date.fromisoformat(today())
    if month > today_d:
        return "future"
    next_month = (month + timedelta(days=32)).replace(day=1)
    end = min(next_month, today_d + timedelta(days=1))
    async with _sync_lock:
        observed = datetime.now(timezone.utc)
        synced = await db.moysklad_last_sync(month)
        if synced and observed - synced < _refresh_age:
            return "synced"
        if month in _failed_at and observed - _failed_at[month] < timedelta(seconds=30):
            return "stale" if synced else "unavailable"
        try:
            docs = await _conducted_shipments(month, end)
            team = studio_team(await db.get_florists())
            assignments = {}
            rows = []
            for doc in docs:
                if doc["applicable"] is not True:
                    continue
                moment = datetime.fromisoformat(doc["moment"])
                sale_day = (moment.astimezone(MSK) if moment.tzinfo else moment).date()
                if not month <= sale_day < end:
                    raise ValueError("Shipment outside requested month")
                kopecks = shipment_amount(doc["sum"])
                if not kopecks:
                    continue
                if sale_day not in assignments:
                    staff = [employee["id"] for employee in team
                             if db.is_scheduled_today(employee, sale_day.isoformat())]
                    assignments[sale_day] = staff[0] if len(staff) == 1 else None
                rows.append((UUID(doc["id"]), sale_day, doc["moment"], str(doc.get("name") or ""),
                             channel_name(doc), kopecks, Decimal(str(shipment_points(kopecks))),
                             estimated_minutes(kopecks), assignments[sale_day]))
            await db.replace_moysklad_sales(month, end, observed, rows)
        except Exception as error:
            log.warning("MoySklad sales refresh failed (%s)", type(error).__name__)
            _failed_at[month] = datetime.now(timezone.utc)
            return "stale" if synced else "unavailable"
        _failed_at.pop(month, None)
        return "synced"
