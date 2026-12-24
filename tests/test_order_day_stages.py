import json
from pathlib import Path
import subprocess

SRC=Path('app/web/static/app.js').read_text()
DATES=SRC[SRC.index('function addDays('):SRC.index('function esc(')]
PROJECT=SRC[SRC.index('function dayOrderStage('):SRC.index('// ── Загрузка данных')]
ESC=next(line for line in SRC.splitlines() if line.startswith('function esc('))
CARDS=SRC[SRC.index('function flowwowDayCardHtml('):SRC.index('function showActionError(')]
ROWS=SRC[SRC.index('function dayTaskRows('):SRC.index('async function refreshDayOrders(')]


def run(script):return json.loads(subprocess.check_output(['node','-e',script],text=True))


def test_wedding_and_regular_assembly_is_previous_day_and_dispatch_is_due_day():
    result=run(DATES+PROJECT+'''
console.log(JSON.stringify(['wedding','regular'].map(type=>{
 const o={id:1,type,date:'2027-01-01'};
 return [dayOrderStage(o,'2026-12-30'),dayOrderStage(o,'2026-12-31'),dayOrderStage(o,'2027-01-01')];
})));''')
    assert result==[[None,'assembly','dispatch'],[None,'assembly','dispatch']]
    result=run(DATES+PROJECT+'''const o={source:'flowwow',date:'2027-01-01'};
console.log(JSON.stringify([dayOrderStage(o,'2026-12-31'),dayOrderStage(o,'2027-01-01')]));''')
    assert result==[None,'flowwow']


def test_assembly_completion_does_not_complete_dispatch_and_cards_open_the_same_order():
    result=run(ESC+'\n'+CARDS+ROWS+'''
const state={dayFilter:null};
function shortDay(day){return day;}
function taskCardHtml(t){return '<TASK>'+t.title+'</TASK>';}
function approvalCard(o){return '<APPROVAL>';}
const order={id:19,type:'wedding',date:'2026-12-25',time:'15:00',end_time:'16:00',client:'Анна <script>',status:'assembled',refs:[]};
const assembly=dayTaskRows([],[],false,[{...order,day_stage:'assembly'}]);
const dispatch=dayTaskRows([],[],false,[{...order,day_stage:'dispatch',delivery_mode:'delivery'}]);
const pickup=localOrderDayCardHtml({...order,day_stage:'dispatch',delivery_mode:'pickup'});
const regular=localOrderDayCardHtml({...order,type:'regular',status:'confirmed',day_stage:'assembly'});
state.dayFilter='open';
console.log(JSON.stringify({assembly,dispatch,pickup,regular,hidden:dayTaskRows([],[],false,[{...order,day_stage:'assembly'}])}));''')
    assert 'Выполнено (1)' in result['assembly'] and '<s>Собрать · свадебный букет' in result['assembly']
    assert 'Выполнено (' not in result['dispatch'] and 'Отправить · свадебный букет' in result['dispatch']
    assert 'Выдать · свадебный букет' in result['pickup']
    assert 'Собрать · обычный заказ' in result['regular'] and 'task-tone-red' in result['regular']
    assert 'task-tone-pink' in result['dispatch']
    assert all('data-day-order="19"' in result[key] for key in ['assembly','dispatch','pickup','regular'])
    assert '&lt;script&gt;' in result['assembly'] and '<script>' not in result['assembly']
    assert 'data-day-order' not in result['hidden']
    assert all('data-toggle' not in result[key] and 'б.' not in result[key] for key in ['assembly','dispatch','regular'])
    assert 'openEditOrderModal(localOrder.dataset.dayOrder)' in SRC


def test_load_day_requests_one_range_and_keeps_only_the_two_order_stages():
    load=SRC[SRC.index('async function loadDayData('):SRC.index('function loadStats(')]
    setup='''const state={role:'all'};function daySales(rows){return rows;}const calls=[];
async function api(path){calls.push(path);return path.startsWith('/api/tasks')?{day_tasks:[]}:path.startsWith('/api/sales')?{sales:[]}:{orders:[
{id:1,type:'regular',date:'2026-12-24'},{id:2,type:'wedding',date:'2026-12-25'},{id:3,type:'wedding',date:'2026-12-26'},
{id:'fw-4',source:'flowwow',date:'2026-12-25'}]};}
'''
    result=run(DATES+PROJECT+setup+load+'''(async()=>{const r=await loadDayData('2026-12-24',null);console.log(JSON.stringify({orders:r.orders,calls}));})();''')
    assert [(row['id'],row['day_stage']) for row in result['orders']]==[(1,'dispatch'),(2,'assembly')]
    assert '/api/orders?date_from=2026-12-24&date_to=2026-12-25' in result['calls']
