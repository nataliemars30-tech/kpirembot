"""Telegram reminders for the order agreement shown in the day view."""
from datetime import datetime, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from app import db
from app.access import is_manager
from app.bot.shifts import _send_once
from app.bot.message_style import notification, when
from app.config import PUBLIC_URL
from app.order_workflow import approval_assignee, approval_day


def keyboard(order_id, delivery_day):
    def action(label, key):
        return InlineKeyboardButton(label, callback_data=f"order_approval:{order_id}:{key}")
    first = [action("✅ Ок", "confirm")]
    if PUBLIC_URL:
        first.append(InlineKeyboardButton("📄 Заказ", web_app=WebAppInfo(
            f"{PUBLIC_URL.rstrip('/')}/?order={order_id}&day={delivery_day}")))
    return InlineKeyboardMarkup([
        first,
        [action("+1ч", "hour"), action("В 17:00", "17:00"), action("В 18:00", "18:00")],
        [action("✏️ Своё время", "manual")],
    ])


def reminder_key(order_id, day):
    return f"order_approval_reminder:{order_id}:{day}"


async def notify(bot, now, can_notify):
    day = now.date().isoformat()
    orders = await db.get_orders(str(now.date() + timedelta(days=1)), str(now.date() + timedelta(days=2)))
    director = await db.get_director()
    current_time = now.strftime("%H:%M")
    for order in orders:
        if order["status"] != "new" or approval_day(order) != day:
            continue
        assignee = await approval_assignee(order)
        employee = await db.get_user_by_id(assignee) if assignee else None
        active = await can_notify(employee)
        order_id = order["id"]
        description = notification(f"💐 Согласование заказа №{order_id}", order["client"], when(order["date"], order.get("time")))
        if "19:00" <= current_time:
            if not director or not director.get("telegram_id"):
                continue
            delivered = await _send_once(
                bot, assignee or director["id"], day, f"order:{order_id}:director",
                director["telegram_id"], f"Заказ не согласован к 19:00 · {order['client']}",
            )
            if active and employee["telegram_id"] != director["telegram_id"]:
                await _send_once(bot, assignee, day, f"order:{order_id}:repeat", employee["telegram_id"],
                                 description, parse_mode="HTML", reply_markup=keyboard(order_id, order["date"]))
                if delivered:
                    await _send_once(bot, assignee, day, f"order:{order_id}:mirror", employee["telegram_id"],
                                     "Директор уведомлён о несогласовании заказа.")
            continue
        if not active:
            continue
        first = (order.get("time") or "")[:5]
        reminder = await db.get_setting(reminder_key(order_id, day))
        if first and first <= current_time:
            await _send_once(bot, assignee, day, f"order:{order_id}:first", employee["telegram_id"],
                             description, parse_mode="HTML", reply_markup=keyboard(order_id, order["date"]))
        if reminder and reminder <= current_time:
            await _send_once(bot, assignee, day, f"order:{order_id}:remind:{reminder}", employee["telegram_id"],
                             description, parse_mode="HTML", reply_markup=keyboard(order_id, order["date"]))


async def accessible_order(order_id, actor, day):
    if not actor or not actor.get("active", True):
        return None
    order = await db.get_order(order_id)
    if not order or order["status"] != "new" or approval_day(order) != day:
        return None
    if await is_manager(actor) or await approval_assignee(order) == actor["id"]:
        return order
    return None


async def set_reminder(order, value, now):
    try:
        selected = datetime.strptime(value, "%H:%M").strftime("%H:%M")
    except ValueError:
        return False
    if not now.strftime("%H:%M") < selected < "19:00":
        return False
    await db.set_setting(reminder_key(order["id"], now.date().isoformat()), selected)
    return True
