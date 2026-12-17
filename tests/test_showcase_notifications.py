import os
import unittest
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

os.environ.setdefault("BOT_TOKEN", "123456:local-check")
os.environ.setdefault("DATABASE_URL", "postgresql://localhost/ren_test")

from app import showcase
from app.utils import MSK


def at(year, month, day, hour, minute=0):
    return MSK.localize(datetime(year, month, day, hour, minute))


class ShowcaseNotificationTest(unittest.IsolatedAsyncioTestCase):
    def test_extension_is_two_days_from_confirmation(self):
        created = at(2026, 12, 15, 12)
        extended = at(2026, 12, 19, 17)
        self.assertEqual(showcase.phase(created, False, at(2026, 12, 19, 18, 59)), "check")
        self.assertEqual(showcase.phase(created, False, at(2026, 12, 19, 19)), "overdue")
        self.assertEqual(showcase.phase(created, True, at(2026, 12, 21, 16, 59), extended), "extended")
        self.assertEqual(showcase.phase(created, True, at(2026, 12, 21, 17), extended), "dismantle")

    async def test_final_alert_goes_to_florist_and_director_with_both_prices(self):
        row = dict(shipment_id=UUID(int=1), created_at=at(2026, 12, 15, 12), number="123",
                   extended=True, extended_at=at(2026, 12, 19, 17), price_kopecks=150000,
                   cost_kopecks=75000, photos=[], remind_at=None, reacted_at=None)

        @asynccontextmanager
        async def acquire():
            yield SimpleNamespace(fetch=AsyncMock(return_value=[row]))

        send = AsyncMock(return_value=True)
        with patch.object(showcase.db, "pool", return_value=SimpleNamespace(acquire=acquire)), \
             patch.object(showcase.db, "get_scheduled_florists", AsyncMock(return_value=[{"id": 3, "telegram_id": 103}])), \
             patch.object(showcase.db, "get_director", AsyncMock(return_value={"id": 1, "telegram_id": 101})), \
             patch("app.bot.shifts._send_once", send):
            await showcase.notify(None, at(2026, 12, 21, 17))
        self.assertEqual([call.args[4] for call in send.await_args_list], [103, 101])
        for call in send.await_args_list:
            self.assertEqual(call.kwargs["parse_mode"], "HTML")
            self.assertIn("1 500,00 ₽", call.args[5])
            self.assertIn("750,00 ₽", call.args[5])
