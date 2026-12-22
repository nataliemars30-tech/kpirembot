"""Генератор задач-стандартов из шаблонов повторений (5S)."""
import json
import logging
from datetime import date as _date, timedelta

from app import db

log = logging.getLogger(__name__)

WEEKDAY_NAMES = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


def repeat_times(value):
    """Validate explicitly supplied occurrence times without guessing a clock."""
    if not isinstance(value, list) or not 2 <= len(value) <= 6:
        raise ValueError("Укажите от 2 до 6 проверок за день")
    if any(not isinstance(clock, str) or len(clock) != 5 or clock[2] != ':'
           or not clock[:2].isdigit() or not clock[3:].isdigit()
           or not 0 <= int(clock[:2]) < 24 or not 0 <= int(clock[3:]) < 60 for clock in value):
        raise ValueError("Укажите время каждой проверки в формате ЧЧ:ММ")
    if len(set(value)) != len(value):
        raise ValueError("Время проверок не должно повторяться")
    return sorted(value)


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
    clocks = ', '.join(cfg['times']) if cfg.get('times') else t.get('scheduled_time', '12:00')
    return f"{sched} · в {clocks} · {t.get('points', 1)} б."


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


async def generate_occurrences(template: dict, day: _date) -> list[int]:
    ds = day.isoformat()
    if not _matches(template, day):
        return []
    cfg = json.loads(template.get('config') or '{}')
    slots = repeat_times(cfg['times']) if 'times' in cfg else [None]
    missing = []
    for slot in slots:
        exists = (await db.has_task_for_template(template['id'], ds, slot) if slot is not None
                  else await db.has_task_for_template(template['id'], ds))
        if not exists:
            missing.append(slot)
    if not missing:
        return []
    assignee = await _pick_assignee(template, ds)
    if not assignee:
        return []
    created = []
    for slot in missing:
        occurrence = dict(template, scheduled_time=slot, _occurrence_slot=slot) if slot is not None else template
        if task_id := await db.create_task_instance(occurrence, ds, assignee):
            created.append(task_id)
    return created


async def generate_occurrence(template: dict, day: _date) -> int | None:
    created = await generate_occurrences(template, day)
    return created[0] if created else None


async def generate_for_date(date_str: str) -> int:
    """Generate due tasks while respecting deleted occurrences."""
    created = 0
    day = _date.fromisoformat(date_str)
    for template in await db.get_templates(active_only=True):
        try:
            instances = await generate_occurrences(template, day)
            if instances:
                if not json.loads(template.get("config") or "{}").get("start_date"):
                    await db.update_template(template["id"], last_run_date=date_str)
                created += len(instances)
        except Exception:
            log.exception("Could not generate template %s", template["id"])
    return created


async def ensure_recurring_range(template: dict, start: _date, length: int) -> list[int]:
    created = []
    for offset in range(length):
        created.extend(await generate_occurrences(template, start + timedelta(days=offset)))
    return created
