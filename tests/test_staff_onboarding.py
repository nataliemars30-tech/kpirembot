import os
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

os.environ.setdefault("BOT_TOKEN", "123456:local-check")
os.environ.setdefault("DATABASE_URL", "postgresql://localhost/ren_test")

from app.bot import handlers, shifts


def update_for(telegram_id=101):
    msg = SimpleNamespace(reply_text=AsyncMock(), photo=[])
    return SimpleNamespace(effective_user=SimpleNamespace(id=telegram_id),
                           effective_chat=SimpleNamespace(id=telegram_id, type="private"),
                           effective_message=msg, message=msg)


@asynccontextmanager
async def transaction():
    yield


class StaffOnboardingTests(unittest.IsolatedAsyncioTestCase):
    async def test_unregistered_start_offers_only_team_buttons(self):
        update = update_for()
        with patch.object(handlers.db, "get_user", AsyncMock(return_value=None)):
            await handlers.start(update, SimpleNamespace(user_data={}))
        call = update.message.reply_text.await_args
        self.assertEqual(call.kwargs["parse_mode"], "HTML")
        buttons = call.kwargs["reply_markup"].inline_keyboard
        self.assertEqual([button.text for button in buttons[0]], ["Я Аня", "Я Кристина", "Я Арсен"])

    async def test_registration_rejects_reuse_of_existing_name(self):
        conn = SimpleNamespace(transaction=transaction, execute=AsyncMock(),
                               fetchval=AsyncMock(return_value="kristina:nonce"),
                               fetchrow=AsyncMock(return_value=None),
                               fetch=AsyncMock(return_value=[{"telegram_id":202,"role":"florist","name":"Катя","active":1}]))
        @asynccontextmanager
        async def acquire():
            yield conn
        with patch.object(handlers.db, "pool", return_value=SimpleNamespace(acquire=acquire)):
            result = await handlers.confirm_staff_signup(101, "kristina", "nonce", True)
        self.assertIn("другим аккаунтом", result)
        self.assertEqual(conn.execute.await_count, 1)  # Only the advisory lock.

    async def test_existing_profile_can_be_confirmed_without_a_duplicate(self):
        conn = SimpleNamespace(transaction=transaction, execute=AsyncMock(),
                               fetchval=AsyncMock(return_value="kristina:nonce"),
                               fetchrow=AsyncMock(return_value={"name":"Катя","role":"florist","active":1}),
                               fetch=AsyncMock(return_value=[{"name":"Аня","telegram_id":202}]))
        @asynccontextmanager
        async def acquire():
            yield conn
        with patch.object(handlers.db, "pool", return_value=SimpleNamespace(acquire=acquire)):
            result = await handlers.confirm_staff_signup(101, "kristina", "nonce", True)
        self.assertEqual(result, "Привязка подтверждена.")
        self.assertIn("ON CONFLICT(telegram_id)", conn.execute.await_args_list[1].args[0])

    async def test_off_duty_blocks_opening_and_upload(self):
        actor = {"id": 3, "name":"Аня", "role":"florist", "active":1}
        update, ctx = update_for(), SimpleNamespace(user_data={})
        with patch.object(shifts, "employee", AsyncMock(return_value=actor)), \
             patch.object(shifts, "on_duty", AsyncMock(return_value=False)), \
             patch.object(handlers.db, "get_user", AsyncMock(return_value=actor)), \
             patch.object(shifts.db, "start_shift", AsyncMock()) as start_shift:
            await shifts.start_open(update, ctx)
            await handlers.cmd_buket(update, ctx)
        start_shift.assert_not_awaited()
        self.assertNotIn("showcase_number", ctx.user_data)

    async def test_six_test_photos_do_not_change_real_shipment(self):
        actor = {"name":"Директор", "role":"director", "active":1, "id":1}
        update = update_for()
        ctx = SimpleNamespace(user_data={"test_florist_enabled":True,"test_florist_name":"Аня"})
        with patch.object(handlers.db, "get_user", AsyncMock(return_value=actor)), \
             patch.object(shifts, "test_on_duty", AsyncMock(return_value=True)), \
             patch.object(handlers.db, "pool", side_effect=AssertionError("test wrote production")):
            await handlers.cmd_buket(update, ctx)
            update.message.text = "TEST"
            await handlers.text_handler(update, ctx)
            for number in range(6):
                update.message.photo = [SimpleNamespace(file_id=f"photo-{number}")]
                await handlers.photo_handler(update, ctx)
        self.assertNotIn("showcase_photo_shipment", ctx.user_data)

    async def test_bouquet_selects_shipment_and_saves_exactly_six_photos(self):
        actor = {"name":"Аня", "role":"florist", "active":1, "id":3}
        update, ctx = update_for(), SimpleNamespace(user_data={})
        shipment_id = UUID(int=4)
        conn = SimpleNamespace(fetchval=AsyncMock(return_value=shipment_id), execute=AsyncMock())
        @asynccontextmanager
        async def acquire():
            yield conn
        with patch.object(handlers.db, "get_user", AsyncMock(return_value=actor)), \
             patch.object(shifts, "on_duty", AsyncMock(return_value=True)), \
             patch("app.showcase.select_photo_shipment", AsyncMock(return_value=str(shipment_id))) as select, \
             patch.object(handlers.db, "pool", return_value=SimpleNamespace(acquire=acquire)):
            await handlers.cmd_buket(update, ctx)
            update.message.text = "772"
            await handlers.text_handler(update, ctx)
            select.assert_awaited_once_with("772", "bouquet")
            for number in range(5):
                update.message.photo = [SimpleNamespace(file_id=f"photo-{number}")]
                await handlers.photo_handler(update, ctx)
            await handlers.photo_handler(update, ctx)
            conn.fetchval.assert_not_awaited()
            update.message.photo = [SimpleNamespace(file_id="photo-5")]
            await handlers.photo_handler(update, ctx)
        conn.fetchval.assert_awaited_once()
        self.assertEqual(conn.fetchval.await_args.args[1:], (shipment_id, [f"photo-{n}" for n in range(6)]))
