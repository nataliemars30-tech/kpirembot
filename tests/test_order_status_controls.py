from pathlib import Path
import json
import subprocess
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from app import db


def test_status_controls_show_pending_confirmed_and_rollback_without_double_post():
    source=Path('app/web/static/app.js').read_text()
    function=source[source.index('const ORDER_STATES ='):source.index('async function renderInventory(')]
    script='''const assert=require('node:assert/strict');
const ME={role:'director'},pendingOrders=new Set(),state={ordersCache:{}};let errors=[],renders=0;
const tg=null;function render(){renders++;}function showActionError(e){errors.push(e.message);}
function chip(status){const attrs={'aria-pressed':String(status==='confirmed')};const classes=new Set();return {
 dataset:{status},disabled:status==='confirmed',getAttribute:k=>attrs[k],setAttribute:(k,v)=>attrs[k]=v,
 classList:{toggle:(k,on)=>on?classes.add(k):classes.delete(k),remove:k=>classes.delete(k),contains:k=>classes.has(k)}};}
const chips=['new','confirmed','assembled','done'].map(chip),feedback={textContent:''},submit={disabled:false};
const form={dataset:{orderId:'19'},elements:{status:{value:'confirmed'}},orderRecord:{status:'confirmed'},querySelector:()=>submit};
const document={getElementById:()=>form,querySelectorAll:s=>s.includes('feedback')?[feedback]:[{querySelectorAll:()=>chips}]};
let release,calls=[];
async function api(path,options){calls.push(path);if(options)return new Promise(r=>release=r);return {status:'assembled'};}
''' + source[source.index('function orderPickup('):source.index('function localOrderDayCardHtml(')] + function + '''
(async()=>{
const first=changeOrderStatus(19,'assembled',chips[2]);
assert.equal(chips[2].getAttribute('aria-pressed'),'true');assert.ok(chips[2].classList.contains('is-pending'));
assert.ok(chips.every(b=>b.disabled));assert.equal(feedback.textContent,'Сохраняю статус…');assert.ok(submit.disabled);
await changeOrderStatus(19,'done',chips[3]);assert.equal(calls.length,1);
release({ok:true});await first;
assert.equal(form.elements.status.value,'assembled');assert.equal(form.orderRecord.status,'assembled');
assert.equal(feedback.textContent,'Сохранено: Собран');assert.equal(chips[0].disabled,false);
assert.equal(chips[2].getAttribute('aria-pressed'),'true');assert.ok(!chips[2].classList.contains('is-pending'));
assert.equal(pendingOrders.size,0);assert.equal(submit.disabled,false);assert.equal(renders,1);
api=async()=>{throw new Error('API error');};
await changeOrderStatus(19,'done',chips[3]);
assert.equal(form.elements.status.value,'assembled');assert.equal(chips[2].getAttribute('aria-pressed'),'true');
assert.equal(chips[3].getAttribute('aria-pressed'),'false');assert.ok(feedback.textContent.startsWith('Не сохранено'));
assert.deepEqual(errors,['API error']);assert.equal(pendingOrders.size,0);assert.equal(submit.disabled,false);
console.log(JSON.stringify({pass:true}));
})().catch(e=>{console.error(e);process.exit(1)});'''
    assert json.loads(subprocess.check_output(['node','-e',script],text=True))=={'pass':True}


@pytest.mark.asyncio
async def test_db_update_order_returns_persisted_id_for_status_endpoint(monkeypatch):
    fetchval=AsyncMock(return_value=19)
    @asynccontextmanager
    async def acquire():yield SimpleNamespace(fetchval=fetchval)
    monkeypatch.setattr(db,'pool',lambda:SimpleNamespace(acquire=acquire))
    assert await db.update_order(19,status='assembled')==19
    assert 'RETURNING id' in fetchval.await_args.args[0]
    assert fetchval.await_args.args[1:]==('assembled',19)
    fetchval.return_value=None
    assert await db.update_order(19,status='done') is None
