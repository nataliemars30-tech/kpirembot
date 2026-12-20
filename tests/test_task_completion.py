import os
import unittest
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("BOT_TOKEN", "123456:local-check")
os.environ.setdefault("DATABASE_URL", "postgresql://localhost/ren_test")

from app.bot import task_completion
from app.utils import MSK


@asynccontextmanager
async def transaction():
    yield


class TaskCompletionTest(unittest.IsolatedAsyncioTestCase):
    async def test_in_work_preserves_photo_and_reminder_buttons(self):
        from app.bot import handlers, keyboards

        task = dict(id=19, title="Проверка", date=handlers.today(), status="pending", assigned_to=2)
        actor = dict(id=2, name="Арсен", active=1)
        message = SimpleNamespace(reply_markup=keyboards.custom_task_kb(19, require_photo=True),
                                  edit_text=AsyncMock(), photo=[])
        query = SimpleNamespace(data="mtask_ack:19", message=message, answer=AsyncMock(),
                                from_user=SimpleNamespace(id=102))
        with patch.multiple(handlers.db, get_user=AsyncMock(return_value=actor),
                            get_task=AsyncMock(return_value=task), update_task=AsyncMock(return_value=19)), \
             patch.object(handlers, "send_to_director", AsyncMock()):
            await handlers.callback_handler(SimpleNamespace(callback_query=query), SimpleNamespace(bot=object()))
        query.answer.assert_awaited_once()
        keyboard = message.edit_text.await_args.kwargs["reply_markup"]
        actions = {button.callback_data for row in keyboard.inline_keyboard for button in row}
        self.assertIn("mtask_done_photo:19", actions)
        self.assertIn("mtask_snooze:15:19", actions)
        self.assertNotIn("mtask_ack:19", actions)

    def test_timeout_keeps_todays_task_actionable_until_rollover(self):
        task = dict(status="missed", date="2026-12-19")
        with patch.object(task_completion, "today", return_value="2026-12-19"):
            self.assertTrue(task_completion.can_complete(task))
            self.assertFalse(task_completion.can_complete(dict(task, rollover_missed=True)))
            self.assertFalse(task_completion.can_complete(dict(task, date="2026-12-18")))

    async def test_saved_transition_queues_one_notification(self):
        task = dict(id=19, title="Проверка", date="2026-12-19", status="pending", assigned_to=2)
        actor = dict(id=2, name="Арсен")
        db_conn = SimpleNamespace(transaction=transaction, execute=AsyncMock(), fetchrow=AsyncMock(
            side_effect=[dict(id=19, title="Проверка", type="custom"), None]))
        @asynccontextmanager
        async def acquire():
            yield db_conn
        with patch.object(task_completion.db, "pool", return_value=SimpleNamespace(acquire=acquire)):
            self.assertTrue(await task_completion.complete(task, actor))
            self.assertFalse(await task_completion.complete(task, actor))
        db_conn.execute.assert_awaited_once()
        self.assertIn("task_completion_delivery", db_conn.execute.await_args.args[0])
        self.assertIn("Арсен", db_conn.execute.await_args.args)
        self.assertIs(db_conn.execute.await_args.args[6], True)

    async def test_notification_escapes_text_and_retries_after_telegram_error(self):
        row = dict(task_id=19, title="<Проверка>", actor_name="Арсен & команда",
                   completed_at=MSK.localize(datetime(2026, 12, 19, 12)), photo_id=None, rating_buttons=False)
        db_conn = SimpleNamespace(transaction=transaction, execute=AsyncMock(), fetch=AsyncMock(return_value=[row]))
        @asynccontextmanager
        async def acquire():
            yield db_conn
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=[RuntimeError("test"), SimpleNamespace(message_id=7)]))
        with patch.multiple(task_completion.db, pool=lambda: SimpleNamespace(acquire=acquire),
                            get_director=AsyncMock(return_value={"telegram_id": 101})):
            with self.assertLogs("app.bot.task_completion", level="ERROR"):
                await task_completion.deliver(bot)
            self.assertIn("retry_after", db_conn.execute.await_args.args[0])
            await task_completion.deliver(bot)
        call = bot.send_message.await_args
        self.assertEqual(call.args[0], 101)
        self.assertEqual(call.kwargs["parse_mode"], "HTML")
        self.assertIn("&lt;Проверка&gt;", call.args[1])
        self.assertNotIn("2026-12-19", call.args[1])
        self.assertIn("delivered_at", db_conn.execute.await_args.args[0])


    async def test_completion_delivery_prompts_director_for_rating(self):
        row = dict(task_id=19, title="Проверка", actor_name="Арсен",
                   completed_at=MSK.localize(datetime(2026, 12, 19, 12)), photo_id=None, rating_buttons=True)
        conn = SimpleNamespace(transaction=transaction, execute=AsyncMock(), fetch=AsyncMock(return_value=[row]))
        @asynccontextmanager
        async def acquire():
            yield conn
        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=7)))
        with patch.multiple(task_completion.db, pool=lambda: SimpleNamespace(acquire=acquire),
                            get_director=AsyncMock(return_value={"telegram_id":101})):
            await task_completion.deliver(bot)
        call = bot.send_message.await_args
        self.assertEqual(call.args[0],101)
        self.assertIn("Оцените выполнение задачи",call.args[1])
        self.assertEqual(call.kwargs["parse_mode"],"HTML")
        buttons = call.kwargs["reply_markup"].inline_keyboard[0]
        self.assertEqual([button.callback_data for button in buttons],["rate:0:19","rate:1:19","rate:2:19"])
        self.assertTrue(any("director_msg_id" in item.args[0] for item in conn.execute.await_args_list))
