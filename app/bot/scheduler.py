"""Планировщик периодических задач бота."""
import json
import logging
from html import escape
from datetime import date as _date, datetime, timedelta

from app.roster import name_key

import pytz
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from app import db
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from app.bot.message_style import notification, when
from app.bot import keyboards as kb
from app.bot.handlers import resend_task_kb, send_task
from app.bot import shifts, order_approvals, task_assignments
from app.bot.task_reminders import REMINDER_INTERVAL
from app.task_rollover import roll_unfinished_tasks
from app.config import TIMEZONE
from app.utils import MSK, now_iso, now_time, today, year_month

log = logging.getLogger(__name__)


def now_msk() -> datetime:
    return datetime.now(MSK)


def today_msk() -> str:
    return today()


def parse_time(t: str) -> tuple[int, int]:
    h, m = map(int, t.split(":"))
    return h, m


def time_to_min(s: str) -> int:
    h, m = map(int, s.split(":"))
    return h * 60 + m


async def is_flowwow_day() -> bool:
    today_s = today_msk()
    start = await db.get_setting("flowwow_start_date", today_s) or today_s
    try:
        diff = (_date.fromisoformat(today_s) - _date.fromisoformat(start)).days
    except ValueError:
        diff = 0
    return diff % 2 == 0


# ── Стандарты (шаблоны повторений) ─────────────────────────

async def job_generate_standards(app):
    """Генерирует задачи-стандарты из шаблонов на сегодня (и догоняет пропуски)."""
    from app.standards import generate_for_date, generate_occurrence
    today_s = today_msk()
    n = await generate_for_date(today_s)
    horizon = _date.fromisoformat(today_s) + timedelta(days=61)
    for template in await db.get_templates(active_only=True):
        if json.loads(template.get("config") or "{}").get("start_date"):
            await generate_occurrence(template, horizon)
    if n:
        log.info(f"[standards] создано {n} задач-стандартов на {today_msk()}")


async def job_flowwow_sync(app):
    """Опрос заказов Flowwow каждые 3 минуты: статусы и автосоздание отгрузки в МойСклад."""
    from app.flowwow import sync_flowwow_orders
    n = await sync_flowwow_orders()
    if n:
        log.info(f"[flowwow] обновлено {n} заказов")


# ── Смена ──────────────────────────────────────────────────

async def job_shift_prompt(app):
    await shifts.notify(app.bot, "open", today_msk())


async def job_shift_reminder(app):
    await shifts.notify(app.bot, "urgent", today_msk())


async def job_shift_escalation(app):
    await shifts.escalate_unopened(app.bot, today_msk())


async def job_shift_followup(app):
    await shifts.notify(app.bot, f"open-followup-{now_msk():%H%M}", today_msk())


async def recover_shift_notifications(app):
    """Catch up only the current shift checkpoint after downtime."""
    now = now_msk()
    clock = now.strftime("%H:%M")
    day = now.date().isoformat()
    if clock >= "21:00":
        await shifts.notify(app.bot, "close", day)
    if "10:20" <= clock < "21:00":
        await shifts.escalate_unopened(app.bot, day)
    elif "10:15" <= clock < "10:20":
        await shifts.notify(app.bot, "open-followup-1015", day)
    elif "10:10" <= clock < "10:15":
        await shifts.notify(app.bot, "open-followup-1010", day)
    elif "10:05" <= clock < "10:10":
        await shifts.notify(app.bot, "urgent", day)
    elif "10:00" <= clock < "10:05":
        await shifts.notify(app.bot, "open", day)


# ── Регламентные задачи ────────────────────────────────────

async def job_vitrina_bouquets(app):
    today_s = today_msk()
    workers = await db.get_working_florists(today_s)
    t_str = await db.get_setting("vitrina_bouquets_time", "14:00") or "14:00"
    for f in workers:
        await send_task(app.bot, f, "vitrina_bouquets", t_str)


async def job_vitrina_compositions(app):
    today_s = today_msk()
    workers = await db.get_working_florists(today_s)
    t_str = await db.get_setting("vitrina_compositions_time", "18:00") or "18:00"
    for f in workers:
        await send_task(app.bot, f, "vitrina_compositions", t_str)


async def job_flowwow(app):
    if not await is_flowwow_day():
        return
    today_s = today_msk()
    workers = await db.get_working_florists(today_s)
    t_str = await db.get_setting("flowwow_time", "15:00") or "15:00"
    for f in workers:
        await send_task(app.bot, f, "flowwow", t_str)


async def job_flowwow_copy(app):
    """11:00 — напоминание скопировать готовые букеты на Flowwow (через день)."""
    if not await is_flowwow_day():
        return
    today_s = today_msk()
    workers = await db.get_working_florists(today_s)
    for f in workers:
        if await db.get_pending_task(f["id"], "flowwow_copy", today_s):
            continue
        task_id = await db.create_task("flowwow_copy", f["id"], today_s, "11:00")
        try:
            msg = await app.bot.send_message(
                f["telegram_id"], notification("🛍 Flowwow", "Скопируйте готовые букеты", "11:00"),
                parse_mode="HTML",
                reply_markup=kb.flowwow_copy_kb(task_id))
            await db.update_task(task_id, florist_msg_id=msg.message_id)
        except Exception as e:
            log.error(e)


# ── Напоминания и таймауты ─────────────────────────────────

async def job_all_task_reminders(app):
    """Повтор регламентных задач без ответа с интервалом 15 минут."""
    now = now_msk()
    today_s = today_msk()
    t = now.hour * 60 + now.minute
    director = await db.get_director()
    workers = await db.get_working_florists(today_s)

    tasks_config = [
        ("vitrina_bouquets",
         time_to_min(await db.get_setting("vitrina_bouquets_time", "14:00") or "14:00"),
         await db.get_setting("vitrina_bouquets_time", "14:00") or "14:00"),
        ("vitrina_compositions",
         time_to_min(await db.get_setting("vitrina_compositions_time", "18:00") or "18:00"),
         await db.get_setting("vitrina_compositions_time", "18:00") or "18:00"),
        ("flowwow",
         time_to_min(await db.get_setting("flowwow_time", "15:00") or "15:00"),
         await db.get_setting("flowwow_time", "15:00") or "15:00"),
        ("flowwow_copy", 11 * 60, "11:00"),
    ]

    for task_type, start_min, task_time in tasks_config:
        if t < start_min + 15:
            continue
        elapsed = t - start_min
        for f in workers:
            task = await db.get_pending_task(f["id"], task_type, today_s)
            if not task or not await task_assignments.regular_reminder_ready(task, f):
                continue
            try:
                await resend_task_kb(app.bot, f, task_type, task["id"])
            except Exception as e:
                log.error(e)
            if director and elapsed % 15 == 0:
                try:
                    await app.bot.send_message(director["telegram_id"],
                        notification("🚨 Нет ответа", f"{f['name']} · {task.get('title') or TASK_NAMES.get(task_type, task_type)}", escape(task_time)),
                        parse_mode="HTML")
                except Exception as e:
                    log.error(e)


async def job_timeout_check(app):
    """Задачи без ответа N минут — закрыть как пропущенные."""
    timeout = int(await db.get_setting("timeout_minutes", "30") or 30)
    director = await db.get_director()
    rows = await db.get_timed_out_tasks(today_msk(), timeout)
    labels = {
        "vitrina_bouquets": "Витрина букетов",
        "vitrina_compositions": "Витрина композиций",
        "flowwow": "Flowwow",
    }
    for t in rows:
        if t["type"] == "standard":
            continue  # стандарты не закрываем таймаутом — только дедлайн «день в день» в 00:05
        await db.update_task(t["id"], status="missed")
        if director:
            try:
                await app.bot.send_message(director["telegram_id"],
                    notification("🚨 Задача закрыта без ответа", t.get("title") or labels.get(t["type"], t["type"]), escape(t["florist_name"])),
                    parse_mode="HTML")
            except Exception as e:
                log.error(e)


async def job_autorating(app):
    """Авто-оценка «Норм», если директор не оценил за 24 часа."""
    tasks = await db.get_unrated_tasks(24)
    for t in tasks:
        await db.update_task(t["id"], rating=1, status="rated", rated_at=now_iso())
        try:
            if not await can_notify_worker(await db.get_user(t["florist_tg"])):
                continue
            await app.bot.send_message(t["florist_tg"],
                notification("📋 Отчёт принят", "Автооценка «Норм»", when(t["date"], None)), parse_mode="HTML")
        except Exception as e:
            log.error(e)


# ── Букеты и композиции ────────────────────────────────────

TASK_NAMES = {
    "vitrina_bouquets": "Витрина букетов",
    "vitrina_compositions": "Витрина композиций",
    "flowwow": "Flowwow",
    "flowwow_copy": "Копирование в Flowwow",
}


def legacy_item_notice(heading, name, item, days):
    detail = f"{days} дн. · Цена: {item['price']:,} ₽ · Себестоимость: {item['cost']:,} ₽"
    return notification(heading, f"{name} №{item['id']}", detail.replace(",", " "))


async def _notify_item_check(app, item, florist, caption, check_kb, kind: str):
    try:
        if item.get("photo_file_id"):
            await app.bot.send_photo(florist["telegram_id"], photo=item["photo_file_id"],
                                     caption=caption, reply_markup=check_kb, parse_mode="HTML")
        else:
            await app.bot.send_message(florist["telegram_id"], caption, reply_markup=check_kb, parse_mode="HTML")
    except Exception as e:
        log.error(e)


async def job_bouquet_check_4day(app):
    days = int(await db.get_setting("bouquet_check_days", "4") or 4)
    director = await db.get_director()
    for b in await db.get_bouquets_for_check(days, "sent_4day"):
        fl = await db.get_user_by_id(b["florist_id"])
        if not await can_notify_worker(fl):
            continue
        caption = legacy_item_notice("🌷 Проверка свежести", "Букет", b, days)
        await _notify_item_check(app, b, fl, caption, kb.bouquet_check_kb(b["id"]), "bouquet")
        await db.update_bouquet(b["id"], sent_4day=1)
        if director:
            try:
                await app.bot.send_message(director["telegram_id"],
                    notification("🌷 Проверка букета", f"№{b['id']} · {b['florist_name']}", f"{days} дн."), parse_mode="HTML")
            except Exception as e:
                log.error(e)


async def job_bouquet_check_6day(app):
    days = int(await db.get_setting("bouquet_max_days", "6") or 6)
    director = await db.get_director()
    for b in await db.get_bouquets_for_check(days, "sent_6day"):
        fl = await db.get_user_by_id(b["florist_id"])
        if not await can_notify_worker(fl):
            continue
        caption = legacy_item_notice("🗑 Пора разобрать", "Букет", b, days)
        await _notify_item_check(app, b, fl, caption, kb.bouquet_check_kb(b["id"]), "bouquet")
        await db.update_bouquet(b["id"], sent_6day=1)
        if director:
            try:
                await app.bot.send_message(director["telegram_id"],
                    notification("🗑 Разбор букета", f"№{b['id']} · {b['florist_name']}", f"{days} дн."), parse_mode="HTML")
            except Exception as e:
                log.error(e)


async def job_composition_check_4day(app):
    """Срок годности композиции строго N дней — уведомляем флориста и директора."""
    days = int(await db.get_setting("composition_check_days", "4") or 4)
    director = await db.get_director()
    for c in await db.get_compositions_for_check(days):
        fl = await db.get_user_by_id(c["florist_id"])
        if not await can_notify_worker(fl):
            continue
        caption = legacy_item_notice("🌷 Проверка свежести", "Композиция", c, days)
        await _notify_item_check(app, c, fl, caption, kb.composition_check_kb(c["id"]), "composition")
        await db.update_composition(c["id"], sent_4day=1)
        if director:
            try:
                await app.bot.send_message(director["telegram_id"],
                    notification("🌷 Проверка композиции", f"№{c['id']} · {c['florist_name']}", f"{days} дн."), parse_mode="HTML")
            except Exception as e:
                log.error(e)


# ── Разовые задачи ─────────────────────────────────────────

async def can_notify_worker(employee):
    """Флорист — только в свою смену; Директор и Арсен — по своим задачам."""
    if not employee or not employee.get("active"):
        return False
    if employee["role"] != "florist" or name_key(employee["name"]) == "арсен":
        return True
    return await shifts.on_duty(employee, today_msk())


async def job_shift_journal_sync(app):
    from app.shift_sheet import sync_shift_sheet
    await sync_shift_sheet()


async def job_showcase_sync(app):
    from app.showcase import inventory
    if 9 <= now_msk().hour <= 21:
        await inventory()


async def job_showcase(app):
    from app.showcase import notify
    now = now_msk()
    if 10 <= now.hour <= 21:
        await notify(app.bot, now)


async def job_order_approvals(app):
    await order_approvals.notify(app.bot, now_msk(), can_notify_worker)


async def job_order_reminders(app):
    reminders = await db.due_order_reminders(now_msk())
    if not reminders:
        return
    director = await db.get_director()
    for order in reminders:
        recipient = await db.get_user_by_id(order["assigned_to"]) if order["assigned_to"] else director
        if not await can_notify_worker(recipient) or not await db.claim_order_reminder(order):
            continue
        try:
            kind = "Свадебный" if order["type"] == "wedding" else "Обычный"
            await app.bot.send_message(recipient["telegram_id"],
                notification("💐 Напоминание о заказе", f"{kind} · {order['client']}", when(order["date"], order["time"])),
                parse_mode="HTML")
        except Exception:
            await db.release_order_reminder(order)
            log.exception("Could not deliver order reminder %s", order["id"])


async def job_task_completions(app):
    from app.bot.task_completion import deliver
    await deliver(app.bot)


async def job_task_assignments(app):
    prepared = await db.prepare_transferred_assignments(today_msk())
    if prepared:
        log.info("Prepared %s transferred task acceptance notices for %s", prepared, today_msk())
    async with db.pool().acquire() as conn:
        rows = await conn.fetch("""
            SELECT q.task_id, q.employee_id, q.requested_at,q.delivery_kind,t.title,t.date,t.scheduled_time,t.rollover_from,t.first_transfer_from,t.carried
            FROM task_assignment_delivery q JOIN tasks t ON t.id=q.task_id
            WHERE q.delivered_at IS NULL AND t.assigned_to=q.employee_id AND t.status='pending'
              AND t.date >= $1 AND NOT t.rollover_missed
              AND (q.task_date IS NULL OR q.task_date=t.date)
            ORDER BY q.requested_at LIMIT 100
        """, today_msk())
    for row in rows:
        try:
            employee = await db.get_user_by_id(row["employee_id"])
            if not await can_notify_worker(employee) or not employee.get("telegram_id"):
                continue
            if not await task_assignments.transfer_ready(row, employee):
                continue
            transferred = row["delivery_kind"] == "transfer"
            callback = f"assignment_ack:{row['task_id']}" + (f":{row['date']}" if transferred else "")
            delivered = await shifts._send_once(
                app.bot, employee["id"], today_msk(),
                f"assignment:{row['task_id']}:{row['requested_at'].isoformat()}",
                employee["telegram_id"],
                notification("↪️ Перенесённая задача" if transferred else "📌 Новая задача", row["title"], when(row["date"], row["scheduled_time"])),
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("Принять", callback_data=callback)
                ]]),
            )
            if delivered:
                async with db.pool().acquire() as conn:
                    await conn.execute("""
                        UPDATE task_assignment_delivery SET delivered_at=now()
                        WHERE task_id=$1 AND requested_at=$2
                    """, row["task_id"], row["requested_at"])
        except Exception:
            log.exception("Task assignment delivery failed for %s", row["task_id"])


async def job_explicit_task_reminders(app):
    for task in await db.get_explicit_task_reminders(now_msk()):
        worker = await db.get_user_by_id(task["assigned_to"])
        if (not await can_notify_worker(worker)
                or not await task_assignments.regular_reminder_ready(task, worker)
                or not await db.claim_task_reminder(task)):
            continue
        try:
            await app.bot.send_message(
                task["telegram_id"],
                notification("🔔 Напоминание по задаче", task["title"], when(task["date"], task["scheduled_time"])),
                parse_mode="HTML",
                reply_markup=kb.custom_task_kb(task["id"], require_photo=bool(task["require_photo"]), long_task=(task.get("duration_min") or 0) >= 120),
            )
            if not task.get("sent_at"):
                await db.update_task(task["id"], sent_at=now_msk().isoformat())
        except Exception:
            await db.release_task_reminder(task)
            log.exception("Could not deliver task reminder %s", task["id"])


async def job_unacknowledged_task_alerts(app):
    now = now_msk()
    director = await db.get_director()
    for task in await db.get_unacknowledged_task_alerts(today_msk()):
        try:
            worker = await db.get_user_by_id(task["assigned_to"])
            if not await can_notify_worker(worker) or not worker.get("telegram_id"):
                continue
            await repeat_without_response(app.bot, task, worker, director, now)
        except Exception:
            log.exception("Task no-response reminder failed for %s", task["id"])


async def repeat_without_response(bot, task, worker, director, now):
    if task.get("ack_at") or task.get("snoozed_until") or task["status"] != "pending":
        return
    if not await task_assignments.transfer_ready(task, worker):
        return
    if (task_assignments.is_transferred(task) and task_assignments.is_shift_employee(worker)
            and not await db.assignment_delivered_for_day(task["id"], worker["id"], task["date"])):
        return
    first = task.get("assignment_delivered_at") or task.get("sent_at")
    if not first:
        return
    first = datetime.fromisoformat(str(first))
    if first.tzinfo is None:
        first = MSK.localize(first)
    prefix = f"task-no-response:{task['id']}:{int(first.timestamp())}:"
    progress = await db.task_repeat_progress(worker["id"], task["date"], prefix + "repeat:")
    count, previous = progress["repeats"], progress["last_repeat"] or first
    if count < 9:
        if now - previous < REMINDER_INTERVAL:
            return
        current = await db.get_task(task["id"])
        if not current or current.get("ack_at") or current.get("snoozed_until") or current["status"] != "pending" or (
            current["assigned_to"] != worker["id"] or current["date"] != task["date"] or current.get("rollover_missed")
        ):
            return
        markup = kb.custom_task_kb(task["id"], bool(task.get("require_photo")),
                                   long_task=(task.get("duration_min") or 0) >= 120)
        if task["date"] > today_msk() or task_assignments.is_transferred(task):
            markup = InlineKeyboardMarkup([[
                InlineKeyboardButton("Принять", callback_data=f"assignment_ack:{task['id']}" + (f":{task['date']}" if task_assignments.is_transferred(task) else ""))
            ]])
        delivered = await shifts._send_once(
            bot, worker["id"], task["date"], f"{prefix}repeat:{count + 1}", worker["telegram_id"],
            notification("🔔 Напоминание по задаче", task["title"], when(task["date"], task["scheduled_time"])),
            parse_mode="HTML", reply_markup=markup,
        )
        if not delivered or count < 8:
            return

    if not director or not director.get("telegram_id"):
        return
    from html import escape
    delivered = await shifts._send_once(
        bot, worker["id"], task["date"], prefix + "director", director["telegram_id"],
        notification("🚨 10 уведомлений без ответа", task["title"], escape(worker["name"])), parse_mode="HTML",
    )
    if delivered and director["telegram_id"] != worker["telegram_id"]:
        await shifts._send_once(
            bot, worker["id"], task["date"], prefix + "mirror", worker["telegram_id"],
            notification("⚠️ Директор уведомлён", task["title"], "Нет реакции на 10 уведомлений"),
            parse_mode="HTML",
        )


async def job_custom_tasks(app):
    """Каждые 5 минут — отправка разовых задач, время которых наступило + повторы."""
    today_s = today_msk()
    now_t = now_time()
    director = await db.get_director()

    due = await db.get_due_custom_tasks(today_s, now_t)
    for t in due:
        try:
            fl = await db.get_user_by_id(t["assigned_to"])
            if not await can_notify_worker(fl) or not await task_assignments.regular_reminder_ready(t, fl):
                continue
            async with db.pool().acquire() as conn, conn.transaction():
                locked = await conn.fetchval("""
                    SELECT id FROM tasks
                    WHERE id=$1 AND date=$2 AND assigned_to=$3 AND scheduled_time=$4
                      AND snoozed_until IS NOT DISTINCT FROM $5 AND status='pending'
                      AND sent_at IS NULL
                    FOR UPDATE SKIP LOCKED
                """, t["id"], t["date"], t["assigned_to"], t["scheduled_time"], t.get("snoozed_until"))
                if not locked:
                    continue
                heading = "⏳ Повторное напоминание" if t.get("snoozed_until") else "🔔 Напоминание по задаче"
                await app.bot.send_message(fl["telegram_id"],
                    notification(heading, t.get("title") or "Задача",
                                 when(t["date"], t.get("snoozed_until") or t["scheduled_time"])),
                    parse_mode="HTML",
                    reply_markup=kb.custom_task_kb(t["id"], require_photo=bool(t.get("require_photo")),
                                                   repeated=bool(t.get("snoozed_until")), long_task=(t.get("duration_min") or 0) >= 120))
                await conn.execute("UPDATE tasks SET sent_at=$2 WHERE id=$1", t["id"], now_msk().isoformat())
        except Exception as e:
            log.error(e)

    now = now_msk()
    for task in await db.get_open_tasks():
        if task["date"] != today_s:
            continue
        try:
            worker = await db.get_user_by_id(task["assigned_to"])
            if not await can_notify_worker(worker) or not await task_assignments.regular_reminder_ready(task, worker):
                continue
            minutes = task.get("duration_min") or 30
            scheduled = task.get("scheduled_time")
            deadline = None
            reason = None
            if minutes >= 120:
                deadline = now.replace(hour=18, minute=0, second=0, microsecond=0)
                reason = "long-deadline"
            elif task.get("ack_at") and scheduled:
                start = datetime.fromisoformat(f"{task['date']}T{scheduled}")
                deadline = min(MSK.localize(start) + timedelta(minutes=minutes * 4),
                               now.replace(hour=18, minute=0, second=0, microsecond=0))
                reason = "duration-x4"
            if director and director.get("telegram_id") and deadline and now >= deadline:
                event = f"task:{task['id']}:{reason}"
                notified = await shifts._send_once(
                    app.bot, worker["id"], task["date"], event + ":director", director["telegram_id"],
                    notification("🚨 Задача не выполнена", f"{worker['name']} · {task.get('title') or 'Задача'}", f"Контроль в {now:%H:%M}"),
                    parse_mode="HTML",
                )
                if notified and director["telegram_id"] != worker["telegram_id"]:
                    await shifts._send_once(
                        app.bot, worker["id"], task["date"], event + ":mirror", worker["telegram_id"],
                        notification("⚠️ Директор уведомлён", task.get("title") or "Задача", f"Контроль в {now:%H:%M}"),
                        parse_mode="HTML",
                    )
        except Exception:
            log.exception("Task reminder or escalation failed for %s", task["id"])


async def job_mandatory_task_deadline(app):
    await roll_unfinished_tasks(now_msk().date())


async def job_close_shift_prompt(app):
    await shifts.notify(app.bot, "close", today_msk())


async def job_kpi_warning(app):
    """25-го числа — предупреждение флористам, если KPI под угрозой."""
    if now_msk().day != 25:
        return
    from app.kpi import calc_kpi
    ym = year_month()
    for f in await db.get_scheduled_florists(today_msk()):
        kpi = await calc_kpi(f["id"], ym)
        at_risk = [name for name, data in [
            ("витрина букетов", kpi["criteria"]["vitrina_bouquets"]),
            ("витрина композиций", kpi["criteria"]["vitrina_compositions"]),
            ("Flowwow", kpi["criteria"]["flowwow"]),
            ("качество букетов", kpi["criteria"]["bouquet_quality"]),
            ("обязательные задачи", kpi["criteria"].get("mandatory_tasks", {"failed": False})),
        ] if data["failed"]]
        if at_risk:
            try:
                await app.bot.send_message(f["telegram_id"],
                    notification("⚠️ KPI под угрозой", f["name"],
                                 "До конца месяца 5 дней · /moy_kpi\n" + "\n".join(f"— {escape(r)}" for r in at_risk)),
                    parse_mode="HTML")
            except Exception as e:
                log.error(e)


async def job_weekly_report(app):
    director = await db.get_director()
    if not director:
        return
    from app.kpi import calc_kpi
    ym = year_month()
    from app.lateness import team_report
    lines = ["📊 <b>Итог недели</b>\n"]
    for f in await db.get_florists():
        kpi = await calc_kpi(f["id"], ym)
        month_shifts = await db.get_month_shifts(f["id"], ym)
        bouquets = await db.get_month_bouquets(ym, f["id"])
        compositions = await db.get_month_compositions(ym, f["id"])
        sold_sum = sum((b.get("sold_price") or b.get("price") or 0)
                       for b in bouquets + compositions
                       if b["status"] in ("sold_studio", "sold_flowwow", "sold_discount"))
        status = "✅ В порядке" if kpi["kpi_passed"] else "⚠️ Есть риски"
        lines.append(f"<b>{escape(f['name'])}</b> · {len(month_shifts)} смен · "
                     f"{sold_sum:,} ₽ · {status}".replace(",", " "))
    lines.extend(["", await team_report(ym)])
    try:
        await app.bot.send_message(director["telegram_id"], "\n".join(lines), parse_mode="HTML")
    except Exception as e:
        log.error(e)


async def job_monthly_report(app):
    director = await db.get_director()
    if not director:
        return
    prev = (now_msk().date().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    from app.bot.claude_ai import generate_monthly_report
    from app.lateness import team_report
    report = await generate_monthly_report(prev)
    try:
        await app.bot.send_message(director["telegram_id"], "📊 <b>Итог месяца</b>\n\n" + escape(report), parse_mode="HTML")
        await app.bot.send_message(director["telegram_id"], await team_report(prev), parse_mode="HTML")
    except Exception as e:
        log.error(e)


# ── Запуск ─────────────────────────────────────────────────

def setup_scheduler(app) -> AsyncIOScheduler:
    tz = pytz.timezone(TIMEZONE)

    async def _run(func):
        try:
            await func(app)
        except Exception as e:
            log.error(f"Job {func.__name__} error: {e}", exc_info=True)

    def wrapn(func):
        async def wrapper():
            await _run(func)
        return wrapper

    scheduler = AsyncIOScheduler(timezone=tz)

    async def _setup():
        vh, vm = parse_time((await db.get_setting("vitrina_bouquets_time", "14:00")) or "14:00")
        ch, cm = parse_time((await db.get_setting("vitrina_compositions_time", "18:00")) or "18:00")
        fh, fm = parse_time((await db.get_setting("flowwow_time", "15:00")) or "15:00")

        startup = now_msk()
        scheduler.add_job(wrapn(recover_shift_notifications), "date", run_date=startup,
                          misfire_grace_time=60)
        scheduler.add_job(wrapn(job_shift_prompt), CronTrigger(hour=10, minute=0, timezone=tz),
                          misfire_grace_time=600)
        scheduler.add_job(wrapn(job_shift_reminder), CronTrigger(hour=10, minute=5, timezone=tz), misfire_grace_time=60)

        scheduler.add_job(wrapn(job_shift_followup), CronTrigger(hour=10, minute="10,15", timezone=tz),
                          misfire_grace_time=60)
        scheduler.add_job(wrapn(job_shift_escalation), CronTrigger(hour=10, minute=20, timezone=tz),
                          misfire_grace_time=60)

        scheduler.add_job(wrapn(job_generate_standards), CronTrigger(hour=6, minute=10, timezone=tz),
                          misfire_grace_time=3600)
        scheduler.add_job(wrapn(job_generate_standards), CronTrigger(hour=14, minute=10, timezone=tz),
                          misfire_grace_time=3600)
        from app.flowwow import configured as flowwow_configured, sync_flowwow_orders
        if flowwow_configured():
            scheduler.add_job(wrapn(job_flowwow_sync), "interval", minutes=3, next_run_time=now_msk())

        scheduler.add_job(wrapn(job_vitrina_bouquets), CronTrigger(hour=vh, minute=vm, timezone=tz))
        scheduler.add_job(wrapn(job_vitrina_compositions), CronTrigger(hour=ch, minute=cm, timezone=tz))
        scheduler.add_job(wrapn(job_flowwow), CronTrigger(hour=fh, minute=fm, timezone=tz))
        scheduler.add_job(wrapn(job_flowwow_copy), CronTrigger(hour=11, minute=0, timezone=tz))

        scheduler.add_job(wrapn(job_all_task_reminders), "interval", minutes=15)
        scheduler.add_job(wrapn(job_timeout_check), "interval", minutes=5)
        scheduler.add_job(wrapn(job_autorating), "interval", hours=1)
        scheduler.add_job(wrapn(job_bouquet_check_4day), CronTrigger(hour=12, minute=0, timezone=tz),
                          misfire_grace_time=3600)
        scheduler.add_job(wrapn(job_bouquet_check_6day), CronTrigger(hour=12, minute=0, timezone=tz),
                          misfire_grace_time=3600)
        scheduler.add_job(wrapn(job_composition_check_4day), CronTrigger(hour=12, minute=0, timezone=tz),
                          misfire_grace_time=3600)
        scheduler.add_job(wrapn(job_custom_tasks), "interval", minutes=5, next_run_time=startup, misfire_grace_time=60)
        scheduler.add_job(wrapn(job_unacknowledged_task_alerts), "interval", seconds=30, next_run_time=startup, misfire_grace_time=60)
        scheduler.add_job(wrapn(job_task_completions), "interval", seconds=15, next_run_time=startup, misfire_grace_time=60)
        scheduler.add_job(wrapn(job_task_assignments), "interval", seconds=30, next_run_time=startup, misfire_grace_time=60)
        scheduler.add_job(wrapn(job_explicit_task_reminders), "interval", seconds=30, next_run_time=startup, misfire_grace_time=60)
        scheduler.add_job(wrapn(job_shift_journal_sync), "interval", minutes=5)
        scheduler.add_job(wrapn(job_showcase_sync), CronTrigger(minute="0,15,30,45", timezone=tz))
        scheduler.add_job(wrapn(job_showcase), CronTrigger(minute="*/5", timezone=tz))
        scheduler.add_job(wrapn(job_order_approvals), CronTrigger(second=0, timezone=tz), next_run_time=startup, misfire_grace_time=60)
        scheduler.add_job(wrapn(job_order_reminders), "interval", minutes=1, next_run_time=startup, misfire_grace_time=60)
        scheduler.add_job(wrapn(job_mandatory_task_deadline), CronTrigger(hour=0, minute=5, timezone=tz),
                          misfire_grace_time=3600)
        scheduler.add_job(wrapn(job_close_shift_prompt), CronTrigger(hour=21, minute=0, timezone=tz))
        scheduler.add_job(wrapn(job_kpi_warning), CronTrigger(hour=10, minute=0, timezone=tz))
        scheduler.add_job(wrapn(job_weekly_report), CronTrigger(day_of_week="mon", hour=9, minute=5, timezone=tz))
        scheduler.add_job(wrapn(job_monthly_report), CronTrigger(day=1, hour=9, minute=0, timezone=tz))

        scheduler.start()
        log.info("Scheduler started")

    return _AsyncSetup(scheduler, _setup)


class _AsyncSetup:
    """Обертка: scheduler создаётся синхронно, джобы добавляются после подключения к БД."""

    def __init__(self, scheduler, coro_factory):
        self.scheduler = scheduler
        self._coro_factory = coro_factory

    async def start(self):
        await self._coro_factory()
