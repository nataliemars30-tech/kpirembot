import os
import unittest
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("BOT_TOKEN", "123456:local-check")
os.environ.setdefault("DATABASE_URL", "postgresql://localhost/ren_test")

from app.bot import shifts
from app.utils import MSK

WORKER = {"id": 3, "telegram_id": 103, "name": "Аня"}
DIRECTOR = {"id": 1, "telegram_id": 101}
DAY = "2026-12-19"


class ShiftEscalationTest(unittest.IsolatedAsyncioTestCase):
    def test_opening_lateness_boundaries(self):
        for clock, kind in (((10, 5, 0), None), ((10, 5, 1), "light"),
                            ((10, 15, 0), "light"), ((10, 15, 1), "heavy"),
                            ((10, 19, 59), "heavy"), ((10, 20, 0), "heavy")):
            with self.subTest(clock=clock):
                self.assertEqual(shifts.opening_lateness(datetime(2026, 12, 19, *clock)), kind)

    async def test_opening_at_1018_notifies_director(self):
        received = MSK.localize(datetime(2026, 12, 19, 10, 18))
        msg = SimpleNamespace(date=received, photo=[SimpleNamespace(file_id="receipt")], reply_text=AsyncMock())
        ctx = SimpleNamespace(user_data={"shift_open_photo": DAY}, bot=object())
        update = SimpleNamespace(effective_message=msg)

        @asynccontextmanager
        async def acquire():
            yield SimpleNamespace(fetchval=AsyncMock(return_value=3))

        with patch.object(shifts, "employee", AsyncMock(return_value=WORKER)), \
             patch.object(shifts, "on_duty", AsyncMock(return_value=True)), \
             patch.multiple(shifts.db, pool=lambda: SimpleNamespace(acquire=acquire),
                            get_shift=AsyncMock(return_value=None), start_shift=AsyncMock(),
                            get_director=AsyncMock(return_value=DIRECTOR)), \
             patch.object(shifts, "_send_once", AsyncMock(return_value=True)) as send:
            self.assertTrue(await shifts.photo(update, ctx, WORKER))
        self.assertEqual(send.await_args.args[4], 101)
        self.assertIn("10:18", send.await_args.args[5])
        self.assertEqual(send.await_args.kwargs["parse_mode"], "HTML")

    async def test_unopened_escalation_mirrors_and_opened_shift_is_skipped(self):
        read = AsyncMock(return_value={"open_receipt_photo": "received"})
        with patch.multiple(shifts.db, get_director=AsyncMock(return_value=DIRECTOR),
                            get_scheduled_florists=AsyncMock(return_value=[WORKER]), get_shift=read), \
             patch.object(shifts, "_send_once", AsyncMock(return_value=True)) as send:
            await shifts.escalate_unopened(None, DAY)
            send.assert_not_awaited()
            read.return_value = None
            await shifts.escalate_unopened(None, DAY)
            self.assertEqual([call.args[4] for call in send.await_args_list], [101, 103])
            for call in send.await_args_list:
                self.assertIn("10:20", call.args[5])
                self.assertNotIn(DAY, call.args[5])
                self.assertEqual(call.kwargs["parse_mode"], "HTML")
