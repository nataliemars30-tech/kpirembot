"""Генератор задач-стандартов из шаблонов повторений (5S)."""
import json
import logging
from datetime import date as _date, timedelta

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
    start = _date.fromisoformat(cfg["start_date"]) if cfg.get("start_date") else None
    if start and day < start:
        return False
    if kind == "daily":
        return True
    if kind == "interval":
        days = int(cfg.get("days") or 3)
        if start:
            return (day - start).days % days == 0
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


async def generate_occurrence(template: dict, day: _date) -> int | None:
    ds = day.isoformat()
    if not _matches(template, day) or await db.has_task_for_template(template["id"], ds):
        return None
    assignee = await _pick_assignee(template, ds)
    return await db.create_task_instance(template, ds, assignee) if assignee else None


async def generate_for_date(date_str: str) -> int:
    """Generate due tasks while respecting deleted occurrences."""
    created = 0
    day = _date.fromisoformat(date_str)
    for template in await db.get_templates(active_only=True):
        try:
            if await generate_occurrence(template, day):
                if not json.loads(template.get("config") or "{}").get("start_date"):
                    await db.update_template(template["id"], last_run_date=date_str)
                created += 1
        except Exception:
            log.exception("Could not generate template %s", template["id"])
    return created


async def ensure_recurring_range(template: dict, start: _date, length: int) -> list[int]:
    created = []
    for offset in range(length):
        if task_id := await generate_occurrence(template, start + timedelta(days=offset)):
            created.append(task_id)
    return created
