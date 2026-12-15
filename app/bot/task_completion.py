"""Telegram feedback for the single successful task-completion transition."""
import logging

from app import db
from app.bot.keyboards import rating_kb

log = logging.getLogger(__name__)


async def notify_completion(bot, task, *, update_original=False, photo=None):
    try:
        florist = await db.get_user_by_id(task["assigned_to"]) if task.get("assigned_to") else None
        director = await db.get_director()
    except Exception:
        log.exception("Could not read notification recipients for task %s", task["id"])
        return

    title = task.get("title") or "Задача"
    if update_original and florist and task.get("florist_msg_id"):
        try:
            await bot.edit_message_text(
                chat_id=florist["telegram_id"], message_id=task["florist_msg_id"],
                text=f"✅ {title} — выполнено!", reply_markup=None,
            )
        except Exception:
            log.warning("Could not update Telegram message for task %s", task["id"])
    if not director:
        return
    text = f"✅ Задача выполнена\n{title}\nИсполнитель: {florist['name'] if florist else '—'}"
    try:
        if photo:
            await bot.send_photo(director["telegram_id"], photo=photo, caption=text[:1024],
                                 reply_markup=rating_kb(task["id"]))
        else:
            await bot.send_message(director["telegram_id"], text[:4096],
                                   reply_markup=rating_kb(task["id"]))
    except Exception:
        log.warning("Could not notify director for task %s", task["id"])
