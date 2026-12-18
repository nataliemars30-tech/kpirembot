"""Private Telegram shift workflow with durable report steps and photo delivery."""
import logging
from datetime import datetime, time
from html import escape

from telegram.error import BadRequest
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, WebAppInfo

from app import db
from app.bot import keyboards as kb
from app.bot.message_style import notification, when
from app.config import PUBLIC_URL
from app.roster import NAMES, name_key
from app.utils import MSK, fmt_minutes, today

log = logging.getLogger(__name__)
OPEN = "Открыть смену"
CLOSE = "Закрыть смену"
PHOTOS_DONE = "Фото отправлены"
FINISH_PROMPT = "Пришлите фото витрины. Можно отправить несколько фото или альбом, затем нажмите «Фото отправлены»."
FRIDGE_PROMPT = "Пришлите фото холодильника. Можно отправить несколько фото или альбом, затем нажмите «Фото отправлены»."


def opening_lateness(received):
    if received.time() > time(10, 15):
        return "heavy"
    if received.time() > time(10, 5):
        return "light"
    return None


async def reply(message, heading, detail, **kwargs):
    kwargs.setdefault("reply_markup", keyboard())
    await message.reply_text(notification(heading, "REN flowers", escape(detail)),
                             parse_mode="HTML", **kwargs)


def opening_button(worker_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("📸 Открыть смену", callback_data=f"shift:{worker_id}")
    ]])



def keyboard(report=False, *, director=False, helper=False):
    if director:
        rows = [[kb.ALL_TASKS, kb.ORDERS], [kb.BOUQUET, kb.COMPOSITION]]
    elif helper:
        rows = [[kb.TASKS, kb.ORDERS]]
    else:
        rows = [[OPEN, CLOSE], [kb.BOUQUET, kb.COMPOSITION], [kb.TASKS, kb.ORDERS]]
    if report:
        rows.append([PHOTOS_DONE])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, is_persistent=True)


async def employee(update):
    chat = update.effective_chat
    user = update.effective_user
    if not chat or not user or chat.type != "private" or chat.id != user.id:
        return None
    employee = await db.get_user(user.id)
    if employee and employee["role"] == "florist" and employee.get("active", 1) and name_key(employee["name"]) != "арсен":
        return employee
    return None


async def on_duty(worker, day):
    if not worker or not worker.get("active", True):
        return False
    name = NAMES.get(name_key(worker.get("name") or ""))
    if name not in ("Аня", "Кристина"):
        return False
    scheduled = await db.get_scheduled_florists(day)
    if not any(NAMES.get(name_key(member["name"])) == name for member in scheduled):
        from app.roster_sync import sync_roster
        await sync_roster()
        scheduled = await db.get_scheduled_florists(day)
    return any(NAMES.get(name_key(member["name"])) == name for member in scheduled)


async def test_on_duty(name, day):
    return await on_duty({"name": name, "active": True}, day)


async def test_shift(update, context, step):
    if not context.user_data.get("test_florist_enabled"):
        return False
    actor = await db.get_user(update.effective_user.id)
    if not actor or actor["role"] != "director" or update.effective_chat.type != "private":
        return False
    name = context.user_data.get("test_florist_name")
    if not name:
        await reply(update.effective_message, "🧪 Тест смены", "Сначала выберите профиль через /start.")
    elif not await test_on_duty(name, today()):
        await reply(update.effective_message, "🧪 Сегодня выходной", f"{name} не стоит в графике смен.")
    else:
        context.user_data["test_florist_photo"] = step
        await reply(update.effective_message, "🧪 Тест смены", f"Пришлите фото чека {'открытия' if step == 'open' else 'закрытия'}. Рабочая смена не изменится.")
    return True


async def pending_report(worker_id):
    async with db.pool().acquire() as conn:
        return db.row_to_dict(await conn.fetchrow("""
            SELECT * FROM shifts WHERE user_id=$1 AND report_step IN ('receipt','fridge','display')
            ORDER BY date DESC LIMIT 1
        """, worker_id))


async def start_open(update, context):
    if await test_shift(update, context, "open"):
        return
    worker = await employee(update)
    if not worker:
        await reply(update.effective_message, "🔒 Действие недоступно", "Проверьте привязку профиля через /start.")
        return
    if not await on_duty(worker, today()):
        await reply(update.effective_message, "🌿 Сегодня выходной", "В графике нет вашей смены.")
        return
    if await db.has_receipt(worker["id"], today()):
        await reply(update.effective_message, "✅ Смена открыта", "Чек уже принят.")
        return
    await db.start_shift(worker["id"], today())
    context.user_data["shift_open_photo"] = today()
    context.user_data.pop("shift_close_photo", None)
    await reply(update.effective_message, "☀️ Открытие смены", "Пришлите фото чека до 10:05.",
                reply_markup=keyboard())


async def start_close(update, context):
    if await test_shift(update, context, "close"):
        return
    worker = await employee(update)
    if not worker:
        await reply(update.effective_message, "🔒 Действие недоступно", "Проверьте привязку профиля через /start.")
        return
    existing = await pending_report(worker["id"])
    if existing is None and not await on_duty(worker, today()):
        await reply(update.effective_message, "🌿 Сегодня выходной", "В графике нет вашей смены.")
        return
    if existing is None and await db.has_shift_closed(worker["id"], today()):
        await reply(update.effective_message, "✅ Смена закрыта", "Фотоотчёт уже принят.")
        return
    if existing is None:
        await db.start_shift(worker["id"], today())
        async with db.pool().acquire() as conn:
            await conn.execute("""
                UPDATE shifts SET report_step='receipt' WHERE user_id=$1 AND date=$2 AND report_step IS NULL
            """, worker["id"], today())
    context.user_data.pop("shift_open_photo", None)
    context.user_data["shift_close_photo"] = existing["date"] if existing else today()
    step = existing["report_step"] if existing else "receipt"
    prompts = {"receipt": "Пришлите фото чека закрытия смены.", "fridge": FRIDGE_PROMPT, "display": FINISH_PROMPT}
    await reply(update.effective_message, "🌙 Закрытие смены", prompts[step],
                reply_markup=keyboard(report=step != "receipt"))


async def photo(update, context, worker):
    if not worker or not await employee(update):
        return False
    msg = update.effective_message
    received = msg.date.astimezone(MSK) if msg.date else datetime.now(MSK)
    day = received.date().isoformat()
    receipt_id = msg.photo[-1].file_id
    opening = context.user_data.get("shift_open_photo") == day
    report = None if opening else await pending_report(worker["id"])
    if report and report["date"] < day and context.user_data.get("shift_close_photo") != report["date"]:
        current = await db.get_shift(worker["id"], day)
        if current and not current["open_receipt_photo"] and await on_duty(worker, day):
            report = None
    if report:
        async with db.pool().acquire() as conn, conn.transaction():
            shift = await conn.fetchrow("SELECT * FROM shifts WHERE user_id=$1 AND date=$2 FOR UPDATE",
                                        worker["id"], report["date"])
            step = shift["report_step"]
            if step == "receipt":
                work_start = datetime.combine(datetime.fromisoformat(shift["date"]).date(), time(10))
                start = work_start
                if shift["receipt_time"]:
                    start = datetime.combine(work_start.date(), time.fromisoformat(shift["receipt_time"]))
                wall = received.replace(tzinfo=None)
                overtime = max(0, int((wall - work_start.replace(hour=21)).total_seconds() // 60))
                worked = max(0, int((wall-start).total_seconds() // 60)) if shift["receipt_time"] else None
                await conn.execute("""
                    UPDATE shifts SET close_receipt_photo=$3,closed_at=$4,close_received_at=$5,
                        overtime_minutes=$6,worked_minutes=$7,close_receipt_album=$8,
                        close_receipt_message_id=$9,report_step='fridge'
                    WHERE user_id=$1 AND date=$2
                """, worker["id"], shift["date"], receipt_id, received.strftime("%H:%M"), received,
                    overtime, worked, msg.media_group_id, msg.message_id)
            elif step in ("fridge", "display"):
                is_receipt = msg.message_id == shift["close_receipt_message_id"] or (
                    msg.media_group_id and msg.media_group_id == shift["close_receipt_album"])
                if not is_receipt:
                    await conn.execute("""
                        INSERT INTO shift_report_photos(user_id,date,stage,message_id,file_id)
                        VALUES($1,$2,$3,$4,$5) ON CONFLICT DO NOTHING
                    """, worker["id"], shift["date"], step, msg.message_id, receipt_id)
                return True
            else:
                return False
        summary = f"Чек принят. Смена закрыта в {received:%H:%M}."
        if overtime:
            summary += f" Переработка: {fmt_minutes(overtime)}."
        await reply(msg, "🌙 Чек принят", summary + "\n\n" + FRIDGE_PROMPT, reply_markup=keyboard(report=True))
        return True

    if not await on_duty(worker, day):
        return False
    shift = await db.get_shift(worker["id"], day)
    waiting = shift and not shift.get("open_receipt_photo") and not shift.get("closed_at")
    # Task photos and product photos have priority unless the user explicitly opened the shift.
    if not opening and (not waiting or any(context.user_data.get(key) for key in (
        "pending_task_id", "pending_custom_task_id", "manual_task_type", "adding_bouquet",
        "bouquet_cost_step", "bouquet_photo", "adding_composition", "composition_cost_step", "composition_photo",
    ))):
        return False
    await db.start_shift(worker["id"], day)
    late_type = opening_lateness(received)
    async with db.pool().acquire() as conn:
        saved = await conn.fetchval("""
            UPDATE shifts SET open_receipt_photo=$3, receipt_time=$4, late_type=$5
            WHERE user_id=$1 AND date=$2 AND open_receipt_photo IS NULL AND closed_at IS NULL RETURNING user_id
        """, worker["id"], day, receipt_id, received.strftime("%H:%M"), late_type)
    context.user_data.pop("shift_open_photo", None)
    if saved:
        status = "Опоздание зафиксировано." if late_type else "Чек принят вовремя."
        if late_type == "heavy":
            director = await db.get_director()
            if director and director.get("telegram_id"):
                await _send_once(
                    context.bot, worker["id"], day, "opened-heavy", director["telegram_id"],
                    notification("⚠️ Смена открыта с опозданием", worker["name"],
                                 f"{when(day, received.strftime('%H:%M'))} · Опоздание типа 2"),
                    parse_mode="HTML",
                )
        await reply(msg, "✅ Смена открыта", f"{received:%H:%M} · {status}", reply_markup=keyboard())
    return True


async def finish_photos(update, context):
    worker = await employee(update)
    if not worker:
        return
    report = await pending_report(worker["id"])
    if not report:
        return
    async with db.pool().acquire() as conn, conn.transaction():
        shift = await conn.fetchrow("SELECT * FROM shifts WHERE user_id=$1 AND date=$2 FOR UPDATE",
                                    worker["id"], report["date"])
        step = shift["report_step"]
        if step not in ("fridge", "display"):
            return
        photos = await conn.fetchval("SELECT count(*) FROM shift_report_photos WHERE user_id=$1 AND date=$2 AND stage=$3",
                                     worker["id"], shift["date"], step)
        if photos:
            await conn.execute("UPDATE shifts SET report_step=$3 WHERE user_id=$1 AND date=$2",
                               worker["id"], shift["date"], "display" if step == "fridge" else "done")
    if photos:
        if step == "display":
            context.user_data.pop("shift_close_photo", None)
        text = FINISH_PROMPT if step == "fridge" else "Фотоотчёт принят."
    else:
        text = "Сначала пришлите хотя бы одну фотографию для этого шага."
    await reply(update.effective_message, "📷 Фотоотчёт смены", text,
                reply_markup=keyboard(report=not photos or step == "fridge"))


async def notify(bot, kind, day):
    for worker in await db.get_scheduled_florists(day):
        worker_id = worker["id"]
        shift = await db.get_shift(worker_id, day)
        if kind == "close" and shift and shift["closed_at"]:
            continue
        opened = bool(shift and shift["open_receipt_photo"])
        if kind not in ("open", "close") and opened:
            continue
        if kind == "open" and opened:
            director = await db.get_director()
            if director and director.get("telegram_id"):
                await _send_once(bot, worker_id, day, "opened-at-ten", director["telegram_id"],
                                 notification("☀️ Смена открыта", worker["name"], when(day, shift["receipt_time"])),
                                 parse_mode="HTML")
            continue
        async with db.pool().acquire() as conn:
            claimed = await conn.fetchval("""
                INSERT INTO shift_notifications(user_id,date,kind) VALUES($1,$2,$3)
                ON CONFLICT DO NOTHING RETURNING user_id
            """, worker_id, day, kind)
        if not claimed:
            continue
        try:
            await db.start_shift(worker_id, day)
            if kind == "close":
                async with db.pool().acquire() as conn:
                    await conn.execute("UPDATE shifts SET report_step='receipt' WHERE user_id=$1 AND date=$2 AND report_step IS NULL AND closed_at IS NULL",
                                       worker_id, day)
            if kind == "close":
                label, callback = "📸 Закрыть смену", f"close_shift:{worker_id}"
                text = notification("🌙 Закрытие смены", "REN flowers", "21:00 · Чек, холодильник, витрина")
            else:
                label, callback = "📸 Открыть смену", f"shift:{worker_id}"
                detail = "10:00 · Пришлите чек до 10:05" if kind == "open" else "Чек открытия ещё не получен. Пришлите фото."
                text = notification("☀️ Открытие смены" if kind == "open" else "⚠️ Чек ещё не получен", "REN flowers", detail)
            await bot.send_message(worker["telegram_id"], text, parse_mode="HTML",
                                   reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=callback)]]))
            # Menu buttons call the same guarded handlers as the commands.
        except Exception:
            log.exception("Shift notification %s failed for %s", kind, worker_id)
            async with db.pool().acquire() as conn:
                await conn.execute("DELETE FROM shift_notifications WHERE user_id=$1 AND date=$2 AND kind=$3",
                                   worker_id, day, kind)


async def _send_once(bot, worker_id, day, kind, telegram_id, message, *, fallback_without_photo=False, **kwargs):
    async with db.pool().acquire() as conn:
        claimed = await conn.fetchval(
            """INSERT INTO shift_notifications(user_id,date,kind) VALUES($1,$2,$3)
               ON CONFLICT DO NOTHING RETURNING user_id""", worker_id, day, kind)
    if not claimed:
        return True
    try:
        if "parse_mode" not in kwargs:
            message = escape(message)
            kwargs["parse_mode"] = "HTML"
        if photo := kwargs.pop("photo", None):
            try:
                await bot.send_photo(telegram_id, photo=photo, caption=message, **kwargs)
            except BadRequest:
                if not fallback_without_photo:
                    raise
                log.warning("Photo rejected for alert %s, sending text", kind)
                await bot.send_message(telegram_id, message, **kwargs)
        else:
            await bot.send_message(telegram_id, message, **kwargs)
        return True
    except Exception:
        log.exception("Shift alert delivery failed: %s", kind)
        async with db.pool().acquire() as conn:
            await conn.execute(
                "DELETE FROM shift_notifications WHERE user_id=$1 AND date=$2 AND kind=$3",
                worker_id, day, kind)
        return False


async def escalate_unopened(bot, day):
    director = await db.get_director()
    if not director or not director.get("telegram_id"):
        return
    for worker in await db.get_scheduled_florists(day):
        worker_id = worker["id"]
        shift = await db.get_shift(worker_id, day)
        if shift and shift["open_receipt_photo"]:
            continue
        journal = InlineKeyboardMarkup([[
            InlineKeyboardButton("Учёт смен и опозданий", web_app=WebAppInfo(f"{PUBLIC_URL}/?shiftJournal=1"))
        ]]) if PUBLIC_URL.startswith("https://") else None
        delivered = await _send_once(
            bot, worker_id, day, "unopened-director", director["telegram_id"],
            notification("🚨 Смена не открыта после 10:15", worker["name"],
                         f"Время проверки: {when(day, '10:20')}"), reply_markup=journal, parse_mode="HTML")
        if delivered:
            await _send_once(
                bot, worker_id, day, "unopened-mirror", worker["telegram_id"],
                notification("⚠️ Директор уведомлён об опоздании", "Смена не открыта",
                             f"{when(day, '10:20')} · Пришлите фото чека открытия"),
                reply_markup=opening_button(worker_id), parse_mode="HTML")
