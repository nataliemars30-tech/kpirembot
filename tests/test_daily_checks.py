import json
from datetime import date
from pathlib import Path
import subprocess
from unittest.mock import AsyncMock

import pytest
from app import standards


@pytest.mark.parametrize('bad', [None, [], ['11:15'], ['11:15','11:15'], ['24:00','20:00'], ['1:15','20:00'], [1,'20:00']])
def test_invalid_daily_times_are_rejected(bad):
    with pytest.raises(ValueError):
        standards.repeat_times(bad)


def test_daily_times_are_sorted_without_changing_their_values():
    assert standards.repeat_times(['20:00','11:15']) == ['11:15','20:00']


@pytest.mark.asyncio
async def test_two_independent_daily_checks_survive_regeneration_and_next_shift(monkeypatch):
    template = {'id':9,'kind':'daily','scheduled_time':'11:15','assign_mode':'shift',
                'config':json.dumps({'times':['11:15','20:00'],'start_date':'2026-12-22'})}
    saved = {}
    deleted = {('2026-12-22','20:00')}
    async def has_task(template_id, day, slot):
        return (day, slot) in saved or (day, slot) in deleted
    async def create(task, day, assignee):
        key = (day, task['scheduled_time'])
        assert key not in saved
        saved[key] = (len(saved)+1, assignee)
        return saved[key][0]
    monkeypatch.setattr(standards.db,'has_task_for_template',has_task)
    monkeypatch.setattr(standards.db,'create_task_instance',create)
    monkeypatch.setattr(standards.db,'get_scheduled_florists',AsyncMock(side_effect=lambda day:[{'id':3 if day=='2026-12-22' else 4}]))
    assert len(await standards.ensure_recurring_range(template,date(2026,12,22),2)) == 3
    assert saved[('2026-12-22','11:15')][1] == 3
    assert ('2026-12-22','20:00') not in saved
    assert saved[('2026-12-23','11:15')][1] == saved[('2026-12-23','20:00')][1] == 4
    assert await standards.ensure_recurring_range(template,date(2026,12,22),2) == []


def test_calendar_shows_next_check_and_reveals_due_check_when_previous_is_overdue():
    source = Path('app/web/static/app.js').read_text()
    functions = source[source.index('function calendarTaskVisible('):source.index('function calendarNavigation(')]
    script = 'function matchesTaskRole(){return true;}\n'+functions+'''
const morning={id:1,template_id:9,date:'2026-12-22',scheduled_time:'11:15',recurrence_times:['11:15','20:00'],future_occurrence:false};
const evening={...morning,id:2,scheduled_time:'20:00',future_occurrence:true};
const early=new Date('2026-12-22T08:00:00Z'),due=new Date('2026-12-22T17:00:00Z');
console.log(JSON.stringify({
 early:[morning,evening].map(t=>calendarTaskVisible(t)&&calendarSequenceVisible(t,early)),
 overdue:[morning,evening].map(t=>calendarTaskVisible(t)&&calendarSequenceVisible(t,due)),
 afterMorning:[{...morning,done:true},{...evening,future_occurrence:false}].map(t=>calendarTaskVisible(t)&&calendarSequenceVisible(t,early)),
 tomorrow:calendarSequenceVisible({...morning,date:'2026-12-23',future_occurrence:true},early),
 afterBoth:calendarSequenceVisible({...morning,date:'2026-12-23',future_occurrence:false},early)
}));'''
    result = json.loads(subprocess.check_output(['node','-e',script],text=True))
    assert result == {'early':[True,False],'overdue':[True,True],'afterMorning':[False,True],'tomorrow':False,'afterBoth':True}
