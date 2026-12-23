from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
import json
import pytest
from app import db


@pytest.mark.asyncio
async def test_one_time_top18_assignment_uses_roster_and_keeps_history_and_times(monkeypatch):
    rows=[dict(id=11,date='2026-12-23',assigned_to=1,assign_mode='fixed'),
          dict(id=12,date='2026-12-24',assigned_to=1,assign_mode='fixed'),
          dict(id=13,date='2026-12-25',assigned_to=1,assign_mode='fixed')]
    conn=SimpleNamespace(execute=AsyncMock(),fetchval=AsyncMock(return_value=None),
                         fetch=AsyncMock(side_effect=[[{'id':9}],rows]))
    @asynccontextmanager
    async def transaction():yield
    @asynccontextmanager
    async def acquire():yield conn
    conn.transaction=transaction
    monkeypatch.setattr(db,'pool',lambda:SimpleNamespace(acquire=acquire))
    monkeypatch.setattr(db,'get_scheduled_florists',AsyncMock(side_effect=lambda day:
        [{'id':3}] if day=='2026-12-23' else [{'id':4}] if day=='2026-12-24' else []))
    result=await db.repair_top18_shift_assignment('2026-12-23')
    assert [row['new'] for row in result]==[3,4,None]
    updates=[call.args for call in conn.execute.await_args_list if 'UPDATE tasks SET' in call.args[0]]
    assert [args[1:] for args in updates]==[(11,3),(12,4),(13,None)]
    assert all("status='pending'" in args[0] and 'scheduled_time=' not in args[0] for args in updates)
    assert sum('INSERT INTO task_assignment_delivery' in call.args[0] for call in conn.execute.await_args_list)==1
    receipt=conn.execute.await_args.args
    assert json.loads(receipt[2])['templates']==[9]
    conn.fetchval.return_value='done'
    conn.fetch.reset_mock();conn.execute.reset_mock()
    assert await db.repair_top18_shift_assignment('2026-12-23')==[]
    conn.fetch.assert_not_awaited()
    assert conn.execute.await_count==1  # lock only; no repeated rewrites


@pytest.mark.asyncio
async def test_roster_fills_only_unassigned_unstarted_shift_checks(monkeypatch):
    from datetime import date
    conn=SimpleNamespace(execute=AsyncMock(),executemany=AsyncMock())
    @asynccontextmanager
    async def transaction():yield
    @asynccontextmanager
    async def acquire():yield conn
    conn.transaction=transaction
    monkeypatch.setattr(db,'pool',lambda:SimpleNamespace(acquire=acquire))
    monkeypatch.setattr(db,'get_florists',AsyncMock(return_value=[
        {'id':3,'name':'Аня'},{'id':4,'name':'Кристина'}]))
    await db.save_roster_days({date(2027,2,1):['Аня'],date(2027,2,2):['Кристина'],date(2027,2,3):[]})
    sql,data=conn.execute.await_args.args
    assert json.loads(data)==[{'day':'2027-02-01','employee':3},{'day':'2027-02-02','employee':4}]
    for guard in ["t.assigned_to IS NULL","t.assign_mode='shift'","t.status='pending'",
                  't.sent_at IS NULL','t.ack_at IS NULL','NOT t.rollover_missed']:
        assert guard in sql
    assert 'INSERT INTO task_assignment_delivery' in sql
