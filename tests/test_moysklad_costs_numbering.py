import asyncio
import json
from unittest.mock import AsyncMock, patch
from uuid import UUID

import httpx
import pytest
from fastapi import HTTPException

from app import flowwow, moysklad_costs as costs
from app.moysklad_numbering import demand_snapshot, next_plain_name

DOC = str(UUID(int=100))
OTHER = str(UUID(int=101))
FLOWER = str(UUID(int=200))
SERVICE = str(UUID(int=201))


@pytest.mark.parametrize('names, expected', [
    (['03520','FW-99999999','03519'], '03521'),
    (['00009','9','FW-20'], '00010'),
    (['FW-123'], '00001'),
    (['99999','FW-123'], '100000'),
    (['INV-99999','00127'], '00128'),
])
def test_plain_number_ignores_foreign_prefixed_sequences(names, expected):
    assert next_plain_name([{'name':name} for name in names]) == expected


@pytest.mark.asyncio
async def test_number_snapshot_does_not_allocate_from_an_incomplete_page():
    client = AsyncMock()
    client.get.return_value = httpx.Response(200, json={'rows':[], 'meta':{'size':2}}, request=httpx.Request('GET','https://example.com'))
    with pytest.raises(ValueError,match='Incomplete'):
        await demand_snapshot(client, {})


@pytest.mark.asyncio
async def test_new_flowwow_document_uses_plain_name_but_keeps_identity_and_manual_edits(monkeypatch):
    writes=[]
    stored=None
    organization={'meta':{'href':flowwow.API_ROOT+'entity/organization/'+str(UUID(int=300))}}
    def handler(request):
        nonlocal stored
        assert request.url.path.endswith('/entity/demand')
        if request.method=='GET':
            if request.url.params.get('filter','').startswith('externalCode='):
                return httpx.Response(200,json={'rows':[stored] if stored else []})
            raise AssertionError('Document creation must not enumerate the shipment archive')
        assert request.method=='POST'
        body=json.loads(request.content);writes.append(body)
        stored={'id':DOC,'name':'03521',**body}  # native MoySklad numbering
        return httpx.Response(201,json=stored)
    factory=httpx.AsyncClient
    monkeypatch.setattr(flowwow,'_configured_token',lambda:'fixture')
    monkeypatch.setattr(flowwow,'_moysklad_defaults',AsyncMock(return_value={
        'organization':organization,'agent':{},'store':{},'sales_channel':None}))
    monkeypatch.setattr(flowwow,'demand_positions',AsyncMock(return_value=[]))
    order={'id':42,'status':1,'delivery_date':'2026-12-23','time_from':'14:00',
           'client_name':'Тест','delivery_type':'Самовывоз','price_kopecks':500000}
    with patch.object(flowwow.httpx,'AsyncClient',side_effect=lambda **kw:factory(transport=httpx.MockTransport(handler),**kw)):
        assert await flowwow.ensure_moysklad_demand(order)==DOC
        stored['name']='Ручной номер'
        assert await flowwow.ensure_moysklad_demand(order)==DOC
    assert len(writes)==1 and 'name' not in writes[0]
    assert writes[0]['externalCode']=='flowwow:42' and 'Flowwow №42' in writes[0]['description']
    assert stored['name']=='Ручной номер'


@pytest.fixture(autouse=True)
def empty_cost_cache():
    costs._cache.clear();costs._inflight.clear();costs._audited.clear()
    costs._gate=asyncio.Semaphore(4)


def position(ref=FLOWER, kind='product', quantity=5, **extra):
    return {'quantity':quantity,'price':99999999,'assortment':{'meta':{
        'href':flowwow.API_ROOT+f'entity/{kind}/{ref}','type':kind}},**extra}


def shipment(doc=DOC):
    return {'id':doc,'moment':'2026-12-23 14:32:10.000','applicable':True,
            **{key:{'id':str(UUID(int=idx))} for idx,key in enumerate(('organization','store','agent'),300)}}


def profit(cost=100000, quantity=5, ref=FLOWER, kind='product'):
    return {'assortment':position(ref,kind)['assortment'], 'sellQuantity':quantity,
            'sellCostSum':cost,'sellSum':99999999}


@pytest.mark.asyncio
@pytest.mark.parametrize('native_cost', [0,100000,100000.4])
async def test_native_profit_cost_is_isolated_and_not_inferred_from_sale_price(native_cost,monkeypatch):
    calls=[]
    async def read(path,params):
        calls.append((path,params))
        if path=='entity/demand': return {'rows':[shipment()]}
        if path.endswith('/positions'): return {'rows':[position()]}
        return {'rows':[profit(native_cost)]}
    monkeypatch.setattr(costs,'_read_collection',read)
    assert await costs.shipment_cost(shipment())==round(native_cost)
    assert calls[-1][0]=='report/profit/byproduct'
    assert calls[-1][1]['momentFrom']=='2026-12-23 14:32:10'
    assert 'entityType=demand' in calls[-1][1]['filter']
    assert 'counterparty=' in calls[-1][1]['filter']


@pytest.mark.asyncio
@pytest.mark.parametrize('rows', [[],[profit(quantity=4)],[profit(cost=None)],
    [profit(cost=True)],[profit(cost='NaN')],[profit(cost=-1)],
    [profit(),profit(ref=SERVICE,kind='service',quantity=1)]])
async def test_incomplete_cost_stays_unknown(rows,monkeypatch):
    async def read(path,params):
        if path=='entity/demand': return {'rows':[shipment()]}
        return {'rows':[position()] if path.endswith('/positions') else rows}
    monkeypatch.setattr(costs,'_read_collection',read)
    assert await costs.shipment_cost(shipment()) is None


@pytest.mark.asyncio
async def test_ambiguous_time_window_is_not_a_document_cost(monkeypatch):
    read=AsyncMock(return_value={'rows':[shipment(),shipment(OTHER)]})
    monkeypatch.setattr(costs,'_read_collection',read)
    assert await costs.shipment_cost(shipment()) is None
    assert read.await_count==1


@pytest.mark.asyncio
async def test_no_context_or_draft_is_not_zero(monkeypatch):
    read=AsyncMock()
    monkeypatch.setattr(costs,'_read_collection',read)
    assert await costs.shipment_cost({'id':DOC}) is None
    assert await costs.shipment_cost({**shipment(),'applicable':False}) is None
    read.assert_not_awaited()


@pytest.mark.asyncio
async def test_cost_permission_failure_does_not_break_inventory(monkeypatch):
    monkeypatch.setattr(costs,'_read_collection',AsyncMock(side_effect=HTTPException(503,'Unavailable')))
    assert await costs.shipment_cost(shipment()) is None


def test_ordinary_number_repair_requires_proven_source_not_just_fw_prefix():
    from app.moysklad_numbering import ordinary_inherited_number
    row={'id':DOC,'name':'FW-123','moment':'2026-12-23 13:00:00','salesChannel':{'name':'Студия'}}
    assert ordinary_inherited_number(row,set(),set())
    assert not ordinary_inherited_number(row,{'123'},set())
    assert not ordinary_inherited_number(row,set(),{DOC})
    assert not ordinary_inherited_number({**row,'externalCode':'flowwow:123'},set(),set())
    assert not ordinary_inherited_number({**row,'description':'Заказ Flowwow'},set(),set())
    assert not ordinary_inherited_number({**row,'moment':'2026-12-22 13:00:00'},set(),set())
    assert not ordinary_inherited_number({**row,'salesChannel':{}},set(),set())
    assert ordinary_inherited_number({**row,'salesChannel':{},'state':{'name':'БУКЕТ-ВИТРИНА'}},set(),set())


@pytest.mark.asyncio
async def test_number_repair_only_writes_name_and_checks_live_document_again(monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from app import moysklad_numbering as numbering
    row={'id':DOC,'name':'FW-123','moment':'2026-12-23 13:00:00','sum':500000,
         'positions':{'rows':[{'price':100000,'quantity':5}]},'salesChannel':{'name':'Студия'}}
    writes=[]
    def transport(request):
        if request.method=='PUT':
            body=json.loads(request.content); writes.append(body);row.update(body)
        return httpx.Response(200,json={'rows':[row,{'name':'03573'}]} if request.url.path.endswith('/demand') else row)
    @asynccontextmanager
    async def transaction():yield
    @asynccontextmanager
    async def acquire():yield SimpleNamespace(transaction=transaction,execute=AsyncMock())
    monkeypatch.setattr(numbering.db,'pool',lambda:SimpleNamespace(acquire=acquire))
    receipt=AsyncMock();monkeypatch.setattr(numbering.db,'set_setting',receipt)
    marker=AsyncMock(return_value=None);monkeypatch.setattr(numbering.db,'get_setting',marker)
    monkeypatch.setattr(numbering,'_configured_token',lambda:'fixture')
    monkeypatch.setattr(numbering,'shipment_details',AsyncMock())
    factory=httpx.AsyncClient
    with patch.object(numbering.httpx,'AsyncClient',side_effect=lambda **kw:factory(transport=httpx.MockTransport(transport),**kw)):
        await numbering.repair_inherited_numbers([dict(row)],set(),set())
        marker.return_value='recorded'
        row['name']='FW-123'  # The owner changed the name back manually.
        await numbering.repair_inherited_numbers([dict(row,name='FW-123')],set(),set())
    assert writes==[{'name':'03574'}]
    assert row['sum']==500000 and row['positions']['rows'][0]['price']==100000
    assert json.loads(receipt.await_args.args[1])['old_name']=='FW-123'


@pytest.mark.asyncio
async def test_flowwow_poll_does_not_wait_for_retired_archive_audit(monkeypatch):
    from app.bot import scheduler
    from app import moysklad_numbering as numbering
    audit=AsyncMock(side_effect=AssertionError('Do not scan the shipment archive before polling orders'))
    sync=AsyncMock(return_value=0)
    monkeypatch.setattr(numbering,'audit_current_numbering',audit)
    monkeypatch.setattr(flowwow,'sync_flowwow_orders',sync)
    await scheduler.job_flowwow_sync(None)
    sync.assert_awaited_once();audit.assert_not_awaited()
