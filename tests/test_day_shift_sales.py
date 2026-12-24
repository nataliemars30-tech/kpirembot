import json
from pathlib import Path
import subprocess

SOURCE=Path('app/web/static/app.js').read_text()
SETTINGS=SOURCE[SOURCE.index('function addDays('):SOURCE.index('function esc(')] + SOURCE[SOURCE.index('function roleFloristId('):SOURCE.index('// ── Загрузка данных')]
BAR=SOURCE[SOURCE.index('function renderShiftTime('):SOURCE.index('function shiftLateMinutes(')]


def run(script):
    return json.loads(subprocess.check_output(['node','-e',script],text=True))


def test_shared_shift_is_eleven_hours_and_personal_office_keeps_twelve_without_sales():
    result=run('let ME,state;\n'+SETTINGS+'''
const team=[{id:2,name:'Арсен',shift_staff:false},{id:3,name:'Аня',shift_staff:true},{id:4,name:'Кристина',shift_staff:true}];
let samples=[];
for(const [role,id,name,shift,filter] of [
 ['director',1,'Директор',false,'all'],['director',1,'Директор',false,'my'],
 ['director',1,'Директор',false,'2'],['director',1,'Директор',false,'4'],
 ['florist',4,'Кристина',true,'all'],['florist',4,'Кристина',true,'my'],
 ['florist',4,'Кристина',false,'my']]) {
 ME={role,id,name,shift_staff:shift,florists:team};state={role:filter};
 samples.push({settings:dayShiftSettings(),sales:daySales([{florist_id:3,minutes:30},{florist_id:4,minutes:45}],roleFloristId())});
}
console.log(JSON.stringify(samples));''')
    assert [row['settings']['shiftMinutes'] for row in result]==[660,720,720,660,660,660,660]
    assert [row['settings']['isOffice'] for row in result]==[False,True,True,False,False,False,False]
    assert result[0]['settings']['wholeShift']
    assert result[5]['sales']==[{'florist_id':4,'minutes':45}]


def test_bar_includes_shipment_time_once_and_recalculates_free_time():
    output=run('function hoursAndMinutes(n){return n+" мин";}\n'+BAR+
        '\nconsole.log(JSON.stringify(renderShiftTime(360,30,false,660)));')
    assert 'Смена 11 ч' in output
    assert 'Продажи · 30 мин' in output
    assert 'Занято 450 мин' in output and 'Свободно 210 мин' in output
    assert output.count('bar-sales')==1
    assert 'Смена 12 ч' not in output


def test_sales_update_refreshes_bar_even_when_order_status_does_not_change():
    refresh=SOURCE[SOURCE.index('async function refreshDayOrders('):SOURCE.index('setInterval(refreshDayOrders,')]
    result=run('''let ME={id:1,role:'director',shift_staff:false,name:'Директор',florists:[]};
let state={role:'all',tab:'day',dayProjection:{ds:'2026-12-24',orders:[],salesMins:0,isOff:false}};
const pendingOrders=new Set();let redraws=0;
const block={dataset:{minutes:'360'},innerHTML:''};
const document={visibilityState:'visible',getElementById:id=>id==='dayShiftBlock'?block:null};
function refreshDayListOnly(){redraws++;}
function renderShiftTime(...args){return JSON.stringify(args);}
async function api(path){return path.includes('/api/sales')?{sales:[{id:'one-demand',florist_id:4,minutes:30}]}:{orders:[]};}
''' + SETTINGS + refresh + '''
(async()=>{await refreshDayOrders();console.log(JSON.stringify({bar:JSON.parse(block.innerHTML),sales:state.dayProjection.salesMins,redraws}));})();''')
    assert result=={'bar':[360,30,False,660],'sales':30,'redraws':0}
