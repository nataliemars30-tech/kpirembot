import json
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID
import subprocess
import pytest
from app import db, showcase
from app.utils import MSK

@asynccontextmanager
async def transaction(): yield

def pool_for(conn):
    @asynccontextmanager
    async def acquire(): yield conn
    return SimpleNamespace(acquire=acquire)


@pytest.mark.asyncio
@pytest.mark.parametrize('action',['rebuild','dismantle'])
async def test_showcase_no_longer_requires_or_collects_reason(monkeypatch,action):
    row={'action':None,'created_at':MSK.localize(datetime(2026,12,22,10)),'extended':False,'extended_at':None}
    conn=SimpleNamespace(transaction=transaction,fetchrow=AsyncMock(return_value=row),execute=AsyncMock())
    monkeypatch.setattr(db,'pool',lambda:pool_for(conn))
    await showcase.apply_action(UUID(int=3),{'action':action},3)
    assert conn.execute.await_args.args[2:4]==(action,None)
    await showcase.apply_action(UUID(int=3),{'action':action,'reason':'old cached client text'},3)
    assert conn.execute.await_args.args[3] is None


@pytest.mark.asyncio
async def test_existing_closed_showcase_reason_is_not_erased(monkeypatch):
    conn=SimpleNamespace(transaction=transaction,fetchrow=AsyncMock(return_value={'action':'rebuild','reason':'history'}),execute=AsyncMock())
    monkeypatch.setattr(db,'pool',lambda:pool_for(conn))
    await showcase.apply_action(UUID(int=3),{'action':'rebuild'},3)
    conn.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_occurrence_and_acceptance_queue_share_one_transaction(monkeypatch):
    conn=SimpleNamespace(transaction=transaction,fetchval=AsyncMock(side_effect=[9,44]),execute=AsyncMock())
    monkeypatch.setattr(db,'pool',lambda:pool_for(conn))
    template={'id':9,'config':'{}','title':'База','scheduled_time':'','mandatory':1,'points':0.25}
    assert await db.create_task_instance(template,'2026-12-26',3)==44
    sql,*values=conn.execute.await_args.args
    assert 'INSERT INTO task_assignment_delivery' in sql and 'ON CONFLICT(task_id) DO NOTHING' in sql
    assert "AT TIME ZONE 'Europe/Moscow'" in sql and values==[44,3,'2026-12-26']
    conn.fetchval.side_effect=[9,None];conn.execute.reset_mock()
    assert await db.create_task_instance(template,'2026-12-26',3) is None
    conn.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_backfill_only_missing_unaccepted_today_recurring_tasks(monkeypatch):
    conn=SimpleNamespace(execute=AsyncMock(return_value='INSERT 0 2'))
    monkeypatch.setattr(db,'pool',lambda:pool_for(conn))
    assert await db.prepare_standard_assignments('2026-12-26')==2
    sql,day=conn.execute.await_args.args
    for clause in ["t.date=$1","t.template_id IS NOT NULL","t.ack_at IS NULL","t.status='pending'","NOT t.rollover_missed","ON CONFLICT(task_id) DO NOTHING"]:
        assert clause in sql
    assert 'scheduled_time' not in sql  # all-day tasks must be delivered too
    assert day=='2026-12-26'


def test_day_card_uses_actual_duration_without_changing_planned_start_or_points():
    src=Path('app/web/static/app.js').read_text()
    function=src[src.index('function taskCardHtml('):src.index('async function prepareTaskReport(')]
    esc=next(line for line in src.splitlines() if line.startswith('function esc('))
    script=esc+function+'''
const ME={id:1,florists:[]},pendingTasks=new Set();
function urgencyOf(){return {cls:'urg-today',label:'Сегодня'};}function taskCardColor(){return 'neutral';}
function fmt(v){return String(v);}function hoursAndMinutes(v){return v+' мин';}
const task={id:1,title:'Проверить воду',duration_min:180,scheduled_time:'11:15',points:3};
console.log(JSON.stringify({plan:taskCardHtml(task),fact:taskCardHtml({...task,actual_minutes:45}),task}));
'''
    result=json.loads(subprocess.check_output(['node','-e',script],text=True))
    assert '180 мин' in result['plan'] and '45 мин' in result['fact'] and '180 мин' not in result['fact']
    assert 'Фактическое время' in result['fact'] and '>11:15</time>' in result['fact']
    assert result['task']['duration_min']==180 and result['task']['points']==3


def test_reason_prompt_removed_in_both_clients_and_short_confirmation_remains():
    src=Path('app/web/static/app.js').read_text()
    assert 'showcaseReasonForm' not in src and 'Причины непродаж</summary>' not in src
    assert 'confirmShowcaseAction(row, action)' in src and 'showcaseActionConfirm' in src
    bot=Path('app/bot/handlers.py').read_text()
    assert '<b>Причина непродажи</b>' not in bot
