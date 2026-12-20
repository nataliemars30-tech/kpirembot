"""Assignment delivery is the start of the no-response reminder cycle."""
import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

os.environ.setdefault("BOT_TOKEN", "123456:local-check")
os.environ.setdefault("DATABASE_URL", "postgresql://localhost/ren_test")

from app.bot import scheduler
from app.utils import MSK

FIRST = MSK.localize(datetime(2026, 12, 19, 10, 0))
WORKER = {"id": 2, "telegram_id": 102, "name": "Арсен"}
DIRECTOR = {"id": 1, "telegram_id": 101}


class AssignmentRepeatTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.task = {"id": 21, "status": "pending", "date": "2026-12-19", "title": "Проверка",
                     "scheduled_time": "12:00", "assigned_to": 2, "assignment_delivered_at": FIRST}
        self.progress = self.enterContext(patch.object(scheduler.db, "task_repeat_progress", AsyncMock()))
        self.send = self.enterContext(patch.object(scheduler.shifts, "_send_once", AsyncMock(return_value=True)))
        self.lookup = self.enterContext(patch.object(scheduler.db, "get_task", AsyncMock(return_value=self.task)))
        self.enterContext(patch.object(scheduler, "today_msk", return_value=self.task["date"]))

    async def tick(self, minute, repeats=0, last=None):
        self.progress.return_value = {"repeats": repeats, "last_repeat": last}
        await scheduler.repeat_without_response(None, self.task, WORKER, DIRECTOR,
                                                FIRST + timedelta(minutes=minute))

    async def test_first_repeat_starts_from_assignment_delivery_before_task_time(self):
        await self.tick(14)
        self.send.assert_not_awaited()
        await self.tick(15)
        self.send.assert_awaited_once()
        self.assertEqual(self.send.await_args.args[4], 102)
        self.assertTrue(self.send.await_args.args[3].endswith("repeat:1"))

    async def test_tenth_alert_escalates_and_mirrors(self):
        await self.tick(135, 8, FIRST + timedelta(minutes=120))
        self.assertEqual([call.args[4] for call in self.send.await_args_list], [102, 101, 102])
        self.assertTrue(self.send.await_args_list[1].args[3].endswith(":director"))
        self.assertTrue(self.send.await_args_list[2].args[3].endswith(":mirror"))

    async def test_ack_and_recent_repeat_stop_delivery(self):
        await self.tick(16, 1, FIRST + timedelta(minutes=15))
        self.send.assert_not_awaited()
        self.task["ack_at"] = FIRST.isoformat()
        await self.tick(20, 1, FIRST + timedelta(minutes=15))
        self.send.assert_not_awaited()

    async def test_failed_tenth_does_not_escalate(self):
        self.send.return_value = False
        await self.tick(135, 8, FIRST + timedelta(minutes=120))
        self.send.assert_awaited_once()
        self.assertEqual(self.send.await_args.args[4], 102)
