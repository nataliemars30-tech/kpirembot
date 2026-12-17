"""Small shared formatters for Telegram notification templates."""
from datetime import date
from html import escape

from app.utils import today

MONTHS = ("янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек")


def when(day, clock):
    clock = (clock or "")[:5]
    try:
        value = date.fromisoformat(day)
    except (ValueError, TypeError):
        return escape(clock or "Время уточняется")
    if day == today():
        return escape(clock or "Сегодня")
    short = f"{value.day} {MONTHS[value.month - 1]}"
    return f"{short} в {escape(clock)}" if clock else short


def notification(heading, subject, detail):
    return f"<b>{escape(heading)}</b>\n\n<b>{escape(str(subject))}</b>\n<i>{detail}</i>"
