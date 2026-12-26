import os
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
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

    def test_check_spacing_assembly_and_snooze(self):
        day = at(2026, 12, 19, 10)
        assembly = at(2026, 12, 19, 12)
        self.assertEqual(showcase.next_check_event(day, assembly, None, {}), "morning")
        deliveries = {"morning": day}
        self.assertIsNone(showcase.next_check_event(at(2026, 12, 19, 10, 4), assembly, None, deliveries))
        self.assertIsNone(showcase.next_check_event(at(2026, 12, 19, 10, 5), assembly, None, deliveries))
        self.assertIsNone(showcase.next_check_event(at(2026, 12, 19, 10, 14), assembly, None, deliveries))
        self.assertEqual(showcase.next_check_event(at(2026, 12, 19, 10, 15), assembly, None, deliveries), "retry:1015")
        self.assertEqual(showcase.next_check_event(assembly, assembly, None, deliveries), "assembly")
        remind_at = at(2026, 12, 19, 12, 15)
        self.assertIsNone(showcase.next_check_event(assembly, assembly, remind_at, deliveries))
        self.assertEqual(showcase.next_check_event(remind_at, assembly, remind_at, deliveries),
                         f"remind:{remind_at.isoformat()}")
        self.assertIsNone(showcase.next_check_event(remind_at, assembly, None,
                                                   {f"event:{index}": day for index in range(10)}))

    async def test_tenth_check_escalates_and_does_not_send_an_eleventh(self):
        now = at(2026, 12, 19, 12, 15)
        row = dict(shipment_id=UUID(int=1), created_at=at(2026, 12, 15, 12), remind_at=None)
        prefix = f"showcase:{row['shipment_id']}:"
        recorded = [{"kind": prefix + f"retry:{index}", "created_at": at(2026, 12, 19, 10) + timedelta(minutes=15 * index)}
                    for index in range(9)]

        @asynccontextmanager
        async def acquire():
            yield SimpleNamespace(fetch=AsyncMock(return_value=recorded))

        worker, director = {"id": 3, "name": "Аня", "telegram_id": 103}, {"id": 1, "telegram_id": 101}
        with patch.object(showcase.db, "pool", return_value=SimpleNamespace(acquire=acquire)), \
             patch("app.bot.shifts._send_once", AsyncMock(return_value=True)) as send:
            await showcase.notify_check_worker(None, worker, director, row, now, "№1", "Цена", None)
            self.assertEqual([call.args[4] for call in send.await_args_list], [103, 101, 103])
            self.assertIn("10 уведомлений", send.await_args_list[1].args[5])
            recorded.append({"kind": prefix + "retry:1215", "created_at": now})
            send.reset_mock()
            await showcase.notify_check_worker(None, worker, director, row, now, "№1", "Цена", None)
            self.assertEqual([call.args[4] for call in send.await_args_list], [101, 103])


    async def test_rejected_photo_keeps_showcase_text_and_buttons(self):
        from telegram.error import BadRequest
        from app.bot.shifts import _send_once

        conn = SimpleNamespace(fetchval=AsyncMock(return_value=3), execute=AsyncMock())

        @asynccontextmanager
        async def acquire():
            yield conn

        bot = SimpleNamespace(send_photo=AsyncMock(side_effect=BadRequest("Wrong file identifier")),
                              send_message=AsyncMock())
        markup = showcase.showcase_keyboard(UUID(int=1), "check")
        with patch.object(showcase.db, "pool", return_value=SimpleNamespace(acquire=acquire)):
            delivered = await _send_once(bot, 3, "2026-12-19", "showcase:test", 103,
                                         "Проверьте витрину", photo="stale",
                                         fallback_without_photo=True, reply_markup=markup, parse_mode="HTML")
        self.assertTrue(delivered)
        conn.execute.assert_not_awaited()
        bot.send_message.assert_awaited_once_with(103, "Проверьте витрину", reply_markup=markup, parse_mode="HTML")
