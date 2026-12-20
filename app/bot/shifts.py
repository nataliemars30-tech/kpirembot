"""Private Telegram shift workflow with durable report steps and photo delivery."""
import logging
from datetime import datetime, time
from html import escape

from telegram.error import BadRequest
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup

from app import db
from app.bot import keyboards as kb
from app.shift_sheet import sync_shift_sheet
from app.roster import NAMES, name_key
from app.utils import MSK, fmt_minutes, today

log = logging.getLogger(__name__)
OPEN = "Открыть смену"
CLOSE = "Закрыть смену"
OPEN_PROMPT = "☀️ Чтобы открыть смену, пришли фото чека."
CLOSE_PROMPT = "🌙 Чтобы закрыть смену, пришли фото чека."
FRIDGE_PROMPT = "✅ Чек принят. ❄️ Далее пришли фото холодильника (можно несколько)."
LATE_PROMPT = "⚠️ Смена до сих пор не открыта. Зафиксировано опоздание, пришли фото чека."
HEAVY_PROMPT = "⚠️ Смена не открыта уже 15 минут. Начинается опоздание 2-й категории. Срочно пришли фото чека."


def opening_lateness(received):
    if received.time() > time(10, 15):
        return "heavy"
    if received.time() >= time(10, 6):
        return "light"
    return None


def opening_minutes(clock, late_type):
    parsed = time.fromisoformat(clock)
    return max(0, parsed.hour * 60 + parsed.minute - 600) if late_type else 0


def opening_details(clock, late_type):
    if late_type is None:
        return ""
    minutes = opening_minutes(clock, late_type)
    category = 1 if late_type == "light" else 2
    return f" Зафиксировано опоздание {category}-й категории ({minutes} минут)."


async def reply(message, text, detail=None):
    if detail:
        text += f" {escape(detail)}"
    await message.reply_text(text, parse_mode="HTML", reply_markup=keyboard())


def opening_button(worker_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("📸 Открыть смену", callback_data=f"shift:{worker_id}")
    ]])



def keyboard(*, director=False, helper=False):
    if director:
        rows = [[kb.ALL_TASKS, kb.ORDERS], [kb.BOUQUET, kb.COMPOSITION]]
    elif helper:
        rows = [[kb.TASKS, kb.ORDERS]]
    else:
        rows = [[OPEN, CLOSE], [kb.NEW_TASK, kb.TASKS, kb.ORDERS],
                [kb.SHOWCASE, kb.ADD_BOUQUET, kb.ADD_COMPOSITION]]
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
    def matches(member):
        return NAMES.get(name_key(member["name"])) == name

    scheduled = await db.get_scheduled_florists(day)
    if not any(map(matches, scheduled)):
        from app.roster_sync import sync_roster
        await sync_roster()
        scheduled = await db.get_scheduled_florists(day)
    return any(map(matches, scheduled))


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
    shift = await db.get_shift(worker["id"], today())
    if shift and shift["open_receipt_photo"]:
        await reply(update.effective_message, f"ℹ️ Смена уже открыта с <b>{shift['receipt_time']}</b>. Чек принят.")
        return
    await db.start_shift(worker["id"], today())
    context.user_data["shift_open_photo"] = today()
    context.user_data.pop("shift_close_photo", None)
    await reply(update.effective_message, OPEN_PROMPT)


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
    if existing is None:
        shift = await db.get_shift(worker["id"], today())
        if not shift or not shift["open_receipt_photo"]:
            await reply(update.effective_message, "⚠️ Смена сегодня не открывалась, закрывать нечего.")
            return
        if shift["closed_at"]:
            await reply(update.effective_message, f"ℹ️ Смена уже закрыта в <b>{shift['closed_at']}</b>. Чек принят.")
            return
        async with db.pool().acquire() as conn:
            await conn.execute("""
                UPDATE shifts SET report_step='receipt' WHERE user_id=$1 AND date=$2 AND report_step IS NULL
            """, worker["id"], today())
    context.user_data.pop("shift_open_photo", None)
    context.user_data["shift_close_photo"] = existing["date"] if existing else today()
    step = existing["report_step"] if existing else "receipt"
    await reply(update.effective_message, CLOSE_PROMPT if step == "receipt" else FRIDGE_PROMPT)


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
    if not report and getattr(msg, "media_group_id", None) and not opening:
        async with db.pool().acquire() as conn:
            report = await conn.fetchrow("""
                SELECT date FROM shifts WHERE user_id=$1 AND fridge_album=$2 AND report_step='done'
            """, worker["id"], msg.media_group_id)
    if report:
        if not await on_duty(worker, report["date"]):
            return False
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
                    UPDATE shifts SET close_receipt_photo=$3,close_received_at=$4,
                        overtime_minutes=$5,worked_minutes=$6,close_receipt_album=$7,
                        close_receipt_message_id=$8,report_step='fridge'
                    WHERE user_id=$1 AND date=$2
                """, worker["id"], shift["date"], receipt_id, received,
                    overtime, worked, msg.media_group_id, msg.message_id)
            elif step in ("fridge", "display", "done"):
                is_receipt = msg.message_id == shift["close_receipt_message_id"] or (
                    msg.media_group_id and msg.media_group_id == shift["close_receipt_album"])
                recent_close = bool(shift["close_received_at"] and
                    (received - shift["close_received_at"].astimezone(MSK)).total_seconds() <= 3600)
                if is_receipt or (step == "done" and shift["fridge_album"] != msg.media_group_id and not recent_close):
                    return True
                inserted = await conn.fetchval("""
                    INSERT INTO shift_report_photos(user_id,date,stage,message_id,file_id)
                    VALUES($1,$2,'fridge',$3,$4) ON CONFLICT DO NOTHING RETURNING message_id
                """, worker["id"], shift["date"], msg.message_id, receipt_id)
                if step != "done":
                    close_clock = shift["closed_at"] or shift["close_received_at"].astimezone(MSK).strftime("%H:%M")
                    await conn.execute("""
                        UPDATE shifts SET report_step='done',fridge_album=$3,closed_at=$4
                        WHERE user_id=$1 AND date=$2
                    """, worker["id"], shift["date"], msg.media_group_id, close_clock)
            else:
                return False
        if step == "receipt":
            await reply(msg, FRIDGE_PROMPT)
            return True
        if step != "done":
            context.user_data.pop("shift_close_photo", None)
            context.application.create_task(sync_shift_sheet())
            await reply(msg, f"🌙 Смена закрыта в <b>{close_clock}</b>. Чек и фотоотчёт приняты.")
            overtime = fmt_minutes(shift["overtime_minutes"] or 0)
            await send_director_photo(
                context.bot, worker, shift["date"], "close-receipt",
                f"🌙 Флорист <b>{escape(worker['name'])}</b> закрыла смену в <b>{close_clock}</b>. "
                f"Переработка: {overtime}.", shift["close_receipt_photo"],
            )
        if inserted:
            await send_director_photo(context.bot, worker, shift["date"], f"fridge-{msg.message_id}",
                                      f"❄️ Холодильник · <b>{escape(worker['name'])}</b>", receipt_id)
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
            UPDATE shifts SET open_receipt_photo=$3, receipt_time=$4, late_type=$5, late_minutes=$6
            WHERE user_id=$1 AND date=$2 AND open_receipt_photo IS NULL AND closed_at IS NULL RETURNING user_id
        """, worker["id"], day, receipt_id, received.strftime("%H:%M"), late_type,
            opening_minutes(received.strftime("%H:%M"), late_type))
    context.user_data.pop("shift_open_photo", None)
    if saved:
        context.application.create_task(sync_shift_sheet())
        clock = received.strftime("%H:%M")
        detail = opening_details(clock, late_type)
        await reply(msg, f"✅ Смена открыта в <b>{clock}</b>. Чек принят.{detail}")
        await send_director_photo(
            context.bot, worker, day, "opened-heavy" if late_type == "heavy" else "opened-receipt",
            director_opened(worker, clock, late_type), receipt_id,
        )
    return True


def director_opened(worker, clock, late_type):
    icon = "⚠️" if late_type else "☀️"
    return (f"{icon} Флорист <b>{escape(worker['name'])}</b> открыла смену в <b>{clock}</b>."
            + opening_details(clock, late_type))


async def send_director_photo(bot, worker, day, kind, message, photo):
    director = await db.get_director()
    if director and director.get("telegram_id"):
        await _send_once(bot, worker["id"], day, kind, director["telegram_id"], message,
                         photo=photo, parse_mode="HTML")


async def notify(bot, kind, day):
    for worker in await db.get_scheduled_florists(day):
        worker_id = worker["id"]
        shift = await db.get_shift(worker_id, day)
        opened = bool(shift and shift["open_receipt_photo"])
        if kind == "close":
            if not opened or shift.get("close_receipt_photo") or shift["closed_at"]:
                continue
            async with db.pool().acquire() as conn:
                await conn.execute("""
                    UPDATE shifts SET report_step='receipt'
                    WHERE user_id=$1 AND date=$2 AND report_step IS NULL AND closed_at IS NULL
                """, worker_id, day)
            text = CLOSE_PROMPT
        elif opened:
            if kind == "open":
                await send_director_photo(bot, worker, day, "opened-at-ten",
                                          director_opened(worker, shift["receipt_time"], shift.get("late_type")),
                                          shift["open_receipt_photo"])
            continue
        else:
            await db.start_shift(worker_id, day)
            if kind == "open":
                text = f"☀️ Доброе утро, <b>{escape(worker['name'])}</b>! Пора открыть смену. Чтобы открыть смену, пришли фото чека."
            else:
                text = HEAVY_PROMPT if kind == "open-followup-1015" else LATE_PROMPT
        await _send_once(bot, worker_id, day, kind, worker["telegram_id"], text, parse_mode="HTML")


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
        delivered = await _send_once(
            bot, worker_id, day, "unopened-director", director["telegram_id"],
            f"🚨 Тревога: смена не открыта в <b>10:20</b>. Флорист <b>{escape(worker['name'])}</b> не вышла на связь с чеком открытия.",
            parse_mode="HTML")
        if delivered:
            await _send_once(
                bot, worker_id, day, "unopened-mirror", worker["telegram_id"],
                "🚨 Смена не открыта в <b>10:20</b>. Директор уведомлён об опоздании. Пришли фото чека, чтобы открыть смену.",
                parse_mode="HTML")
