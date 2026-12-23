"""Retirement targets machine codes, never titles or historical rewards."""
import ast
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import db, flowwow
from app.bot import handlers, scheduler, task_completion
from app.legacy_tasks import LEGACY_TASK_TYPES, active_task_sql, is_builtin_task, retirement_preview, retirement_counts


@pytest.mark.parametrize('task_type', LEGACY_TASK_TYPES)
@pytest.mark.asyncio
async def test_old_creators_cannot_reappear_on_next_day_or_restart(monkeypatch, task_type):
    def forbidden_pool():
        pytest.fail('A retired creator attempted to access the database')
    monkeypatch.setattr(db, 'pool', forbidden_pool)
    bot = SimpleNamespace(send_message=AsyncMock())
    for day in ('2026-12-22', '2026-12-23', '2026-12-23'):
        monkeypatch.setattr(handlers, 'today', lambda: day)
        with pytest.raises(ValueError, match='отключены'):
            await db.create_task(task_type, 3, day, '14:00')
        assert await handlers.send_task(bot, {'id': 3}, task_type, '14:00', force=True) is None
        await handlers.send_missed_tasks(bot, {'id': 3}, '20:00')
        await handlers.resend_task_kb(bot, {'id': 3}, task_type, 1)
    bot.send_message.assert_not_awaited()


def test_filters_hide_only_standalone_legacy_tasks_and_preserve_history():
    conn = sqlite3.connect(':memory:')
    conn.execute('CREATE TABLE tasks (id INTEGER, type TEXT, template_id INTEGER, status TEXT, points REAL, title TEXT)')
    records = []
    for task_type in LEGACY_TASK_TYPES:
        for status in ('pending', 'in_hour', 'waiting_photo', 'no', 'missed', 'cancelled', 'done', 'rated', 'submitted', 'ack'):
            records.append((len(records)+1, task_type, None, status, 5.6, 'Витрина букетов'))
    for task_type, template_id in [('custom', None), ('standard', 9), *[(code, 9) for code in LEGACY_TASK_TYPES]]:
        records.append((len(records)+1, task_type, template_id, 'pending', 3.0, 'Витрина букетов'))
    conn.executemany('INSERT INTO tasks VALUES (?,?,?,?,?,?)', records)
    before = conn.execute('SELECT * FROM tasks ORDER BY id').fetchall()
    working = conn.execute(f'SELECT id FROM tasks t WHERE {active_task_sql("t")}').fetchall()
    visible = conn.execute(f'SELECT id FROM tasks t WHERE {active_task_sql("t", keep_completed=True)}').fetchall()
    assert {row[0] for row in working} == {row[0] for row in records if row[2] is not None or row[1] == 'custom'}
    assert {row[0] for row in visible} == {row[0] for row in records if row[2] is not None or row[1] == 'custom' or row[3] in ('done','rated','submitted','ack')}
    assert conn.execute('SELECT * FROM tasks ORDER BY id').fetchall() == before
    assert not is_builtin_task({'type':'standard', 'title':'Витрина букетов', 'template_id':9})
    assert not is_builtin_task({'type':'flowwow', 'template_id':9})
    assert not task_completion.can_complete({'type':'flowwow','template_id':None,'status':'pending'})
    with pytest.raises(ValueError):
        active_task_sql('t; DELETE FROM tasks')
    conn.close()


@pytest.mark.asyncio
async def test_inventory_is_read_only_and_separates_history(monkeypatch):
    @asynccontextmanager
    async def transaction():
        yield
    rows = [
        {'id':1, 'status':'pending', 'rollover_missed':False},
        {'id':2, 'status':'rated', 'rollover_missed':False},
        {'id':3, 'status':'missed', 'rollover_missed':True},
        {'id':4, 'status':'cancelled', 'rollover_missed':False},
    ]
    conn = SimpleNamespace(transaction=transaction, execute=AsyncMock(), fetch=AsyncMock(return_value=rows))
    @asynccontextmanager
    async def acquire():
        yield conn
    monkeypatch.setattr(db, 'pool', lambda: SimpleNamespace(acquire=acquire))
    result = await retirement_preview()
    assert [r['id'] for r in result['would_hide_open']] == [1]
    assert [r['id'] for r in result['preserve_history']] == [2,3]
    assert [r['id'] for r in result['already_cancelled']] == [4]
    assert result['database_changes'] is False
    conn.execute.assert_awaited_once_with('SET TRANSACTION READ ONLY')
    query, codes = conn.fetch.await_args.args
    assert 'SELECT' in query and 'template_id IS NULL' in query
    assert codes == list(LEGACY_TASK_TYPES)


@pytest.mark.asyncio
@pytest.mark.parametrize('command', [
    'cmd_manual_vitrina_bukety', 'cmd_manual_vitrina_komp', 'cmd_manual_flowwow',
    'cmd_test_vitrina', 'cmd_test_komp', 'cmd_test_flowwow',
])
async def test_old_manual_and_test_commands_do_not_delete_or_create_tasks(monkeypatch, command):
    monkeypatch.setattr(db, 'get_user', AsyncMock(return_value={'role':'florist'}))
    monkeypatch.setattr(handlers, 'is_director', AsyncMock(return_value=True))
    def forbidden_pool():
        pytest.fail('Old command attempted database mutation')
    monkeypatch.setattr(db, 'pool', forbidden_pool)
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(effective_user=SimpleNamespace(id=3), effective_message=message, message=message)
    context = SimpleNamespace(user_data={'manual_task_type':'flowwow'})
    await getattr(handlers, command)(update, context)
    assert 'отключены' in message.reply_text.await_args.args[0]
    assert message.reply_text.await_args.kwargs == {'parse_mode':'HTML'}
    if command.startswith('cmd_manual'):
        assert 'manual_task_type' not in context.user_data


def registered_jobs(source):
    return [node.args[0].args[0].id for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == 'add_job' and node.args and isinstance(node.args[0], ast.Call)
            and isinstance(node.args[0].func, ast.Name) and node.args[0].func.id == 'wrapn']


@pytest.mark.asyncio
async def test_startup_inventory_only_reads_counts(monkeypatch):
    conn = SimpleNamespace(fetch=AsyncMock(return_value=[{'type':'flowwow', 'hidden_open':2, 'stored_records':5}]))
    @asynccontextmanager
    async def acquire():
        yield conn
    monkeypatch.setattr(db, 'pool', lambda: SimpleNamespace(acquire=acquire))
    assert await retirement_counts() == {'flowwow': {'hidden_open':2, 'stored_records':5}}
    query, types, statuses = conn.fetch.await_args.args
    assert query.strip().startswith('SELECT') and 'template_id IS NULL' in query
    assert types == list(LEGACY_TASK_TYPES)
    assert statuses == ['done','rated','submitted','ack','cancelled']


@pytest.mark.asyncio
async def test_scheduler_restarts_keep_all_new_jobs_and_flowwow_import(monkeypatch):
    retired = {'job_vitrina_bouquets','job_vitrina_compositions','job_flowwow','job_flowwow_copy','job_all_task_reminders'}
    expected = [
        'recover_shift_notifications', 'job_shift_prompt', 'job_shift_reminder',
        'job_shift_followup', 'job_shift_escalation', 'job_generate_standards', 'job_generate_standards',
        'job_timeout_check', 'job_autorating', 'job_bouquet_check_4day', 'job_bouquet_check_6day',
        'job_composition_check_4day', 'job_custom_tasks', 'job_unacknowledged_task_alerts',
        'job_task_completions', 'job_task_assignments', 'job_explicit_task_reminders',
        'job_shift_journal_sync', 'job_showcase_sync', 'job_showcase', 'job_order_approvals',
        'job_order_reminders', 'job_mandatory_task_deadline', 'job_close_shift_prompt',
        'job_kpi_warning', 'job_weekly_report', 'job_monthly_report', 'job_flowwow_sync',
    ]
    assert sorted(registered_jobs(Path('app/bot/scheduler.py').read_text())) == sorted(expected)
    # Task evaluation is paused separately; its old job must not be scheduled.
    expected.remove('job_autorating')
    instances = []
    class FakeScheduler:
        def __init__(self, **kwargs):
            self.jobs = []
            instances.append(self)
        def add_job(self, callback, *args, **kwargs):
            enclosed = dict(zip(callback.__code__.co_freevars, [cell.cell_contents for cell in callback.__closure__]))
            self.jobs.append(enclosed['func'].__name__)
        def start(self):
            pass
    monkeypatch.setattr(scheduler, 'AsyncIOScheduler', FakeScheduler)
    monkeypatch.setattr(scheduler, 'retirement_counts', AsyncMock(return_value={}))
    monkeypatch.setattr(flowwow, 'configured', lambda: True)
    for day in (22, 23, 23):
        monkeypatch.setattr(scheduler, 'now_msk', lambda: datetime(2026,12,day,10,0))
        await scheduler.setup_scheduler(SimpleNamespace()).start()
        assert sorted(instances[-1].jobs) == sorted(expected)
        assert not retired.intersection(instances[-1].jobs)
        assert {'job_flowwow_sync', 'job_generate_standards', 'job_custom_tasks', 'job_task_assignments',
                'job_explicit_task_reminders', 'job_unacknowledged_task_alerts'} <= set(instances[-1].jobs)
