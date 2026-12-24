"""Approved five-stage local order flow, without duplicate Day cards."""
import json
from pathlib import Path
import subprocess
from unittest.mock import AsyncMock

import pytest
from app.order_workflow import ORDER_STATUSES, order_status, order_status_label, approvals_for_day

SOURCE = Path('app/web/static/app.js').read_text()
ESC = next(line for line in SOURCE.splitlines() if line.startswith('function esc('))
CARDS = SOURCE[SOURCE.index('function orderPickup('):SOURCE.index('function completedTaskRow(')]
ROWS = SOURCE[SOURCE.index('function dayTaskRows('):SOURCE.index('async function refreshDayOrders(')]
APPROVAL = SOURCE[SOURCE.index('function approvalCard('):SOURCE.index('async function loadShipments(')]


def run(script):
    return json.loads(subprocess.check_output(['node', '-e', script], text=True))


@pytest.mark.parametrize('mode,label', [('delivery', 'Отправлен'), ('pickup', 'Выдан')])
def test_chain_is_one_existing_order_and_final_completion_only(mode, label):
    setup = ESC + CARDS + ROWS + APPROVAL + '''
const state={dayFilter:null};function shortDay(day){return day;}
function taskCardHtml(task){return '<TASK>'+task.title+'</TASK>';}
function flowwowDayCardHtml(){throw new Error('local flow must not call Flowwow');}
const order={id:19,type:'regular',date:'2026-12-25',client:'Анна <script>',day_stage:'assembly',delivery_mode:MODE};
const approval={order_id:19,delivery_date:order.date,client:order.client,type:'regular'};
const result=['new','confirmed','assembled','sent','done'].map(status=>
 dayTaskRows([{title:'Рабочая задача',scheduled_time:'10:00',done:false}], [{...approval,status}],false,[{...order,status}]));
state.dayFilter='open';
console.log(JSON.stringify({result,onlyOpen:dayTaskRows([],[],false,[{...order,status:'done'}])}));
'''.replace('MODE', json.dumps(mode))
    output = run(setup)
    for index, next_status in enumerate(['confirmed', 'assembled', 'sent', 'done']):
        html = output['result'][index]
        assert html.count('data-local-order-id="19"') == 1
        assert html.count('data-day-order="19"') == 1
        assert html.count('data-day-order-status="19"') == 1
        assert f'data-next-status="{next_status}"' in html
        assert 'Выполнено (' not in html
        assert html.index('data-local-order-id') < html.index('Рабочая задача')
        assert '<script>' not in html and '&lt;script&gt;' in html
    assert f'>{label}</button>' in output['result'][2]
    completed = output['result'][4]
    assert 'data-local-order-id' not in completed
    assert completed.count('data-day-order="19"') == 1
    assert completed.index('Рабочая задача') < completed.index('Выполнено (1)')
    assert '<s>Выполнен ·' in completed
    assert 'data-day-order' not in output['onlyOpen']


def test_shared_status_and_legacy_history_are_preserved():
    assert list(ORDER_STATUSES) == ['new', 'confirmed', 'assembled', 'sent', 'done']
    assert order_status('delivered') == 'done'
    assert order_status('in_progress') == 'assembled'
    assert order_status('sent') == 'sent'
    assert order_status_label('sent', {'details': '{"delivery_mode":"pickup"}'}) == 'Выдан'
    assert order_status_label('sent', {'delivery': 'Самовывоз'}) == 'Выдан'
    assert order_status_label('sent', {'delivery_mode': 'delivery', 'delivery': 'Самовывоз'}) == 'Отправлен'
    assert order_status_label('done', {}) == 'Выполнен'


@pytest.mark.asyncio
async def test_approval_projection_keeps_actual_status_and_pickup_mode(monkeypatch):
    from app import order_workflow as workflow
    monkeypatch.setattr(workflow.db, 'get_orders', AsyncMock(return_value=[{
        'id':19,'type':'wedding','date':'2026-12-26','client':'Анна',
        'status':'sent','assigned_to':3,'details':'{"delivery_mode":"pickup"}',
    }]))
    monkeypatch.setattr(workflow, 'is_manager', AsyncMock(return_value=True))
    result = await approvals_for_day('2026-12-24', {'id':1})
    assert result[0]['status'] == 'sent' and result[0]['delivery_mode'] == 'pickup'
    assert result[0]['done'] is True  # approval completed, order still not done
