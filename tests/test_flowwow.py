import os
from unittest.mock import AsyncMock, patch

import httpx
import pytest

os.environ.setdefault("BOT_TOKEN", "123456:local-check")
os.environ.setdefault("DATABASE_URL", "postgresql://localhost/ren_test")
os.environ["FLOWWOW_TOKEN"] = "fw-test"
os.environ["FLOWWOW_SHOP_ID"] = "260"

from app import flowwow


def test_normalize_order_and_api_card():
    raw = {
        "id": 5202232, "shopId": 260, "status": 5, "createdDate": 1797000000,
        "deliveryDateFrom": 1797094800, "deliveryDateTo": 1797098400,
        "deliveryType": 5, "address": "СПб; Литейный 1",
        "price": "4600.00", "user": {"name": "Анна", "phone": ""},
        "photoBeforeUrl": "https://example.com/fw.jpg",
        "products": [{"name": "Букет №1", "offerId": "REN-1", "count": 1, "price": "4600.00", "discount": "0", "images": []}],
    }
    order = flowwow.normalize_order(raw)
    assert order["id"] == 5202232
    assert order["status"] == 5
    assert order["price_kopecks"] == 460000
    card = flowwow.to_api_order(order)
    assert card["source"] == "flowwow"
    assert card["flowwow_status_label"] == "Собран (фото загружено)"
    assert card["amount"] == 4600
    assert card["prepaid"] == 4600
    assert card["refs"] == ["https://example.com/fw.jpg"]


def test_order_photos_keep_all_provider_urls_and_remove_duplicate_references():
    source = {'id':7, 'price':'1000', 'photoBeforeUrl':'https://example.com/assembled.jpg',
              'products':[{'name':'Букет','images':['https://example.com/original.jpg?signature=keep',
                                                  'https://example.com/second.jpg']},
                          {'name':'Букет 2','images':['https://example.com/second.jpg']}]}
    saved = flowwow.normalize_order(source)
    card = flowwow.to_api_order(saved)
    assert card['refs'] == ['https://example.com/assembled.jpg',
                            'https://example.com/original.jpg?signature=keep',
                            'https://example.com/second.jpg']
    assert saved['photo_url'] == source['photoBeforeUrl']
    assert source['products'][0]['images'][0] in saved['items_json']


def test_legacy_saved_product_photo_is_available_before_next_sync():
    import json
    saved = flowwow.normalize_order({'id':7, 'price':'1000'})
    saved['items_json'] = json.dumps([{'name':'Букет','count':1,'image':'https://example.com/full.jpg'}])
    assert flowwow.to_api_order(saved)['refs'] == ['https://example.com/full.jpg']


@pytest.mark.asyncio
async def test_fetch_orders_retries_on_423():
    calls = 0
    async def handler(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(423, json={"message": "locked"})
        return httpx.Response(200, json={"items": [{"id": 1, "status": 1, "createdDate": 1797760000}]})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url=flowwow.FLOWWOW_BASE) as client:
        with patch("asyncio.sleep", AsyncMock()):
            orders = await flowwow.fetch_orders(client, flowwow.date(2026, 12, 20), flowwow.date(2026, 12, 25))
    assert calls == 2
    assert orders[0]["id"] == 1


@pytest.mark.asyncio
async def test_sync_keeps_manual_and_deleted_demand_links_across_repeated_runs(monkeypatch):
    links = {1: "manually-edited-demand", 2: "deleted-demand"}
    raw_orders = [{"id": number, "status": 5} for number in [1, 2, 3]]
    async def stored_links(ids):
        return {key: value for key, value in links.items() if key in ids}
    async def save_link(number, link):
        links[number] = link
    monkeypatch.setattr(flowwow, "configured", lambda: True)
    monkeypatch.setattr(flowwow, "fetch_orders", AsyncMock(return_value=raw_orders))
    monkeypatch.setattr(flowwow, "_get_json", AsyncMock(return_value={}))
    monkeypatch.setattr(flowwow, "normalize_order", lambda raw: {**raw, "delivery_date": "2026-12-20"})
    monkeypatch.setattr(flowwow.db, "get_flowwow_demand_ids", stored_links)
    monkeypatch.setattr(flowwow.db, "get_scheduled_florists", AsyncMock(return_value=[]))
    monkeypatch.setattr(flowwow.db, "upsert_flowwow_order", AsyncMock(return_value=False))
    monkeypatch.setattr(flowwow.db, "set_flowwow_demand_id", save_link)
    creator = AsyncMock(return_value="new-demand")
    monkeypatch.setattr(flowwow, "ensure_moysklad_demand", creator)
    await flowwow.sync_flowwow_orders()
    await flowwow.sync_flowwow_orders()
    creator.assert_awaited_once()
    assert creator.await_args.args[0]["id"] == 3
    assert links == {1: "manually-edited-demand", 2: "deleted-demand", 3: "new-demand"}


@pytest.mark.asyncio
async def test_persisted_deleted_demand_does_not_touch_moysklad(monkeypatch):
    monkeypatch.setattr(flowwow, "_configured_token", lambda: "ms")
    factory = AsyncMock()
    monkeypatch.setattr(flowwow.httpx, "AsyncClient", factory)
    await flowwow.ensure_moysklad_demand({"id": 2, "status": 5, "ms_demand_id": "deleted-demand"})
    factory.assert_not_called()


@pytest.mark.asyncio
async def test_new_future_order_is_not_delayed_by_two_week_delivery_window():
    future = int(flowwow.datetime(2027, 3, 1, tzinfo=flowwow.timezone.utc).timestamp())
    past = int(flowwow.datetime(2026, 11, 1, tzinfo=flowwow.timezone.utc).timestamp())
    orders = [{'id': 1, 'status': 1, 'deliveryDateFrom': future},
              {'id': 2, 'status': 2, 'deliveryDateFrom': future},
              {'id': 3, 'status': 6, 'deliveryDateFrom': future},
              {'id': 4, 'status': 1, 'deliveryDateFrom': past}]
    async def handler(request):
        return httpx.Response(200, json={'items': orders})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=flowwow.FLOWWOW_BASE) as client:
        result = await flowwow.fetch_orders(client, flowwow.date(2026, 12, 20), flowwow.date(2027, 1, 5))
    assert [order['id'] for order in result] == [1, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize('status', [1, 2, 3, 4, 5, 7, 10, 11, 12])
@pytest.mark.parametrize('finance_available', [True, False])
async def test_incoming_order_creates_once_and_uses_settlement_before_assembly(monkeypatch, status, finance_available):
    links = {}
    detail = {'costDetails': {'currency': 'RUB', **{key: {'value': value} for key, value in {
        'productPrice': 31500, 'dopProductPrice': 0, 'delivery': 0,
        'commissionSum': 12490, 'clientBonuses': 1153, 'rentCost': 0,
        'deliveryCompensationCost': 153,
    }.items()}}}
    async def stored_links(ids):
        return dict(links)
    async def save_link(number, link):
        links[number] = link
    async def create(order):
        if finance_available:
            assert order['settlement']['net_kopecks'] == 1770400
        else:
            assert order['settlement'] is None
        return 'first-demand'
    monkeypatch.setattr(flowwow, 'configured', lambda: True)
    monkeypatch.setattr(flowwow, 'fetch_orders', AsyncMock(return_value=[{'id': 42, 'status': status}]))
    monkeypatch.setattr(flowwow, '_get_json', AsyncMock(return_value=detail if finance_available else {}))
    monkeypatch.setattr(flowwow, 'normalize_order', lambda raw: {**raw, 'delivery_date': '2099-12-23'})
    monkeypatch.setattr(flowwow.db, 'get_flowwow_demand_ids', stored_links)
    monkeypatch.setattr(flowwow.db, 'get_scheduled_florists', AsyncMock(return_value=[]))
    monkeypatch.setattr(flowwow.db, 'upsert_flowwow_order', AsyncMock(return_value=True))
    monkeypatch.setattr(flowwow.db, 'set_flowwow_demand_id', save_link)
    creator = AsyncMock(side_effect=create)
    monkeypatch.setattr(flowwow, 'ensure_moysklad_demand', creator)
    await flowwow.sync_flowwow_orders()
    await flowwow.sync_flowwow_orders()
    creator.assert_awaited_once()
    assert links == {42: 'first-demand'}
    assert flowwow.SCORED_STATUSES == {3, 4, 5, 7, 10}


@pytest.mark.asyncio
@pytest.mark.parametrize('status', [6, 9, 99])
async def test_cancelled_or_unknown_order_never_creates_shipment(monkeypatch, status):
    monkeypatch.setattr(flowwow, '_configured_token', lambda: 'ms')
    factory = AsyncMock()
    monkeypatch.setattr(flowwow.httpx, 'AsyncClient', factory)
    assert await flowwow.ensure_moysklad_demand({'id': 42, 'status': status}) is None
    factory.assert_not_called()
