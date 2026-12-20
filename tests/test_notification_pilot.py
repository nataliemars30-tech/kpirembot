import os
from contextlib import ExitStack
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from httpx import ASGITransport, AsyncClient

os.environ.update(BOT_TOKEN="123:test-token", DATABASE_URL="postgresql://test:test@localhost/test")

from app.bot import notification_pilot as pilot
from app.main import build_bot_app
from app.web import api
from app.web.auth import WebAppUser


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

    async def test_ten_attempts_one_escalation_and_stop(self):
        with patch.object(pilot, "is_director", AsyncMock(return_value=True)), patch.object(
            pilot.asyncio, "get_running_loop", return_value=self.clock):
            await pilot.start(self.update, self.context)
            session = self.app.bot_data[pilot.SESSIONS][70]
            for step in range(15, 166, 15):
                self.elapsed = 100 + step
                await pilot._deliver(self.app, 70, session)
            messages = [call.args[1] for call in self.app.bot.send_message.await_args_list]
            self.assertEqual(len(messages), 12)
            self.assertIn("13:15", messages[-2])
            self.assertIn("Алерт директору", messages[-2])
            self.assertIn("Директор уведомлён", messages[-1])
            self.assertTrue(all(call.kwargs["parse_mode"] == "HTML" for call in self.app.bot.send_message.await_args_list))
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
            await pilot.callback(self.update, self.context)
            self.assertTrue(session.snapshot()["done"])
            self.assertEqual(self.app.bot.send_message.await_count, 2)
            chat_id, message = self.app.bot.send_message.await_args.args
            self.assertEqual(chat_id, 70)
            self.assertIn("<b>Тест · ТОП-18</b>", message)
            self.assertIn("Задача выполнена", message)
            self.assertNotIn("<i>", message)
            self.assertIn("Задача выполнена", self.query.edit_message_text.await_args.args[0])
            self.assertNotIn("<i>", self.query.edit_message_text.await_args.args[0])
            self.assertEqual(self.query.edit_message_text.await_args.kwargs["parse_mode"], "HTML")

    async def test_miniapp_shares_state_only_with_the_director_who_started_the_test(self):
        session = pilot.Pilot(100, "test-token")
        ds = session.snapshot()["date"]
        self.app.bot_data[pilot.SESSIONS] = {70: session}
        web = api.create_app(self.app)
        telegram_id = 70
        role = "director"
        web.dependency_overrides[api.current_user] = lambda: WebAppUser(id=telegram_id)
        async with AsyncClient(transport=ASGITransport(app=web), base_url="http://test") as client:
            with ExitStack() as patches:
                patches.enter_context(patch.object(api.db, "get_user", AsyncMock(
                    side_effect=lambda uid: {"id": uid + 100, "role": role}
                )))
                for name, result in (("get_day_tasks", []), ("get_points_stats", {"total": 0}),
                                     ("get_standards_stats", {}), ("get_scheduled_florists", []), ("get_orders", []), ("get_shift_summaries", [])):
                    patches.enter_context(patch.object(api.db, name, AsyncMock(return_value=result)))
                day = await client.get("/api/tasks", params={"date": ds})
                self.assertEqual(day.status_code, 200)
                self.assertEqual(day.json()["notification_test"], session.snapshot())
                self.assertEqual(day.json()["day_tasks"], [])
                self.assertEqual(day.json()["briefing"]["open_count"], 0)

                for tg_id, actor_role, token in (
                    (71, "director", session.token), (70, "florist", session.token),
                    (70, "director", "old-token"),
                ):
                    telegram_id, role = tg_id, actor_role
                    result = await client.post("/api/notification-test/complete", json={"token": token})
                    self.assertEqual(result.status_code, 404)
                    if telegram_id != 70 or role != "director":
                        day = await client.get("/api/tasks", params={"date": ds})
                        self.assertNotIn("notification_test", day.json())
                self.assertFalse(session.completed)

                self.query.data = f"renpilot:{session.token}:done"
                with patch.object(pilot, "is_director", AsyncMock(return_value=True)):
                    await pilot.callback(self.update, self.context)
                day = await client.get("/api/tasks", params={"date": ds})
                self.assertTrue(day.json()["notification_test"]["done"])
                self.assertEqual(day.json()["briefing"]["rating"], 0)

                for _ in range(2):
                    result = await client.post("/api/notification-test/complete", json={"token": session.token})
                    self.assertEqual(result.status_code, 200)
                    self.assertTrue(result.json()["done"])

                self.app.bot.send_message.assert_awaited_once()
                fresh = pilot.Pilot(100, "fresh")
                self.app.bot_data[pilot.SESSIONS][70] = fresh
                result = await client.post("/api/notification-test/complete", json={"token": fresh.token})
                self.assertEqual(result.status_code, 200)
                self.assertTrue(fresh.completed)
                self.assertEqual(self.app.bot.send_message.await_count, 2)

    async def test_application_registers_pilot(self):
        app = build_bot_app()
        matching = [h for group in app.handlers.values() for h in group
                    if getattr(h, "callback", None) is pilot.start]
        self.assertEqual(len(matching), 1)
