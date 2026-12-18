"""Today’s Telegram list and its own compact controls."""
from datetime import date, datetime, timedelta
from html import escape

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from app.bot.task_completion import DONE_STATUSES
from app.kpi import TASK_LABELS

TRANSFER_DRAFT = "task_list_transfer"
TRANSFER_STATUSES = ("pending", "in_hour")
URGENCY = {"today": "❗ Сегодня", "important": "📌 Важно", "window": "🌿 Окно"}


def is_order_assembly(task):
    return any(task.get(key) == "order_assembly" for key in ("type", "kind", "category")) or bool(
        task.get("order_id") and task.get("kind") != "order_approval")


def count_label(count):
    word = "раз" if 11 <= count % 100 <= 14 or count % 10 not in (2, 3, 4) else "раза"
    return f"{count} {word}"


def format_task(number, task, day, origin):
    urgency = task.get("urgency") or {"hard": "today", "light": "window"}.get(task.get("difficulty"), "important")
    clock = task.get("scheduled_time") or ""
    if not clock:
        clock = "В течение дня"
    elif urgency == "window" and task.get("duration_min"):
        start = datetime.strptime(clock[:5], "%H:%M")
        clock = f"{clock[:5]}–{start + timedelta(minutes=task['duration_min']):%H:%M}"
    detail = [URGENCY.get(urgency, URGENCY["important"])]
    if origin:
        age = (date.fromisoformat(day) - date.fromisoformat(origin["original_day"])).days
        age_label = "Вчерашняя" if age == 1 else f"{age} дн. назад" if age > 1 else "Перенесена"
        created = origin.get("created_day")
        creation = f"создана {created:%d.%m}" if created else "дата создания неизвестна"
        detail.append(f"{age_label} ({creation}, перенесена {count_label(task.get('carried') or 0)})")
    if task["status"] in DONE_STATUSES:
        detail.append("Готово")
    title = (task.get("title") or TASK_LABELS.get(task["type"], "Задача"))[:300]
    return f"<b>{number}. {escape(clock)} · {escape(title)}</b>\n<i>{escape(' · '.join(detail))}</i>"


def controls(number, task, *, can_finish, can_transfer):
    buttons = []
    suffix = f"{task['id']}:{task['date']}"
    if can_finish:
        buttons.append(InlineKeyboardButton(f"{number}. Готово", callback_data=f"tasklist:done:{suffix}"))
    if can_transfer:
        buttons.append(InlineKeyboardButton(f"{number}. Перенести", callback_data=f"tasklist:move:{suffix}"))
    return InlineKeyboardMarkup([buttons]) if buttons else None
