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
            return httpx.Response(200,json={'rows':[{'name':'03520'},{'name':'FW-99999999'}]})
        assert request.method=='POST'
        body=json.loads(request.content);writes.append(body)
        stored={'id':DOC,**body}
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
    assert len(writes)==1 and writes[0]['name']=='03521'
    assert writes[0]['externalCode']=='flowwow:42' and 'Flowwow №42' in writes[0]['description']
    assert stored['name']=='Ручной номер'


@pytest.fixture(autouse=True)
def empty_cost_cache():
    costs._cache.clear();costs._inflight.clear();costs._audited.clear()
    costs._gate=asyncio.Semaphore(4)


def position(ref=FLOWER, kind='product', quantity=5, **extra):
    return {'quantity':quantity,'price':99999999,'assortment':{'meta':{
        'href':flowwow.API_ROOT+f'entity/{kind}/{ref}','type':kind}},**extra}


def operation(doc=DOC, quantity=-5, cost=100000):
    return {'operation':{'meta':{'href':flowwow.API_ROOT+f'entity/demand/{doc}','type':'demand'}},
            'stock':quantity,'sumCost':cost}


@pytest.mark.asyncio
@pytest.mark.parametrize('native_cost', [0,100000,-100000])
async def test_actual_operation_cost_is_used_without_sale_price_or_buyprice(native_cost,monkeypatch):
    async def read(path,params):
        if path.endswith('/positions'):return {'rows':[position()]}
        return {'rows':[operation(cost=native_cost),operation(doc=OTHER,cost=999999)]}
    monkeypatch.setattr(costs,'_read_collection',read)
    assert await costs.shipment_cost({'id':DOC,'applicable':True})==abs(native_cost)


@pytest.mark.asyncio
@pytest.mark.parametrize('row',[{},operation(quantity=-4),operation(quantity=5),
    {'operation':operation()['operation'],'stock':-5},operation(cost=True),operation(cost='NaN')])
async def test_missing_incomplete_or_ambiguous_cost_does_not_become_zero(row,monkeypatch):
    async def read(path,params):
        return {'rows':[position()] if path.endswith('/positions') else [row]}
    monkeypatch.setattr(costs,'_read_collection',read)
    assert await costs.shipment_cost({'id':DOC}) is None


@pytest.mark.asyncio
async def test_component_cache_is_shared_across_shipments_and_adds_document_service_cost(monkeypatch):
    calls=[]
    async def read(path,params):
        calls.append(path)
        if path.endswith('/positions'):
            quantity=5 if DOC in path else 10
            return {'rows':[position(quantity=quantity),position(ref=SERVICE,kind='service',quantity=2,cost=1500)]}
        return {'rows':[operation(),operation(doc=OTHER,quantity=-10,cost=200000)]}
    monkeypatch.setattr(costs,'_read_collection',read)
    assert await asyncio.gather(costs.shipment_cost({'id':DOC}),costs.shipment_cost({'id':OTHER}))==[103000,203000]
    assert calls.count('report/byoperations/stock')==1


@pytest.mark.asyncio
async def test_cost_permission_failure_does_not_hide_inventory_or_invent_cost(monkeypatch):
    monkeypatch.setattr(costs,'_read_collection',AsyncMock(side_effect=HTTPException(502,'Нет доступа')))
    assert await costs.shipment_cost({'id':DOC}) is None
    assert await costs.shipment_cost({'id':DOC,'applicable':False}) is None
