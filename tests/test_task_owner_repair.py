import os
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

os.environ.setdefault("BOT_TOKEN", "123:test")
os.environ.setdefault("DATABASE_URL", "postgresql://localhost/test")

from app.task_owner_repair import repair_task_owner
from app.utils import today


@asynccontextmanager
async def transaction():
    yield


class RepairTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.old = {"id": 3, "name": "Катя", "active": 0, "role": "florist", "telegram_id": 200}
        self.new = {"id": 8, "name": "Кристина", "active": 1, "role": "florist", "telegram_id": 201}
        self.task = {"id": 19, "title": "Проверка", "assigned_to": 3, "date": today(), "status": "missed"}
        self.conn = SimpleNamespace(transaction=Mock(side_effect=lambda **_: transaction()),
                                    fetch=AsyncMock(return_value=[self.old, self.new]),
                                    fetchrow=AsyncMock(return_value=self.task), execute=AsyncMock())

    async def test_preview_makes_no_write(self):
        result = await repair_task_owner(self.conn, 19, 3, 8, 201)
        self.assertFalse(result["applied"])
        self.assertEqual(result["to_profile"], 8)
        self.conn.transaction.assert_called_once_with(readonly=True)
        self.conn.execute.assert_not_awaited()

    async def test_explicit_repair_changes_only_assignee(self):
        result = await repair_task_owner(self.conn, 19, 3, 8, 201, apply=True)
        self.assertTrue(result["applied"])
        self.assertEqual(self.conn.execute.await_args.args,
                         ("UPDATE tasks SET assigned_to=$1 WHERE id=$2", 8, 19))
        self.assertIn("FOR UPDATE", self.conn.fetchrow.await_args.args[0])

    async def test_wrong_telegram_profile_completed_and_other_day_are_rejected(self):
        for problem in ("telegram", "other_name", "already_done", "other_day", "wrong_owner"):
            with self.subTest(problem=problem):
                self.new["name"] = "Аня" if problem == "other_name" else "Кристина"
                self.task.update(status="done" if problem == "already_done" else "pending",
                                 date="1999-12-01" if problem == "other_day" else today(),
                                 assigned_to=9 if problem == "wrong_owner" else 3)
                with self.assertRaises(ValueError):
                    await repair_task_owner(self.conn, 19, 3, 8, 999 if problem == "telegram" else 201)
                self.conn.execute.assert_not_awaited()
