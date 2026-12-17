"""Showcase workflow attached to existing MoySklad shipment IDs."""
from datetime import datetime, timedelta
from uuid import UUID

from fastapi import HTTPException
from html import escape

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from app import db
from app.utils import MSK

ACTIONS = {"sold", "rebuild", "dismantle", "extend", "remind"}


def created_time(value):
    parsed = datetime.fromisoformat(value)
    return MSK.localize(parsed) if parsed.tzinfo is None else parsed.astimezone(MSK)


def phase(created, extended, now):
    check = created.date() + timedelta(days=4)
    if extended:
        cutoff = check + timedelta(days=2)
        return "dismantle" if now.date() >= cutoff else "extended"
    if now.date() > check or (now.date() == check and now.hour >= 19):
        return "overdue"
    return "check" if now.date() == check else "fresh"


async def inventory(month=None):
    from app.web.moysklad import showcase_shipments

    now = datetime.now(MSK)
    month = month or now.strftime("%Y-%m")
    try:
        if datetime.strptime(month, "%Y-%m").strftime("%Y-%m") != month:
            raise ValueError
    except (ValueError, TypeError):
        raise HTTPException(422, "Выберите месяц в формате ГГГГ-ММ") from None
    current = {}
    for shipment in await showcase_shipments():
        try:
            shipment_id = UUID(shipment["id"])
            created = created_time(shipment["created_at"])
        except (ValueError, TypeError, KeyError):
            continue
        current[shipment_id] = {**shipment, "created_at": created}
    async with db.pool().acquire() as conn:
        if current:
            await conn.executemany("""
                INSERT INTO showcase_tracking(shipment_id,category,number,created_at)
                VALUES($1,$2,$3,$4) ON CONFLICT(shipment_id) DO NOTHING
            """, [(key, row["category"], row["number"] or "", row["created_at"])
                  for key, row in current.items()])
        recorded = await conn.fetch("""
            SELECT * FROM showcase_tracking
            WHERE shipment_id = ANY($1::uuid[]) OR to_char(created_at AT TIME ZONE 'Europe/Moscow','YYYY-MM')=$2
        """, list(current), month)
    rows, statistics, reasons = [], {"bouquet": [0, 0], "composition": [0, 0]}, {}
    for tracked in recorded:
        shipment_id = tracked["shipment_id"]
        if tracked["created_at"].astimezone(MSK).strftime("%Y-%m") == month:
            group = statistics[tracked["category"]]
            group[1] += 1
            group[0] += tracked["action"] == "sold"
            if tracked["reason"]:
                reasons[tracked["reason"]] = reasons.get(tracked["reason"], 0) + 1
        if shipment_id in current and not tracked["action"]:
            row = current[shipment_id]
            rows.append({**row, "photo_count": len(tracked["photos"]),
                         "age": max(1, (now.date() - row["created_at"].date()).days + 1),
                         "phase": phase(row["created_at"], tracked["extended"], now)})
    rows.sort(key=lambda row: row["created_at"], reverse=True)
    return {"rows": rows, "month": month, "statistics": statistics, "reasons": reasons}


async def apply_action(shipment_id, payload):
    action = payload.get("action")
    reason = str(payload.get("reason") or "").strip()
    if action not in ACTIONS or len(reason) > 160 or (action in {"rebuild", "dismantle"} and not reason):
        raise HTTPException(422, "Проверьте действие и укажите причину")
    now = datetime.now(MSK)
    async with db.pool().acquire() as conn, conn.transaction():
        row = await conn.fetchrow("SELECT * FROM showcase_tracking WHERE shipment_id=$1 FOR UPDATE", shipment_id)
        if not row:
            raise HTTPException(404, "Позиция не найдена")
        if row["action"]:
            if row["action"] == action:
                return
            raise HTTPException(409, "Позиция уже обработана")
        created = row["created_at"].astimezone(MSK)
        current_phase = phase(created, row["extended"], now)
        if action == "extend":
            if current_phase not in {"check", "overdue"} or now.date() >= created.date() + timedelta(days=6):
                raise HTTPException(409, "Продление недоступно для этой позиции")
            await conn.execute("UPDATE showcase_tracking SET extended=true,remind_at=NULL WHERE shipment_id=$1", shipment_id)
        elif action == "remind":
            remind_at = now + timedelta(minutes=30)
            if current_phase != "check" or remind_at.hour >= 19:
                raise HTTPException(409, "Напоминание доступно до 19:00 в день проверки")
            await conn.execute("UPDATE showcase_tracking SET remind_at=$2 WHERE shipment_id=$1", shipment_id, remind_at)
        else:
            await conn.execute(
                "UPDATE showcase_tracking SET action=$2,reason=$3,remind_at=NULL WHERE shipment_id=$1",
                shipment_id, action, reason or None)


async def select_photo_shipment(text):
    from app.web.moysklad import showcase_shipments

    matches = [row for row in await showcase_shipments() if row["number"] == text.strip().lstrip("№").strip()]
    if len(matches) != 1:
        return None
    row = matches[0]
    async with db.pool().acquire() as conn:
        await conn.execute("""
            INSERT INTO showcase_tracking(shipment_id,category,number,created_at)
            VALUES($1,$2,$3,$4) ON CONFLICT(shipment_id) DO NOTHING
        """, UUID(row["id"]), row["category"], row["number"], created_time(row["created_at"]))
    return row["id"]


def showcase_keyboard(item_id, state):
    def button(label, action):
        return InlineKeyboardButton(label, callback_data=f"show:{action}:{item_id}")
    first = [button("👌 +2 дня", "extend"), button("🔄 Пересобр.", "rebuild"), button("🗑 Разобрать", "dismantle")]
    second = [button("💰 Продан", "sold"), button("⏱ Отложить", "remind"), button("🖼 6 фото", "photos")]
    if state == "dismantle":
        return InlineKeyboardMarkup([[first[2], second[2]]])
    if state != "check":
        second.remove(second[1])
    return InlineKeyboardMarkup([first, second])


async def notify(bot, now):
    from app.bot.shifts import _send_once

    staff = await db.get_scheduled_florists(now.date().isoformat())
    if not staff:
        return
    async with db.pool().acquire() as conn:
        rows = await conn.fetch("""
            SELECT * FROM showcase_tracking
            WHERE action IS NULL AND (created_at AT TIME ZONE 'Europe/Moscow')::date <= $1::date - 4
              AND (created_at AT TIME ZONE 'Europe/Moscow')::date >= $1::date - 6
        """, now.date())
    for row in rows:
        created = row["created_at"].astimezone(MSK)
        state = phase(created, row["extended"], now)
        label = "Проверьте позицию до 19:00"
        events = []
        if state == "check":
            events.append("morning")
            if now.time() >= created.time():
                events.append("assembly")
            if row["remind_at"] and now >= row["remind_at"]:
                events.append(f"remind:{row['remind_at'].isoformat()}")
        elif state in {"overdue", "dismantle"}:
            events.append(state)
            label = "Обязательно разобрать" if state == "dismantle" else "Срок проверки истёк"
        item_id = row["shipment_id"]
        markup = showcase_keyboard(item_id, state)
        for worker in staff:
            for event in events:
                await _send_once(bot, worker["id"], now.date().isoformat(), f"showcase:{item_id}:{event}",
                                 worker["telegram_id"], f"🌷 <b>{label}</b>\n<b>Отгрузка №{escape(row['number'])}</b>"
                                 f"\n<i>Время: {now:%H:%M}</i>", reply_markup=markup, parse_mode="HTML")
