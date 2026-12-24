from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app import db
from app.bot import handlers, scheduler

DAY='2026-12-24'


@pytest.mark.asyncio
async def test_old_timer_never_closes_new_custom_or_standard_tasks(monkeypatch):
    monkeypatch.setattr(db,'get_setting',AsyncMock(return_value='30'))
    monkeypatch.setattr(db,'get_director',AsyncMock(return_value={'telegram_id':101}))
    monkeypatch.setattr(db,'get_timed_out_tasks',AsyncMock(return_value=[
        {'id':17,'type':'custom','scheduled_time':''},
        {'id':18,'type':'standard','scheduled_time':'10:00'}]))
    update=AsyncMock();monkeypatch.setattr(db,'update_task',update)
    send=AsyncMock()
    await scheduler.job_timeout_check(SimpleNamespace(bot=SimpleNamespace(send_message=send)))
    update.assert_not_awaited();send.assert_not_awaited()


@pytest.mark.asyncio
async def test_timeout_query_excludes_new_tasks_before_casting_clock(monkeypatch):
    fetch=AsyncMock(return_value=[])
    @asynccontextmanager
    async def acquire():yield SimpleNamespace(fetch=fetch)
    monkeypatch.setattr(db,'pool',lambda:SimpleNamespace(acquire=acquire))
    assert await db.get_timed_out_tasks(DAY,30)==[]
    sql,*params=fetch.await_args.args
    assert "t.type NOT IN ('custom','standard')" in sql
    assert 't.scheduled_time ~' in sql
    assert params==[DAY,'30']


@pytest.mark.asyncio
@pytest.mark.parametrize('person', [
    {'id':3,'name':'Аня','role':'florist','active':1},
    {'id':4,'name':'Кристина','role':'florist','active':1},
    {'id':2,'name':'Арсен','role':'florist','active':1},
    {'id':1,'name':'Директор','role':'director','active':1},
])
async def test_original_accept_button_works_after_pending_is_restored(monkeypatch,person):
    task={'id':17,'title':'Посчитать реальный состав премиума','status':'pending',
          'assigned_to':person['id'],'date':DAY,'scheduled_time':'','ack_at':None}
    monkeypatch.setattr(db,'get_user',AsyncMock(return_value=person))
    monkeypatch.setattr(db,'get_task',AsyncMock(return_value=task))
    update=AsyncMock();monkeypatch.setattr(db,'update_task',update)
    edit=AsyncMock();monkeypatch.setattr(handlers,'safe_edit',edit)
    director=AsyncMock();monkeypatch.setattr(handlers,'send_to_director',director)
    message=SimpleNamespace(reply_text=AsyncMock())
    query=SimpleNamespace(data='assignment_ack:17',from_user=SimpleNamespace(id=103),
                          message=message,answer=AsyncMock())
    await handlers.callback_handler(SimpleNamespace(callback_query=query),SimpleNamespace(bot=object()))
    query.answer.assert_awaited_once()
    assert update.await_args.args==(17,)
    assert update.await_args.kwargs['ack_at']
    assert edit.await_args.args[1]=='Принято · Посчитать реальный состав премиума'
    message.reply_text.assert_not_awaited()
    task['ack_at']='2026-12-24T11:10:00+03:00'
    update.reset_mock();director.reset_mock()
    await handlers.callback_handler(SimpleNamespace(callback_query=query),SimpleNamespace(bot=object()))
    update.assert_not_awaited();director.assert_not_awaited()
    assert edit.await_args.args[1]=='Задача уже принята.'


@pytest.mark.asyncio
async def test_current_timeout_recovery_is_once_and_uses_history_evidence(monkeypatch):
    conn=SimpleNamespace(execute=AsyncMock(),fetchval=AsyncMock(return_value=None),
                         fetch=AsyncMock(return_value=[{'id':17,'title':'Проверка','assigned_to':3,'scheduled_time':''}]))
    @asynccontextmanager
    async def transaction():yield
    @asynccontextmanager
    async def acquire():yield conn
    conn.transaction=transaction
    monkeypatch.setattr(db,'pool',lambda:SimpleNamespace(acquire=acquire))
    assert (await db.repair_false_task_timeouts(DAY))[0]['id']==17
    sql=conn.fetch.await_args.args[0]
    for guard in ["t.status='missed'","t.date=$1","t.no_reason IS NULL",
                  "h.before_values->>'status'='pending'","h.after_values->>'status'='missed'",
                  't.photo_file_id IS NULL','t.report_attachment_id IS NULL','NOT t.rollover_missed']:
        assert guard in sql
    conn.fetchval.return_value='done';conn.fetch.reset_mock()
    assert await db.repair_false_task_timeouts(DAY)==[]
    conn.fetch.assert_not_awaited()
