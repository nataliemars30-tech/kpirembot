from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.bot import shifts
from app.utils import MSK

DAY = "2026-12-19"
ANYA = {"id": 3, "telegram_id": 103, "name": "Аня"}
KRISTINA = {"id": 4, "telegram_id": 104, "name": "Кристина"}
DIRECTOR = {"telegram_id": 101}


@pytest.mark.parametrize("clock,kind,minutes", [
    ("09:58", None, 0), ("10:00", None, 0), ("10:05", None, 0),
    ("10:05:59", None, 0), ("10:06", "light", 6),
    ("10:11", "light", 11), ("10:17", "heavy", 17), ("10:20", "heavy", 20),
    ("10:25", "heavy", 25),
])
@pytest.mark.asyncio
async def test_opening_receipt(clock, kind, minutes, monkeypatch):
    worker = ANYA if minutes < 15 else KRISTINA
    conn = SimpleNamespace(fetchval=AsyncMock(return_value=worker["id"]))

    @asynccontextmanager
    async def acquire():
        yield conn

    monkeypatch.setattr(shifts.db, "pool", lambda: SimpleNamespace(acquire=acquire))
    monkeypatch.setattr(shifts.db, "get_scheduled_florists", AsyncMock(return_value=[worker]))
    monkeypatch.setattr(shifts.db, "get_shift", AsyncMock(return_value=None))
    monkeypatch.setattr(shifts.db, "start_shift", AsyncMock())
    monkeypatch.setattr(shifts.db, "get_director", AsyncMock(return_value=DIRECTOR))
    monkeypatch.setattr(shifts, "employee", AsyncMock(return_value=worker))
    msg = SimpleNamespace(date=MSK.localize(datetime.fromisoformat(f"{DAY}T{clock}")),
                          photo=[SimpleNamespace(file_id="receipt")], reply_text=AsyncMock())
    bot = SimpleNamespace(send_photo=AsyncMock())
    context = SimpleNamespace(user_data={}, bot=bot, application=SimpleNamespace(
        create_task=Mock(side_effect=lambda coro: coro.close())))
    monkeypatch.setattr(shifts, "today", lambda: DAY)
    update = SimpleNamespace(effective_message=msg)
    await shifts.start_open(update, context)
    assert msg.reply_text.await_args.args[0] == shifts.OPEN_PROMPT
    assert await shifts.photo(update, context, worker)
    assert conn.fetchval.await_args_list[0].args[-2:] == (kind, minutes)
    assert bot.send_photo.await_args.args == (101,)
    assert bot.send_photo.await_args.kwargs["photo"] == "receipt"
    message = msg.reply_text.await_args.args[0]
    assert "<i>" not in message and clock[:5] in message
    print(worker["name"], clock, kind, minutes, message)


@pytest.mark.parametrize("roster", [[], [ANYA], [KRISTINA]], ids=["off", "anya", "kristina"])
@pytest.mark.asyncio
async def test_scheduled_messages(roster, monkeypatch):
    monkeypatch.setattr(shifts.db, "get_scheduled_florists", AsyncMock(return_value=roster))
    monkeypatch.setattr(shifts.db, "get_shift", AsyncMock(return_value=None))
    monkeypatch.setattr(shifts.db, "start_shift", AsyncMock())
    monkeypatch.setattr(shifts.db, "get_director", AsyncMock(return_value=DIRECTOR))
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(shifts, "_send_once", send)
    for kind in ("open", "urgent", "open-followup-1010", "open-followup-1015", "close"):
        await shifts.notify(None, kind, DAY)
    await shifts.escalate_unopened(None, DAY)
    recipients = [call.args[4] for call in send.await_args_list]
    assert recipients == ([roster[0]["telegram_id"]] * 4 + [101, roster[0]["telegram_id"]] if roster else [])
    for call in send.await_args_list:
        assert "<i>" not in call.args[5]
        assert "reply_markup" not in call.kwargs
        print(call.args[3:6])
    print("Получатели:", recipients)


@pytest.mark.asyncio
async def test_two_step_close_and_album(monkeypatch):
    shift = dict(date=DAY, report_step="receipt", receipt_time="10:00", closed_at=None,
                 open_receipt_photo="opening", close_receipt_photo=None, fridge_album=None)
    def execute(query, *args):
        if "report_step='fridge'" in query:
            shift.update(report_step="fridge", close_receipt_photo=args[2], close_received_at=args[3],
                         overtime_minutes=args[4], close_receipt_album=args[6], close_receipt_message_id=args[7])
        if "report_step='done'" in query:
            shift.update(report_step="done", fridge_album=args[2], closed_at=args[3])

    @asynccontextmanager
    async def transaction():
        yield

    conn = SimpleNamespace(transaction=transaction, fetchrow=AsyncMock(return_value=shift),
                           execute=AsyncMock(side_effect=execute), fetchval=AsyncMock(return_value=1))

    @asynccontextmanager
    async def acquire():
        yield conn

    monkeypatch.setattr(shifts.db, "pool", lambda: SimpleNamespace(acquire=acquire))
    monkeypatch.setattr(shifts.db, "get_scheduled_florists", AsyncMock(return_value=[KRISTINA]))
    monkeypatch.setattr(shifts, "employee", AsyncMock(return_value=KRISTINA))
    monkeypatch.setattr(shifts, "pending_report", AsyncMock(side_effect=lambda _: shift if shift["report_step"] != "done" else None))
    director = AsyncMock()
    monkeypatch.setattr(shifts, "send_director_photo", director)
    context = SimpleNamespace(user_data={}, bot=object(), application=SimpleNamespace(
        create_task=Mock(side_effect=lambda coro: coro.close())))
    for number, (filename, album) in enumerate([("check", None), ("fridge-1", "album"), ("fridge-2", "album")], 1):
        msg = SimpleNamespace(date=MSK.localize(datetime.fromisoformat(f"{DAY}T21:3{number}")),
                              photo=[SimpleNamespace(file_id=filename)], reply_text=AsyncMock(),
                              message_id=number, media_group_id=album)
        assert await shifts.photo(SimpleNamespace(effective_message=msg), context, KRISTINA)
        if number == 1:
            assert shift["closed_at"] is None
            assert msg.reply_text.await_args.args[0] == shifts.FRIDGE_PROMPT
        if number <= 2:
            print(msg.reply_text.await_args.args[0])
        else:
            msg.reply_text.assert_not_awaited()
    assert shift["closed_at"] == "21:31" and shift["report_step"] == "done"
    assert [call.args[-1] for call in director.await_args_list] == ["check", "fridge-1", "fridge-2"]
    context.application.create_task.assert_called_once()
    print("Директору:", [call.args[-1] for call in director.await_args_list])


@pytest.mark.asyncio
async def test_wrong_account_cannot_open_on_someone_elses_day(monkeypatch):
    monkeypatch.setattr(shifts, "today", lambda: DAY)
    monkeypatch.setattr(shifts, "employee", AsyncMock(return_value=KRISTINA))
    monkeypatch.setattr(shifts.db, "get_scheduled_florists", AsyncMock(return_value=[ANYA]))
    monkeypatch.setattr("app.roster_sync.sync_roster", AsyncMock())
    start = AsyncMock()
    monkeypatch.setattr(shifts.db, "start_shift", start)
    msg = SimpleNamespace(reply_text=AsyncMock())
    await shifts.start_open(SimpleNamespace(effective_message=msg), SimpleNamespace(user_data={}))
    start.assert_not_awaited()
    print("Кристина в смену Ани:", msg.reply_text.await_args.args[0])
