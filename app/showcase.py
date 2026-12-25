"""Showcase workflow attached to existing MoySklad shipment IDs."""
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from fastapi import HTTPException
from html import escape

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from app import db
from app.utils import MSK

ACTIONS = {"sold", "rebuild", "dismantle", "extend", "remind"}


async def save_photos(shipment_id, photos, *, replace=False, expected_count=None):
    """Store a whole validated batch and its references in one transaction."""
    if not 1 <= len(photos) <= 6 or (replace and len(photos) != 6):
        raise HTTPException(422, "Выберите от 1 до 6 фото; для замены — все 6")
    async with db.pool().acquire() as conn, conn.transaction():
        row = await conn.fetchrow("SELECT photos, action FROM showcase_tracking WHERE shipment_id=$1 FOR UPDATE", shipment_id)
        if not row:
            raise HTTPException(404, "Позиция не найдена. Обновите витрину")
        if row["action"]:
            raise HTTPException(409, "Позиция уже обработана")
        previous = list(row["photos"])
        if expected_count is not None and expected_count != len(previous):
            raise HTTPException(409, "Фото уже изменились. Откройте карточку заново")
        if not replace and len(previous) + len(photos) > 6:
            raise HTTPException(409, "У позиции может быть только 6 фото")
        refs = [] if replace else previous
        for media_type, content in photos:
            photo_id = uuid4()
            await conn.execute("INSERT INTO showcase_photo_files(id,shipment_id,media_type,content) VALUES($1,$2,$3,$4)",
                               photo_id, shipment_id, media_type, content)
            refs.append(f"web:{photo_id}")
        await conn.execute("UPDATE showcase_tracking SET photos=$2 WHERE shipment_id=$1", shipment_id, refs)
        if replace:
            await conn.execute("DELETE FROM showcase_photo_files WHERE shipment_id=$1 AND NOT (id = ANY($2::uuid[]))",
                               shipment_id, [UUID(ref[4:]) for ref in refs])
    return len(refs)


async def photo_media(ref):
    """Telegram file_id or persistent Mini App photo, also usable by bot alerts."""
    if not ref.startswith("web:"):
        return ref
    async with db.pool().acquire() as conn:
        content = await conn.fetchval("SELECT content FROM showcase_photo_files WHERE id=$1", UUID(ref[4:]))
    if content is None:
        raise HTTPException(404, "Фото не найдено")
    return bytes(content)


async def photo_content(ref, bot=None):
    if ref.startswith("web:"):
        async with db.pool().acquire() as conn:
            row = await conn.fetchrow("SELECT media_type,content FROM showcase_photo_files WHERE id=$1", UUID(ref[4:]))
        if row is None:
            raise HTTPException(404, "Фото не найдено")
        return row["media_type"], bytes(row["content"])
    if bot is None:
        raise HTTPException(503, "Фото из Telegram временно недоступно")
    file = await bot.get_file(ref)
    return "image/jpeg", bytes(await file.download_as_bytearray())


async def day_items(day):
    """Current shelf decisions, projected from the same tracking rows; no KPI tasks."""
    now = datetime.now(MSK)
    if day != now.date().isoformat():
        return []
    async with db.pool().acquire() as conn:
        tracked = await conn.fetch("""
            SELECT * FROM showcase_tracking WHERE action IS NULL AND active_on_shelf=true
              AND last_seen_at IS NOT NULL
              AND (created_at AT TIME ZONE 'Europe/Moscow')::date <= $1::date - 4
            ORDER BY created_at, shipment_id
        """, now.date())
    rows = []
    for row in tracked:
        created = row["created_at"].astimezone(MSK)
        state = phase(created, row["extended"], now, row["extended_at"])
        if state not in {"check", "overdue", "dismantle"}:
            continue
        rows.append({"id": str(row["shipment_id"]), "number": row["number"], "category": row["category"],
                     "created_at": created, "photo_count": len(row["photos"]), "phase": state,
                     "age": max(1, (now.date() - created.date()).days + 1),
                     "price_kopecks": row["price_kopecks"], "cost_kopecks": row["cost_kopecks"]})
    return rows


def created_time(value):
    parsed = datetime.fromisoformat(value)
    return MSK.localize(parsed) if parsed.tzinfo is None else parsed.astimezone(MSK)


def phase(created, extended, now, extended_at=None):
    check = created.date() + timedelta(days=4)
    if extended:
        cutoff = extended_at + timedelta(days=2) if extended_at else MSK.localize(datetime.combine(check + timedelta(days=2), created.time()))
        return "dismantle" if now >= cutoff else "extended"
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
    async with db.pool().acquire() as conn, conn.transaction():
        if current:
            await conn.executemany("""
                INSERT INTO showcase_tracking(shipment_id,category,number,created_at,price_kopecks,cost_kopecks,last_seen_at,active_on_shelf)
                VALUES($1,$2,$3,$4,$5,$6,$7,true) ON CONFLICT(shipment_id) DO UPDATE SET
                    price_kopecks=excluded.price_kopecks,cost_kopecks=excluded.cost_kopecks,last_seen_at=excluded.last_seen_at,
                    active_on_shelf=true
            """, [(key, row["category"], row["number"] or "", row["created_at"], row["price_kopecks"], row["cost_kopecks"], now)
                  for key, row in current.items()])
        await conn.execute("UPDATE showcase_tracking SET active_on_shelf=false WHERE active_on_shelf=true AND NOT (shipment_id = ANY($1::uuid[]))",
                           list(current))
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
                         "phase": phase(row["created_at"], tracked["extended"], now, tracked["extended_at"])})
    rows.sort(key=lambda row: row["created_at"], reverse=True)
    return {"rows": rows, "month": month, "statistics": statistics, "reasons": reasons}


async def apply_action(shipment_id, payload, actor_id=None):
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
        current_phase = phase(created, row["extended"], now, row["extended_at"])
        if action == "extend":
            if current_phase != "check":
                raise HTTPException(409, "Продление недоступно для этой позиции")
            await conn.execute("UPDATE showcase_tracking SET extended=true,extended_at=$2,remind_at=NULL,reacted_at=$2,reacted_by=$3 WHERE shipment_id=$1", shipment_id, now, actor_id)
        elif action == "remind":
            minutes = payload.get("minutes", 30)
            if type(minutes) is not int or minutes not in (15, 30, 60):
                raise HTTPException(422, "Выберите 15, 30 минут или 1 час")
            remind_at = now + timedelta(minutes=minutes)
            if current_phase != "check" or remind_at.hour >= 19:
                raise HTTPException(409, "Напоминание доступно до 19:00 в день проверки")
            await conn.execute("UPDATE showcase_tracking SET remind_at=$2,reacted_at=$3,reacted_by=$4 WHERE shipment_id=$1", shipment_id, remind_at, now, actor_id)
        else:
            await conn.execute(
                "UPDATE showcase_tracking SET action=$2,reason=$3,remind_at=NULL,reacted_at=$4,reacted_by=$5 WHERE shipment_id=$1",
                shipment_id, action, reason or None, now, actor_id)


def _norm_shipment_number(value: str) -> str:
    cleaned = str(value or "").strip().lstrip("№").strip()
    return cleaned.lstrip("0") or "0" if cleaned.isdigit() else cleaned.casefold()


async def select_photo_shipment(text, category=None):
    from app.web.moysklad import showcase_shipments

    target = _norm_shipment_number(text)
    matches = [row for row in await showcase_shipments()
               if _norm_shipment_number(row["number"]) == target
               and (category is None or row["category"] == category)]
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
        first = first[1:]
        second = [second[0], second[2]]
    return InlineKeyboardMarkup([first, second])


def showcase_reminder_keyboard(item_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(label, callback_data=f"show:remind{minutes}:{item_id}")
        for minutes, label in ((15, "⏱ 15м"), (30, "⏱ 30м"), (60, "⏱ 1ч"))
    ]])


def _money(value):
    return "нет данных" if value is None else f"{value / 100:,.2f}".replace(",", " ").replace(".", ",") + " ₽"


MAX_CHECK_ALERTS = 10
CHECK_ALERT_INTERVAL = timedelta(minutes=5)


def next_check_event(now, assembly_at, remind_at, deliveries):
    """Choose one check message, with the daily cap including morning and timed notices."""
    if now.hour >= 19 or len(deliveries) >= MAX_CHECK_ALERTS:
        return None
    if not deliveries:
        return "morning"
    last_sent = max(deliveries.values())
    if now - last_sent < CHECK_ALERT_INTERVAL:
        return None
    if remind_at:
        if now < remind_at:
            return None
        key = f"remind:{remind_at.isoformat()}"
        if key not in deliveries:
            return key
    if now >= assembly_at and "assembly" not in deliveries:
        return "assembly"
    return f"retry:{now:%H%M}"


async def notify_check_worker(bot, worker, director, row, now, subject, details, photo):
    from app.bot.message_style import notification
    from app.bot.shifts import _send_once

    day = now.date().isoformat()
    item_id = row["shipment_id"]
    prefix = f"showcase:{item_id}:"
    created = row["created_at"].astimezone(MSK)
    assembly = MSK.localize(datetime.combine(now.date(), created.time()))
    async with db.pool().acquire() as conn:
        recorded = await conn.fetch("""
            SELECT kind,created_at FROM shift_notifications
            WHERE user_id=$1 AND date=$2 AND kind LIKE $3
        """, worker["id"], day, prefix + "%")
    deliveries = {event["kind"][len(prefix):]: event["created_at"] for event in recorded
                  if event["kind"] in {prefix + "morning", prefix + "assembly"}
                  or event["kind"].startswith((prefix + "retry:", prefix + "remind:"))}
    event = next_check_event(now, assembly, row["remind_at"], deliveries)
    count = len(deliveries)
    if event:
        delivered = await _send_once(
            bot, worker["id"], day, prefix + event, worker["telegram_id"],
            notification("🌷 Проверьте позицию до 19:00", subject, details),
            reply_markup=showcase_keyboard(item_id, "check"), parse_mode="HTML", photo=photo, fallback_without_photo=True,
        )
        count += int(delivered)
    if count < MAX_CHECK_ALERTS or not director or not director.get("telegram_id"):
        return
    delivered = await _send_once(
        bot, worker["id"], day, prefix + "no-response-director", director["telegram_id"],
        notification("🚨 Витрина: 10 уведомлений без ответа",
                     f"{subject} · {worker['name']}", details),
        parse_mode="HTML", photo=photo, fallback_without_photo=True,
    )
    if delivered and director["telegram_id"] != worker["telegram_id"]:
        await _send_once(
            bot, worker["id"], day, prefix + "no-response-mirror", worker["telegram_id"],
            notification("⚠️ Директор уведомлён", subject, details),
            reply_markup=showcase_keyboard(item_id, "check"), parse_mode="HTML",
        )


async def notify(bot, now):
    from app.bot.message_style import notification, when
    from app.bot.shifts import _send_once

    day = now.date().isoformat()
    staff = await db.get_scheduled_florists(day)
    director = await db.get_director()
    async with db.pool().acquire() as conn:
        rows = await conn.fetch("""
            SELECT * FROM showcase_tracking
            WHERE action IS NULL AND (created_at AT TIME ZONE 'Europe/Moscow')::date <= $1::date - 4
              AND last_seen_at >= $2::timestamptz - interval '30 minutes'
        """, now.date(), now)
    for row in rows:
        created = row["created_at"].astimezone(MSK)
        state = phase(created, row["extended"], now, row["extended_at"])
        label = {
            "check": "Проверьте позицию до 19:00",
            "overdue": "Срок проверки истёк",
            "dismantle": "Обязательно разобрать",
        }.get(state)
        if not label:
            continue
        item_id = row["shipment_id"]
        details = (f"Сборка: {when(created.date().isoformat(), created.strftime('%H:%M'))}\n"
                   f"Цена: {_money(row['price_kopecks'])} · Себестоимость: {_money(row['cost_kopecks'])}")
        subject = f"Отгрузка №{row['number']}"
        try:
            photo = await photo_media(row["photos"][0]) if row["photos"] else None
        except HTTPException:
            photo = None  # The decision alert must still be delivered without a photo.
        for worker in staff:
            if state == "check":
                await notify_check_worker(bot, worker, director, row, now, subject, details, photo)
            else:
                event_day = created.date().isoformat()
                await _send_once(bot, worker["id"], event_day, f"showcase:{item_id}:{state}",
                                 worker["telegram_id"], notification(f"🌷 {label}", subject, details),
                                 reply_markup=showcase_keyboard(item_id, state), parse_mode="HTML", photo=photo, fallback_without_photo=True)
        if director and director.get("telegram_id"):
            check_day = created.date() + timedelta(days=4)
            if now.date() == check_day:
                await _send_once(bot, director["id"], day, f"showcase:{item_id}:director-check",
                                 director["telegram_id"],
                                 notification("🌷 Не продано 5 дней", subject, details), parse_mode="HTML", photo=photo, fallback_without_photo=True)
            if state == "dismantle":
                await _send_once(bot, director["id"], created.date().isoformat(), f"showcase:{item_id}:director-final",
                                 director["telegram_id"],
                                 notification("🚨 Обязательно разобрать", subject, details), parse_mode="HTML", photo=photo, fallback_without_photo=True)
