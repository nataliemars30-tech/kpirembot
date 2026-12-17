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
