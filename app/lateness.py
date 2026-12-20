"""Monthly attendance ledger derived from scheduled shifts and opening receipts."""
from datetime import date, timedelta
from html import escape

from app import db
from app.roster import NAMES, name_key
from app.utils import fmt_money, today


def calculate(scheduled_days, receipts):
    light_count = heavy_count = streak_count = total_count = 0
    previous_day = None
    block_late = False
    events = {}
    for day in sorted(set(scheduled_days)):
        if previous_day is not None and date.fromisoformat(day) - date.fromisoformat(previous_day) > timedelta(days=1):
            if not block_late:
                streak_count = 0
            block_late = False
        previous_day = day
        category = receipts.get(day)
        # Historical medium was an opening after 10:15.
        if category == "medium":
            category = "heavy"
        if category not in ("light", "heavy"):
            continue
        first_in_block = not block_late
        if first_in_block:
            streak_count += 1
            block_late = True
        light_count += category == "light"
        heavy_count += category == "heavy"
        total_count += 1
        fine = max(
            1500 if total_count == 4 else 0,
            5000 if total_count >= 6 and not any(e["fine_rub"] >= 5000 for e in events.values()) else 0,
            3000 if category == "heavy" and heavy_count == 4 else 0,
            1500 if first_in_block and streak_count in (3, 4) else 0,
        )
        events[day] = {"category": category, "fine_rub": fine}
    if not block_late:
        streak_count = 0
    return dict(light_count=light_count, heavy_count=heavy_count, streak_count=streak_count,
                total_count=total_count, fine_rub=sum(event["fine_rub"] for event in events.values()),
                events=events)


async def monthly(employee, month, *, through=None):
    start = date.fromisoformat(month + "-01")
    next_month = (start + timedelta(days=32)).replace(day=1)
    end = min(next_month - timedelta(days=1), date.fromisoformat(through or today()))
    if end < start or not employee:
        return calculate([], {})
    roster = await db.roster_for_range(start, end, [employee])
    name = NAMES.get(name_key(employee["name"]), employee["name"])
    scheduled = [day for day, staff in roster.items() if any(worker["name"] == name for worker in staff)]
    shifts = await db.get_month_shifts(employee["id"], month)
    receipts = {}
    for shift in shifts:
        if shift.get("open_receipt_photo"):
            category = shift["late_type"]
            if category == "no_show" and (shift.get("receipt_time") or "") > "11:00":
                category = "heavy"
            receipts[shift["date"]] = category
    return calculate(scheduled, receipts)


def format_summary(summary):
    return (f"1-я категория: {summary['light_count']} · 2-я категория: {summary['heavy_count']}\n"
            f"Серия по графику: {summary['streak_count']} · Штрафы: {fmt_money(summary['fine_rub'])}")


async def team_report(month):
    lines = ["⏰ <b>Опоздания и штрафы за месяц</b>"]
    for employee in await db.get_florists():
        lines.append(f"<b>{escape(employee['name'])}</b>\n{format_summary(await monthly(employee, month))}")
    return "\n\n".join(lines)
