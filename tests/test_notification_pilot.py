import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.update(BOT_TOKEN="123:test-token", DATABASE_URL="postgresql://test:test@localhost/test")

from app.bot import notification_pilot as pilot
from app.main import build_bot_app


class NotificationPilotTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = SimpleNamespace(bot_data={}, bot=SimpleNamespace(send_message=AsyncMock()))
        self.context = SimpleNamespace(application=self.app)
        self.query = SimpleNamespace(data="", answer=AsyncMock(), edit_message_text=AsyncMock())
        self.update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=70, type="private"), effective_user=SimpleNamespace(id=70),
            effective_message=SimpleNamespace(reply_text=AsyncMock()), callback_query=self.query)
        self.clock = SimpleNamespace(time=lambda: self.elapsed)
        self.elapsed = 100
        self.scheduled = []
        self.schedule_patch = patch.object(pilot, "_schedule", side_effect=lambda *args: self.scheduled.append(args[-1]))
        self.schedule_patch.start()
        self.addCleanup(self.schedule_patch.stop)

    async def test_private_director_only_and_same_chat(self):
        with patch.object(pilot, "is_director", AsyncMock(return_value=False)):
            await pilot.start(self.update, self.context)
        self.app.bot.send_message.assert_not_called()
        self.update.effective_chat.type = "group"
        with patch.object(pilot, "is_director", AsyncMock(return_value=True)):
            await pilot.start(self.update, self.context)
        self.app.bot.send_message.assert_not_called()
        self.update.effective_chat.type = "private"
        with patch.object(pilot, "is_director", AsyncMock(return_value=True)):
            await pilot.start(self.update, self.context)
        self.assertEqual(self.app.bot.send_message.await_args.args[0], 70)

    async def test_four_attempts_one_escalation_and_stop(self):
        with patch.object(pilot, "is_director", AsyncMock(return_value=True)), patch.object(
            pilot.asyncio, "get_running_loop", return_value=self.clock):
            await pilot.start(self.update, self.context)
            session = self.app.bot_data[pilot.SESSIONS][70]
            for step in (5, 10, 15, 20, 25):
                self.elapsed = 100 + step
                await pilot._deliver(self.app, 70, session)
            messages = [call.args[1] for call in self.app.bot.send_message.await_args_list]
            self.assertEqual(len(messages), 5)
            self.assertIn("11:20", messages[-1])
            self.assertIn("Директору", messages[-1])
            await pilot.stop(self.update, self.context)
            self.assertNotIn(70, self.app.bot_data[pilot.SESSIONS])

    async def test_work_timer_and_completion(self):
        with patch.object(pilot, "is_director", AsyncMock(return_value=True)), patch.object(
            pilot.asyncio, "get_running_loop", return_value=self.clock):
            await pilot.start(self.update, self.context)
            session = self.app.bot_data[pilot.SESSIONS][70]
            self.elapsed = 107
            self.query.data = f"renpilot:{session.token}:work"
            await pilot.callback(self.update, self.context)
            self.assertIn("11:22", self.query.edit_message_text.await_args.args[0])
            self.query.data = f"renpilot:{session.token}:done"
            await pilot.callback(self.update, self.context)
            self.elapsed = 122
            await pilot._deliver(self.app, 70, session)
            self.app.bot.send_message.assert_awaited_once()

    async def test_application_registers_pilot(self):
        app = build_bot_app()
        matching = [h for group in app.handlers.values() for h in group
                    if getattr(h, "callback", None) is pilot.start]
        self.assertEqual(len(matching), 1)
