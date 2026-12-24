"""Approval dates and statuses used by the order board and the day view."""
from datetime import date, timedelta
import json

from app import db
from app.access import is_manager

ORDER_STATUSES = {
    "new": "Новый",
    "confirmed": "Согласовано",
    "assembled": "Собран",
    "sent": "Отправлен",
    "done": "Выполнен",
}


def order_status(value):
    return {"in_progress": "assembled", "delivered": "done"}.get(value, value or "new")


def order_status_label(value, order):
    details = order.get("details") or {}
    if isinstance(details, str):
        details = json.loads(details)
    mode = order.get("delivery_mode") or details.get("delivery_mode")
    pickup = mode == "pickup" or (not mode and str(order.get("delivery") or "").startswith("Самовывоз"))
    return "Выдан" if value == "sent" and pickup else ORDER_STATUSES[value]

def approval_day(order: dict) -> str:
    days = 2 if order["type"] == "wedding" else 1
    return (date.fromisoformat(order["date"]) - timedelta(days=days)).isoformat()


async def approval_assignee(order: dict) -> int | None:
    if order.get("assigned_to"):
        return order["assigned_to"]
    staff = await db.get_scheduled_florists(approval_day(order))
    return staff[0]["id"] if len(staff) == 1 else None


async def approvals_for_day(day: str, user: dict) -> list:
    today = date.fromisoformat(day)
    rows = await db.get_orders(str(today + timedelta(days=1)), str(today + timedelta(days=2)))
    manager = await is_manager(user)
    approvals = []
    for order in rows:
        if approval_day(order) != day:
            continue
        assignee = await approval_assignee(order)
        if not manager and assignee != user["id"]:
            continue
        approvals.append({
            "order_id": order["id"], "client": order["client"], "delivery_date": order["date"],
            "type": order["type"], "assignee": assignee, "done": order.get("status", "new") != "new",
            "status": order_status(order.get("status")),
            "delivery": order.get("delivery") or "",
            "delivery_mode": (json.loads(order["details"]) if isinstance(order.get("details"), str)
                              else order.get("details") or {}).get("delivery_mode"),
        })
    return approvals
