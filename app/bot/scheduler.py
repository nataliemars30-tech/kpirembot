"""Планировщик периодических задач бота."""
import json
import logging
from datetime import date as _date, datetime, timedelta

import pytz
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from app import db
from app.bot import keyboards as kb
from app.bot.handlers import resend_task_kb, send_shift_report, send_task, shift_prompt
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


# ── Смена ──────────────────────────────────────────────────

async def job_shift_prompt(app):
    """В начале смены — кнопка начала смены флористам, у кого рабочий день по графику."""
    await shift_prompt(app.bot, await db.get_scheduled_florists(today_msk()))


async def job_shift_reminder(app):
    """Каждые 5 минут в окне смены — напоминает открыть смену или прислать чек."""
    now = now_msk()
    t = now.hour * 60 + now.minute
    today_s = today_msk()

    shift_time = await db.get_setting("shift_start_time", "10:00") or "10:00"
    sh, sm = map(int, shift_time.split(":"))
    shift_min = sh * 60 + sm
    if not (shift_min - 10 <= t <= shift_min + 120):
        return

    director = await db.get_director()
    florists = await db.get_scheduled_florists(today_s)

    for f in florists:
        has_r = await db.has_receipt(f["id"], today_s)
        has_s = await db.has_shift(f["id"], today_s)
        if has_r:
            continue

        if not has_s:
            # Только в первые 5 минут — один раз
            if t <= shift_min + 5:
                try:
                    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
                    await app.bot.send_message(
                        f["telegram_id"], "Открой смену!",
                        reply_markup=InlineKeyboardMarkup([[
                            InlineKeyboardButton(f"Начать смену — {f['name']}",
                                                 callback_data=f"shift:{f['id']}")
                        ]]))
                except Exception as e:
                    log.error(f"[shift_reminder] {f['name']}: {e}")
            if director:
                try:
                    await app.bot.send_message(director["telegram_id"], f"{f['name']} не открыла смену")
                except Exception as e:
                    log.error(e)
        else:
            # Смена открыта, но нет чека — напоминаем каждые 5 минут
            try:
                await app.bot.send_message(f["telegram_id"], "Не забудь прислать фото чека с терминала!")
            except Exception as e:
                log.error(f"[shift_reminder] {f['name']}: {e}")
            if director:
                try:
                    await app.bot.send_message(director["telegram_id"], f"{f['name']} — нет фото чека")
                except Exception as e:
                    log.error(e)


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
                f["telegram_id"], "11:00 — Скопируй готовые букеты на Flowwow!",
                reply_markup=kb.flowwow_copy_kb(task_id))
            await db.update_task(task_id, florist_msg_id=msg.message_id)
        except Exception as e:
            log.error(e)


# ── Напоминания и таймауты ─────────────────────────────────

async def job_all_task_reminders(app):
    """Каждые 5 минут — повтор задач без ответа; директору каждые 15 минут."""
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
        if t < start_min + 5:
            continue
        elapsed = t - start_min
        for f in workers:
            task = await db.get_pending_task(f["id"], task_type, today_s)
            if not task:
                continue
            try:
                await resend_task_kb(app.bot, f, task_type, task["id"])
            except Exception as e:
                log.error(e)
            if director and elapsed % 15 == 0:
                try:
                    await app.bot.send_message(director["telegram_id"],
                        f"Нет ответа — {f['name']}, {task_type.replace('_', ' ')} ({task_time})")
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
                    f"Задача закрыта — нет ответа\n"
                    f"📋 «{t.get('title') or labels.get(t['type'], t['type'])}»\n"
                    f"👤 {t['florist_name']}")
            except Exception as e:
                log.error(e)


async def job_autorating(app):
    """Авто-оценка «Норм», если директор не оценил за 24 часа."""
    tasks = await db.get_unrated_tasks(24)
    for t in tasks:
        await db.update_task(t["id"], rating=1, status="rated", rated_at=now_iso())
        try:
            await app.bot.send_message(t["florist_tg"],
                f"Отчёт за {t['date']} засчитан как «Норм» автоматически")
        except Exception as e:
            log.error(e)


# ── Букеты и композиции ────────────────────────────────────

async def _notify_item_check(app, item, florist, caption, check_kb, kind: str):
    try:
        if item.get("photo_file_id"):
            await app.bot.send_photo(florist["telegram_id"], photo=item["photo_file_id"],
                                     caption=caption, reply_markup=check_kb)
        else:
            await app.bot.send_message(florist["telegram_id"], caption, reply_markup=check_kb)
    except Exception as e:
        log.error(e)


async def job_bouquet_check_4day(app):
    days = int(await db.get_setting("bouquet_check_days", "4") or 4)
    director = await db.get_director()
    for b in await db.get_bouquets_for_check(days, "sent_4day"):
        fl = await db.get_user_by_id(b["florist_id"])
        if not fl:
            continue
        caption = f"Букету #{b['id']} уже {days} дня!\nЦена: {b['price']:,} ₽ · Что с ним?".replace(",", " ")
        await _notify_item_check(app, b, fl, caption, kb.bouquet_check_kb(b["id"]), "bouquet")
        await db.update_bouquet(b["id"], sent_4day=1)
        if director:
            try:
                await app.bot.send_message(director["telegram_id"],
                    f"Напомнила {b['florist_name']} о букете #{b['id']} ({days} дней)")
            except Exception as e:
                log.error(e)


async def job_bouquet_check_6day(app):
    days = int(await db.get_setting("bouquet_max_days", "6") or 6)
    director = await db.get_director()
    for b in await db.get_bouquets_for_check(days, "sent_6day"):
        fl = await db.get_user_by_id(b["florist_id"])
        if not fl:
            continue
        caption = f"Букету #{b['id']} уже {days} дней! Пора разобрать."
        await _notify_item_check(app, b, fl, caption, kb.bouquet_check_kb(b["id"]), "bouquet")
        await db.update_bouquet(b["id"], sent_6day=1)
        if director:
            try:
                await app.bot.send_message(director["telegram_id"],
                    f"Букет #{b['id']} — {b['florist_name']} — {days} дней, нужно разобрать!")
            except Exception as e:
                log.error(e)


async def job_composition_check_4day(app):
    """Срок годности композиции строго N дней — уведомляем флориста и директора."""
    days = int(await db.get_setting("composition_check_days", "4") or 4)
    director = await db.get_director()
    for c in await db.get_compositions_for_check(days):
        fl = await db.get_user_by_id(c["florist_id"])
        if not fl:
            continue
        caption = (f"Композиции #{c['id']} уже {days} дня — срок годности истёк!\n"
                   f"Цена: {c['price']:,} ₽ · Пора разобрать.".replace(",", " "))
        await _notify_item_check(app, c, fl, caption, kb.composition_check_kb(c["id"]), "composition")
        await db.update_composition(c["id"], sent_4day=1)
        if director:
            try:
                await app.bot.send_message(director["telegram_id"],
                    f"Напомнила {c['florist_name']} разобрать композицию #{c['id']} ({days} дня, срок истёк)")
            except Exception as e:
                log.error(e)


# ── Разовые задачи ─────────────────────────────────────────

async def job_explicit_task_reminders(app):
    for task in await db.get_explicit_task_reminders(now_msk()):
        if not await db.claim_task_reminder(task):
            continue
        try:
            await app.bot.send_message(
                task["telegram_id"],
                f"Напоминание · {task['title']}\n{task['date']} в {task['scheduled_time']}",
                reply_markup=kb.custom_task_kb(task["id"], require_photo=bool(task["require_photo"])),
            )
        except Exception:
            await db.release_task_reminder(task)
            log.exception("Could not deliver task reminder %s", task["id"])


async def job_custom_tasks(app):
    """Каждые 5 минут — отправка разовых задач, время которых наступило + повторы."""
    today_s = today_msk()
    now_t = now_time()
    director = await db.get_director()

    due = await db.get_due_custom_tasks(today_s, now_t)
    for t in due:
        try:
            fl = await db.get_user_by_id(t["assigned_to"])
            if not fl:
                continue
            is_mandatory = bool(t.get("mandatory"))
            diff_key = "hard" if is_mandatory else (t.get("difficulty") or "normal")
            diff_emoji = {"light": "🌱 Когда-нибудь", "normal": "⭐️ Обычная",
                          "hard": "❗️ Срочная"}.get(diff_key, "⭐️")
            await app.bot.send_message(fl["telegram_id"],
                f"Новая задача: <b>«{t.get('title') or '—'}»</b>\n"
                f"🕐 {t.get('scheduled_time', '')}\n\n<i>{diff_emoji}</i>",
                parse_mode="HTML",
                reply_markup=kb.custom_task_kb(t["id"], require_photo=bool(t.get("require_photo"))))
            await db.update_task(t["id"], sent_at=now_msk().isoformat())
        except Exception as e:
            log.error(e)

    # Повторы каждые 10 минут — задачи без ответа
    now = now_msk()
    pending = await db.get_pending_sent_custom_tasks(today_s)
    for t in pending:
        try:
            if t.get("snoozed_until") and now_t < t["snoozed_until"]:
                continue
            sent_at = datetime.fromisoformat(str(t["sent_at"]))
            if sent_at.tzinfo is None:
                sent_at = MSK.localize(sent_at)
            elapsed = (now - sent_at).total_seconds() / 60
            if elapsed < 10:
                continue
            fl = await db.get_user_by_id(t["assigned_to"])
            if not fl:
                continue
            diff_label = {"light": "🌱 Когда-нибудь", "normal": "⭐️ Обычная",
                          "hard": "❗️ Срочная"}.get(t.get("difficulty") or "normal", "⭐️")
            if int(elapsed) % 10 < 5:
                await app.bot.send_message(fl["telegram_id"],
                    f"Напоминание: <b>«{t.get('title') or '—'}»</b>\n"
                    f"🕐 {t.get('scheduled_time', '')}\n\n<i>{diff_label}</i>",
                    parse_mode="HTML",
                    reply_markup=kb.custom_task_kb(t["id"], require_photo=bool(t.get("require_photo"))))
            if director and int(elapsed) % 60 < 5:
                await app.bot.send_message(director["telegram_id"],
                    f"⏳ <b>{fl['name']}</b> не отвечает на задачу\n"
                    f"«{t.get('title') or '—'}»\n\n<i>уже {int(elapsed)} мин</i>",
                    parse_mode="HTML",
                    reply_markup=kb.ask_reason_kb(t["id"]))
        except Exception as e:
            log.error(e)


async def job_mandatory_task_deadline(app):
    """00:05 — обязательные задачи, не сделанные вчера: минус KPI и перенос на сегодня."""
    yesterday = (now_msk().date() - timedelta(days=1)).isoformat()
    today_s = today_msk()
    director = await db.get_director()
    for t in await db.get_missed_mandatory_tasks(yesterday):
        try:
            await db.update_task(t["id"], status="missed_mandatory")
            fl = await db.get_user_by_id(t["assigned_to"])
            await db.create_custom_task(t["assigned_to"], t["created_by"], today_s,
                                        t["scheduled_time"], t["title"],
                                        t.get("difficulty") or "normal", mandatory=True)
            if fl:
                try:
                    await app.bot.send_message(fl["telegram_id"],
                        f"⚠️ Задача «{t.get('title') or '—'}» не выполнена в срок вчера — минус в KPI.\n"
                        f"Перенесена на сегодня, нужно выполнить обязательно.")
                except Exception as e:
                    log.error(e)
            if director:
                try:
                    await app.bot.send_message(director["telegram_id"],
                        f"🔴 {fl['name'] if fl else '?'} не выполнила обязательную задачу "
                        f"«{t.get('title') or '—'}» — минус KPI.\nЗадача перенесена на сегодня.")
                except Exception as e:
                    log.error(e)
        except Exception as e:
            log.error(e)


# ── Отчёты ─────────────────────────────────────────────────

async def job_shift_report(app):
    """20:50 — отчёт смены флористу и директору перед закрытием."""
    today_s = today_msk()
    for f in await db.get_working_florists(today_s):
        if not await db.has_shift_closed(f["id"], today_s):
            try:
                await send_shift_report(app.bot, f["id"], today_s)
            except Exception as e:
                log.error(e)


async def job_close_shift_prompt(app):
    """21:00 — кнопка закрытия смены."""
    today_s = today_msk()
    for f in await db.get_working_florists(today_s):
        if not await db.has_shift_closed(f["id"], today_s):
            try:
                await app.bot.send_message(f["telegram_id"], "🔒 Пора закрывать смену!",
                                           reply_markup=kb.close_shift_kb(f["id"]))
            except Exception as e:
                log.error(e)


async def job_kpi_warning(app):
    """25-го числа — предупреждение флористам, если KPI под угрозой."""
    if now_msk().day != 25:
        return
    from app.kpi import calc_kpi
    ym = year_month()
    for f in await db.get_florists():
        kpi = await calc_kpi(f["id"], ym)
        at_risk = [name for name, data in [
            ("витрина букетов", kpi["criteria"]["vitrina_bouquets"]),
            ("витрина композиций", kpi["criteria"]["vitrina_compositions"]),
            ("Flowwow", kpi["criteria"]["flowwow"]),
            ("качество букетов", kpi["criteria"]["bouquet_quality"]),
            ("опоздания", kpi["criteria"]["lates"]),
            ("обязательные задачи", kpi["criteria"].get("mandatory_tasks", {"failed": False})),
        ] if data["failed"]]
        if at_risk:
            try:
                await app.bot.send_message(f["telegram_id"],
                    "До конца месяца 5 дней!\n\nKPI под угрозой:\n" +
                    "\n".join(f"— {r}" for r in at_risk) +
                    "\n\nЕщё можно исправить. /moy_kpi для деталей.")
            except Exception as e:
                log.error(e)


async def job_weekly_report(app):
    director = await db.get_director()
    if not director:
        return
    from app.kpi import calc_kpi
    ym = year_month()
    lines = [f"Итог недели — {now_msk().strftime('%d.%m.%Y')}\n"]
    for f in await db.get_florists():
        kpi = await calc_kpi(f["id"], ym)
        shifts = await db.get_month_shifts(f["id"], ym)
        bouquets = await db.get_month_bouquets(ym, f["id"])
        compositions = await db.get_month_compositions(ym, f["id"])
        sold_sum = sum((b.get("sold_price") or b.get("price") or 0)
                       for b in bouquets + compositions
                       if b["status"] in ("sold_studio", "sold_flowwow", "sold_discount"))
        lates = await db.get_month_lates(f["id"], ym)
        total_l = sum(lates.values())
        status = "✅ В порядке" if kpi["kpi_passed"] else "⚠️ Есть риски"
        lines.append(f"{f['name']}: {len(shifts)} смен · "
                     f"{sold_sum:,} ₽ · {total_l} опозданий · {status}".replace(",", " "))
    try:
        await app.bot.send_message(director["telegram_id"], "\n".join(lines))
    except Exception as e:
        log.error(e)


async def job_monthly_report(app):
    director = await db.get_director()
    if not director:
        return
    prev = (now_msk().date().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    from app.bot.claude_ai import generate_monthly_report
    report = await generate_monthly_report(prev)
    try:
        await app.bot.send_message(director["telegram_id"], report)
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

    import asyncio
    def wrapn(func):
        def wrapper():
            asyncio.ensure_future(_run(func))
        return wrapper

    scheduler = AsyncIOScheduler(timezone=tz)

    async def _setup():
        sh, sm = parse_time((await db.get_setting("shift_start_time", "10:00")) or "10:00")
        vh, vm = parse_time((await db.get_setting("vitrina_bouquets_time", "14:00")) or "14:00")
        ch, cm = parse_time((await db.get_setting("vitrina_compositions_time", "18:00")) or "18:00")
        fh, fm = parse_time((await db.get_setting("flowwow_time", "15:00")) or "15:00")

        scheduler.add_job(wrapn(job_shift_prompt), CronTrigger(hour=sh, minute=sm, timezone=tz),
                          misfire_grace_time=600)
        scheduler.add_job(wrapn(job_shift_reminder), "interval", minutes=5)

        scheduler.add_job(wrapn(job_generate_standards), CronTrigger(hour=6, minute=10, timezone=tz),
                          misfire_grace_time=3600)
        scheduler.add_job(wrapn(job_generate_standards), CronTrigger(hour=14, minute=10, timezone=tz),
                          misfire_grace_time=3600)

        scheduler.add_job(wrapn(job_vitrina_bouquets), CronTrigger(hour=vh, minute=vm, timezone=tz))
        scheduler.add_job(wrapn(job_vitrina_compositions), CronTrigger(hour=ch, minute=cm, timezone=tz))
        scheduler.add_job(wrapn(job_flowwow), CronTrigger(hour=fh, minute=fm, timezone=tz))
        scheduler.add_job(wrapn(job_flowwow_copy), CronTrigger(hour=11, minute=0, timezone=tz))

        scheduler.add_job(wrapn(job_all_task_reminders), "interval", minutes=5)
        scheduler.add_job(wrapn(job_timeout_check), "interval", minutes=5)
        scheduler.add_job(wrapn(job_autorating), "interval", hours=1)
        scheduler.add_job(wrapn(job_bouquet_check_4day), CronTrigger(hour=12, minute=0, timezone=tz),
                          misfire_grace_time=3600)
        scheduler.add_job(wrapn(job_bouquet_check_6day), CronTrigger(hour=12, minute=0, timezone=tz),
                          misfire_grace_time=3600)
        scheduler.add_job(wrapn(job_composition_check_4day), CronTrigger(hour=12, minute=0, timezone=tz),
                          misfire_grace_time=3600)
        scheduler.add_job(wrapn(job_custom_tasks), "interval", minutes=5)
        scheduler.add_job(wrapn(job_explicit_task_reminders), "interval", seconds=30)
        scheduler.add_job(wrapn(job_mandatory_task_deadline), CronTrigger(hour=0, minute=5, timezone=tz),
                          misfire_grace_time=3600)
        scheduler.add_job(wrapn(job_shift_report), CronTrigger(hour=20, minute=50, timezone=tz))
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
