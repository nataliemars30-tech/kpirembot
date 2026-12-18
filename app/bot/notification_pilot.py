"""Private, accelerated reminder rehearsal in the director's chat."""
import asyncio
import json
import logging
import secrets
from datetime import datetime, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.error import TelegramError

from app.bot.message_style import notification
from app.bot.handlers import is_director
from app.bot.task_reminders import LIMIT, answer_reminder, next_delivery, snooze_choices
from app.config import PUBLIC_URL
from app.utils import MSK

log = logging.getLogger(__name__)
SESSIONS = "private_notification_pilots"
TITLE = "Тест · ТОП-18"


class Pilot:
    def __init__(self, elapsed, token):
        self.reference = MSK.localize(datetime.combine(datetime.now(MSK).date(), datetime.min.time()))
        self.reference += timedelta(hours=11)
        self.started = elapsed
        self.token = token
        self.timer = None
        self.completed = False
        self.task = {"duration_min": 15}

    def now(self, elapsed):
        return self.reference + timedelta(minutes=max(0, elapsed - self.started))

    def cancel_timer(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None

    def keyboard(self):
        times = [InlineKeyboardButton(f"⏱ {n}м", callback_data=f"renpilot:{self.token}:{n}")
                 for n in snooze_choices(self.task)]
        rows = [times[i:i + 3] for i in range(0, len(times), 3)]
        state = self.task.get("reminder_state") or "{}"
        actions = [InlineKeyboardButton("✅ Готово", callback_data=f"renpilot:{self.token}:done")]
        if not json.loads(state).get("started_at"):
            actions.insert(0, InlineKeyboardButton("▶️ В работе", callback_data=f"renpilot:{self.token}:work"))
        rows.insert(0, actions)
        return InlineKeyboardMarkup([row for row in rows if row])

    def snapshot(self):
        return {
            "token": self.token,
            "title": TITLE,
            "date": self.reference.date().isoformat(),
            "scheduled_time": self.reference.strftime("%H:%M"),
            "duration_min": self.task["duration_min"],
            "done": self.completed,
        }


def get_pilot(app, chat_id):
    return app.bot_data.get(SESSIONS, {}).get(chat_id) if app else None


async def complete(app, chat_id, pilot):
    if get_pilot(app, chat_id) is not pilot or pilot.completed:
        return
    pilot.completed = True
    pilot.cancel_timer()
    markup = None
    if PUBLIC_URL.startswith("https://"):
        markup = InlineKeyboardMarkup([[
            InlineKeyboardButton("📱 Mini App", web_app=WebAppInfo(url=PUBLIC_URL))
        ]])
    try:
        await app.bot.send_message(
            chat_id, notification("✅ Тест завершён", TITLE, "Задача выполнена"), parse_mode="HTML",
            reply_markup=markup,
        )
    except TelegramError:
        log.exception("Could not send director's test completion message")


async def _director_chat(update):
    chat, user = update.effective_chat, update.effective_user
    return bool(chat and user and chat.type == "private" and chat.id == user.id
                and await is_director(user.id))


def _schedule(app, chat_id, pilot, state):
    pilot.cancel_timer()
    if not state.get("due"):
        return
    loop = asyncio.get_running_loop()
    delay = max(0, (datetime.fromisoformat(state["due"]) - pilot.now(loop.time())).total_seconds() / 60)

    def wake():
        if app.running and app.bot_data.get(SESSIONS, {}).get(chat_id) is pilot:
            app.create_task(_deliver(app, chat_id, pilot))

    pilot.timer = loop.call_later(delay + 0.05, wake)


async def _deliver(app, chat_id, pilot):
    if get_pilot(app, chat_id) is not pilot or pilot.completed:
        return
    now = pilot.now(asyncio.get_running_loop().time())
    delivery = next_delivery(pilot.task, now)
    if delivery is None:
        _schedule(app, chat_id, pilot, json.loads(pilot.task.get("reminder_state") or "{}"))
        return
    kind, state = delivery
    pilot.task["reminder_state"] = json.dumps(state)
    _schedule(app, chat_id, pilot, state)
    if kind in {"stop", "director"}:
        return
    escalated = state.get("count") == LIMIT
    if escalated:
        state = {**state, "phase": "escalated", "due": None, "alerted": True}
        pilot.task["reminder_state"] = json.dumps(state)
        pilot.cancel_timer()
    heading = {
        "initial": "Новая задача",
        "retry": "Напоминание",
        "snoozed": f"Прошло {state.get('last_snooze', 0)} мин",
        "work_finished": "Плановое время работы истекло",
    }[kind]
    await app.bot.send_message(chat_id, notification(f"🔔 Тест · {heading}", TITLE, f"{now:%H:%M} · 15 мин"), parse_mode="HTML",
                               reply_markup=pilot.keyboard())
    if escalated:
        await app.bot.send_message(
            chat_id, notification("🚨 Тест · Алерт директору", TITLE, f"{now:%H:%M} · 10 уведомлений без ответа"),
            parse_mode="HTML")
        await app.bot.send_message(
            chat_id, notification("⚠️ Тест · Директор уведомлён", TITLE, "Нет реакции на 10 уведомлений"),
            parse_mode="HTML")



async def start(update, context):
    if not await _director_chat(update):
        return
    chat_id = update.effective_chat.id
    sessions = context.application.bot_data.setdefault(SESSIONS, {})
    if prior := sessions.pop(chat_id, None):
        prior.cancel_timer()
    await update.effective_message.reply_text(
        "🧪 <b>Проверка уведомлений</b>\n<i>Тест только в этом чате. 1 секунда = 1 минута по сценарию. "
        "Карточка теста появится во вкладке «День» в Mini App. "
        "Чтобы остановить тест, отправь /stop_test_notifications.</i>", parse_mode="HTML")
    pilot = Pilot(asyncio.get_running_loop().time(), secrets.token_hex(4))
    sessions[chat_id] = pilot
    await _deliver(context.application, chat_id, pilot)


async def stop(update, context):
    if not await _director_chat(update):
        return
    if pilot := context.application.bot_data.get(SESSIONS, {}).pop(update.effective_chat.id, None):
        pilot.cancel_timer()
    await update.effective_message.reply_text("⏹ <b>Тест остановлен.</b>", parse_mode="HTML")


async def callback(update, context, *, acknowledged=False):
    query = update.callback_query
    if not acknowledged:
        await query.answer()
    if not await _director_chat(update):
        await update.effective_message.reply_text("<i>Действие недоступно.</i>", parse_mode="HTML")
        return
    _, token, action = query.data.split(":")
    chat_id = update.effective_chat.id
    pilot = get_pilot(context.application, chat_id)
    if not pilot or pilot.token != token or pilot.completed:
        await update.effective_message.reply_text("<i>Эта проверка завершилась.</i>", parse_mode="HTML")
        return
    if action == "done":
        await complete(context.application, chat_id, pilot)
        await query.edit_message_text(notification("✅ Тест завершён", TITLE, "Задача выполнена"), parse_mode="HTML")
        return
    now = pilot.now(asyncio.get_running_loop().time())
    state = answer_reminder(pilot.task, "work" if action == "work" else "snooze",
                            now, int(action) if action.isdecimal() else None)
    if not state:
        await update.effective_message.reply_text("<i>Это действие сейчас недоступно.</i>", parse_mode="HTML")
        return
    pilot.task["reminder_state"] = json.dumps(state)
    _schedule(context.application, chat_id, pilot, state)
    due = datetime.fromisoformat(state["due"])
    text = "В работе" if action == "work" else "Отложено"
    await query.edit_message_text(notification(f"⏱ Тест · {text}", TITLE, f"Напомню в {due:%H:%M}"), parse_mode="HTML",
                                  reply_markup=pilot.keyboard())
