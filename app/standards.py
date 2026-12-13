"""Генератор задач-стандартов из шаблонов повторений (5S)."""
import json
import logging
from datetime import date as _date

from app import db

log = logging.getLogger(__name__)

WEEKDAY_NAMES = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


def describe_template(t: dict) -> str:
    """Человекочитаемое описание расписания шаблона."""
    try:
        cfg = json.loads(t.get("config") or "{}")
    except Exception:
        cfg = {}
    kind = t.get("kind") or "daily"
    if kind == "daily":
        sched = "ежедневно (по сменам)"
    elif kind == "interval":
        sched = f"каждые {cfg.get('days', 3)}–{cfg.get('days_max', cfg.get('days', 3))} дн."
    elif kind == "monthdays":
        nums = ", ".join(str(n) for n in cfg.get("monthdays", []))
        sched = f"числа месяца: {nums}"
    elif kind == "weekdays":
        days = ", ".join(WEEKDAY_NAMES[d] for d in cfg.get("weekdays", []) if 0 <= d <= 6)
        sched = f"дни недели: {days}"
    else:
        sched = kind
    return f"{sched} · в {t.get('scheduled_time', '12:00')} · {t.get('points', 1)} б."


def _matches(t: dict, day: _date) -> bool:
    try:
        cfg = json.loads(t.get("config") or "{}")
    except Exception:
        cfg = {}
    kind = t.get("kind") or "daily"
    if kind == "daily":
        return True
    if kind == "interval":
        days = int(cfg.get("days") or 3)
        last = t.get("last_run_date")
        if not last:
            return True
        try:
            last_d = _date.fromisoformat(str(last)[:10])
        except ValueError:
            return True
        return (day - last_d).days >= days
    if kind == "monthdays":
        return day.day in [int(n) for n in cfg.get("monthdays", [])]
    if kind == "weekdays":
        return day.weekday() in [int(n) for n in cfg.get("weekdays", [])]
    return False


async def _pick_assignee(t: dict, date_str: str) -> int | None:
    if (t.get("assign_mode") or "shift") == "fixed" and t.get("assigned_to"):
        fl = await db.get_user_by_id(t["assigned_to"])
        return fl["id"] if fl else None
    scheduled = await db.get_scheduled_florists(date_str)
    return scheduled[0]["id"] if scheduled else None


async def generate_for_date(date_str: str) -> int:
    """Создаёт экземпляры всех подходящих шаблонов на дату. Возвращает число созданных."""
    created = 0
    try:
        day = _date.fromisoformat(date_str)
    except ValueError:
        return 0
    for t in await db.get_templates(active_only=True):
        if not _matches(t, day):
            continue
        if await db.has_task_for_template(t["id"], date_str):
            continue
        assignee = await _pick_assignee(t, date_str)
        if not assignee:
            continue
        try:
            await db.create_task_instance(t, date_str, assignee)
            await db.update_template(t["id"], last_run_date=date_str)
            created += 1
        except Exception as e:
            log.error(f"generate template {t['id']}: {e}")
    return created
