from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app import db
from app.bot import scheduler, task_assignments, handlers
from app.utils import MSK

DAY = '2026-12-21'
STAMP = MSK.localize(datetime(2026, 12, 21, 10, 2))


def worker(number=3):
    return dict(id=number, name='Аня' if number == 3 else 'Кристина', role='florist', active=1, telegram_id=100+number)


def transferred(number=3, day=DAY):
    return dict(id=20, assigned_to=number, date=day, status='pending', title='Смена воды', carried=1,
                scheduled_time='12:00', rollover_from=10, first_transfer_from=None, ack_at=None)


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['new', 'transfer'])
@pytest.mark.parametrize('day,on_duty,opened,closed,expected', [
    (DAY, True, True, False, True), (DAY, True, False, False, False),
    (DAY, False, True, False, False), (DAY, True, True, True, False),
    ('2026-12-22', True, True, False, False), ('2026-12-20', True, True, False, False),
])
async def test_transfer_requires_target_date_scheduled_open_shift(monkeypatch, day, on_duty, opened, closed, expected, kind):
    monkeypatch.setattr(task_assignments, 'today', lambda: DAY)
    monkeypatch.setattr(task_assignments.shifts, 'on_duty', AsyncMock(return_value=on_duty))
    monkeypatch.setattr(db, 'get_shift', AsyncMock(return_value=dict(open_receipt_photo='receipt' if opened else None,
                                                                   closed_at='21:00' if closed else None)))
    task = transferred(day=day)
    if kind == 'new': task.update(rollover_from=None, first_transfer_from=None, carried=0)
    assert await task_assignments.transfer_ready(task, worker()) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['new', 'transfer'])
@pytest.mark.parametrize('number', [3, 4])
async def test_same_florist_or_replacement_gets_one_notice_after_opening_and_after_restart(monkeypatch, number, kind):
    employee = worker(number)
    row = {**transferred(number), 'task_id': 20, 'employee_id': number, 'requested_at': STAMP, 'delivery_kind': kind}
    if kind == 'new': row.update(rollover_from=None, first_transfer_from=None, carried=0)
    delivered = False
    opened = False
    async def fetch(*args):
        return [] if delivered else [row]
    async def execute(*args):
        nonlocal delivered
        if 'SET delivered_at=now()' in args[0]:
            delivered = True
    conn = SimpleNamespace(fetch=fetch, execute=execute)
    @asynccontextmanager
    async def acquire():
        yield conn
    monkeypatch.setattr(db, 'pool', lambda: SimpleNamespace(acquire=acquire))
    monkeypatch.setattr(db, 'prepare_transferred_assignments', AsyncMock(return_value=0))
    monkeypatch.setattr(db, 'get_user_by_id', AsyncMock(return_value=employee))
    async def get_shift(*args):
        return dict(open_receipt_photo='receipt' if opened else None, closed_at=None)
    monkeypatch.setattr(db, 'get_shift', get_shift)
    monkeypatch.setattr(task_assignments.shifts, 'on_duty', AsyncMock(return_value=True))
    monkeypatch.setattr(task_assignments, 'today', lambda: DAY)
    monkeypatch.setattr(scheduler, 'today_msk', lambda: DAY)
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(scheduler.shifts, '_send_once', send)
    app = SimpleNamespace(bot=object())
    await scheduler.job_task_assignments(app)
    send.assert_not_awaited()
    opened = True
    await scheduler.job_task_assignments(app)
    await scheduler.job_task_assignments(SimpleNamespace(bot=object()))
    send.assert_awaited_once()
    assert send.await_args.args[4] == employee['telegram_id']
    assert ('Перенесённая задача' if kind == 'transfer' else 'Новая задача') in send.await_args.args[5]
    button = send.await_args.kwargs['reply_markup'].inline_keyboard[0][0]
    assert button.text == 'Принять' and button.callback_data == ('assignment_ack:20:'+DAY if kind == 'transfer' else 'assignment_ack:20')


@pytest.mark.asyncio
async def test_regular_reminder_waits_for_new_acceptance(monkeypatch):
    task = transferred()
    monkeypatch.setattr(task_assignments, 'transfer_ready', AsyncMock(return_value=True))
    monkeypatch.setattr(db, 'assignment_delivered_for_day', AsyncMock(return_value=True))
    assert not await task_assignments.regular_reminder_ready(task, worker())
    task['ack_at'] = STAMP.isoformat()
    assert await task_assignments.regular_reminder_ready(task, worker())


@pytest.mark.asyncio
@pytest.mark.parametrize('callback,delivered,accept', [
    ('assignment_ack:20', True, False),
    ('assignment_ack:20:2026-12-20', True, False),
    ('assignment_ack:20:2026-12-21', False, False),
    ('assignment_ack:20:2026-12-21', True, True),
])
async def test_only_new_date_button_after_delivery_accepts_transfer(monkeypatch, callback, delivered, accept):
    employee = worker()
    task = transferred()
    monkeypatch.setattr(db, 'get_user', AsyncMock(return_value=employee))
    monkeypatch.setattr(db, 'get_task', AsyncMock(return_value=task))
    monkeypatch.setattr(db, 'assignment_delivered_for_day', AsyncMock(return_value=delivered))
    monkeypatch.setattr(task_assignments, 'transfer_ready', AsyncMock(return_value=True))
    save = AsyncMock()
    monkeypatch.setattr(db, 'update_task', save)
    monkeypatch.setattr(handlers, 'safe_edit', AsyncMock())
    monkeypatch.setattr(handlers, 'send_to_director', AsyncMock())
    message = SimpleNamespace(reply_text=AsyncMock())
    q = SimpleNamespace(data=callback, from_user=SimpleNamespace(id=103), message=message, answer=AsyncMock())
    update = SimpleNamespace(callback_query=q)
    await handlers.callback_handler(update, SimpleNamespace(bot=object()))
    assert save.await_count == int(accept)
    q.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_prepare_off_day_does_not_enqueue_or_change_anything(monkeypatch):
    monkeypatch.setattr(db, 'get_scheduled_florists', AsyncMock(return_value=[]))
    pool = AsyncMock()
    monkeypatch.setattr(db, 'pool', pool)
    assert await db.prepare_transferred_assignments(DAY) == 0
    pool.assert_not_called()


@pytest.mark.asyncio
async def test_started_in_miniapp_keeps_deadline_checks_without_assignment_race(monkeypatch):
    task = {**transferred(), "status": "in_hour"}
    monkeypatch.setattr(task_assignments, "transfer_ready", AsyncMock(return_value=True))
    assert await task_assignments.regular_reminder_ready(task, worker())
    monkeypatch.setattr(task_assignments, "transfer_ready", AsyncMock(return_value=False))
    assert not await task_assignments.regular_reminder_ready(task, worker())


@pytest.mark.asyncio
@pytest.mark.parametrize('number', [3,4])
async def test_new_task_repeats_and_deadline_notices_wait_for_own_opened_shift(monkeypatch, number):
    employee = worker(number)
    task = dict(id=30, assigned_to=number, date=DAY, status='pending', title='Новая', ack_at=None)
    monkeypatch.setattr(task_assignments, 'today', lambda: DAY)
    on_duty = AsyncMock(return_value=True)
    monkeypatch.setattr(task_assignments.shifts, 'on_duty', on_duty)
    shift = AsyncMock(return_value=None)
    monkeypatch.setattr(db,'get_shift',shift)
    assert not await task_assignments.regular_reminder_ready(task,employee)  # 00:00; no receipt for the new date
    shift.assert_awaited_with(number,DAY)
    shift.return_value={'open_receipt_photo':'receipt','closed_at':None}
    assert await task_assignments.regular_reminder_ready(task,employee)
    shift.return_value={'open_receipt_photo':'receipt','closed_at':'21:00'}
    assert not await task_assignments.regular_reminder_ready(task,employee)
    on_duty.return_value=False
    shift.reset_mock()
    assert not await task_assignments.regular_reminder_ready(task,employee)
    shift.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_response_cannot_repeat_or_escalate_at_midnight_before_opening(monkeypatch):
    task={**transferred(), 'carried':0, 'rollover_from':None, 'assignment_delivered_at':STAMP}
    monkeypatch.setattr(task_assignments,'today',lambda:DAY)
    monkeypatch.setattr(task_assignments.shifts,'on_duty',AsyncMock(return_value=True))
    monkeypatch.setattr(db,'get_shift',AsyncMock(return_value=None))
    progress=AsyncMock();monkeypatch.setattr(db,'task_repeat_progress',progress)
    send=AsyncMock();monkeypatch.setattr(scheduler.shifts,'_send_once',send)
    await scheduler.repeat_without_response(object(),task,worker(),{'id':1,'telegram_id':101},MSK.localize(datetime(2026,12,21,0)))
    send.assert_not_awaited();progress.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('person',[{'id':1,'role':'director','name':'Директор'}, {'id':2,'role':'florist','name':'Арсен'}])
async def test_manager_task_delivery_does_not_depend_on_florist_receipt(monkeypatch,person):
    shift=AsyncMock();monkeypatch.setattr(db,'get_shift',shift)
    assert await task_assignments.transfer_ready({'date':'2027-01-01'},person)
    shift.assert_not_awaited()
