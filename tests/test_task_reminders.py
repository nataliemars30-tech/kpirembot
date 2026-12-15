import os
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("BOT_TOKEN", "123:test-token")
os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost/test")

from app.bot import handlers, scheduler
from app.bot.task_reminders import reminder_state
from app.utils import MSK


class SchedulerNotificationsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.start = MSK.localize(datetime(2026, 12, 14, 11))
        self.now = self.start
        self.task = {
            "id": 42, "title": "ТОП-18", "assigned_to": 7, "type": "standard",
            "status": "pending", "date": "2026-12-14", "scheduled_time": "11:00",
            "duration_min": 15, "reminder_state": None,
        }
        self.florist = {"id": 7, "telegram_id": 101, "name": "Флорист"}
        self.director = {"id": 8, "telegram_id": 202, "name": "Директор"}
        self.events = []
        self.fail_once = False
        self.app = SimpleNamespace(bot=SimpleNamespace(send_message=self.send_message))
        patches = ExitStack()
        self.addCleanup(patches.close)
        bindings = {
            "get_custom_reminder_tasks": AsyncMock(side_effect=self.due_tasks),
            "get_user_by_id": AsyncMock(return_value=self.florist),
            "get_director": AsyncMock(return_value=self.director),
            "get_user": AsyncMock(return_value=self.florist),
            "get_task": AsyncMock(side_effect=lambda _: self.task.copy()),
            "update_task": AsyncMock(side_effect=lambda _, **values: self.task.update(values)),
            "change_task_reminder": AsyncMock(side_effect=self.change_state),
        }
        for name, mock in bindings.items():
            patches.enter_context(patch.object(scheduler.db, name, mock))
        patches.enter_context(patch.object(scheduler, "now_msk", lambda: self.now))
        patches.enter_context(patch.object(handlers, "datetime", SimpleNamespace(
            now=lambda _: self.now, fromisoformat=datetime.fromisoformat)))

    def due_tasks(self, day, time, now):
        data = reminder_state(self.task)
        due = data.get("due")
        initial = not data and self.task["date"] == day and time >= self.task["scheduled_time"]
        return [self.task.copy()] if self.task["status"] == "pending" and (initial or due and due <= now) else []

    def change_state(self, old, state):
        if self.task["status"] != "pending" or self.task["reminder_state"] != old.get("reminder_state"):
            return False
        self.task["reminder_state"] = state
        return True

    async def send_message(self, chat, text, **kwargs):
        if self.fail_once:
            self.fail_once = False
            raise RuntimeError("test: delivery failed")
        markup = kwargs.get("reply_markup")
        buttons = {b.text for row in markup.inline_keyboard for b in row} if markup else set()
        self.events.append((self.now.strftime("%H:%M"), chat, text, buttons))
        return SimpleNamespace(message_id=len(self.events))

    async def tick(self, minute):
        self.now = self.start + timedelta(minutes=minute)
        await scheduler.job_custom_tasks(self.app)

    async def press(self, callback, minute):
        self.now = self.start + timedelta(minutes=minute)
        message = SimpleNamespace(photo=None, edit_text=AsyncMock(), reply_text=AsyncMock())
        query = SimpleNamespace(answer=AsyncMock(), data=callback, message=message,
                                from_user=SimpleNamespace(id=self.florist["telegram_id"]))
        await handlers.callback_handler(SimpleNamespace(callback_query=query),
                                        SimpleNamespace(bot=self.app.bot, user_data={}))
        return message

    def times(self, recipient):
        return [time for time, chat, _, _ in self.events if chat == recipient]

    async def test_four_messages_and_only_one_escalation(self):
        for minute in range(0, 61):
            await self.tick(minute)
        self.assertEqual(self.times(101), ["11:00", "11:05", "11:10", "11:15"])
        self.assertEqual(self.times(202), ["11:20"])
        self.assertIn("ТОП-18", self.events[-1][2])

    async def test_snooze_stops_series_and_consumes_total_budget(self):
        await self.tick(0)
        message = await self.press("mtask_snooze:30:42", 2)
        self.assertIn("11:32", message.edit_text.await_args.args[0])
        await self.press("mtask_snooze:15:42", 3)
        for minute in (5, 10, 15, 20, 31, 32):
            await self.tick(minute)
        self.assertEqual(self.times(101), ["11:00", "11:32"])
        self.assertIn("Прошло 30 мин", self.events[-1][2])
        self.assertNotIn("Отложить на 15 мин", self.events[-1][3])

    async def test_work_uses_duration_and_keeps_completion_button(self):
        await self.tick(0)
        message = await self.press("mtask_work:42", 7)
        markup = message.edit_text.await_args.kwargs["reply_markup"]
        self.assertIn("✅ Выполнено", {button.text for row in markup.inline_keyboard for button in row})
        await self.press("mtask_work:42", 8)
        for minute in (8, 10, 15, 20, 21, 22):
            await self.tick(minute)
        self.assertEqual(self.times(101), ["11:00", "11:22"])
        self.assertIn("Плановое время работы истекло", self.events[-1][2])
        self.task["status"] = "done"
        await self.tick(30)
        self.assertEqual(self.times(101), ["11:00", "11:22"])

    async def test_only_one_director_alert_even_after_snooze_and_new_series(self):
        self.task["duration_min"] = 45
        for minute in (0, 5, 10, 15, 20):
            await self.tick(minute)
        await self.press("mtask_snooze:30:42", 21)
        await self.tick(51)
        await self.press("mtask_snooze:30:42", 52)
        for minute in (82, 87, 92, 97, 102, 110):
            await self.tick(minute)
        self.assertEqual(self.times(202), ["11:20"])
        self.assertEqual(reminder_state(self.task)["snooze_minutes"], 60)
        self.assertEqual(reminder_state(self.task)["phase"], "escalated")

    async def test_failed_send_can_be_retried_without_using_attempt(self):
        self.fail_once = True
        with self.assertLogs("app.bot.scheduler", "ERROR"):
            await self.tick(0)
        self.assertIsNone(self.task["reminder_state"])
        await self.tick(1)
        self.assertEqual(reminder_state(self.task)["count"], 1)
        self.assertEqual(self.times(101), ["11:01"])
