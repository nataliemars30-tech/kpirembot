import logging
from html import escape
from secrets import token_hex
import re
from datetime import date as _date, datetime, timedelta

from telegram import BotCommand, BotCommandScopeChat, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from app import db
from app.access import is_manager
from app.order_workflow import ORDER_STATUSES, order_status
from app.bot.message_style import notification, when
from app.bot import task_completion, task_list, long_tasks
from app.bot import keyboards as kb
from app.roster import NAMES, name_key
from app.config import ANTHROPIC_API_KEY, PUBLIC_URL
from app.bot import florist_tasks, shifts, order_approvals
from app.kpi import (TASK_LABELS, RATING_LABELS, calc_kpi, format_custom_tasks_stats,
                     format_kpi, format_sales_report, premium_from_stats)
from app.lateness import format_summary, monthly, team_report
from app.utils import MSK, fmt_minutes, fmt_money, now_iso, now_time, today, year_month

log = logging.getLogger(__name__)

TASK_DIFFICULTY_LABELS = {"light": "🌱 Когда-нибудь", "normal": "⭐️ Обычная", "hard": "❗️ Срочная"}
TASK_DIFFICULTY_WEIGHTS = {"light": 1, "normal": 1, "hard": 1}


async def is_director(tid: int) -> bool:
    u = await db.get_user(tid)
    return bool(u and u.get("active", True) and u["role"] == "director")


async def cmd_bind_arsen(update, ctx):
    director = await db.get_user(update.effective_user.id)
    if not director or director["role"] != "director" or update.effective_chat.type != "private":
        return
    if len(ctx.args) != 1 or not ctx.args[0].isascii() or not ctx.args[0].isdigit():
        await update.message.reply_text("Формат: /arsen Telegram_ID. Арсен может узнать свой ID командой /myid.", parse_mode="HTML")
        return
    target = await db.get_user(int(ctx.args[0]))
    if not target or not target.get("active") or name_key(target["name"]) != "арсен":
        await update.message.reply_text("<b>Активный аккаунт Арсена с таким ID не найден.</b>", parse_mode="HTML")
        return
    await db.set_setting("arsen_manager_telegram_id", str(target["telegram_id"]))
    await set_user_commands(ctx.bot, target["telegram_id"], target["role"])
    await update.message.reply_text("<b>Доступ Арсена подтверждён.</b>", parse_mode="HTML")


async def cmd_myid(update, ctx):
    if update.effective_chat.type == "private":
        await update.message.reply_text(f"<b>Ваш Telegram ID:</b> <code>{update.effective_user.id}</code>", parse_mode="HTML")


async def send_to_director(bot, text, reply_markup=None, photo=None, parse_mode=None):
    d = await db.get_director()
    if not d:
        return None
    if photo:
        return await bot.send_photo(d["telegram_id"], photo=photo, caption=text,
                                    reply_markup=reply_markup, parse_mode=parse_mode)
    return await bot.send_message(d["telegram_id"], text, reply_markup=reply_markup,
                                  parse_mode=parse_mode)


async def edit_callback_message(q, method, text, **kwargs):
    if kwargs.get("parse_mode") is None:
        text = escape(text)
        kwargs["parse_mode"] = "HTML"
    try:
        if method == "edit_caption":
            await q.message.edit_caption(caption=text, **kwargs)
        else:
            await q.message.edit_text(text, **kwargs)
    except TelegramError as error:
        if isinstance(error, BadRequest) and "message is not modified" in str(error).lower():
            return
        log.warning("Callback message edit rejected: %s", error)
        markup = kwargs.get("reply_markup")
        if isinstance(markup, InlineKeyboardMarkup):
            await q.message.reply_text(text, **kwargs)
        else:
            await q.message.reply_text(text, parse_mode=kwargs.get("parse_mode"))


async def safe_edit(q, text, parse_mode=None, *, reply_markup=None):
    has_media = getattr(q.message, "photo", None) or getattr(q.message, "document", None)
    method = "edit_caption" if has_media else "edit_text"
    await edit_callback_message(q, method, text, reply_markup=reply_markup, parse_mode=parse_mode)


async def unavailable_callback(q):
    await q.message.reply_text("Действие недоступно или кнопка устарела.", parse_mode="HTML")


async def set_user_commands(bot, telegram_id: int, role: str):
    try:
        user = await db.get_user(telegram_id)
        manager = await is_manager(user)
        commands = []
        staff_name = NAMES.get(name_key(user["name"])) if user and user.get("active") else None
        if not manager and staff_name in ("Аня", "Кристина"):
            commands.extend([
                BotCommand("otkryt", "Открыть смену"),
                BotCommand("zakryt", "Закрыть смену"),
            ])
        commands.extend([
            BotCommand("zadachi", "Все задачи на сегодня" if manager else "Задачи на сегодня"),
            BotCommand("zakazy", "Заказы на сегодня"),
            BotCommand("buket", "Добавить букет"),
            BotCommand("kompoziciya", "Добавить композицию"),
            BotCommand("menu", "Показать кнопки чата"),
        ])
        await bot.set_my_commands(commands, scope=BotCommandScopeChat(chat_id=telegram_id))
    except Exception:
        log.exception("Failed to update Telegram commands")


async def sync_user_commands(bot):
    director = await db.get_director()
    if director:
        await set_user_commands(bot, director["telegram_id"], "director")
    for worker in await db.get_florists():
        await set_user_commands(bot, worker["telegram_id"], "florist")


def _director_help():
    lines = [
        "/zadacha — поставить задачу флористу",
        "/zadachi — все открытые задачи",
        "/kpi — KPI флористов за месяц",
        "/prodazhi — продажи и прибыль",
        "/vitrina — активные букеты",
        "/nastroyki — настройки",
        "/chasy — часы и переработки",
        "/otchet — отчёт за месяц",
    ]
    if ANTHROPIC_API_KEY:
        lines.append("Любой текст — вопрос Claude об аналитике студии")
    return "\n".join(lines)


def _florist_help():
    return ("\n/start — профиль\n"
            "/otkryt — открыть смену\n"
            "/zakryt — закрыть смену\n"
            "/buket — новый букет\n"
            "/kompoziciya — новая композиция\n"
            "/vitrina — активные букеты\n"
            "/zadacha — поставить себе задачу\n"
            "/zadachi — мои открытые задачи\n"
            "/moy_kpi — мой KPI за месяц\n"
            "/pravila — правила и мои штрафы")


# ── /start ────────────────────────────────────────────────

STAFF_NAMES = {"anya": "Аня", "kristina": "Кристина", "arsen": "Арсен"}


def private_chat(update):
    chat, user = update.effective_chat, update.effective_user
    return bool(chat and user and chat.type == "private" and chat.id == user.id)


async def choose_staff(update, *, test=False):
    keys = ("anya", "kristina") if test else tuple(STAFF_NAMES)
    await update.effective_message.reply_text(
        notification("👤 Тестовый профиль" if test else "👤 Кто зашёл?", "REN flowers",
                     "Выберите имя. Рабочий аккаунт не изменится." if test else "Выберите своё имя из команды."),
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton(f"Я {STAFF_NAMES[key]}", callback_data=f"staff:{'test' if test else 'pick'}:{key}")
            for key in keys
        ]]), parse_mode="HTML",
    )


async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not private_chat(update):
        return
    tid = update.effective_user.id
    user = await db.get_user(tid)
    if user and user["role"] == "director" and ctx.user_data.get("test_florist_enabled"):
        await choose_staff(update, test=True)
        return
    if not user or (user["role"] != "director" and name_key(user["name"]) not in NAMES):
        await choose_staff(update)
        return
    if not user.get("active"):
        await update.message.reply_text(notification("🔒 Профиль отключён", user["name"], "Обратитесь к Директору."),
                                        parse_mode="HTML")
        return
    await set_user_commands(ctx.bot, tid, user["role"])
    director = user["role"] == "director"
    helper = name_key(user["name"]) == "арсен"
    on_shift = not director and not helper and await shifts.on_duty(user, today())
    detail = "Директор" if director else "Сотрудник" if helper else "Сегодня на смене" if on_shift else "Сегодня выходной"
    label = NAMES.get(name_key(user["name"]), user["name"]) if not director else user["name"]
    await update.message.reply_text(notification("👋 Добро пожаловать", label, detail),
                                    parse_mode="HTML", reply_markup=shifts.keyboard(director=await is_manager(user), helper=helper))


async def cmd_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not private_chat(update):
        return
    user = await db.get_user(update.effective_user.id)
    if not user or not user.get("active"):
        await start(update, ctx)
        return
    test = user["role"] == "director" and ctx.user_data.get("test_florist_enabled")
    if test and not ctx.user_data.get("test_florist_name"):
        await choose_staff(update, test=True)
        return
    await set_user_commands(ctx.bot, update.effective_user.id, user["role"])
    manager = not test and await is_manager(user)
    helper = name_key(user["name"]) == "арсен"
    report = await shifts.pending_report(user["id"]) if not (test or manager or helper) else None
    await update.message.reply_text(
        notification("📋 Меню", "REN flowers", "Выберите действие на клавиатуре под сообщением."),
        parse_mode="HTML",
        reply_markup=shifts.keyboard(
            report=bool(report and report["report_step"] in ("fridge", "display")),
            director=manager, helper=helper,
        ),
    )


async def cmd_florist_profile(update, ctx):
    if private_chat(update):
        user = await db.get_user(update.effective_user.id)
        if not user or user["role"] != "director":
            await choose_staff(update)


async def cmd_test_florist(update, ctx):
    if not private_chat(update) or not await is_director(update.effective_user.id):
        return
    stop = ctx.args == ["off"]
    for key in ("test_florist_name", "test_florist_photo", "showcase_number", "showcase_photo_shipment", "showcase_new_photos"):
        ctx.user_data.pop(key, None)
    if stop:
        ctx.user_data.pop("test_florist_enabled", None)
        await start(update, ctx)
    else:
        ctx.user_data["test_florist_enabled"] = True
        await choose_staff(update, test=True)


async def staff_callback(update, ctx, user):
    q = update.callback_query
    if not private_chat(update):
        return await unavailable_callback(q)
    _, action, key, *extra = q.data.split(":")
    if key not in STAFF_NAMES:
        return await unavailable_callback(q)
    name = STAFF_NAMES[key]
    tid = update.effective_user.id
    if action == "test":
        if user and user["role"] == "director" and ctx.user_data.get("test_florist_enabled") and key != "arsen":
            ctx.user_data["test_florist_name"] = name
            ctx.user_data.pop("test_florist_photo", None)
            on_shift = await shifts.test_on_duty(name, today())
            status = "Сегодня на смене" if on_shift else "Сегодня выходной"
            await q.message.reply_text(notification("🧪 Тестовый профиль", name, f"{status} · Выход: /test_florist off"),
                                       parse_mode="HTML", reply_markup=shifts.keyboard())
        return
    if action == "pick":
        if user and (user["role"] == "director" or (
            name_key(user["name"]) in NAMES and NAMES[name_key(user["name"])] != name
        )):
            await q.message.reply_text("<b>🔒 Аккаунт уже привязан к другой роли.</b>", parse_mode="HTML")
            return
        director = await db.get_director()
        if not director or not director.get("telegram_id"):
            await q.message.reply_text("<b>⚠️ Нет Директора для подтверждения регистрации.</b>", parse_mode="HTML")
            return
        nonce = token_hex(4)
        await db.set_setting(f"staff_signup:{tid}", f"{key}:{nonce}")
        buttons = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Принять", callback_data=f"staff:approve:{key}:{tid}:{nonce}"),
            InlineKeyboardButton("❌ Отказать", callback_data=f"staff:decline:{key}:{tid}:{nonce}"),
        ]])
        await ctx.bot.send_message(director["telegram_id"],
                                   notification("👤 Запрос на регистрацию", name,
                                                f"Telegram: {escape(q.from_user.full_name)} · ID: {tid}"),
                                   parse_mode="HTML", reply_markup=buttons)
        await safe_edit(q, notification("📨 Запрос отправлен", name, "Ожидайте подтверждения Директора."),
                        parse_mode="HTML")
        return
    if action not in ("approve", "decline") or not user or user["role"] != "director" or len(extra) != 2:
        return await unavailable_callback(q)
    target, nonce = int(extra[0]), extra[1]
    result = await confirm_staff_signup(target, key, nonce, action == "approve")
    if result != "Привязка подтверждена.":
        await safe_edit(q, notification("📋 Регистрация", name, escape(result)), parse_mode="HTML")
        if result == "В регистрации отказано.":
            await ctx.bot.send_message(target, notification("🔒 Регистрация отклонена", name, "Уточните у Директора."),
                                       parse_mode="HTML")
        return
    await set_user_commands(ctx.bot, target, "florist")
    manager = await is_manager(await db.get_user(target))
    await ctx.bot.send_message(target, notification("✅ Профиль привязан", name, "Откройте /start для проверки смены."),
                               parse_mode="HTML", reply_markup=shifts.keyboard(director=manager, helper=key == "arsen"))
    await safe_edit(q, notification("✅ Сотрудник привязан", name, f"Telegram ID: {target}"), parse_mode="HTML")


async def confirm_staff_signup(target, key, nonce, approve):
    name = STAFF_NAMES[key]
    async with db.pool().acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(1598794317)")
        setting = f"staff_signup:{target}"
        pending = await conn.fetchval("SELECT value FROM settings WHERE key=$1 FOR UPDATE", setting)
        if pending != f"{key}:{nonce}":
            return "Запрос уже обработан или заменён."
        if not approve:
            await conn.execute("DELETE FROM settings WHERE key=$1", setting)
            return "В регистрации отказано."
        current = await conn.fetchrow(
            "SELECT telegram_id, name, role, active FROM users WHERE telegram_id=$1", target
        )
        if current and current["role"] == "director":
            return "Эту учётную запись нельзя переключить с роли директора."
        await conn.execute("""
            INSERT INTO users(telegram_id, name, role, active)
            VALUES($1, $2, 'florist', 1)
            ON CONFLICT(telegram_id) DO UPDATE
            SET name = excluded.name, role = 'florist', active = 1
        """, target, name)
        await conn.execute("DELETE FROM settings WHERE key=$1", setting)
    return "Привязка подтверждена."


# ── Смена ─────────────────────────────────────────────────

async def shift_prompt(bot, florists):
    await shifts.notify(bot, "open", today())


async def send_task(bot, florist, task_type, scheduled_time, force=False):
    today_s = today()
    if not await shifts.on_duty(florist, today_s):
        return
    if not force and await db.get_pending_task(florist["id"], task_type, today_s):
        return
    if not await db.has_shift(florist["id"], today_s):
        return
    task_id = await db.create_task(task_type, florist["id"], today_s, scheduled_time)
    from app.bot.message_style import notification
    titles = {"vitrina_bouquets": "Витрина букетов", "vitrina_compositions": "Витрина композиций",
              "flowwow": "Обновление Flowwow", "flowwow_copy": "Копирование в Flowwow"}
    try:
        msg = await bot.send_message(
            florist["telegram_id"], notification("📋 Задача на смену", titles.get(task_type, "Задача"), f"{scheduled_time} · Пришлите фото или скрин"), parse_mode="HTML",
            reply_markup=kb.task_response_kb(task_id, task_type))
        await db.update_task(task_id, florist_msg_id=msg.message_id)
    except Exception as e:
        log.error(e)


async def send_missed_tasks(bot, user, now_time_str):
    """Если флорист открыла смену позже расписания — досылаем просроченные задачи."""
    try:
        h, m = map(int, now_time_str.split(":"))
        t = h * 60 + m
    except Exception:
        return
    schedule = [
        ("vitrina_bouquets", 14 * 60, await db.get_setting("vitrina_bouquets_time", "14:00")),
        ("flowwow", 15 * 60, await db.get_setting("flowwow_time", "15:00")),
        ("vitrina_compositions", 18 * 60, await db.get_setting("vitrina_compositions_time", "18:00")),
    ]
    for task_type, task_min, task_time in schedule:
        if t > task_min:
            if not await db.get_pending_task(user["id"], task_type, today()):
                await send_task(bot, user, task_type, task_time)


# ── Callbacks ─────────────────────────────────────────────

async def callback_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    try:
        await q.answer()
    except TelegramError:
        log.warning("Could not acknowledge callback", exc_info=True)
    if not q.message:
        return
    try:
        await dispatch_callback(update, ctx)
    except BadRequest as error:
        if "message is not modified" not in str(error).lower():
            log.warning("Callback rejected by Telegram: %s", error)
            await report_callback_failure(q)
    except Exception:
        log.exception("Callback processing failed")
        await report_callback_failure(q)


async def report_callback_failure(q):
    try:
        await q.message.reply_text(
            "Действие не удалось завершить. Откройте актуальный список и проверьте состояние.",
            parse_mode="HTML",
        )
    except TelegramError:
        log.warning("Could not display callback error", exc_info=True)


async def dispatch_callback(update, ctx):
    q = update.callback_query
    data = q.data
    if not isinstance(data, str):
        return await unavailable_callback(q)
    if re.fullmatch(r"renpilot:[0-9a-f]{8}:(15|30|work|done)", data):
        from app.bot import notification_pilot
        return await notification_pilot.callback(update, ctx, acknowledged=True)
    user = await db.get_user(q.from_user.id)

    if data.startswith("staff:"):
        await staff_callback(update, ctx, user)
        return

    if not user or not user.get("active", True):
        return await unavailable_callback(q)
    if data.startswith(("ttarget:", "tkind:", "tstdcat:", "trec:", "tstdpts:",
                        "tflorist:", "tdiff:", "tmand:", "tphoto:", "tdate:")):
        if not await is_manager(user):
            return await unavailable_callback(q)

    if data.startswith("tasklist:"):
        if not private_chat(update):
            return await unavailable_callback(q)
        match = re.fullmatch(r"tasklist:(done|move):([0-9]+):([0-9]{4}-[0-9]{2}-[0-9]{2})", data)
        if not match:
            return await unavailable_callback(q)
        action, task_id, day = match.groups()
        task = await db.get_task(int(task_id))
        if (not task or task["date"] != day or day != today()
                or not task_completion.can_complete(task) or task_list.is_order_assembly(task)):
            return await unavailable_callback(q)
        own = task["assigned_to"] == user["id"]
        if action == "move":
            if not own or user["role"] == "director" or task["status"] not in task_list.TRANSFER_STATUSES:
                return await unavailable_callback(q)
            ctx.user_data[task_list.TRANSFER_DRAFT] = {"id": task["id"], "day": day}
            await q.message.reply_text("На какую дату перенести задачу? Напиши дату в формате ГГГГ-ММ-ДД.", parse_mode="HTML")
        elif own or await is_manager(user):
            if task.get("require_photo") or task["type"] in ("vitrina_bouquets", "vitrina_compositions", "flowwow"):
                if not await task_completion.change_open_status(task, "waiting_photo"):
                    return await unavailable_callback(q)
                ctx.user_data["pending_custom_task_id"] = task["id"]
                await q.message.reply_text("📷 Пришли фото выполненной задачи.", parse_mode="HTML")
            elif await task_completion.complete(task, user, rating_buttons=True):
                await safe_edit(q, "✅ Задача выполнена.")
            else:
                return await unavailable_callback(q)
        else:
            return await unavailable_callback(q)
        return

    if data.startswith("show:"):
        from uuid import UUID
        from fastapi import HTTPException
        from telegram import InputMediaPhoto
        from app.showcase import apply_action, showcase_reminder_keyboard
        _, action, raw_id = data.split(":", 2)
        shipment_id = UUID(raw_id)
        if not user or not user.get("active"):
            return await unavailable_callback(q)
        if action == "remind":
            await q.message.reply_text("⏱ <b>Когда напомнить?</b>", parse_mode="HTML",
                                       reply_markup=showcase_reminder_keyboard(shipment_id))
            return
        if action == "photos":
            async with db.pool().acquire() as conn:
                photos = await conn.fetchval(
                    "SELECT photos FROM showcase_tracking WHERE shipment_id=$1", shipment_id)
            if photos and len(photos) == 6:
                await q.message.reply_media_group([InputMediaPhoto(photo) for photo in photos])
            else:
                await q.message.reply_text("Не все 6 фото загружены.", parse_mode="HTML")
        elif action in {"rebuild", "dismantle"}:
            ctx.user_data["showcase_pending_action"] = (raw_id, action)
            await q.message.reply_text("<b>Причина непродажи</b>\nОтветьте текстом.", parse_mode="HTML")
        else:
            try:
                minutes = {"remind15": 15, "remind30": 30, "remind60": 60}.get(action)
                await apply_action(shipment_id, {"action": "remind", "minutes": minutes} if minutes else {"action": action}, user["id"])
            except HTTPException as error:
                await q.message.reply_text(escape(str(error.detail)), parse_mode="HTML")
            else:
                await q.message.reply_text("✅ <b>Отметка сохранена.</b>", parse_mode="HTML")
                await q.edit_message_reply_markup(reply_markup=None)
        return

    if data.startswith("assignment_ack:"):
        parts = data.split(":")
        task_id = int(parts[1])
        task = await db.get_task(task_id)
        from app.bot.task_assignments import is_transferred, transfer_ready
        if task and is_transferred(task):
            if (not user or len(parts) != 3 or parts[2] != task["date"]
                    or not await transfer_ready(task, user)
                    or not await db.assignment_delivered_for_day(task_id, user["id"], task["date"])):
                return await unavailable_callback(q)
        if user and task and task["assigned_to"] == user["id"] and task["status"] == "pending" and not task.get("rollover_missed"):
            if task.get("ack_at"):
                await safe_edit(q, "Задача уже принята.")
                return
            await db.update_task(task_id, ack_at=now_iso())
            await safe_edit(q, f"Принято · {task['title']}")
            if user["role"] != "director":
                await send_to_director(
                    ctx.bot,
                    notification("✅ Задача принята", f"{user['name']} · {task['title']}",
                                 f"Исполнитель подтвердил получение задачи ({task['date'][8:]}.{task['date'][5:7]})"),
                    parse_mode="HTML")
        else:
            await unavailable_callback(q)
        return

    if data.startswith(("longapprove:", "longdecline:")):
        if not await is_manager(user):
            return await unavailable_callback(q)
        from app.bot import long_tasks
        action, raw_id, *requested_for = data.split(":")
        task_id = int(raw_id)
        async with db.pool().acquire() as conn:
            request = await conn.fetchrow("SELECT * FROM task_transfer_requests WHERE task_id=$1 AND decision IS NULL", task_id)
        if not request:
            await safe_edit(q, "Запрос уже обработан.")
            return
        requested_date = request["requested_date"]
        if requested_date and not await is_director(q.from_user.id):
            return await unavailable_callback(q)
        if requested_for != ([request["task_date"]] if requested_date else []):
            await safe_edit(q, "Этот запрос уже неактуален.")
            return
        if requested_date and (request["task_date"] < today() or requested_date <= today()):
            await safe_edit(q, "Срок согласования прошёл.")
            return
        if action == "longapprove":
            accepted = await long_tasks.move(task_id, approved=True, expected_date=request["task_date"],
                                             employee_id=request["employee_id"], request_required=True,
                                             requested_date=requested_date, decided_by=user["id"])
            result = "Перенос разрешён без снижения баллов."
        else:
            async with db.pool().acquire() as conn:
                accepted = await conn.fetchval("""
                    UPDATE task_transfer_requests r SET decision='declined', decided_by=$3,
                        decided_at=now(), new_employee_id=t.assigned_to, carried_at_decision=COALESCE(t.carried,0)
                    FROM tasks t
                    WHERE r.task_id=$1 AND r.task_date=$2 AND r.decision IS NULL
                      AND t.id=r.task_id AND t.date=r.task_date AND t.assigned_to=r.employee_id
                      AND NOT t.rollover_missed AND t.status IN ('pending','in_hour') RETURNING r.task_id
                """, task_id, request["task_date"], user["id"])
            result = "Перенос не согласован."
        if accepted:
            employee = await db.get_user_by_id(request["employee_id"])
            if employee and employee["telegram_id"] != q.from_user.id:
                await ctx.bot.send_message(employee["telegram_id"], result, parse_mode="HTML")
        await safe_edit(q, result if accepted else "Задача уже изменилась.")
        return

    if data.startswith("mtask_"):
        task = await db.get_task(int(data.rsplit(":", 1)[-1]))
        if not user or not user.get("active", True) or not task or (task["assigned_to"] != user["id"] and not await is_manager(user)):
            return await unavailable_callback(q)
        if not task_completion.can_complete(task) or task["date"] != today():
            await q.message.reply_text("Это уведомление больше не актуально.")
            return
        if data.startswith(("mtask_ask_move:", "mtask_cannot_finish:")):
            if (task.get("duration_min") or 0) < 120:
                return await unavailable_callback(q)
            from app.bot import long_tasks
            if data.startswith("mtask_cannot_finish:"):
                moved = await long_tasks.move(task["id"], approved=False, expected_date=task["date"],
                                              employee_id=task["assigned_to"])
                if moved:
                    await safe_edit(q, "Невыполнение учтено. Задача перенесена по графику.")
                else:
                    await unavailable_callback(q)
                return
            director = await db.get_director()
            if not director or not director.get("telegram_id"):
                await q.message.reply_text("Не удалось найти получателя запроса.")
                return
            async with db.pool().acquire() as conn:
                saved = await conn.fetchval("""
                    INSERT INTO task_transfer_requests(task_id,task_date,employee_id) VALUES($1,$2,$3)
                    ON CONFLICT(task_id) DO UPDATE SET task_date=excluded.task_date,
                      employee_id=excluded.employee_id, decision=NULL, requested_date=NULL, reason=NULL, task_snapshot=NULL,
                      decided_by=NULL, decided_at=NULL, new_employee_id=NULL, carried_at_decision=NULL
                    WHERE task_transfer_requests.task_date <> excluded.task_date
                    RETURNING task_id
                """, task["id"], task["date"], task["assigned_to"])
            if saved:
                await db.update_task(task["id"], ack_at=now_iso())
                try:
                    await ctx.bot.send_message(director["telegram_id"], f"{user['name']} просит перенести «{task['title']}» на завтра.", reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("Разрешить", callback_data=f"longapprove:{task['id']}"),
                        InlineKeyboardButton("Отклонить", callback_data=f"longdecline:{task['id']}"),
                    ]]))
                except Exception:
                    async with db.pool().acquire() as conn:
                        await conn.execute("DELETE FROM task_transfer_requests WHERE task_id=$1 AND decision IS NULL", task["id"])
                    raise
                await safe_edit(q, "Запрос отправлен директору.")
            else:
                await q.message.reply_text("Запрос по этой задаче уже есть.")
            return
        if data.startswith("mtask_options:"):
            await db.update_task(task["id"], ack_at=now_iso())
            await q.edit_message_reply_markup(kb.custom_task_kb(task["id"], bool(task.get("require_photo"))))
            return
        if data.startswith("mtask_manual:"):
            await db.update_task(task["id"], ack_at=now_iso())
            ctx.user_data["manual_task_reminder"] = task["id"]
            await q.message.reply_text("Во сколько напомнить сегодня? Напишите время в формате ЧЧ:ММ.")
            return

    if data.startswith("order_approval:"):
        _, order_id, action = data.split(":", 2)
        now = datetime.now(MSK)
        order = await order_approvals.accessible_order(int(order_id), user, today())
        if not order:
            await safe_edit(q, "Согласование больше не доступно.")
        elif action == "confirm":
            if await db.confirm_new_order(order["id"]):
                await safe_edit(q, "Заказ согласован.")
            else:
                await unavailable_callback(q)
        elif action == "manual":
            ctx.user_data["order_approval_time"] = order["id"]
            await q.message.reply_text("Во сколько напомнить? Напишите время в формате ЧЧ:ММ.")
        else:
            if action == "hour" and (now + timedelta(hours=1)).date() != now.date():
                await q.message.reply_text("Срок согласования сегодня до 19:00.")
                return
            value = (now + timedelta(hours=1)).strftime("%H:%M") if action == "hour" else action
            if await order_approvals.set_reminder(order, value, now):
                await q.message.reply_text(f"Напомню в {value}.")
            else:
                await q.message.reply_text("Выберите время позже текущего и до 19:00.")
        return

    if data.startswith("shift:"):
        if user and user["id"] == int(data.split(":")[1]):
            await shifts.start_open(update, ctx)
        else:
            await unavailable_callback(q)

    elif data.startswith("task_done:"):
        _, task_id, task_type = data.split(":")
        task_id = int(task_id)
        task = await db.get_task(task_id)
        if not task or task["status"] in ("done", "rated", "submitted"):
            return await unavailable_callback(q)
        if not user or task["assigned_to"] != user["id"]:
            return await unavailable_callback(q)
        if task_type == "flowwow_copy":
            if await task_completion.complete(task, user, submitted=True):
                await edit_callback_message(q, "edit_text", "✅ Букеты скопированы на Flowwow.", reply_markup=None)
        else:
            if not await task_completion.change_open_status(task, "waiting_photo"):
                return await unavailable_callback(q)
            ctx.user_data["pending_task_id"] = task_id
            ctx.user_data["pending_task_type"] = task_type
            await edit_callback_message(q, "edit_text", "Отлично! Пришли фото.", reply_markup=None)

    elif data.startswith("task_hour:"):
        _, task_id, task_type = data.split(":")
        task_id = int(task_id)
        task = await db.get_task(task_id)
        if (not user or not task or task["assigned_to"] != user["id"]
                or task["status"] not in ("pending", "in_hour") or task.get("rollover_missed")):
            return await unavailable_callback(q)
        await db.update_task(task_id, status="in_hour", in_hour_at=now_iso())
        await edit_callback_message(q, "edit_text", "Хорошо! Напомню через час.")
        u = await db.get_user_by_id(task["assigned_to"])
        label = TASK_LABELS.get(task_type, task_type)
        await send_to_director(ctx.bot,
            f"⏳ {u['name'] if u else '?'} нажала «Через час»\nЗадача: {label} ({task['scheduled_time']})")
        import asyncio
        async def remind():
            await asyncio.sleep(3600)
            t = await db.get_task(task_id)
            if t and t["status"] == "in_hour":
                try:
                    await ctx.bot.send_message(q.from_user.id, "Час прошёл! Задача готова?",
                        reply_markup=kb.task_after_hour_kb(task_id, task_type))
                except Exception:
                    pass
        asyncio.create_task(remind())

    elif data.startswith("task_no:"):
        _, task_id, task_type = data.split(":")
        task = await db.get_task(int(task_id))
        if (not user or not task or task["assigned_to"] != user["id"]
                or task["status"] not in ("pending", "in_hour") or task.get("rollover_missed")):
            return await unavailable_callback(q)
        if not await task_completion.change_open_status(task, "no"):
            return await unavailable_callback(q)
        await edit_callback_message(q, "edit_text", "Понятно. Напиши причину:")
        ctx.user_data["reason_task_id"] = int(task_id)

    elif data.startswith("rate:"):
        _, rating, task_id = data.split(":")
        rating, task_id = int(rating), int(task_id)
        if not await is_director(q.from_user.id):
            return await unavailable_callback(q)
        await db.update_task(task_id, rating=rating, status="rated", rated_at=now_iso())
        txt = f"\n\nОценка: {RATING_LABELS[rating]}"
        await safe_edit(q, (q.message.caption or q.message.text or "") + txt)
        task = await db.get_task(task_id)
        if task:
            fl = await db.get_user_by_id(task["assigned_to"])
            if fl:
                label = TASK_LABELS.get(task["type"], task["type"])
                await ctx.bot.send_message(fl["telegram_id"], f"Оценка за {label}: {RATING_LABELS[rating]}")

    elif data.startswith("brate:"):
        _, rating, bouquet_id = data.split(":")
        rating, bouquet_id = int(rating), int(bouquet_id)
        if not await is_director(q.from_user.id):
            return await unavailable_callback(q)
        await db.update_bouquet(bouquet_id, director_rating=rating)
        txt = f"\n\nОценка: {RATING_LABELS[rating]}"
        await safe_edit(q, (q.message.caption or q.message.text or "") + txt)
        bouquet = await db.get_bouquet(bouquet_id)
        if bouquet:
            fl = await db.get_user_by_id(bouquet["florist_id"])
            if fl:
                await ctx.bot.send_message(fl["telegram_id"],
                    f"Директор оценил букет #{bouquet_id}: {RATING_LABELS[rating]}")

    elif data.startswith("bsell:"):
        _, channel, bouquet_id = data.split(":")
        bouquet_id = int(bouquet_id)
        bouquet = await db.get_bouquet(bouquet_id)
        if not bouquet or bouquet["status"] != "in_vitrina":
            await q.message.reply_text("Букет уже не в витрине.")
            return
        if channel in ("flowwow", "discount"):
            ctx.user_data["sell_bouquet_id"] = bouquet_id
            ctx.user_data["sell_channel"] = channel
            if channel == "flowwow":
                await q.message.reply_text(f"Букет #{bouquet_id}\nВведи фактическую цену продажи на Flowwow:")
            else:
                await q.message.reply_text(f"Букет #{bouquet_id}\nВведи новую цену продажи (со скидкой):")
        else:
            sold_price = bouquet["price"]
            await db.update_bouquet(bouquet_id, status="sold_studio", sale_channel="studio",
                                    sold_at=now_iso(), sold_price=sold_price)
            profit = sold_price - (bouquet.get("cost") or 0)
            await safe_edit(q,
                f"✅ Букет #{bouquet_id} продан в студии!\n"
                f"Цена: {fmt_money(sold_price)} · Прибыль: {fmt_money(profit)}")
            fl = await db.get_user_by_id(bouquet["florist_id"])
            await send_to_director(ctx.bot,
                f"💰 Букет #{bouquet_id} продан в студии\n"
                f"Флорист: {fl['name'] if fl else '—'}\n"
                f"Цена: {fmt_money(sold_price)} · Прибыль: ~{fmt_money(profit)}")

    elif data.startswith("bdisassemble:"):
        bouquet_id = int(data.split(":")[1])
        bouquet = await db.get_bouquet(bouquet_id)
        if not bouquet:
            return await unavailable_callback(q)
        await db.update_bouquet(bouquet_id, status="disassembled", disassembled_at=now_iso())
        await safe_edit(q, f"🗑 Букет #{bouquet_id} разобран — цветы пойдут в новый букет.")
        fl = await db.get_user_by_id(bouquet["florist_id"])
        await send_to_director(ctx.bot,
            f"🗑 Букет #{bouquet_id} разобран\nФлорист: {fl['name'] if fl else '—'}")

    elif data.startswith("breassemble:"):
        bouquet_id = int(data.split(":")[1])
        bouquet = await db.get_bouquet(bouquet_id)
        if not bouquet:
            return await unavailable_callback(q)
        ctx.user_data["reassemble_bouquet_id"] = bouquet_id
        await safe_edit(q,
            f"🔄 Букет #{bouquet_id} пересобран!\n"
            f"Введи через запятую новую себестоимость и цену продажи\n"
            f"Например: 2000, 3500\n\n"
            f"(Срок годности считается с даты первой сборки — {str(bouquet.get('created_at', '—'))[:10]})")
        fl = await db.get_user_by_id(bouquet["florist_id"])
        await send_to_director(ctx.bot,
            f"🔄 {fl['name'] if fl else '?'} пересобрала букет #{bouquet_id} — ждём новую цену")

    elif data.startswith("bcheck:"):
        bouquet_id = int(data.split(":")[1])
        await db.update_bouquet(bouquet_id, checked_at=now_iso())
        await safe_edit(q, f"👍 Букет #{bouquet_id} проверен — всё хорошо, продаётся дальше!")
        bouquet = await db.get_bouquet(bouquet_id)
        fl = await db.get_user_by_id(bouquet["florist_id"]) if bouquet else None
        check_days = int(await db.get_setting("bouquet_check_days", "4") or 4)
        await send_to_director(ctx.bot,
            f"👍 Букет #{bouquet_id} проверен на {check_days}-й день\n"
            f"Флорист: {fl['name'] if fl else '—'} — продаётся дальше")

    elif data.startswith("crate:"):
        _, rating, composition_id = data.split(":")
        rating, composition_id = int(rating), int(composition_id)
        if not await is_director(q.from_user.id):
            return await unavailable_callback(q)
        await db.update_composition(composition_id, director_rating=rating)
        txt = f"\n\nОценка: {RATING_LABELS[rating]}"
        await safe_edit(q, (q.message.caption or q.message.text or "") + txt)
        composition = await db.get_composition(composition_id)
        if composition:
            fl = await db.get_user_by_id(composition["florist_id"])
            if fl:
                await ctx.bot.send_message(fl["telegram_id"],
                    f"Директор оценил композицию #{composition_id}: {RATING_LABELS[rating]}")

    elif data.startswith("csell:"):
        _, channel, composition_id = data.split(":")
        composition_id = int(composition_id)
        composition = await db.get_composition(composition_id)
        if not composition or composition["status"] != "in_vitrina":
            await q.message.reply_text("Композиция уже не в витрине.")
            return
        if channel in ("flowwow", "discount"):
            ctx.user_data["sell_composition_id"] = composition_id
            ctx.user_data["sell_channel"] = channel
            if channel == "flowwow":
                await q.message.reply_text(f"Композиция #{composition_id}\nВведи фактическую цену продажи на Flowwow:")
            else:
                await q.message.reply_text(f"Композиция #{composition_id}\nВведи новую цену продажи (со скидкой):")
        else:
            sold_price = composition["price"]
            await db.update_composition(composition_id, status="sold_studio", sale_channel="studio",
                                        sold_at=now_iso(), sold_price=sold_price)
            profit = sold_price - (composition.get("cost") or 0)
            await safe_edit(q,
                f"✅ Композиция #{composition_id} продана в студии!\n"
                f"Цена: {fmt_money(sold_price)} · Прибыль: {fmt_money(profit)}")
            fl = await db.get_user_by_id(composition["florist_id"])
            await send_to_director(ctx.bot,
                f"💰 Композиция #{composition_id} продана в студии\n"
                f"Флорист: {fl['name'] if fl else '—'}\n"
                f"Цена: {fmt_money(sold_price)} · Прибыль: ~{fmt_money(profit)}")

    elif data.startswith("cdisassemble:"):
        composition_id = int(data.split(":")[1])
        composition = await db.get_composition(composition_id)
        if not composition:
            return await unavailable_callback(q)
        await db.update_composition(composition_id, status="disassembled", disassembled_at=now_iso())
        await safe_edit(q, f"🗑 Композиция #{composition_id} разобрана — материалы пойдут в новую работу.")
        fl = await db.get_user_by_id(composition["florist_id"])
        await send_to_director(ctx.bot,
            f"🗑 Композиция #{composition_id} разобрана\nФлорист: {fl['name'] if fl else '—'}")

    elif data.startswith("creassemble:"):
        composition_id = int(data.split(":")[1])
        composition = await db.get_composition(composition_id)
        if not composition:
            return await unavailable_callback(q)
        ctx.user_data["reassemble_composition_id"] = composition_id
        await safe_edit(q,
            f"🔄 Композиция #{composition_id} пересобрана!\n"
            f"Введи через запятую новую себестоимость и цену продажи\n"
            f"Например: 1500, 2800\n\n"
            f"(Срок годности считается с даты первой сборки — {str(composition.get('created_at', '—'))[:10]})")
        fl = await db.get_user_by_id(composition["florist_id"])
        await send_to_director(ctx.bot,
            f"🔄 {fl['name'] if fl else '?'} пересобрала композицию #{composition_id} — ждём новую цену")

    # ── Новая модель постановки: цель → вид → параметры ──

    elif data.startswith("ttarget:"):
        target = data.split(":")[1]
        ctx.user_data["new_task_target"] = "shift" if target == "shift" else int(target)
        if target != "shift":
            fl = await db.get_user_by_id(int(target))
            if fl:
                days = []
                from datetime import date as _d, timedelta as _td
                first = _d.fromisoformat(today())
                roster = await db.roster_for_range(first, first + _td(days=13))
                for d, staff in roster.items():
                    if any(member["id"] == fl["id"] for member in staff):
                        days.append(d[8:] + "." + d[5:7])
                hint = f"График {fl['name']}: " + (", ".join(days[:6]) if days else "смен не запланировано") \
                    + ("" if await shifts.on_duty(fl, today()) else " ⚠️ сегодня выходной")
                await edit_callback_message(q, "edit_text", f"Кому: {fl['name']}\n{hint}\n\nКакой вид задачи?",
                                          reply_markup=kb.task_kind_kb(is_director=True))
                return
        await edit_callback_message(q, "edit_text", "Кому: 👥 кто в смене по «Графику REN»\n\nКакой вид задачи?",
                                  reply_markup=kb.task_kind_kb(is_director=True))

    elif data.startswith("tkind:"):
        kind = data.split(":")[1]
        ctx.user_data["new_task_kind"] = kind
        if kind == "custom":
            ctx.user_data["new_task_step"] = "text"
            await edit_callback_message(q, "edit_text", "Опиши задачу (можно списком через перенос строки):", reply_markup=None)
        elif kind == "standard":
            ctx.user_data["new_std_step"] = "title"
            await edit_callback_message(q, "edit_text", "🔄 Стандарт — постоянная задача по расписанию.\n\nНазови её (например: «Замена воды»):",
                                      reply_markup=None)
        elif kind == "adhoc":
            ctx.user_data["new_adhoc"] = True
            await edit_callback_message(q, "edit_text", "⚡ Опиши, что уже сделано (начислются баллы за внеплановую):", reply_markup=None)

    elif data.startswith("tstdcat:"):
        ctx.user_data["new_std_category"] = data.split(":")[1]
        ctx.user_data["new_std_step"] = "recurrence"
        await edit_callback_message(q, "edit_text", "Как повторяется стандарт?", reply_markup=kb.std_recurrence_kb())

    elif data.startswith("trec:"):
        rec = data.split(":")[1]
        ctx.user_data["new_std_recurrence"] = rec
        if rec == "daily":
            ctx.user_data["new_std_step"] = "time"
            await edit_callback_message(q, "edit_text", "🔄 Каждая смена\n\nВо сколько напоминать? Формат ЧЧ:ММ (например 12:00)",
                                      reply_markup=None)
        elif rec == "interval":
            ctx.user_data["new_std_step"] = "interval_days"
            await edit_callback_message(q, "edit_text", "🔁 Каждые N дней\n\nВведи интервал, например: 3\n(или диапазон «3-5» — система возьмёт середину)",
                                      reply_markup=None)
        elif rec == "monthdays":
            ctx.user_data["new_std_step"] = "monthdays"
            await edit_callback_message(q, "edit_text", "📅 Числа месяца\n\nВведи через запятую, например: 1, 15", reply_markup=None)
        elif rec == "weekdays":
            ctx.user_data["new_std_step"] = "weekdays"
            await edit_callback_message(q, "edit_text", "📆 Дни недели\n\nВведи через запятую, например: пн, чт\n(пн вт ср чт пт сб вс)",
                                      reply_markup=None)

    elif data.startswith("tstdpts:"):
        ctx.user_data["new_std_points"] = int(data.split(":")[1])
        ctx.user_data["new_std_step"] = "photo"
        await edit_callback_message(q, "edit_text", "Нужно ли фото-подтверждение при выполнении?", reply_markup=kb.task_photo_confirm_kb())

    elif data.startswith("idea:"):
        if not await is_director(q.from_user.id):
            return await unavailable_callback(q)
        _, action, idea_id = data.split(":")
        idea = None
        async with db.pool().acquire() as conn:
            idea = db.row_to_dict(await conn.fetchrow("SELECT * FROM kaizen_ideas WHERE id = $1", int(idea_id)))
        if not idea:
            return await unavailable_callback(q)
        if action == "accept":
            await db.update_idea(idea["id"], status="accepted")
            await safe_edit(q, f"✅ Принято · +{idea.get('points', 2)} б.")
            try:
                await ctx.bot.send_message(idea["user_id"],
                    f"💡 Твоя идея принята: «{idea['text']}»\nНачислено +{idea.get('points', 2)} б. к рейтингу месяца!")
            except Exception as e:
                log.error(e)
        else:
            await db.update_idea(idea["id"], status="rejected")
            await safe_edit(q, "❌ Отклонено")
            try:
                await ctx.bot.send_message(idea["user_id"],
                    f"Идея не принята: «{idea['text']}»\nОбсуди с директором, как доработать.")
            except Exception as e:
                log.error(e)

    elif data.startswith("tflorist:"):
        florist_id = int(data.split(":")[1])
        director = await db.get_user(q.from_user.id)
        fl = await db.get_user_by_id(florist_id)
        ctx.user_data["new_task_assigned_to"] = florist_id
        ctx.user_data["new_task_created_by"] = director["id"] if director else None
        ctx.user_data["new_task_step"] = "text"
        await edit_callback_message(q, "edit_text", f"Опиши задачу для {fl['name'] if fl else 'флориста'}:", reply_markup=None)

    elif data.startswith("tdiff:"):
        level = data.split(":")[1]
        ctx.user_data["new_task_difficulty"] = level
        ctx.user_data["new_task_step"] = "mandatory"
        await edit_callback_message(q, "edit_text",
            f"{TASK_DIFFICULTY_LABELS.get(level, level)}\n\n"
            "Обязательно выполнить день в день?\n"
            "Если да — и задача не будет сделана, это минус в KPI, и она автоматически перенесётся на следующий день.",
            reply_markup=kb.task_mandatory_kb())

    elif data.startswith("tmand:"):
        mandatory = data.split(":")[1] == "yes"
        ctx.user_data["new_task_mandatory"] = mandatory
        ctx.user_data["new_task_step"] = "photo_confirm"
        await edit_callback_message(q, "edit_text", "Нужно ли фото-подтверждение когда задача выполнена?",
                                  reply_markup=kb.task_photo_confirm_kb())

    elif data.startswith("tphoto:"):
        require_photo = data.split(":")[1] == "yes"
        # Ветка мастера стандартов: создание шаблона
        if ctx.user_data.get("new_std_step") == "photo":
            ctx.user_data["new_std_require_photo"] = require_photo
            await _create_standard(update, ctx, q)
            return
        ctx.user_data["new_task_require_photo"] = require_photo
        ctx.user_data["new_task_step"] = "date"
        await edit_callback_message(q, "edit_text",
            "На какую дату?\nВыбери кнопку или напиши дату сама (например 05.07 или 05.07.2026):",
            reply_markup=kb.task_date_kb())

    elif data.startswith("tdate:"):
        choice = data.split(":")[1]
        task_date = today() if choice == "today" else (_date.today() + timedelta(days=1)).isoformat()
        ctx.user_data["new_task_date"] = task_date
        ctx.user_data["new_task_step"] = "time"
        await edit_callback_message(q, "edit_text",
            f"Дата: {task_date}\n\n"
            "Во сколько напомнить? Формат ЧЧ:ММ (например 16:30)\n"
            "Или напиши «сейчас» для немедленной отправки.",
            reply_markup=None)

    elif data.startswith("mtask_ack:"):
        markup = getattr(q.message, "reply_markup", None)
        if markup:
            rows = [[button for button in row if button.callback_data != data]
                    for row in markup.inline_keyboard]
            markup = InlineKeyboardMarkup([row for row in rows if row])
        first_ack = not task.get("ack_at") and await db.update_task(task["id"], ack_at=now_iso())
        await safe_edit(q, f"👍 В работе · {task.get('title') or 'Задача'}", reply_markup=markup)
        if first_ack:
            await send_to_director(ctx.bot, notification(
                "👍 Задача в работе", task.get("title") or "Задача", user["name"]
            ), parse_mode="HTML")

    elif data.startswith("mtask_done:"):
        task_id = int(data.split(":")[1])
        task = await db.get_task(task_id)
        if not task or task["status"] in ("done", "rated"):
            return await unavailable_callback(q)
        if task.get("require_photo"):
            await q.message.reply_text("Для этой задачи нужен фотоотчёт. Выберите «Готово с фото».", parse_mode="HTML")
            return
        if not await task_completion.complete(task, user, rating_buttons=True):
            await safe_edit(q, "Задача уже изменилась. Открой её заново.")
            return
        await safe_edit(q, f"✅ {task.get('title') or 'Задача'} — выполнено!")

    elif data.startswith("mtask_done_photo:"):
        task_id = int(data.split(":")[1])
        task = await db.get_task(task_id)
        if not task or task["status"] in ("done", "rated"):
            return await unavailable_callback(q)
        if not task.get("require_photo") or not await task_completion.change_open_status(task, "waiting_photo"):
            return await unavailable_callback(q)
        ctx.user_data["pending_custom_task_id"] = task_id
        await safe_edit(q, f"📷 Пришли фото выполненной задачи «{task.get('title') or '—'}»:")

    elif data.startswith("mtask_no:"):
        task_id = int(data.split(":")[1])
        task = await db.get_task(task_id)
        if not task:
            return await unavailable_callback(q)
        if not await task_completion.change_open_status(task, "no"):
            return await unavailable_callback(q)
        await safe_edit(q, "Понятно. Напиши причину — почему не получилось:")
        ctx.user_data["reason_task_id"] = task_id
        fl = await db.get_user_by_id(task["assigned_to"])
        await send_to_director(ctx.bot,
            f"❌ {fl['name'] if fl else '?'} нажала «Не сделано»\n"
            f"«{task.get('title') or '—'}» — ждём причину")

    elif data.startswith("mtask_snooze:"):
        _, minutes, task_id = data.split(":")
        minutes, task_id = int(minutes), int(task_id)
        task = await db.get_task(task_id)
        if not task:
            return await unavailable_callback(q)
        remind_at = datetime.now(MSK) + timedelta(minutes=minutes)
        if minutes not in (15, 30, 60) or remind_at.date().isoformat() != task["date"]:
            await q.message.reply_text("Выберите время напоминания в пределах дня задачи.")
            return
        snooze_until = remind_at.strftime("%H:%M")
        await db.update_task(task_id, snoozed_until=snooze_until, ack_at=now_iso(), sent_at=None)
        await safe_edit(q, f"⏰ Напомню в {snooze_until}")
        fl = await db.get_user_by_id(task["assigned_to"])
        await send_to_director(ctx.bot,
            f"⏰ {fl['name'] if fl else '?'} отложила задачу на {minutes} мин\n"
            f"«{task.get('title') or '—'}» — напомню в {snooze_until}")

    elif data.startswith("mtask_move:"):
        task_id = int(data.split(":")[1])
        task = await db.get_task(task_id)
        if not task:
            return await unavailable_callback(q)
        actor = await db.get_user(q.from_user.id)
        if not actor or (not await is_manager(actor) and task["assigned_to"] != actor["id"]):
            return await unavailable_callback(q)
        await db.update_task(task_id, ack_at=now_iso())
        limit = db.task_move_limit(task)
        if limit is not None and (task.get("carried") or 0) >= limit:
            await q.message.reply_text("Лимит переносов исчерпан.", parse_mode="HTML")
            return
        new_date = (_date.fromisoformat(task["date"]) + timedelta(days=1)).isoformat()
        ctx.user_data["move_task_id"] = task_id
        ctx.user_data["move_task_date"] = new_date
        await safe_edit(q,
            f"📅 Переносим «{task.get('title') or 'Задача'}» на {new_date}\n"
            f"Во сколько напомнить? Формат ЧЧ:ММ (например 10:30)\n"
            f"Или напиши «то же» чтобы оставить {task.get('scheduled_time', '—')}")

    elif data.startswith("reason_rate:"):
        _, rating, task_id = data.split(":")
        task_id = int(task_id)
        if not await is_director(q.from_user.id):
            return await unavailable_callback(q)
        task = await db.get_task(task_id)
        if not task:
            return await unavailable_callback(q)
        await db.update_task(task_id, reason_rating=rating)
        fl = await db.get_user_by_id(task["assigned_to"])
        if rating == "bad":
            await safe_edit(q, f"👎 Оценка «Плохо» — минус KPI для {fl['name'] if fl else '?'}")
            if fl:
                await ctx.bot.send_message(fl["telegram_id"],
                    f"⚠️ Директор оценила твою причину по задаче «{task.get('title') or '—'}»\n"
                    f"Оценка: 👎 Плохо — это минус в KPI.\nОзнакомься и нажми подтверждение.",
                    reply_markup=kb.task_ack_kb(task_id))
        else:
            await safe_edit(q, f"👌 Оценка «Норм» — KPI без изменений для {fl['name'] if fl else '?'}")
            if fl:
                await ctx.bot.send_message(fl["telegram_id"],
                    f"Директор оценила причину по задаче «{task.get('title') or '—'}»\n"
                    f"Оценка: 👌 Норм — KPI без изменений.",
                    reply_markup=kb.task_ack_kb(task_id))

    elif data.startswith("task_ack:"):
        task_id = int(data.split(":")[1])
        task = await db.get_task(task_id)
        await db.update_task(task_id, status="ack")
        await safe_edit(q, "✅ Ознакомлена")
        u = await db.get_user(q.from_user.id)
        await send_to_director(ctx.bot,
            f"✅ {u['name'] if u else q.from_user.first_name} ознакомилась с оценкой по задаче "
            f"«{task.get('title') if task else '—'}»")

    elif data.startswith("ask_reason:"):
        task_id = int(data.split(":")[1])
        task = await db.get_task(task_id)
        if not task:
            return await unavailable_callback(q)
        fl = await db.get_user_by_id(task["assigned_to"])
        if fl:
            label = task.get("title") or TASK_LABELS.get(task["type"], task["type"])
            await ctx.bot.send_message(fl["telegram_id"],
                f"❓ Директор спрашивает почему не выполнена задача:\n\n📋 «{label}»\n\nНапиши причину:")
            await db.update_task(task_id, status="waiting_reason")
        await safe_edit(q, f"🔔 Отправила запрос флористу {fl['name'] if fl else ''}")

    elif data.startswith("ask_skip:"):
        await safe_edit(q, "🔕 Уведомление проигнорировано")

    elif data.startswith("shift_rate:"):
        # Оценка смены директором (исправлено: единая ветка, без мёртвого кода)
        _, rating, florist_id, date_str = data.split(":")
        florist_id = int(florist_id)
        if not await is_director(q.from_user.id):
            return await unavailable_callback(q)
        fl = await db.get_user_by_id(florist_id)
        messages = {
            "fire": "🔥 Директор оценила твою смену — Огонь! Так держать!",
            "good": "👍 Директор оценила твою смену — Хорошо!",
            "ok":   "😐 Директор: смена прошла нормально, есть к чему стремиться.",
            "bad":  "😤 Директор недовольна сменой. Нужно поговорить.",
        }
        director_labels = {
            "fire": "🔥 Огонь!", "good": "👍 Хорошо",
            "ok": "😐 Нормально", "bad": "😤 Плохо",
        }
        if fl:
            await ctx.bot.send_message(fl["telegram_id"], messages.get(rating, "Оценка получена"))
        await safe_edit(q, f"Оценка смены {fl['name'] if fl else '?'} · {date_str}: {director_labels.get(rating, rating)}")

    elif data.startswith("fcopy:"):
        parts = data.split(":")
        action = parts[1]
        task_id = int(parts[2])
        task = await db.get_task(task_id)
        if (not user or not task or task["assigned_to"] != user["id"]
                or task["status"] not in ("pending", "in_hour") or task.get("rollover_missed")):
            return await unavailable_callback(q)
        if action == "done":
            if await task_completion.complete(task, user, submitted=True):
                await safe_edit(q, "✅ Букеты скопированы на Flowwow.")
            else:
                await unavailable_callback(q)
        elif action == "later":
            snooze_until = (datetime.now(MSK) + timedelta(minutes=15)).strftime("%H:%M")
            await db.update_task(task_id, snoozed_until=snooze_until, sent_at=None)
            await edit_callback_message(q, "edit_text", f"⏰ Напомню в {snooze_until}.", reply_markup=None)
        elif action == "no":
            if not await task_completion.change_open_status(task, "missed"):
                return await unavailable_callback(q)
            await db.update_task(task_id, no_reason="Не скопировала")
            await edit_callback_message(q, "edit_text", "Понятно. Директор получит уведомление.", reply_markup=None)
            await send_to_director(ctx.bot, f"❌ {user['name']} не скопировала букеты на Flowwow (11:00)")
        else:
            await unavailable_callback(q)

    elif data.startswith("shortage:"):
        parts = data.split(":")
        action = parts[1]
        florist_id = int(parts[2])
        fl = await db.get_user_by_id(florist_id)
        director = await db.get_director()
        active_count = await db.count_active_bouquets()
        if action == "done":
            await edit_callback_message(q, "edit_text", f"Отлично! Букеты собраны. На витрине: {active_count}", reply_markup=None)
            if director:
                await ctx.bot.send_message(director["telegram_id"],
                    f"✅ {fl['name']} собрала букеты — на витрине {active_count}")
        elif action == "hour":
            await edit_callback_message(q, "edit_text", "Хорошо! Напомню через час.", reply_markup=None)
            if director:
                await ctx.bot.send_message(director["telegram_id"],
                    f"⏰ {fl['name']}: соберёт букеты через час (на витрине {active_count})")
        elif action == "nostock":
            await edit_callback_message(q, "edit_text", "Напиши причину — почему не из чего собрать?", reply_markup=None)
            ctx.user_data["shortage_reason_florist"] = florist_id

    elif data.startswith("shortage_dir:"):
        parts = data.split(":")
        action = parts[1]
        florist_id = int(parts[2])
        fl = await db.get_user_by_id(florist_id)
        if action == "ok":
            await edit_callback_message(q, "edit_text", (q.message.text or "") + "\n\n👍 Принято", reply_markup=None)
        elif action == "warn":
            await edit_callback_message(q, "edit_text", (q.message.text or "") + "\n\n⚠️ Замечание зафиксировано", reply_markup=None)
            if fl:
                try:
                    await ctx.bot.send_message(fl["telegram_id"],
                        "⚠️ Директор зафиксировал замечание по витрине букетов.")
                except Exception as e:
                    log.error(e)

    elif data.startswith("close_shift:"):
        if user and user["id"] == int(data.split(":")[1]):
            await shifts.start_close(update, ctx)
        else:
            await unavailable_callback(q)

    elif data.startswith("late_ack:"):
        parts = data.split(":")
        florist_id = int(parts[1])
        late_min = parts[2] if len(parts) > 2 else "?"
        fl = await db.get_user_by_id(florist_id)
        if not fl:
            return await unavailable_callback(q)
        await safe_edit(q, (q.message.caption or q.message.text or "") + "\n\n👀 Ознакомлена")
        try:
            await ctx.bot.send_message(fl["telegram_id"],
                f"😤 Директор ознакомлена с опозданием на {late_min} мин.\n"
                f"Директор не доволен. Опоздание записано в KPI.")
        except Exception as e:
            log.error(e)

    elif data.startswith("florist_toggle:"):
        if not await is_director(q.from_user.id):
            return await unavailable_callback(q)
        florist_id = int(data.split(":")[1])
        fl = await db.get_user_by_id(florist_id)
        if not fl:
            return await unavailable_callback(q)
        await db.update_user(florist_id, active=0 if fl["active"] else 1)
        status = "активирован" if not fl["active"] else "деактивирован"
        await edit_callback_message(q, "edit_text",
            f"{fl['name']} {status}.",
            reply_markup=kb.settings_florists_kb(await db.get_florists(active_only=False)))

    elif data.startswith("florist_schedule:"):
        if not await is_director(q.from_user.id):
            return await unavailable_callback(q)
        florist_id = int(data.split(":")[1])
        fl = await db.get_user_by_id(florist_id)
        if not fl:
            return await unavailable_callback(q)
        await edit_callback_message(q, "edit_text",
            f"Введи дату первой рабочей смены {fl['name']} в формате ГГГГ-ММ-ДД\n"
            f"Например: 2026-07-01", reply_markup=None)
        ctx.user_data["setting_schedule_florist"] = florist_id

    elif data.startswith("settings:"):
        section = data.split(":")[1]
        if section == "main":
            await edit_callback_message(q, "edit_text", "Настройки:", reply_markup=kb.settings_main_kb())
        elif section == "times":
            await edit_callback_message(q, "edit_text", "Время напоминаний:", reply_markup=kb.settings_times_kb())
        elif section == "kpi":
            await edit_callback_message(q, "edit_text", "Пороги KPI:", reply_markup=kb.settings_kpi_kb())
        elif section == "bouquet":
            await edit_callback_message(q, "edit_text", "Срок годности:", reply_markup=kb.settings_bouquet_kb())
        elif section == "florists":
            florists = await db.get_florists(active_only=False)
            if not florists:
                await edit_callback_message(q, "edit_text", "Флористов нет.", reply_markup=None)
                return
            ym = year_month()
            lines = [f"Флористов: {len(florists)}\n"]
            for f in florists:
                month_shifts = await db.get_month_shifts(f["id"], ym)
                status = "Активна" if f["active"] else "Неактивна"
                lines.append(f"{f['name']} — {status} — смен в {ym}: {len(month_shifts)}")
            await edit_callback_message(q, "edit_text", "\n".join(lines),
                reply_markup=kb.settings_florists_kb(florists))

    elif data.startswith("setval:"):
        if not await is_director(q.from_user.id):
            return await unavailable_callback(q)
        setting_key = data.split(":")[1]
        current = await db.get_setting(setting_key, "—")
        ctx.user_data["setting_key"] = setting_key
        label = kb.SETTING_LABELS.get(setting_key, setting_key)
        await edit_callback_message(q, "edit_text", f"Текущее: {current}\nВведи новое {label}:")
    else:
        await unavailable_callback(q)


# ── Фото ──────────────────────────────────────────────────

async def resend_task_kb(bot, florist, task_type, task_id):
    from app.bot.message_style import notification
    titles = {"vitrina_bouquets": "Витрина букетов", "vitrina_compositions": "Витрина композиций",
              "flowwow": "Обновление Flowwow", "flowwow_copy": "Копирование в Flowwow"}
    try:
        await bot.send_message(
            florist["telegram_id"], notification("🔔 Напоминание", titles.get(task_type, "Задача"), "Пришлите фото или скрин"), parse_mode="HTML",
            reply_markup=kb.task_response_kb(task_id, task_type))
    except Exception as e:
        log.error(f"resend_task_kb error: {e}")


async def send_showcase_prompt(update, heading, detail):
    user = await db.get_user(update.effective_user.id)
    manager = await is_manager(user)
    helper = bool(user and name_key(user["name"]) == "арсен")
    await update.effective_message.reply_text(notification(heading, "Витрина REN", escape(detail)),
                                            parse_mode="HTML", reply_markup=shifts.keyboard(director=manager, helper=helper))


async def can_upload_showcase(user, ctx):
    if not user or not user.get("active"):
        return False
    if user["role"] == "director":
        if ctx.user_data.get("test_florist_enabled"):
            name = ctx.user_data.get("test_florist_name")
            return bool(name and await shifts.test_on_duty(name, today()))
        return True
    return await is_manager(user) or await shifts.on_duty(user, today())


def showcase_upload_key(user):
    return f"showcase_upload_interrupted:{user['id']}"


async def explain_interrupted_upload(update, ctx, user):
    if (not private_chat(update) or not user.get("active")
            or ctx.user_data.get("test_florist_enabled") or ctx.user_data.get("showcase_number")
            or ctx.user_data.get("showcase_photo_shipment")):
        return False
    if not await db.get_setting(showcase_upload_key(user)):
        return False
    await send_showcase_prompt(update, "🔄 Загрузка прервалась",
        "Бот перезапустился. Нажмите «Букет» или «Композиция», заново введите номер отгрузки и отправьте 6 фото.")
    await db.set_setting(showcase_upload_key(user), "")
    return True


async def begin_showcase_upload(update, ctx, category):
    if not private_chat(update):
        return
    user = await db.get_user(update.effective_user.id)
    if not await can_upload_showcase(user, ctx):
        test = bool(user and user["role"] == "director" and ctx.user_data.get("test_florist_enabled"))
        if test:
            name = ctx.user_data.get("test_florist_name")
            detail = (f"Тестовый профиль: {name}. Сегодня выходной по графику. Выход из теста: /test_florist off."
                      if name else "Тестовый режим. Выберите профиль через /start. Выход: /test_florist off.")
        elif not user or not user.get("active"):
            detail = "Профиль не активен. Проверьте регистрацию через /start."
        else:
            detail = f"{NAMES.get(name_key(user['name']), user['name'])}: сегодня выходной. В графике нет вашей смены."
        await send_showcase_prompt(update, "🌿 Загрузка недоступна", detail)
        return
    ctx.user_data.pop("showcase_photo_shipment", None)
    ctx.user_data.pop("showcase_new_photos", None)
    for key in ("adding_bouquet", "adding_composition", "bouquet_cost_step", "composition_cost_step",
                "bouquet_photo", "composition_photo", "showcase_pending_action"):
        ctx.user_data.pop(key, None)
    ctx.user_data["showcase_number"] = category
    demo = user["role"] == "director" and ctx.user_data.get("test_florist_enabled")
    if not demo:
        await db.set_setting(showcase_upload_key(user), category)
    await send_showcase_prompt(update, "🧪 Тест загрузки" if demo else "💐 Готовая позиция",
                               "Введите TEST для пробной отгрузки." if demo else "Введите номер отгрузки из МойСклад.")


async def photo_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = await db.get_user(update.effective_user.id)
    if not user:
        return
    if await explain_interrupted_upload(update, ctx, user):
        return
    file_id = update.message.photo[-1].file_id

    demo = user["role"] == "director" and ctx.user_data.get("test_florist_enabled")
    if shipment_id := ctx.user_data.get("showcase_photo_shipment"):
        from uuid import UUID
        if not private_chat(update) or not await can_upload_showcase(user, ctx):
            return
        photos = ctx.user_data.setdefault("showcase_new_photos", [])
        if file_id in photos:
            return
        photos.append(file_id)
        if len(photos) < 6:
            await send_showcase_prompt(update, "📷 Фото принято", f"Добавлено {len(photos)} из 6.")
            return
        if demo:
            saved = shipment_id == "TEST"
        else:
            try:
                async with db.pool().acquire() as conn:
                    saved = await conn.fetchval("""
                        UPDATE showcase_tracking SET photos=$2 WHERE shipment_id=$1 AND action IS NULL RETURNING shipment_id
                    """, UUID(shipment_id), photos[:6])
            except Exception:
                photos.pop()
                raise
        if not demo:
            await db.set_setting(showcase_upload_key(user), "")
        ctx.user_data.pop("showcase_photo_shipment", None)
        ctx.user_data.pop("showcase_new_photos", None)
        detail = "6 фото приняты в тесте. Рабочая отгрузка не изменена." if demo else "Все 6 фото добавлены к отгрузке."
        await send_showcase_prompt(update, "✅ Загрузка завершена" if saved else "⚠️ Позиция уже обработана",
                                   detail if saved else "Заново проверьте номер рабочей отгрузки.")
        return

    if demo:
        if ctx.user_data.pop("test_florist_photo", None):
            await send_showcase_prompt(update, "🧪 Чек принят в тесте", "Рабочая смена не изменена.")
        else:
            await send_showcase_prompt(update, "🧪 Тестовый профиль", "Сначала откройте тест смены или загрузки.")
        return

    if private_chat(update) and user.get("active") and not any(ctx.user_data.get(key) for key in (
        "shift_open_photo", "shift_close_photo", "pending_custom_task_id", "pending_task_id", "manual_task_type",
    )):
        async with db.pool().acquire() as conn:
            waiting = await conn.fetchval("""
                SELECT EXISTS(SELECT 1 FROM tasks WHERE assigned_to=$1 AND date=$2
                              AND status='waiting_photo' AND NOT rollover_missed)
            """, user["id"], today())
        if waiting:
            await update.message.reply_text(notification(
                "📷 Фото пока не привязано", "Ожидается фото задачи",
                "Нажмите «Фото» в уведомлении о задаче и отправьте снимок ещё раз. Для чека сначала выберите открытие или закрытие смены."),
                parse_mode="HTML")
            return

    if await shifts.photo(update, ctx, user):
        return

    # Фото для разовой задачи с require_photo
    if "pending_custom_task_id" in ctx.user_data:
        task_id = ctx.user_data.pop("pending_custom_task_id")
        task = await db.get_task(task_id)
        if not task or (task["assigned_to"] != user["id"] and not await is_manager(user)) or task["status"] != "waiting_photo" or not await task_completion.complete(
            task, user, photo=file_id, rating_buttons=True
        ):
            await update.message.reply_text("Задача уже изменилась. Открой её заново.")
            return
        await update.message.reply_text("✅ Фото получено, задача засчитана!")
        return

    # Фото регламентной задачи
    if "pending_task_id" in ctx.user_data:
        task_id = ctx.user_data.pop("pending_task_id")
        task_type = ctx.user_data.pop("pending_task_type", "")
        task = await db.get_task(task_id)
        if not task or task["assigned_to"] != user["id"] or task["status"] != "waiting_photo" or not await task_completion.complete(
            task, user, photo=file_id, submitted=True, rating_buttons=True
        ):
            await update.message.reply_text("Задача уже изменилась. Открой её заново.")
            return
        await update.message.reply_text("Фото получено! Отправляю директору.")
        if task_type == "vitrina_bouquets":
            active_count = await db.count_active_bouquets()
            min_v = int(await db.get_setting("min_vitrina_bouquets", "6") or 6)
            if active_count < min_v:
                need = min_v - active_count
                await update.message.reply_text(
                    f"На витрине сейчас: {active_count} букетов\n"
                    f"Минимум: {min_v}\nНужно собрать ещё: {need}",
                    reply_markup=kb.vitrina_shortage_kb(user["id"]))
        return

    # Ручной отчёт
    if "manual_task_type" in ctx.user_data:
        task_type = ctx.user_data.pop("manual_task_type")
        task_id = await db.create_task(task_type, user["id"], today(), now_time())
        task = await db.get_task(task_id)
        if task and await task_completion.complete(task, user, photo=file_id, submitted=True, rating_buttons=True):
            await update.message.reply_text("Фото получено! Отправляю директору на оценку.")
        return

    # Букет — фото
    if ctx.user_data.get("adding_bouquet"):
        ctx.user_data["bouquet_photo"] = file_id
        ctx.user_data["adding_bouquet"] = False
        ctx.user_data["bouquet_cost_step"] = True
        await update.message.reply_text(
            "Введи через запятую: себестоимость, цена продажи\nНапример: 2000, 3500")
        return

    # Композиция — фото
    if ctx.user_data.get("adding_composition"):
        ctx.user_data["composition_photo"] = file_id
        ctx.user_data["adding_composition"] = False
        ctx.user_data["composition_cost_step"] = True
        await update.message.reply_text(
            "Введи через запятую: себестоимость, цена продажи\nНапример: 1500, 2800")
        return

    await update.message.reply_text("Используй /buket для нового букета или команды витрины.")


# ── Текст ─────────────────────────────────────────────────

def _parse_cost_price(text: str) -> tuple[int, int] | None:
    try:
        parts = [p.strip().replace(" ", "") for p in text.split(",")]
        if len(parts) != 2:
            return None
        return int(parts[0]), int(parts[1])
    except (ValueError, AttributeError):
        return None


def _parse_time_str(text: str) -> str | None:
    m = re.match(r"^(\d{1,2}):(\d{2})$", text.strip())
    if not m or not (0 <= int(m.group(1)) <= 23 and 0 <= int(m.group(2)) <= 59):
        return None
    return f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"


def _parse_date_str(text: str) -> str | None:
    t = text.strip().lower()
    if t in ("сегодня", "today"):
        return _date.today().isoformat()
    if t in ("завтра", "tomorrow"):
        return (_date.today() + timedelta(days=1)).isoformat()
    m = re.match(r"^(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?$", text.strip())
    if not m:
        return None
    d, mo = int(m.group(1)), int(m.group(2))
    y = int(m.group(3)) if m.group(3) else _date.today().year
    try:
        return _date(y, mo, d).isoformat()
    except ValueError:
        return "invalid"


async def text_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = await db.get_user(update.effective_user.id)
    if not user or not user.get("active", True):
        await update.message.reply_text("Открой /start, чтобы проверить доступ.", parse_mode="HTML")
        return
    text = update.message.text.strip()

    if text in (kb.NEW_TASK, kb.TASKS, kb.ALL_TASKS, kb.ORDERS, kb.SHOWCASE,
                kb.BOUQUET, kb.COMPOSITION, kb.ADD_BOUQUET, kb.ADD_COMPOSITION):
        ctx.user_data.pop(task_list.TRANSFER_DRAFT, None)
        ctx.user_data.pop(florist_tasks.DRAFT, None)
        if text == kb.NEW_TASK:
            await cmd_new_task(update, ctx)
        elif text == kb.ORDERS:
            await cmd_view_orders(update, ctx)
        elif text in (kb.TASKS, kb.ALL_TASKS):
            await cmd_view_tasks(update, ctx)
        elif text == kb.SHOWCASE:
            await cmd_vitrina(update, ctx)
        else:
            category = "bouquet" if text in (kb.BOUQUET, kb.ADD_BOUQUET) else "composition"
            await begin_showcase_upload(update, ctx, category)
        return
    draft = ctx.user_data.get(task_list.TRANSFER_DRAFT)
    if draft and private_chat(update):
        if text.casefold() == "отмена":
            ctx.user_data.pop(task_list.TRANSFER_DRAFT, None)
            await update.message.reply_text("Запрос отменён.", parse_mode="HTML")
            return
        if "date" not in draft:
            try:
                new_day = _date.fromisoformat(text).isoformat()
                if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text) or new_day <= max(draft["day"], today()):
                    raise ValueError()
            except ValueError:
                await update.message.reply_text("Укажи будущую дату в формате ГГГГ-ММ-ДД или напиши «Отмена».", parse_mode="HTML")
                return
            draft["date"] = new_day
            await update.message.reply_text("Почему нужен перенос? Напиши причину или «Отмена».", parse_mode="HTML")
            return
        try:
            task = await db.get_task(draft["id"])
            if not task or task["date"] != draft["day"]:
                raise long_tasks.TransferError(409, "Задача уже изменилась")
            await long_tasks.request_transfer(ctx.bot, task, user, draft["date"], text)
        except long_tasks.TransferError as error:
            if error.status in (403, 409):
                ctx.user_data.pop(task_list.TRANSFER_DRAFT, None)
            await update.message.reply_text(escape(error.message), parse_mode="HTML")
        else:
            ctx.user_data.pop(task_list.TRANSFER_DRAFT, None)
            await update.message.reply_text("Запрос отправлен Директору. Пока действует исходный срок.", parse_mode="HTML")
        return

    if florist_tasks.DRAFT in ctx.user_data and await menu_employee(update, ctx):
        await florist_tasks.advance(update, ctx, user, text)
        return

    if pending := ctx.user_data.get("showcase_pending_action"):
        from uuid import UUID
        from fastapi import HTTPException
        from app.showcase import apply_action
        try:
            await apply_action(UUID(pending[0]), {"action": pending[1], "reason": text}, user["id"])
        except HTTPException as error:
            await update.message.reply_text(escape(str(error.detail)), parse_mode="HTML")
            if error.status_code != 422:
                ctx.user_data.pop("showcase_pending_action", None)
        else:
            ctx.user_data.pop("showcase_pending_action", None)
            await update.message.reply_text("<b>Причина сохранена.</b>", parse_mode="HTML")
        return

    showcase_menu = {
        "фото витрины": "any", "добавить букет": "bouquet", "добавить готовый букет": "bouquet",
        "добавить композицию": "composition", "добавить готовую композицию": "composition",
    }
    if text.casefold() in showcase_menu:
        await begin_showcase_upload(update, ctx, showcase_menu[text.casefold()])
        return
    if await explain_interrupted_upload(update, ctx, user):
        return
    if category := ctx.user_data.get("showcase_number"):
        from app.showcase import select_photo_shipment
        from fastapi import HTTPException
        if not private_chat(update) or not await can_upload_showcase(user, ctx):
            return
        demo = user["role"] == "director" and ctx.user_data.get("test_florist_enabled")
        try:
            if demo:
                shipment_id = "TEST" if text.upper() == "TEST" else None
            else:
                shipment_id = await select_photo_shipment(text, category if category in ("bouquet", "composition") else None)
        except HTTPException as error:
            await send_showcase_prompt(update, "⚠️ МойСклад недоступен", str(error.detail))
            return
        if not shipment_id:
            await send_showcase_prompt(update, "🔎 Отгрузка не найдена",
                "Введите TEST." if demo else "Проверьте номер, тип букета или композиции и статус витрины.")
            return
        ctx.user_data.pop("showcase_number", None)
        ctx.user_data["showcase_photo_shipment"] = shipment_id
        await send_showcase_prompt(update, "📷 Отгрузка найдена", "Отправьте 6 разных фото. Можно одним альбомом.")
        return

    if user["role"] == "director" and ctx.user_data.get("test_florist_enabled"):
        await send_showcase_prompt(update, "🧪 Тестовый профиль", "Выберите действие в меню. Выход: /test_florist off.")
        return

    if task_id := ctx.user_data.get("manual_task_reminder"):
        task = await db.get_task(task_id)
        if not task or task["date"] != today() or task["status"] != "pending" or (
            not await is_manager(user) and task["assigned_to"] != user["id"]
        ):
            ctx.user_data.pop("manual_task_reminder", None)
            await update.message.reply_text("Эта задача больше не доступна для напоминания.")
        elif not (when := _parse_time_str(text)) or when <= now_time():
            await update.message.reply_text("Укажите более позднее время сегодня в формате ЧЧ:ММ.")
        else:
            await db.update_task(task_id, snoozed_until=when, sent_at=None)
            ctx.user_data.pop("manual_task_reminder", None)
            await update.message.reply_text(f"Напомню в {when}.")
        return

    if order_id := ctx.user_data.get("order_approval_time"):
        now = datetime.now(MSK)
        order = await order_approvals.accessible_order(order_id, user, today())
        if not order:
            ctx.user_data.pop("order_approval_time", None)
            await update.message.reply_text("Согласование больше не доступно.")
        elif await order_approvals.set_reminder(order, text, now):
            ctx.user_data.pop("order_approval_time", None)
            await update.message.reply_text(f"Напомню в {text}.")
        else:
            await update.message.reply_text("Введите время в формате ЧЧ:ММ, позже текущего и до 19:00.")
        return

    # Кайдзен-идея (после /ideya без текста)
    if ctx.user_data.pop("awaiting_idea", None):
        await _save_idea(update, ctx, user, text)
        return

    # Внеплановая задача (мастер)
    if ctx.user_data.pop("new_adhoc", None):
        await _log_adhoc(update, ctx, user, text)
        return

    # ── Шаги мастера стандартов ──
    std_step = ctx.user_data.get("new_std_step")
    if std_step == "title":
        ctx.user_data["new_std_title"] = text
        ctx.user_data["new_std_step"] = "category"
        await update.message.reply_text("Выбери категорию стандарта:", reply_markup=kb.std_category_kb())
        return
    if std_step == "interval_days":
        import re as _re
        m = _re.match(r"^(\d{1,2})(?:\s*[-–]\s*(\d{1,2}))?$", text)
        if not m:
            await update.message.reply_text("Формат: одно число (3) или диапазон (3-5)")
            return
        d1 = int(m.group(1))
        d2 = int(m.group(2)) if m.group(2) else d1
        if not (1 <= d1 <= 30 and d1 <= d2 <= 30):
            await update.message.reply_text("Интервал от 1 до 30 дней")
            return
        ctx.user_data["new_std_config"] = {"days": round((d1 + d2) / 2)}
        ctx.user_data["new_std_step"] = "time"
        await update.message.reply_text(f"🔁 Каждые {d1}" + (f"–{d2} дн." if d2 != d1 else " дн.") +
                                        "\n\nВо сколько напоминать? Формат ЧЧ:ММ")
        return
    if std_step == "monthdays":
        import re as _re
        nums = []
        for part in text.split(","):
            part = part.strip()
            if part.isdigit() and 1 <= int(part) <= 31:
                nums.append(int(part))
        if not nums:
            await update.message.reply_text("Введи числа через запятую, например: 1, 15")
            return
        ctx.user_data["new_std_config"] = {"monthdays": sorted(set(nums))}
        ctx.user_data["new_std_step"] = "time"
        await update.message.reply_text(f"📅 Числа: {', '.join(map(str, sorted(set(nums))))}\n\nВо сколько напоминать? Формат ЧЧ:ММ")
        return
    if std_step == "weekdays":
        names = {"пн": 0, "вт": 1, "ср": 2, "чт": 3, "пт": 4, "сб": 5, "вс": 6}
        days = []
        for part in text.lower().replace(" ", "").split(","):
            if part in names:
                days.append(names[part])
        if not days:
            await update.message.reply_text("Введи дни через запятую, например: пн, чт")
            return
        ctx.user_data["new_std_config"] = {"weekdays": sorted(set(days))}
        ctx.user_data["new_std_step"] = "time"
        lbl = ", ".join(["пн", "вт", "ср", "чт", "пт", "сб", "вс"][d] for d in sorted(set(days)))
        await update.message.reply_text(f"📆 Дни недели: {lbl}\n\nВо сколько напоминать? Формат ЧЧ:ММ")
        return
    if std_step == "time":
        t = _parse_time_str(text)
        if not t:
            await update.message.reply_text("Формат времени: ЧЧ:ММ, например 12:00")
            return
        ctx.user_data["new_std_time"] = t
        ctx.user_data["new_std_step"] = "points"
        await update.message.reply_text("Сколько баллов за выполнение?", reply_markup=kb.std_points_kb())
        return

    # Причина нехватки букетов на витрине
    if "shortage_reason_florist" in ctx.user_data:
        florist_id = ctx.user_data.pop("shortage_reason_florist")
        d = await db.get_director()
        if d:
            fl = await db.get_user_by_id(florist_id)
            name = fl["name"] if fl else "Флорист"
            await ctx.bot.send_message(d["telegram_id"],
                f"❌ {name}: не из чего собрать букеты на витрину\nПричина: {text}",
                reply_markup=kb.director_shortage_kb(florist_id))
        await update.message.reply_text("Причина отправлена директору.")
        return

    # График флориста
    if "setting_schedule_florist" in ctx.user_data:
        florist_id = ctx.user_data.pop("setting_schedule_florist")
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", text):
            await update.message.reply_text("Формат: ГГГГ-ММ-ДД, например 2026-07-01. Попробуй ещё раз:")
            ctx.user_data["setting_schedule_florist"] = florist_id
            return
        await db.update_user(florist_id, schedule_start_date=text)
        fl = await db.get_user_by_id(florist_id)
        await update.message.reply_text(f"✅ График {fl['name']} установлен с {text}")
        return

    # Перенос задачи — ввод нового времени
    if "move_task_id" in ctx.user_data:
        task_id = ctx.user_data.pop("move_task_id")
        new_date = ctx.user_data.pop("move_task_date")
        task = await db.get_task(task_id)
        if text.strip().lower() in ("то же", "тоже", "same"):
            new_time = task["scheduled_time"] if task else now_time()
        else:
            new_time = _parse_time_str(text)
            if not new_time:
                await update.message.reply_text("Формат времени: ЧЧ:ММ, например 10:30\nИли напиши «то же»")
                ctx.user_data["move_task_id"] = task_id
                ctx.user_data["move_task_date"] = new_date
                return
        if not task or (not await is_manager(user) and task["assigned_to"] != user["id"]):
            return
        if not await db.move_task_with_limit(task_id, task["date"], date=new_date, scheduled_time=new_time,
                                             sent_at=None, snoozed_until=None, status="pending"):
            await update.message.reply_text("Перенос уже выполнен или лимит переносов исчерпан.")
            return
        title = task.get("title") or "Задача"
        detail = when(new_date, new_time)
        await update.message.reply_text(notification("↪️ Задача перенесена", title, detail), parse_mode="HTML")
        await send_to_director(ctx.bot, notification("↪️ Задача перенесена", f"{user['name']} · {title}", detail),
                               parse_mode="HTML")
        return

    # Причина невыполнения задачи
    if "reason_task_id" in ctx.user_data:
        task_id = ctx.user_data.pop("reason_task_id")
        task = await db.get_task(task_id)
        await db.update_task(task_id, no_reason=text, task_reason=text, status="no")
        await update.message.reply_text("Записала. Директор получит причину и оценит.")
        if task and task["type"] == "custom":
            label = task.get("title") or "разовая задача"
            await send_to_director(ctx.bot,
                f"❌ <b>{user['name']}</b> не выполнила задачу\n«{label}»\n\nПричина: {text}",
                parse_mode="HTML", reply_markup=kb_inline_reason_rate(task_id))
        else:
            label = TASK_LABELS.get(task["type"], task["type"]) if task else "задача"
            await send_to_director(ctx.bot,
                f"❌ Задача не выполнена — {user['name']}\n{label}\nПричина: {text}")
        return

    # Разовая задача — текст (одна или пакет через перенос строки)
    if ctx.user_data.get("new_task_step") == "text":
        lines = [l.strip() for l in text.splitlines() if l.strip()]
        if len(lines) > 1:
            ctx.user_data["new_task_titles"] = lines
            ctx.user_data["new_task_step"] = "difficulty"
            await update.message.reply_text(
                f"Отлично! {len(lines)} задач:\n" + "\n".join(f"• {l}" for l in lines) +
                "\n\nНасколько они сложные? (один уровень для всех)",
                reply_markup=kb.task_difficulty_kb())
        else:
            ctx.user_data["new_task_title"] = lines[0] if lines else text
            ctx.user_data["new_task_step"] = "difficulty"
            await update.message.reply_text("Насколько сложная задача?", reply_markup=kb.task_difficulty_kb())
        return

    # Разовая задача — дата вручную
    if ctx.user_data.get("new_task_step") == "date":
        task_date = _parse_date_str(text)
        if task_date == "invalid":
            await update.message.reply_text("Такой даты не существует, проверь и напиши ещё раз.")
            return
        if not task_date:
            await update.message.reply_text(
                "Формат даты: ДД.ММ или ДД.ММ.ГГГГ (например 05.07 или 05.07.2026), "
                "или напиши «сегодня»/«завтра»")
            return
        ctx.user_data["new_task_date"] = task_date
        ctx.user_data["new_task_step"] = "time"
        await update.message.reply_text(
            f"Дата: {task_date}\n\n"
            "Во сколько напомнить? Формат ЧЧ:ММ (например 16:30)\n"
            "Или напиши «сейчас» для немедленной отправки.")
        return

    # Разовая задача — время → создание
    if ctx.user_data.get("new_task_step") == "time":
        if text.lower() in ("сейчас", "now"):
            scheduled_time = now_time()
        else:
            scheduled_time = _parse_time_str(text)
            if not scheduled_time:
                await update.message.reply_text("Формат времени: ЧЧ:ММ, например 16:30 (или «сейчас»)")
                return
        await _create_custom_tasks(update, ctx, scheduled_time)
        return

    # Пересборка букета — новые себестоимость и цена
    if "reassemble_bouquet_id" in ctx.user_data:
        bouquet_id = ctx.user_data.pop("reassemble_bouquet_id")
        parsed = _parse_cost_price(text)
        if not parsed:
            await update.message.reply_text("Формат: себестоимость, цена — через запятую\nНапример: 2000, 3500")
            ctx.user_data["reassemble_bouquet_id"] = bouquet_id
            return
        cost, price = parsed
        await db.update_bouquet(bouquet_id, cost=cost, price=price)
        bouquet = await db.get_bouquet(bouquet_id)
        await update.message.reply_text(
            f"✅ Букет #{bouquet_id} обновлён!\n"
            f"Новая себестоимость: {fmt_money(cost)}\nНовая цена: {fmt_money(price)}\n"
            f"Срок годности считается с {str(bouquet.get('created_at', '—'))[:10]}",
            reply_markup=kb.bouquet_status_kb(bouquet_id))
        await send_to_director(ctx.bot,
            f"🔄 Букет #{bouquet_id} пересобран — {user['name']}\n"
            f"Себестоимость: {fmt_money(cost)} · Цена: {fmt_money(price)}")
        return

    # Пересборка композиции
    if "reassemble_composition_id" in ctx.user_data:
        composition_id = ctx.user_data.pop("reassemble_composition_id")
        parsed = _parse_cost_price(text)
        if not parsed:
            await update.message.reply_text("Формат: себестоимость, цена — через запятую\nНапример: 1500, 2800")
            ctx.user_data["reassemble_composition_id"] = composition_id
            return
        cost, price = parsed
        await db.update_composition(composition_id, cost=cost, price=price)
        composition = await db.get_composition(composition_id)
        await update.message.reply_text(
            f"✅ Композиция #{composition_id} обновлена!\n"
            f"Новая себестоимость: {fmt_money(cost)}\nНовая цена: {fmt_money(price)}\n"
            f"Срок годности считается с {str(composition.get('created_at', '—'))[:10]}",
            reply_markup=kb.composition_status_kb(composition_id))
        await send_to_director(ctx.bot,
            f"🔄 Композиция #{composition_id} пересобрана — {user['name']}\n"
            f"Себестоимость: {fmt_money(cost)} · Цена: {fmt_money(price)}")
        return

    # Себестоимость и цена букета
    if ctx.user_data.get("bouquet_cost_step"):
        parsed = _parse_cost_price(text)
        if not parsed:
            await update.message.reply_text("Формат: себестоимость, цена — через запятую\nНапример: 2000, 3500")
            return
        ctx.user_data["bouquet_cost_step"] = False
        cost, price = parsed
        photo = ctx.user_data.pop("bouquet_photo", None)
        if not photo:
            await update.message.reply_text("Что-то пошло не так. Начни заново: /buket")
            return
        bouquet_id = await db.create_bouquet(user["id"], photo, cost, price)
        await update.message.reply_text(
            f"Букет #{bouquet_id} добавлен!\nСебестоимость: {fmt_money(cost)}\nЦена: {fmt_money(price)}",
            reply_markup=kb.bouquet_status_kb(bouquet_id))
        d = await db.get_director()
        if d:
            caption = (f"🌸 Новый букет #{bouquet_id}\nФлорист: {user['name']}\n"
                       f"Себестоимость: {fmt_money(cost)} · Цена: {fmt_money(price)}\n\nОцени:")
            await ctx.bot.send_photo(d["telegram_id"], photo=photo,
                                     caption=caption, reply_markup=kb.bouquet_rating_kb(bouquet_id))
        return

    # Себестоимость и цена композиции
    if ctx.user_data.get("composition_cost_step"):
        parsed = _parse_cost_price(text)
        if not parsed:
            await update.message.reply_text("Формат: себестоимость, цена — через запятую\nНапример: 1500, 2800")
            return
        ctx.user_data["composition_cost_step"] = False
        cost, price = parsed
        photo = ctx.user_data.pop("composition_photo", None)
        if not photo:
            await update.message.reply_text("Что-то пошло не так. Начни заново: /kompoziciya")
            return
        composition_id = await db.create_composition(user["id"], photo, cost, price)
        await update.message.reply_text(
            f"Композиция #{composition_id} добавлена!\nСебестоимость: {fmt_money(cost)}\nЦена: {fmt_money(price)}",
            reply_markup=kb.composition_status_kb(composition_id))
        d = await db.get_director()
        if d:
            caption = (f"🎋 Новая композиция #{composition_id}\nФлорист: {user['name']}\n"
                       f"Себестоимость: {fmt_money(cost)} · Цена: {fmt_money(price)}\n\nОцени:")
            await ctx.bot.send_photo(d["telegram_id"], photo=photo,
                                     caption=caption, reply_markup=kb.composition_rating_kb(composition_id))
        return

    # Новая цена продажи букета
    if "sell_bouquet_id" in ctx.user_data:
        bouquet_id = ctx.user_data.pop("sell_bouquet_id")
        channel = ctx.user_data.pop("sell_channel", "discount")
        try:
            sold_price = int(text.replace(" ", ""))
        except ValueError:
            await update.message.reply_text("Введи цену цифрами, например: 2800")
            ctx.user_data["sell_bouquet_id"] = bouquet_id
            ctx.user_data["sell_channel"] = channel
            return
        bouquet = await db.get_bouquet(bouquet_id)
        if not bouquet:
            await update.message.reply_text("Букет не найден.")
            return
        status = f"sold_{channel}" if channel != "discount" else "sold_discount"
        await db.update_bouquet(bouquet_id, status=status, sale_channel=channel,
                                sold_at=now_iso(), sold_price=sold_price)
        profit = sold_price - (bouquet.get("cost") or 0)
        ch_label = ("на Flowwow" if channel == "flowwow"
                    else f"в студии со скидкой (было {fmt_money(bouquet['price'])})")
        await update.message.reply_text(f"✅ Букет #{bouquet_id} продан {ch_label}!\nЦена: {fmt_money(sold_price)}")
        fl = await db.get_user_by_id(bouquet["florist_id"])
        await send_to_director(ctx.bot,
            f"{'🛍' if channel == 'flowwow' else '🏷'} Букет #{bouquet_id} продан {ch_label}\n"
            f"Флорист: {fl['name'] if fl else '—'}\n"
            f"Цена: {fmt_money(sold_price)} · Прибыль: ~{fmt_money(profit)}")
        return

    # Новая цена продажи композиции
    if "sell_composition_id" in ctx.user_data:
        composition_id = ctx.user_data.pop("sell_composition_id")
        channel = ctx.user_data.pop("sell_channel", "discount")
        try:
            sold_price = int(text.replace(" ", ""))
        except ValueError:
            await update.message.reply_text("Введи цену цифрами, например: 2200")
            ctx.user_data["sell_composition_id"] = composition_id
            ctx.user_data["sell_channel"] = channel
            return
        composition = await db.get_composition(composition_id)
        if not composition:
            await update.message.reply_text("Композиция не найдена.")
            return
        status = f"sold_{channel}" if channel != "discount" else "sold_discount"
        await db.update_composition(composition_id, status=status, sale_channel=channel,
                                    sold_at=now_iso(), sold_price=sold_price)
        profit = sold_price - (composition.get("cost") or 0)
        ch_label = ("на Flowwow" if channel == "flowwow"
                    else f"в студии со скидкой (было {fmt_money(composition['price'])})")
        await update.message.reply_text(f"✅ Композиция #{composition_id} продана {ch_label}!\nЦена: {fmt_money(sold_price)}")
        fl = await db.get_user_by_id(composition["florist_id"])
        await send_to_director(ctx.bot,
            f"{'🛍' if channel == 'flowwow' else '🏷'} Композиция #{composition_id} продана {ch_label}\n"
            f"Флорист: {fl['name'] if fl else '—'}\n"
            f"Цена: {fmt_money(sold_price)} · Прибыль: ~{fmt_money(profit)}")
        return

    # Значение настройки
    if "setting_key" in ctx.user_data and user["role"] == "director":
        key = ctx.user_data.pop("setting_key")
        await db.set_setting(key, text)
        await update.message.reply_text(f"Сохранено: {key} = {text}", reply_markup=kb.settings_main_kb())
        return

    # Claude для директора
    if user["role"] == "director" and ANTHROPIC_API_KEY:
        await update.message.reply_text("Анализирую данные...")
        from app.bot.claude_ai import ask_claude
        response = await ask_claude(text)
        await update.message.reply_text(f"Claude: {response}")
        return

    await update.message.reply_text(_florist_help())


def kb_inline_reason_rate(task_id):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("👎 Слабая", callback_data=f"reason_rate:bad:{task_id}"),
        InlineKeyboardButton("👌 Норм", callback_data=f"reason_rate:norm:{task_id}"),
    ]])


async def _create_custom_tasks(update: Update, ctx: ContextTypes.DEFAULT_TYPE, scheduled_time: str):
    """Создание одной или пакета разовых задач после ввода времени."""
    if not await is_manager(await menu_employee(update, ctx)):
        ctx.user_data.pop("new_task_step", None)
        return
    assigned_to = ctx.user_data.pop("new_task_assigned_to", None) \
        or ctx.user_data.pop("new_task_target", None)
    created_by = ctx.user_data.pop("new_task_created_by", None)
    difficulty = ctx.user_data.pop("new_task_difficulty", "normal")
    mandatory = ctx.user_data.pop("new_task_mandatory", False)
    require_photo = ctx.user_data.pop("new_task_require_photo", False)
    task_date = ctx.user_data.pop("new_task_date", today())
    titles = ctx.user_data.pop("new_task_titles", None)
    title = ctx.user_data.pop("new_task_title", None)
    ctx.user_data.pop("new_task_step", None)

    # «Кто в смене» — назначаем по графику на дату задачи
    if created_by is None:
        u = await db.get_user(update.effective_user.id)
        created_by = u["id"] if u else None
    if assigned_to == "shift":
        scheduled = await db.get_scheduled_florists(task_date)
        if not scheduled:
            await update.message.reply_text(
                f"⚠️ По графику 2/2 на {task_date} никто не работает. Поставь конкретному флористу.")
            return
        assigned_to = scheduled[0]["id"]

    fl = await db.get_user_by_id(assigned_to)
    if mandatory:
        difficulty = "hard"
    points_map = {"light": 1, "normal": 2, "hard": 3}
    points = points_map.get(difficulty, 2)
    mand_txt = " 🔴 день в день"
    photo_txt = "\n📷 Требуется фото-подтверждение" if require_photo else ""
    diff_label = TASK_DIFFICULTY_LABELS.get(difficulty, difficulty)

    if titles:  # пакетный режим
        created = []
        for t_title in titles:
            tid = await db.create_custom_task(assigned_to, created_by, task_date, scheduled_time,
                                              t_title, difficulty, mandatory, require_photo)
            await db.update_task(tid, kind="custom", points=points)
            created.append((tid, t_title))
        await update.message.reply_text(
            f"✅ Создано {len(created)} задач!\n" +
            "\n".join(f"• «{t}»" for _, t in created) +
            f"\n{diff_label} · {task_date} в {scheduled_time}{mand_txt}{photo_txt}\n"
            f"Кому: {fl['name'] if fl else '—'}")
        if assigned_to != created_by and fl:
            try:
                for tid, t_title in created:
                    await ctx.bot.send_message(fl["telegram_id"],
                        f"Новая задача: <b>«{t_title}»</b>\n🕐 {scheduled_time}\n\n❗ {diff_label}",
                        parse_mode="HTML",
                        reply_markup=kb.custom_task_kb(tid, require_photo=require_photo))
            except Exception as e:
                log.error(e)
        elif assigned_to == created_by:
            await send_to_director(ctx.bot,
                f"📝 {fl['name'] if fl else 'Флорист'} поставила себе {len(created)} задач\n" +
                "\n".join(f"• «{t}»" for _, t in created) +
                f"\n{diff_label} · {task_date} {scheduled_time}{mand_txt}")
    else:
        task_id = await db.create_custom_task(assigned_to, created_by, task_date, scheduled_time,
                                              title, difficulty, mandatory, require_photo)
        await db.update_task(task_id, kind="custom", points=points)
        await update.message.reply_text(
            f"✅ Задача создана!\n«{title}»\n"
            f"{diff_label} · {task_date} в {scheduled_time}{mand_txt}{photo_txt}\n"
            f"Кому: {fl['name'] if fl else '—'}")
        if assigned_to != created_by and fl:
            try:
                await ctx.bot.send_message(fl["telegram_id"],
                    f"Новая задача: <b>«{title}»</b>\n🕐 {scheduled_time}\n\n❗ {diff_label}",
                    parse_mode="HTML",
                    reply_markup=kb.custom_task_kb(task_id, require_photo=require_photo))
            except Exception as e:
                log.error(e)
        else:
            await send_to_director(ctx.bot,
                f"📝 {fl['name'] if fl else 'Флорист'} поставила себе задачу\n"
                f"«{title}» · {diff_label} · {task_date} {scheduled_time}{mand_txt}")


async def _create_standard(update: Update, ctx: ContextTypes.DEFAULT_TYPE, q):
    """Создаёт шаблон стандарта из собранных в мастере данных."""
    import json
    from app.standards import generate_for_date, describe_template

    title = ctx.user_data.pop("new_std_title", None)
    category = ctx.user_data.pop("new_std_category", "общее")
    rec = ctx.user_data.pop("new_std_recurrence", "daily")
    cfg = ctx.user_data.pop("new_std_config", {})
    sched_time = ctx.user_data.pop("new_std_time", "12:00")
    points = ctx.user_data.pop("new_std_points", 1)
    require_photo = ctx.user_data.pop("new_std_require_photo", False)
    ctx.user_data.pop("new_std_step", None)
    target = ctx.user_data.pop("new_task_target", "shift")

    assign_mode = "fixed" if target != "shift" else "shift"
    assigned_to = target if target != "shift" else None

    tid = await db.create_template(title, category, rec, cfg, sched_time, points,
                                   assign_mode, assigned_to, require_photo, mandatory=True)
    created_today = await generate_for_date(today())

    assign_txt = "кто в смене (по графику)" if assign_mode == "shift" else "конкретному флористу"
    await q.message.edit_text(
        f"✅ Стандарт создан!\n«{title}»\n{describe_template(await db.get_template(tid))}\n"
        f"Категория: {category} · Исполнитель: {assign_txt}\n\n"
        f"Задачи будут появляться автоматически. Сегодня создано: {created_today}")
    await send_to_director(ctx.bot,
        f"🆕 Новый стандарт: «{title}» ({category})\n{describe_template(await db.get_template(tid))}\n"
        f"Исполнитель: {assign_txt}")


async def _log_adhoc(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user: dict, text: str):
    """Фиксирует внеплановую выполненную задачу (+баллы)."""
    pts = int(await db.get_setting("adhoc_points", "2") or 2)
    async with db.pool().acquire() as conn:
        await conn.execute(
            "INSERT INTO tasks (type, kind, assigned_to, created_by, date, scheduled_time, title, "
            "status, points, submitted_at, difficulty) "
            "VALUES ('custom', 'adhoc', $1, $1, $2, $3, $4, 'done', $5, $6, 'normal')",
            user["id"], today(), now_time(), text, pts, now_iso())
    await update.message.reply_text(f"⚡ Зафиксировано: «{text}» — +{pts} б. к рейтингу месяца!")
    await send_to_director(ctx.bot,
        f"⚡ <b>{user['name']}</b> зафиксировала внеплановую\n«{text}» — +{pts} б.",
        parse_mode="HTML")


# ── Команды ───────────────────────────────────────────────

async def cmd_otkryt(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await shifts.start_open(update, ctx)


async def send_shift_report(bot, florist_id: int, date_str: str):
    """Отчёт смены за 10 минут до закрытия."""
    fl = await db.get_user_by_id(florist_id)
    if not fl:
        return

    shift = await db.get_shift(florist_id, date_str)
    open_time = shift.get("receipt_time", "—") if shift else "—"
    late_type = shift.get("late_type") if shift else None
    if late_type is None:
        time_line = f"Открыта: {open_time} ✅ вовремя"
    else:
        late_labels = {"light": "лёгкое опоздание", "medium": "опоздание",
                       "heavy": "серьёзное опоздание", "no_show": "критическое опоздание"}
        time_line = f"Открыта: {open_time} ⚠️ {late_labels.get(late_type, 'опоздание')}"

    lines = [f"📊 Итог смены · {fl['name']} · {date_str[8:]}.{date_str[5:7]}", "",
             "🕐 СМЕНА", f"  {time_line}", ""]

    tasks_std = await db.get_month_tasks(date_str, florist_id)
    std_map = {t["type"]: t for t in tasks_std}

    def task_line(label, emoji, task_type):
        t = std_map.get(task_type)
        if not t:
            return None
        if t["status"] in ("submitted", "rated", "done"):
            rating = RATING_LABELS.get(t.get("rating"), "")
            return f"{emoji} {label} — ✅ сдала {('(' + rating + ')') if rating else ''}"
        return f"{emoji} {label} — ❌ не сдала"

    std_lines = []
    l = task_line("ВИТРИНА БУКЕТОВ", "🌸", "vitrina_bouquets")
    if l:
        std_lines.append(l)
    l = task_line("ВИТРИНА КОМПОЗИЦИЙ", "🎋", "vitrina_compositions")
    if l:
        std_lines.append(l)
    flowwow_task = std_map.get("flowwow")
    if flowwow_task:
        if flowwow_task["status"] in ("submitted", "rated", "done"):
            std_lines.append("🛍 FLOWWOW — ✅ сдала")
        else:
            std_lines.append("🛍 FLOWWOW — ❌ не сдала")
    if std_lines:
        lines += std_lines + [""]

    custom_tasks = await db.get_day_custom_tasks(date_str, florist_id)
    done_c = [t for t in custom_tasks if t["status"] in ("done", "rated", "ack")]
    fail_c = [t for t in custom_tasks if t["status"] in ("no", "missed", "missed_mandatory")]
    pend_c = [t for t in custom_tasks if t["status"] == "pending"]
    if custom_tasks:
        lines.append(f"📋 РАЗОВЫЕ ЗАДАЧИ ({len(done_c)} из {len(custom_tasks)})")
        for t in done_c:
            diff = TASK_DIFFICULTY_LABELS.get(t.get("difficulty") or "normal", "")
            lines.append(f"  ✅ {t.get('title') or '—'} {diff}")
        for t in fail_c:
            diff = TASK_DIFFICULTY_LABELS.get(t.get("difficulty") or "normal", "")
            reason = f" · {t.get('no_reason')}" if t.get("no_reason") else ""
            lines.append(f"  ❌ {t.get('title') or '—'} {diff}{reason}")
        for t in pend_c:
            diff = TASK_DIFFICULTY_LABELS.get(t.get("difficulty") or "normal", "")
            lines.append(f"  ⏳ {t.get('title') or '—'} {diff} (не закрыта)")
        lines.append("")

    stats = await db.get_day_stats(florist_id, date_str)
    vitrina_lines = []
    if stats["new_b"] or stats["new_c"]:
        parts = []
        if stats["new_b"]:
            n = stats["new_b"]
            parts.append(f"{n} букет{'а' if n in (2, 3, 4) else 'ов' if n > 4 else ''}")
        if stats["new_c"]:
            n = stats["new_c"]
            parts.append(f"{n} композиц{'ии' if n in (2, 3, 4) else 'ий' if n > 4 else 'ия'}")
        vitrina_lines.append(f"  ➕ Собрано: {', '.join(parts)}")
    if stats["sold_studio"] or stats["sold_fw"]:
        parts = []
        if stats["sold_studio"]:
            parts.append(f"{stats['sold_studio']} в студии")
        if stats["sold_fw"]:
            parts.append(f"{stats['sold_fw']} на Flowwow")
        vitrina_lines.append(f"  💰 Продано: {', '.join(parts)}")
    if stats["disasm_b"] or stats["disasm_c"]:
        parts = []
        if stats["disasm_b"]:
            parts.append(f"{stats['disasm_b']} букет")
        if stats["disasm_c"]:
            parts.append(f"{stats['disasm_c']} композиция")
        vitrina_lines.append(f"  🗑 Разобрано: {', '.join(parts)}")
    if vitrina_lines:
        lines.append("🌹 ВИТРИНА · движение за смену")
        lines += vitrina_lines
        lines.append("")

    total = (len([t for t in tasks_std
                  if t["type"] in ("vitrina_bouquets", "vitrina_compositions") and std_map.get(t["type"])])
             + (1 if flowwow_task else 0) + len(custom_tasks))
    done = (len([t for t in tasks_std
                 if t["type"] in ("vitrina_bouquets", "vitrina_compositions")
                 and std_map.get(t["type"]) and std_map[t["type"]]["status"] in ("submitted", "rated", "done")])
            + (1 if flowwow_task and flowwow_task["status"] in ("submitted", "rated", "done") else 0)
            + len(done_c))
    pct = round(done / total * 100) if total else 100

    lines += ["━" * 16, f"📈 СМЕНА ВЫПОЛНЕНА НА {pct}%"]
    text = "\n".join(lines)

    await bot.send_message(fl["telegram_id"], text)
    d = await db.get_director()
    if d:
        await bot.send_message(d["telegram_id"], text,
                               reply_markup=kb.shift_rate_kb(florist_id, date_str))


async def cmd_zakryt(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await shifts.start_close(update, ctx)


async def cmd_new_task(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = await menu_employee(update, ctx)
    if not user:
        return
    from app.access import is_manager
    if await is_manager(user):
        florists = await db.get_florists()
        if not florists:
            await update.message.reply_text("Нет активных флористов.")
            return
        await update.message.reply_text(
            "Кому ставим задачу?\n(подсказка по графику появится после выбора)",
            reply_markup=kb.task_target_kb(florists))
    else:
        await florist_tasks.start(update, ctx, user)


async def cmd_ideya(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Кайдзен-идея от флориста."""
    user = await db.get_user(update.effective_user.id)
    if not user:
        return
    text = update.message.text.partition(" ")[2].strip()
    if not text:
        ctx.user_data["awaiting_idea"] = True
        await update.message.reply_text("💡 Опиши идею улучшения — как удобнее работать, что убрать, что передвинуть:")
        return
    await _save_idea(update, ctx, user, text)


async def _save_idea(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user: dict, text: str):
    pts = int(await db.get_setting("kaizen_points", "2") or 2)
    idea_id = await db.create_idea(user["id"], text)
    await update.message.reply_text(f"💡 Идея отправлена директору! Если примут — +{pts} б. к рейтингу.")
    await send_to_director(ctx.bot,
        f"💡 Идея от <b>{user['name']}</b>:\n«{text}»",
        parse_mode="HTML", reply_markup=kb.idea_rate_kb(idea_id))


async def menu_employee(update, ctx):
    if not private_chat(update):
        return None
    user = await db.get_user(update.effective_user.id)
    if not user or not user.get("active"):
        return None
    if user["role"] == "director" and ctx.user_data.get("test_florist_enabled"):
        await send_showcase_prompt(update, "🧪 Тестовый профиль", "Для просмотра рабочих данных выйдите из теста: /test_florist off.")
        return None
    return user


async def cmd_view_tasks(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = await menu_employee(update, ctx)
    if not user:
        return
    day = today()
    manager = await is_manager(user)
    all_tasks = manager and (update.effective_message.text or "").strip() == kb.ALL_TASKS
    rows = await db.get_day_tasks(day, user["id"]) if manager and not all_tasks else await db.get_day_tasks(day)
    tasks = sorted(
        (task for task in rows if not task_list.is_order_assembly(task) and task["status"] != "cancelled"
         and (manager or task["assigned_to"] == user["id"] or task.get("visibility") == "all")),
        key=lambda task: (task.get("scheduled_time") or "99:99", task["id"]),
    )
    if not tasks:
        await update.message.reply_text("📋 На сегодня задач нет.", parse_mode="HTML")
        return
    origins = await db.get_task_origins([
        task["id"] for task in tasks if task.get("rollover_from") or task.get("carried") or task.get("first_transfer_from")
    ])
    await update.message.reply_text(f"<b>Задачи на сегодня ({len(tasks)})</b>", parse_mode="HTML")
    for number, task in enumerate(tasks, 1):
        own = task["assigned_to"] == user["id"]
        buttons = task_list.controls(
            number, task, can_finish=(own or manager) and task_completion.can_complete(task),
            can_transfer=own and user["role"] != "director" and task["status"] in task_list.TRANSFER_STATUSES,
        )
        await update.message.reply_text(task_list.format_task(number, task, day, origins.get(task["id"])),
                                        parse_mode="HTML", reply_markup=buttons)


async def cmd_view_orders(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await menu_employee(update, ctx):
        return
    day = today()
    orders = await db.get_orders(day, day)
    fw_orders = await db.get_flowwow_orders(day, day)
    if not orders and not fw_orders:
        await update.message.reply_text("📦 На сегодня заказов нет.", parse_mode="HTML")
        return
    entries = []
    import json
    for order in sorted(orders, key=lambda row: (row.get("time") or "99:99", row["id"])):
        details = order.get("details") or {}
        if isinstance(details, str):
            details = json.loads(details)
        client = " ".join(details.get(key) or "" for key in ("last_name", "first_name")).strip()
        client = client or order.get("client") or "Клиент не указан"
        clock = order.get("time") or "Время уточняется"
        if details.get("end_time") and order.get("time"):
            clock += "–" + details["end_time"]
        status = ORDER_STATUSES.get(order_status(order.get("status")), "Статус уточняется")
        comment = order.get("comment") or ""
        line = f"<b>{escape(clock)} · {escape(client[:250])}</b>\n💐 Букеты · {status}" + (f" · {escape(comment[:350])}" if comment else "")
        entries.append((order.get("time") or "99:99", str(order["id"]), line))
    from app.flowwow import to_api_order
    for row in fw_orders:
        order = to_api_order(row)
        clock = order["time"] or "Время уточняется"
        if order["time"] and order["end_time"]:
            clock += "–" + order["end_time"]
        line = (f"<b>{escape(clock)} · {escape(order['client'] or 'Клиент не указан')}</b>\n"
                f"💐 Заказ Flowwow №{order['flowwow_id']} · {escape(order['flowwow_status_label'])}")
        if order["comment"]:
            line += " · " + escape(order["comment"][:350])
        entries.append((order["time"] or "99:99", str(order["id"]), line))
    await send_menu_lines(update.message, "📦 Заказы на сегодня:", [entry[2] for entry in sorted(entries)])


async def send_menu_lines(message, heading, lines):
    text = heading
    for line in lines:
        if len(text) + len(line) + 1 > 4000:
            await message.reply_text(text, parse_mode="HTML")
            text = heading
        text += "\n" + line
    await message.reply_text(text, parse_mode="HTML")


async def cmd_buket(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await begin_showcase_upload(update, ctx, "bouquet")


async def cmd_kompoziciya(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await begin_showcase_upload(update, ctx, "composition")


async def cmd_vitrina(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await menu_employee(update, ctx):
        return
    from app.showcase import inventory, _money
    from fastapi import HTTPException
    try:
        rows = (await inventory())["rows"]
    except HTTPException:
        await update.message.reply_text("💐 Витрина временно недоступна.", parse_mode="HTML")
        return
    if not rows:
        await update.message.reply_text("💐 На витрине пока нет позиций.", parse_mode="HTML")
        return
    lines = []
    for row in rows:
        label = "Букет" if row["category"] == "bouquet" else "Композиция"
        number = escape(str(row["number"] or "—"))
        price = _money(row["price_kopecks"])
        cost = _money(row["cost_kopecks"])
        lines.append(f"• {label} <b>№{number}</b> · {price} / {cost} · {row['age']} дн.")
    await send_menu_lines(update.message, "💐 Витрина · цена / себестоимость", lines)


async def cmd_vitrina_kompozicii(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = await db.get_user(update.effective_user.id)
    if not user:
        return
    compositions = await db.get_active_compositions()
    if not compositions:
        await update.message.reply_text("Активных композиций в витрине нет.")
        return
    now = datetime.now(MSK)
    check_days = int(await db.get_setting("composition_check_days", "4") or 4)
    await update.message.reply_text(f"Активных композиций в витрине: {len(compositions)} шт.")
    for c in compositions:
        try:
            created = datetime.fromisoformat(str(c["created_at"]))
            if created.tzinfo is None:
                created = MSK.localize(created)
        except Exception:
            created = now
        days = (now - created).days
        warn = " ⚠️ Пора разобрать!" if days >= check_days else ""
        caption = (f"Композиция #{c['id']}\nФлорист: {c['florist_name']}\n"
                   f"Себестоимость: {fmt_money(c.get('cost') or 0)}\nЦена: {fmt_money(c['price'])}\n"
                   f"В витрине: {days} дн.{warn}")
        if c.get("photo_file_id"):
            await update.message.reply_photo(photo=c["photo_file_id"], caption=caption,
                                             reply_markup=kb.composition_status_kb(c["id"]))
        else:
            await update.message.reply_text(caption, reply_markup=kb.composition_status_kb(c["id"]))


async def cmd_my_kpi(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = await db.get_user(update.effective_user.id)
    if not user or user["role"] != "florist":
        return
    ym = year_month()
    kpi = await calc_kpi(user["id"], ym)
    tasks = await db.get_month_custom_tasks(ym, user["id"])
    await update.message.reply_text(
        escape(format_kpi(user["name"], kpi,
                          format_custom_tasks_stats(tasks, TASK_DIFFICULTY_WEIGHTS)))
        + "\n\n⏰ <b>Опоздания и штрафы</b>\n" + format_summary(await monthly(user, ym)),
        parse_mode="HTML")


async def cmd_report(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await is_manager(await menu_employee(update, ctx)):
        return
    await update.message.reply_text("Собираю отчёт...")
    from app.bot.claude_ai import generate_monthly_report
    report = await generate_monthly_report(year_month())
    await update.message.reply_text(report)
    await update.message.reply_text(await team_report(year_month()), parse_mode="HTML")


async def cmd_kpi(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await is_manager(await menu_employee(update, ctx)):
        return
    ym = year_month()
    for f in await db.get_florists():
        kpi = await calc_kpi(f["id"], ym)
        tasks = await db.get_month_custom_tasks(ym, f["id"])
        await update.message.reply_text(
            escape(format_kpi(f["name"], kpi, format_custom_tasks_stats(tasks, TASK_DIFFICULTY_WEIGHTS)))
            + "\n\n⏰ <b>Опоздания и штрафы</b>\n" + format_summary(await monthly(f, ym)),
            parse_mode="HTML")


async def cmd_chasy(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await is_manager(await menu_employee(update, ctx)):
        return
    ym = year_month()
    standard_h = await db.get_setting("standard_shift_hours", "12")
    lines = [f"⏱ Часы и переработки — {ym}", f"Норма смены: {standard_h} ч\n"]
    for f in await db.get_florists():
        shifts = await db.get_month_shifts(f["id"], ym)
        closed = [s for s in shifts if s.get("closed_at")]
        total_worked = sum(s.get("worked_minutes") or 0 for s in closed)
        total_overtime = sum(s.get("overtime_minutes") or 0 for s in closed)
        ot_shifts = sum(1 for s in closed if (s.get("overtime_minutes") or 0) > 0)
        lines.append(
            f"{f['name']}:\n"
            f"  Смен закрыто: {len(closed)}\n"
            f"  Отработано всего: {fmt_minutes(total_worked)}\n"
            f"  Переработка: {fmt_minutes(total_overtime)} ({ot_shifts} смен с переработкой)\n")
    await update.message.reply_text("\n".join(lines))


async def cmd_sales(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = await db.get_user(update.effective_user.id)
    if not user:
        return
    ym = year_month()
    pct = int(await db.get_setting("overhead_pct", "25") or 25)
    if user["role"] == "director":
        lines = [f"Продажи и прибыль — {ym}\n"]
        total_rev = 0
        total_profit = 0
        for f in await db.get_florists():
            bouquets = await db.get_month_bouquets(ym, f["id"])
            compositions = await db.get_month_compositions(ym, f["id"])
            lines.append(format_sales_report(bouquets, f["name"], pct))
            lines.append(format_sales_report(compositions, f"{f['name']} (композиции)", pct))
            lines.append("")
            for item in bouquets + compositions:
                if item["status"] in ("sold_studio", "sold_flowwow", "sold_discount"):
                    sp = item.get("sold_price") or item.get("price") or 0
                    sc = item.get("cost") or 0
                    total_rev += sp
                    total_profit += sp - sc - int(sc * pct / 100)
        lines.append(f"ИТОГО:\nВыручка: {fmt_money(total_rev)}\nПрибыль: ~{fmt_money(total_profit)}")
        await update.message.reply_text("\n".join(lines))
    else:
        bouquets = await db.get_month_bouquets(ym, user["id"])
        compositions = await db.get_month_compositions(ym, user["id"])
        await update.message.reply_text(
            format_sales_report(bouquets, user["name"], pct) + "\n\n" +
            format_sales_report(compositions, f"{user['name']} (композиции)", pct))


async def cmd_settings(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await is_director(update.effective_user.id):
        return
    await update.message.reply_text("Настройки:", reply_markup=kb.settings_main_kb())


async def cmd_manual_vitrina_bukety(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = await db.get_user(update.effective_user.id)
    if not user or user["role"] != "florist":
        return
    ctx.user_data["manual_task_type"] = "vitrina_bouquets"
    await update.message.reply_text("Пришли фото витрины готовых букетов:")


async def cmd_manual_vitrina_komp(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = await db.get_user(update.effective_user.id)
    if not user or user["role"] != "florist":
        return
    ctx.user_data["manual_task_type"] = "vitrina_compositions"
    await update.message.reply_text("Пришли фото витрины готовых композиций:")


async def cmd_manual_flowwow(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = await db.get_user(update.effective_user.id)
    if not user or user["role"] != "florist":
        return
    ctx.user_data["manual_task_type"] = "flowwow"
    await update.message.reply_text("Пришли фото или скрин Flowwow:")


async def cmd_pravila(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = await db.get_user(update.effective_user.id)
    if not user or user["role"] != "florist":
        return
    month = year_month()
    lates = await monthly(user, month)
    points = await db.get_points_stats(month, user["id"])
    base = await db.get_standards_stats(month, user["id"])
    premium = premium_from_stats(points, base)
    lines = [
        "📋 <b>Правила студии REN</b>",
        "Открытие: «Открыть смену» → фото чека. До 10:05 включительно — вовремя.",
        "Закрытие: «Закрыть смену» → фото чека → фото холодильника.",
        "",
        "⏰ <b>Опоздания и штрафы за месяц</b>",
        "1-я категория: после 10:05 до 10:15 включительно. 2-я категория: после 10:15.",
        "5-е опоздание 1-й категории: 1 500 ₽. 4-е опоздание 2-й категории: 3 000 ₽.",
        "3-й рабочий отрезок с опозданием подряд: 1 500 ₽. При совпадении действует большая сумма.",
        format_summary(lates),
        "",
        f"За месяц: <b>{points['total']} б.</b> · База {base['pct']}% · Премия <b>{premium} ₽</b>.",
    ]
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


# ── Демо-данные для наглядности ───────────────────────────

DEMO_TEMPLATES = [
    # (title, category, kind, config, time, points)
    ("Топ-18 проверка", "ежедневные", "daily", {}, "20:00", 1),
    ("Замена воды во всех вазах", "вода", "interval", {"days": 4}, "12:00", 2),
    ("Инвентаризация", "инвентаризация", "monthdays", {"monthdays": [1, 15]}, "11:00", 3),
    ("Генеральная холодильников", "уборка", "interval", {"days": 14}, "17:00", 3),
    ("Пост в IG", "контент", "weekdays", {"weekdays": [0, 3]}, "14:00", 2),
]


async def cmd_seed_demo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Наполняет систему демо-данными (стандарты + история месяца). Только директор."""
    if not await is_director(update.effective_user.id):
        await update.message.reply_text("⛔ Команда только для директора. Ваш аккаунт не найден как директор — напишите /start.")
        log.warning(f"seed_demo отклонён: user {update.effective_user.id}")
        return
    import random
    from datetime import date as _d, timedelta as _td
    from app.standards import generate_for_date
    rng = random.Random(42)

    await update.message.reply_text("Создаю демо-данные: стандарты, история месяца, задачи…")
    log.info(f"[seed_demo] старт от user {update.effective_user.id}")

    # 1. Шаблоны
    existing = {t["title"] for t in await db.get_templates(active_only=False)}
    for title, cat, kind, cfg, tme, pts in DEMO_TEMPLATES:
        if title not in existing:
            await db.create_template(title, cat, kind, cfg, tme, pts,
                                     assign_mode="shift", mandatory=True)

    # 2. Экземпляры 1..сегодня
    today_d = _d.today()
    first = today_d.replace(day=1)
    for i in range((today_d - first).days + 1):
        d = (first + _td(days=i)).isoformat()
        await generate_for_date(d)

    # 3. Статусы прошедших дней: 78% выполнено, 12% пропущено, 10% «не сделано»
    async with db.pool().acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, date FROM tasks WHERE type = 'standard' AND date < $1", today().isoformat())
        for r in rows:
            roll = rng.random()
            if roll < 0.78:
                await conn.execute(
                    "UPDATE tasks SET status = 'done', submitted_at = date || ' ' || scheduled_time "
                    "WHERE id = $1", r["id"])
            elif roll < 0.90:
                await conn.execute("UPDATE tasks SET status = 'missed' WHERE id = $1", r["id"])
            else:
                await conn.execute(
                    "UPDATE tasks SET status = 'no', no_reason = 'не успели по клиентам' WHERE id = $1",
                    r["id"])

    # сегодняшние стандарты — как выполненные (смена заканчивается)
    async with db.pool().acquire() as conn:
        await conn.execute(
            "UPDATE tasks SET status = 'done', submitted_at = $1 WHERE type = 'standard' AND date = $2",
            now_iso(), today())

    # 4. Разовые задачи (вчера/сегодня выполнены, завтра — открытые)
    florists = await db.get_florists()
    if florists:
        f0 = florists[0]
        f1 = florists[1] if len(florists) > 1 else florists[0]
        y = (today_d - _td(days=1)).isoformat()
        tmrw = (today_d + _td(days=1)).isoformat()
        customs = [
            (f0["id"], y, "11:00", "Пересадить фаленопсисы (3 шт.)", "hard", "done", 3),
            (f0["id"], today(), "10:30", "Принять поставку от поставщика", "normal", "done", 2),
            (f1["id"], today(), "13:00", "Срочный букет — клиент зашёл", "normal", "done", 2),
            (f0["id"], tmrw, "10:30", "Пересадить монстеру в большой горшок", "normal", "pending", 2),
            (f1["id"], tmrw, "16:00", "Собрать заказ Ольге К. — букет 3500", "hard", "pending", 3),
        ]
        for fid, d, tme, ttl, diff, st, pts in customs:
            tid = await db.create_custom_task(fid, fid, d, tme, ttl, diff, False, False)
            await db.update_task(tid, kind="custom", points=pts,
                                 status=st, submitted_at=now_iso() if st == "done" else None)
        # внеплановые за месяц
        for i in range(3):
            d = (today_d - _td(days=rng.randint(1, 10))).isoformat()
            async with db.pool().acquire() as conn:
                await conn.execute(
                    "INSERT INTO tasks (type, kind, assigned_to, created_by, date, scheduled_time, title, "
                    "status, points, submitted_at, difficulty) VALUES "
                    "('custom','adhoc',$1,$1,$2,'18:00',$3,'done',$4,$5,'normal')",
                    f0["id"], d, f"Внеплановая помощь клиенту ({i+1})", 2, d + " 18:20")

    # 5. Кайдзен-идеи
    if florists:
        await db.create_idea(florists[0]["id"], "Ведро для обрезков у каждого рабочего места")
        ideas = await db.get_ideas()
        for idea in ideas:
            if "Ведро" in idea["text"] and idea["status"] == "pending":
                await db.update_idea(idea["id"], status="accepted")
        if len(florists) > 1:
            await db.create_idea(florists[1]["id"],
                                 "Переставить стеллаж с упаковкой ближе к столу — экономит минут 10")

    # 6. Демо-заказы (2 шт., если ещё нет)
    existing_orders = await db.get_orders(first.isoformat(), today())
    if not any(o["client"].startswith("Анна Соколова") for o in existing_orders):
        await db.create_order(
            date=today(), time="17:00", otype="wedding", client="Анна Соколова",
            phone="+7 (921) 555-12-34", delivery="Доставка · Измайловский пр., 18",
            refs=["https://images.unsplash.com/photo-1561181286-d3fee7d55364?auto=format&fit=crop&w=400&q=80",
                  "https://images.unsplash.com/photo-1526047932273-341f2a7631f9?auto=format&fit=crop&w=400&q=80"],
            composition="Ранункулюсы, эвкалипт, пионовидная роза",
            has_card=True, card_text="Счастья и тепла вашей семье!",
            call_note="Позвонить за 40 минут до выезда", comment="Лента в молочном оттенке",
            budget_mode="range", amount=15000, amount_max=18000, prepaid=8000)
    tmrw_orders = await db.get_orders((today_d + _td(days=1)).isoformat(), (today_d + _td(days=1)).isoformat())
    if not any(o["client"].startswith("Дмитрий Волков") for o in tmrw_orders):
        await db.create_order(
            date=(today_d + _td(days=1)).isoformat(), time="12:30", otype="regular",
            client="Дмитрий Волков", phone="+7 (911) 777-45-89", delivery="Самовывоз · Студия",
            refs=["https://images.unsplash.com/photo-1487530811168-88055a038072?auto=format&fit=crop&w=400&q=80"],
            composition="Диантусы, маттиола, рускус", has_card=False,
            call_note="Написать в Telegram перед сборкой", comment="Строго до 5 000 ₽",
            budget_mode="up_to", amount=5000, prepaid=2000)

    await update.message.reply_text(
        "✅ Готово!\n\nОткройте приложение (кнопка REN Studio):\n"
        "• 📋 День — брифинг и закрытые сегодня задачи\n"
        "• 🗓 Месяц — календарь декабря со всеми задачами\n"
        "• 🎯 Стандарты — дисциплина и прогресс по каждому\n\n"
        "Завтра флористам придут реальные уведомления по стандартам в 11:00–20:00. "
        "Убрать демо-данные: /clear_demo")
    log.info("[seed_demo] завершено")


async def cmd_clear_demo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await is_director(update.effective_user.id):
        return
    async with db.pool().acquire() as conn:
        titles = [t[0] for t in DEMO_TEMPLATES]
        await conn.execute(
            "DELETE FROM tasks WHERE template_id IN (SELECT id FROM task_templates WHERE title = ANY($1))",
            titles)
        await conn.execute("DELETE FROM task_templates WHERE title = ANY($1)", titles)
        await conn.execute(
            "DELETE FROM tasks WHERE (title LIKE 'Пересадить%' OR title LIKE 'Принять поставку%' "
            "OR title LIKE 'Срочный букет%' OR title LIKE 'Собрать заказ Ольге%' "
            "OR title LIKE 'Внеплановая помощь%') AND created_by = assigned_to")
        await conn.execute(
            "DELETE FROM kaizen_ideas WHERE text LIKE 'Ведро для обрезков%' "
            "OR text LIKE 'Переставить стеллаж%'")
    await update.message.reply_text("🧹 Демо-данные удалены. Стандарты и задачи из демо сняты.")


# ── Служебные команды директора ───────────────────────────

async def cmd_reset_users(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await is_director(update.effective_user.id):
        return
    async with db.pool().acquire() as conn:
        await conn.execute("DELETE FROM tasks WHERE assigned_to IN (SELECT id FROM users WHERE role='florist')")
        await conn.execute("DELETE FROM bouquets WHERE florist_id IN (SELECT id FROM users WHERE role='florist')")
        await conn.execute("DELETE FROM compositions WHERE florist_id IN (SELECT id FROM users WHERE role='florist')")
        await conn.execute("DELETE FROM shifts WHERE user_id IN (SELECT id FROM users WHERE role='florist')")
        await conn.execute("DELETE FROM users WHERE role = 'florist'")
    await update.message.reply_text("Все флористы удалены. Теперь они могут зарегистрироваться заново через /start")


async def cmd_reset_tasks(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await is_director(update.effective_user.id):
        return
    async with db.pool().acquire() as conn:
        await conn.execute("DELETE FROM tasks WHERE date = $1", today())
    await update.message.reply_text(f"Все задачи за {today()} удалены.")


async def cmd_debug(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await is_director(update.effective_user.id):
        return
    from app.utils import MSK as _MSK
    now = datetime.now(_MSK)
    today_s = now.date().isoformat()
    t = now.hour * 60 + now.minute
    lines = [
        f"Время МСК: {now.strftime('%H:%M:%S')}",
        f"Сегодня: {today_s}",
        f"Минут от 00:00: {t}",
        f"PUBLIC_URL: {PUBLIC_URL}",
    ]
    florists = await db.get_florists()
    lines.append(f"Флористов в базе: {len(florists)}")
    for f in florists:
        has_s = await db.has_shift(f["id"], today_s)
        has_r = await db.has_receipt(f["id"], today_s)
        lines.append(f"\n{f['name']}:\n  Смена: {'ДА' if has_s else 'НЕТ'}\n  Чек: {'ДА' if has_r else 'НЕТ'}")
    await update.message.reply_text("\n".join(lines))


async def cmd_test_smena(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await is_director(update.effective_user.id):
        return
    florists = await db.get_florists()
    await shift_prompt(ctx.bot, florists)
    await update.message.reply_text(f"Отправила кнопку смены {len(florists)} флористам.")


async def cmd_test_alert(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await is_director(update.effective_user.id):
        return
    await shifts.notify(ctx.bot, "urgent", today())
    await update.message.reply_text("Проверены срочные напоминания только по сегодняшнему графику.")


async def cmd_test_vitrina(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await is_director(update.effective_user.id):
        return
    today_s = today()
    workers = await db.get_working_florists(today_s)
    if not workers:
        await update.message.reply_text("Нет флористов на смене сегодня.")
        return
    for f in workers:
        async with db.pool().acquire() as conn:
            await conn.execute("DELETE FROM tasks WHERE assigned_to = $1 AND type = $2 AND date = $3",
                               f["id"], "vitrina_bouquets", today_s)
        await send_task(ctx.bot, f, "vitrina_bouquets", now_time())
    await update.message.reply_text(f"Отправила задачу витрины букетов {len(workers)} флористам.")


async def cmd_test_komp(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await is_director(update.effective_user.id):
        return
    today_s = today()
    workers = await db.get_working_florists(today_s)
    if not workers:
        await update.message.reply_text("Нет флористов на смене сегодня.")
        return
    for f in workers:
        await send_task(ctx.bot, f, "vitrina_compositions", now_time())
    await update.message.reply_text(f"Отправила задачу витрины композиций {len(workers)} флористам.")


async def cmd_test_flowwow(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await is_director(update.effective_user.id):
        return
    today_s = today()
    workers = await db.get_working_florists(today_s)
    if not workers:
        await update.message.reply_text("Нет флористов на смене сегодня.")
        return
    for f in workers:
        await send_task(ctx.bot, f, "flowwow", now_time())
    await update.message.reply_text(f"Отправила задачу Flowwow {len(workers)} флористам.")


async def cmd_test_reminder(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await is_director(update.effective_user.id):
        return
    florists = await db.get_florists()
    for f in florists:
        try:
            await ctx.bot.send_message(f["telegram_id"], "🔴 ТЕСТ: Открой смену! Нажми /otkryt")
        except Exception as e:
            log.error(e)
    await update.message.reply_text(f"Отправила напоминание о смене {len(florists)} флористам.")
