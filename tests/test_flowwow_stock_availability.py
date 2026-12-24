import json
from unittest.mock import AsyncMock
from decimal import Decimal
import httpx
import pytest
from app import flowwow_composition as composition

ROOT=composition.API_ROOT
STORE={'meta':{'href':ROOT+'entity/store/store-id'}}


def product(ref='rose',name='Роза',price=50000):
    return {'name':name,'meta':{'href':ROOT+'entity/product/'+ref,'type':'product'},'salePrices':[{'value':price}]}


def row(ref='rose',stock=10,quantity=10):
    return {'meta':product(ref)['meta'],'stock':stock,'quantity':quantity}


@pytest.mark.asyncio
async def test_checks_target_store_and_merged_quantity_without_partial_replacement():
    calls=[]
    def respond(request):
        calls.append(request)
        return httpx.Response(200,json={'rows':[row(stock=8,quantity=8)],'meta':{'size':1}})
    unresolved=[]
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        kept=await composition.available_components(client,[(product(),5),(product(),5)],STORE,{},unresolved)
    assert kept==[]
    assert 'Роза × 10' in unresolved[0] and 'недостаточно остатка' in unresolved[0]
    query=calls[0].url.params['filter']
    assert 'store='+STORE['meta']['href'] in query and 'stockMode=all' in query and 'quantityMode=all' in query
    assert all(call.method=='GET' for call in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize('stock,available,expected',[(5,5,True),(5,3,False),(0,5,False),(-1,-1,False)])
async def test_uses_both_physical_stock_and_available_quantity(stock,available,expected):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request:
        httpx.Response(200,json={'rows':[row(stock=stock,quantity=available)]}))) as client:
        kept=await composition.available_components(client,[(product(),5)],STORE,{},[])
    assert bool(kept)==expected
    if kept:
        assert kept[0][1]==5 and kept[0][0]['salePrices']==[{'value':50000}]


@pytest.mark.asyncio
async def test_missing_stock_component_is_skipped_before_discount_allocation(monkeypatch):
    monkeypatch.setattr(composition,'recipe',AsyncMock(return_value=[('Роза',5),('Лента',1)]))
    monkeypatch.setattr(composition,'stocked_product',AsyncMock(side_effect=[product(),product('ribbon','Лента',5000)]))
    unresolved=[]
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request:
        httpx.Response(200,json={'rows':[row('ribbon',1,1)]}))) as client:
        positions=await composition.demand_positions(client,{'items_json':json.dumps([{'count':1}]),'price_kopecks':350000},
            shop_id=1,flowwow_headers={},moysklad_headers={},unresolved=unresolved,store=STORE)
    assert len(positions)==1 and positions[0]['quantity']==1 and positions[0]['price']==5000
    assert positions[0]['discount']==0
    assert unresolved and 'Роза' in unresolved[0]


@pytest.mark.asyncio
@pytest.mark.parametrize('status,payload',[(403,{}),(200,{'rows':[],'meta':{'size':1}}),(200,{'rows':[row(stock='NaN')]})])
async def test_access_or_incomplete_stock_response_is_not_zero_stock(status,payload):
    unresolved=[]
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request:
        httpx.Response(status,json=payload))) as client:
        with pytest.raises((httpx.HTTPStatusError,RuntimeError)):
            await composition.available_components(client,[(product(),5)],STORE,{},unresolved)
    assert unresolved==[]
