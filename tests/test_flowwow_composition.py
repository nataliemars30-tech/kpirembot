import json
from decimal import Decimal
from unittest.mock import patch, AsyncMock

import httpx
import pytest

from app import flowwow
from app.flowwow_composition import demand_positions, priced_positions


def product(name="Роза", number="rose"):
    return {"name": name, "meta": {"type": "product", "href": f"{flowwow.API_ROOT}entity/product/{number}"},
            "salePrices": [{"value": 50000}]}


@pytest.mark.asyncio
@pytest.mark.parametrize('has_known_product', [False, True])
async def test_missing_recipe_does_not_block_known_components_or_create_catalogue_entries(has_known_product):
    requests = []
    def handler(request):
        requests.append(request)
        if request.url.host == 'apis.flowwow.com':
            offer_id = json.loads(request.content)['offerIds'][0]
            return httpx.Response(200,json={'items':[{'offerId':offer_id, **({'consist':[
                {'name':'Роза','val':5,'measure':1}]} if offer_id=='known' else {})}]})
        assert request.method == 'GET'
        return httpx.Response(200,json={'rows':[product()]})
    items = [{'offer_id':'unknown','name':'Букет без состава','count':2}]
    if has_known_product:
        items.append({'offer_id':'known','name':'Букет с составом','count':1})
    unresolved=[]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        positions=await demand_positions(client,{'items_json':json.dumps(items),'price_kopecks':1770400},
            shop_id=260,flowwow_headers={},moysklad_headers={},unresolved=unresolved)
    assert len(positions) == int(has_known_product)
    if positions:
        assert positions[0]['quantity']==5 and positions[0]['price']==50000 and positions[0]['discount']==0
    assert 'Букет без состава' in unresolved[0] and '× 2' in unresolved[0]
    assert 'не списаны' in unresolved[0]
    assert not any(request.method=='POST' and request.url.host=='api.moysklad.ru' for request in requests)


@pytest.mark.asyncio
@pytest.mark.parametrize('items_missing', [False, True])
async def test_empty_missing_recipe_shipment_is_created_once_with_payout(monkeypatch, items_missing):
    current=None
    writes=[]
    def handler(request):
        nonlocal current
        if request.url.host=='apis.flowwow.com':
            return httpx.Response(200,json={'items':[{'offerId':'no-recipe'}]})
        assert request.url.path.endswith('/entity/demand')
        if request.method=='GET':return httpx.Response(200,json={'rows':[current] if current else []})
        assert request.method=='POST'
        body=json.loads(request.content);writes.append(body)
        current={'id':'created-empty',**body}
        return httpx.Response(201,json=current)
    monkeypatch.setattr(flowwow,'_configured_token',lambda:'ms')
    monkeypatch.setattr(flowwow,'_moysklad_defaults',AsyncMock(return_value={
        'organization':{},'agent':{},'store':{},'sales_channel':None}))
    order={'id':42,'status':1,'delivery_date':'2026-12-22','time_from':'14:00',
        'client_name':'Тест','delivery_type':'Самовывоз','price_kopecks':3150000,
        'items_json':json.dumps([] if items_missing else [{'offer_id':'no-recipe','count':1,'name':'Букет'}]),
        'settlement':{'paid_kopecks':3150000,'deductions_kopecks':1379600,'net_kopecks':1770400}}
    factory=httpx.AsyncClient
    with patch.object(flowwow.httpx,'AsyncClient',side_effect=lambda **kwargs:factory(transport=httpx.MockTransport(handler),**kwargs)):
        assert await flowwow.ensure_moysklad_demand(order)=='created-empty'
        current['description']='Ручная правка'
        assert await flowwow.ensure_moysklad_demand(order)=='created-empty'
    assert len(writes)==1 and writes[0]['positions']==[]
    assert 'к выплате 17704.00 ₽' in writes[0]['description']
    assert 'не списаны' in writes[0]['description']
    assert current['description']=='Ручная правка'


@pytest.mark.asyncio
async def test_recipe_stock_quantities_total_and_distinct_tokens():
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.host == "apis.flowwow.com":
            assert request.headers["Authorization"] == "Bearer fw"
            return httpx.Response(200, json={"items": [{
                "offerId": "REN-1", "consist": [
                    {"name": "Роза", "val": 5, "measure": 1},
                    {"name": "Лента", "val": 1, "measure": 1},
                    {"name": "роза", "val": 2, "measure": 1},
                ],
            }]})
        assert request.headers["Authorization"] == "Bearer ms"
        name = request.url.params["search"]
        return httpx.Response(200, json={"rows": [product(name, name)], "meta": {"size": 1}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        positions = await demand_positions(client, {
            "items_json": json.dumps([{"offer_id": "REN-1", "count": 2}]), "price_kopecks": 315000,
        }, shop_id=260, flowwow_headers={"Authorization": "Bearer fw"},
            moysklad_headers={"Authorization": "Bearer ms"})
    quantities = {}
    for position in positions:
        href = position["assortment"]["meta"]["href"]
        quantities[href] = quantities.get(href, 0) + position["quantity"]
    assert sorted(quantities.values()) == [2, 14]
    assert sum((Decimal(str(p["price"])) * p["quantity"] * (1 - Decimal(str(p.get("discount", 0))) / 100)).quantize(Decimal("1")) for p in positions) == 315000
    assert len(requests) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("stock", [[], [product(), product(number="another")]])
async def test_missing_or_ambiguous_stock_fails_without_writes(stock):
    def handler(request):
        if request.url.host == "apis.flowwow.com":
            return httpx.Response(200, json={"items": [{"productId": 10, "consist": [
                {"name": "Роза", "val": 5, "measure": 1},
            ]}]})
        assert request.method == "GET"
        return httpx.Response(200, json={"rows": stock})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(RuntimeError, match="однозначных совпадений"):
            await demand_positions(client, {
                "items_json": json.dumps([{"product_id": 10, "count": 1}]), "price_kopecks": 100,
            }, shop_id=260, flowwow_headers={}, moysklad_headers={})


def test_price_rounding_keeps_every_unit_and_kopeck():
    positions = priced_positions([(product(), 7), (product("Лента", "ribbon"), 2)], 315000)
    assert sum(p["quantity"] for p in positions) == 9
    assert sum(p["price"] * p["quantity"] * (1 - p["discount"] / 100) for p in positions) == 315000
    assert all(type(p["quantity"]) is int and p["price"] == 50000 for p in positions)
    assert len(positions) == 2


@pytest.mark.asyncio
async def test_failed_duplicate_check_never_creates_document(monkeypatch):
    client = AsyncMock()
    client.get.return_value = httpx.Response(503, request=httpx.Request("GET", "https://api.moysklad.ru"))
    client.__aenter__.return_value = client
    monkeypatch.setattr(flowwow, "_configured_token", lambda: "ms")
    with patch.object(flowwow.httpx, "AsyncClient", return_value=client):
        result = await flowwow.ensure_moysklad_demand({"id": 27491773, "status": 3})
    assert result is None
    client.post.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('status', [1, 2, 3])
async def test_real_entry_point_posts_recipe_and_preserves_existing_document(monkeypatch, status):
    transport_requests = []
    reference = {"meta": {"href": flowwow.API_ROOT + "entity/organization/org"}}

    def handler(request):
        transport_requests.append(request)
        path = request.url.path
        if path.endswith("/entity/demand") and request.method == "GET":
            return httpx.Response(200, json={"rows": []})
        if request.url.host == "apis.flowwow.com":
            return httpx.Response(200, json={"items": [{"offerId": "REN-1", "consist": [
                {"name": "Роза", "val": 7, "measure": 1},
            ]}]})
        if path.endswith("/report/stock/all"):
            assert "store=" + flowwow.API_ROOT + "entity/store/store" in request.url.params["filter"]
            return httpx.Response(200, json={"rows": [{"meta": product()["meta"], "stock": 100, "quantity": 100}]})
        if path.endswith("/entity/product"):
            return httpx.Response(200, json={"rows": [product()]})
        if path.endswith("/entity/demand") and request.method == "POST":
            body = json.loads(request.content)
            assert body["positions"] == [{"quantity": 7, "price": 50000, "discount": 80.0,
                                          "assortment": {"meta": product()["meta"]}}]
            assert body["applicable"] is True
            assert 'Удержания Flowwow не подтверждены' in body['description']
            return httpx.Response(200, json={"id": "demand-id"})
        raise AssertionError(str(request.url))

    factory = httpx.AsyncClient
    monkeypatch.setattr(flowwow, "_configured_token", lambda: "ms")
    monkeypatch.setattr(flowwow, "_moysklad_defaults", AsyncMock(return_value={
        "organization": reference, "agent": reference, "store": {"meta": {"href": flowwow.API_ROOT + "entity/store/store"}}, "sales_channel": None,
    }))
    with patch.object(flowwow.httpx, "AsyncClient", side_effect=lambda **kwargs: factory(
            transport=httpx.MockTransport(handler), **kwargs)):
        result = await flowwow.ensure_moysklad_demand({
            "id": 27491773, "status": status, "delivery_date": "2026-12-20", "time_from": "11:44",
            "price_kopecks": 70000, "client_name": "Тест", "delivery_type": "Самовывоз",
            "items_json": json.dumps([{"offer_id": "REN-1", "count": 1}]),
        })
    assert result == "demand-id"
    assert not any("entity/service" in str(request.url) for request in transport_requests)


@pytest.mark.asyncio
async def test_unmatched_component_never_creates_any_catalogue_entry():
    requests = []
    def handler(request):
        requests.append(request)
        if request.url.host == "apis.flowwow.com":
            return httpx.Response(200, json={"items": [{"offerId": "REN-1", "consist": [
                {"name": "Роза", "val": 5, "measure": 1},
            ]}]})
        assert request.method == "GET"
        return httpx.Response(200, json={"rows": []})
    unresolved = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        positions = await demand_positions(client, {
            "items_json": json.dumps([{"offer_id": "REN-1", "count": 1}]), "price_kopecks": 100,
        }, shop_id=260, flowwow_headers={}, moysklad_headers={}, unresolved=unresolved)
    assert positions == []
    assert unresolved == ["Роза × 5 шт."]
    assert not any("entity/service" in str(request.url) for request in requests)


@pytest.mark.asyncio
async def test_existing_today_document_is_never_repaired(monkeypatch):
    requests = []
    def handler(request):
        requests.append(request)
        assert request.method == "GET"
        assert request.url.path.endswith("/entity/demand")
        return httpx.Response(200, json={"rows": [{
            "id": "existing", "name": "Моя ручная правка", "sum": 123,
            "description": "Неполный состав: мой комментарий", "applicable": False,
        }]})
    factory = httpx.AsyncClient
    monkeypatch.setattr(flowwow, "_configured_token", lambda: "ms")
    resolver = AsyncMock()
    monkeypatch.setattr(flowwow, "demand_positions", resolver)
    with patch.object(flowwow.httpx, "AsyncClient", side_effect=lambda **kwargs: factory(
            transport=httpx.MockTransport(handler), **kwargs)):
        result = await flowwow.ensure_moysklad_demand({
            "id": 27491773, "status": 3, "delivery_date": "2026-12-20",
            "settlement": {"net_kopecks": 1770400},
        })
    assert result == "existing"
    assert len(requests) == 1
    resolver.assert_not_awaited()


def test_settlement_matches_order_27491773_without_double_counting():
    from app.flowwow_finance import settlement
    raw = {"price": "31500", "costDetails": {
        "currency": "RUB", "productPrice": {"value": 31500}, "dopProductPrice": {"value": 0},
        "delivery": {"value": 0}, "commissionSum": {"value": 12490}, "clientBonuses": {"value": 1153},
        "rentCost": {"value": 0}, "deliveryCompensationCost": {"value": 153},
        "commission": {"value": 11529}, "acquirePercent": {"value": 961},
        "productCommissions": [{"value": 11529}],
    }}
    raw["price"] = "35000"
    assert settlement(raw)["net_kopecks"] == 1770400
    assert settlement(raw)["deductions_kopecks"] == 1379600
    assert settlement({"price": 31500}) is None


def test_discount_only_merges_existing_product_and_preserves_base_price():
    existing = product()
    positions = priced_positions([(existing, 4), (existing, 3), (product("Лента", "ribbon"), 2)], 177041)
    assert len(positions) == 2
    assert positions[0]["quantity"] == 7
    assert all(position["price"] == 50000 for position in positions)
    total = sum((Decimal(str(p["price"])) * p["quantity"] * (1 - Decimal(str(p["discount"])) / 100))
                .quantize(Decimal("1")) for p in positions)
    assert total == 177041


def test_discount_only_rejects_total_above_base_and_missing_price():
    with pytest.raises(RuntimeError, match="нельзя получить скидкой"):
        priced_positions([(product(), 1)], 50001)
    unpriced = product()
    unpriced["salePrices"] = []
    with pytest.raises(RuntimeError, match="нет исходной цены"):
        priced_positions([(unpriced, 1)], 100)


@pytest.mark.asyncio
async def test_partial_recipe_skips_missing_and_ambiguous_keeps_prices_and_counts():
    def handler(request):
        if request.url.host == "apis.flowwow.com":
            return httpx.Response(200, json={"items": [{"productId": 10, "consist": [
                {"name": "Роза", "val": 5, "measure": 1},
                {"name": "Лента", "val": 1, "measure": 1},
                {"name": "Зелень", "val": 2, "measure": 1},
            ]}]})
        assert request.method == "GET"
        name = request.url.params.get("search")
        if name is None:
            return httpx.Response(200, json={"rows": []})
        rows = [product()] if name == "Роза" else [] if name == "Лента" else [product("Зелень", "a"), product("Зелень", "b")]
        return httpx.Response(200, json={"rows": rows})
    unresolved = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        positions = await demand_positions(client, {
            "items_json": json.dumps([{"product_id": 10, "count": 2}]), "price_kopecks": 1770400,
        }, shop_id=260, flowwow_headers={}, moysklad_headers={}, unresolved=unresolved)
    assert len(positions) == 1
    assert positions[0]["quantity"] == 10
    assert positions[0]["price"] == 50000
    assert positions[0]["discount"] == 0
    assert unresolved == ["Лента × 2 шт.", "Зелень × 4 шт."]


@pytest.mark.asyncio
async def test_catalogue_http_error_never_becomes_skipped_component():
    def handler(request):
        if request.url.host == "apis.flowwow.com":
            return httpx.Response(200, json={"items": [{"productId": 10, "consist": [
                {"name": "Роза", "val": 5, "measure": 1},
            ]}]})
        return httpx.Response(403)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await demand_positions(client, {
                "items_json": json.dumps([{"product_id": 10, "count": 1}]), "price_kopecks": 100,
            }, shop_id=260, flowwow_headers={}, moysklad_headers={}, unresolved=[])


@pytest.mark.asyncio
@pytest.mark.parametrize("matched", [False, True])
async def test_partial_document_created_once_with_payout_and_preserved_afterward(monkeypatch, matched):
    current = None
    writes = []
    positions = [{"quantity": 8, "price": 30000, "discount": 0,
                  "assortment": {"meta": product()["meta"]}}] if matched else []
    def handler(request):
        nonlocal current
        if request.method == "POST":
            body = json.loads(request.content)
            writes.append(body)
            current = {"id": "existing", **body}
            return httpx.Response(200, json=current)
        assert request.method == "GET"
        return httpx.Response(200, json={"rows": [current] if current else []})
    async def resolve(client, order, **kwargs):
        kwargs["unresolved"].append("Гиперикум × 4 шт.")
        return positions
    factory = httpx.AsyncClient
    monkeypatch.setattr(flowwow, "_configured_token", lambda: "ms")
    monkeypatch.setattr(flowwow, "demand_positions", resolve)
    monkeypatch.setattr(flowwow, "_moysklad_defaults", AsyncMock(return_value={
        "organization": {}, "agent": {}, "store": {}, "sales_channel": None,
    }))
    order = {"id": 27491773, "status": 3, "delivery_date": "2026-12-20", "time_from": "11:44",
             "price_kopecks": 3150000, "client_name": "Тест", "delivery_type": "Самовывоз",
             "settlement": {"paid_kopecks": 3150000, "deductions_kopecks": 1379600, "net_kopecks": 1770400}}
    with patch.object(flowwow.httpx, "AsyncClient", side_effect=lambda **kwargs: factory(
            transport=httpx.MockTransport(handler), **kwargs)):
        assert await flowwow.ensure_moysklad_demand(order) == "existing"
        current["positions"] = []
        current["description"] = "Ручной комментарий владельца"
        assert await flowwow.ensure_moysklad_demand(order) == "existing"
    assert len(writes) == 1
    assert writes[0]["positions"] == positions
    assert "к выплате 17704.00 ₽" in writes[0]["description"]
    assert "Гиперикум × 4 шт." in writes[0]["description"]
    assert current["description"] == "Ручной комментарий владельца"


@pytest.mark.asyncio
async def test_marketplace_abbreviations_find_existing_stock_and_preserve_identity():
    from app.flowwow_composition import stocked_product, stock_name_key
    existing = product("Роза Франц Нина", "nina")
    queries = []
    def handler(request):
        assert request.method == "GET"
        queries.append(dict(request.url.params))
        return httpx.Response(200, json={"rows": [] if "search" in request.url.params else [existing]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        resolved = await stocked_product(client, "Nina роза французская", {})
        assert resolved == existing
    assert len(queries) == 2
    assert stock_name_key("Гвоздика зеленая") != stock_name_key("Гвоздика белая")
    assert stock_name_key("Роза Франц Нина") != stock_name_key("Роза Франц Мондиаль")
    assert stock_name_key("Эвкалипт S") != stock_name_key("Эвкалипт M")


@pytest.mark.asyncio
async def test_stock_catalogue_reads_all_pages_and_reuses_client_cache():
    from app.flowwow_composition import stock_catalogue
    offsets = []
    def handler(request):
        offset = int(request.url.params["offset"])
        offsets.append(offset)
        return httpx.Response(200, json={"rows": [product(number=str(offset))], "meta": {"size": 2}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert len(await stock_catalogue(client, {})) == 2
        assert len(await stock_catalogue(client, {})) == 2
    assert offsets == [0, 1]


@pytest.mark.parametrize("source,target", [
    ("Гиперикум", "Гиперекум"),
    ("вегги роза пионовидная", "роза однг Вегги"),
    ("роза ред тренсеттер", "роза куст РЕД ТРЕНСЕТТЕР"),
    ("роза французская красная nina", "Роза Франц Нина"),
])
def test_verified_marketplace_same_cultivar_names(source, target):
    from app.flowwow_composition import stock_name_key
    assert stock_name_key(source) == stock_name_key(target)
    assert stock_name_key(source) != stock_name_key("Роза Франц Мондиаль")
    assert stock_name_key("Эустома зеленая") != stock_name_key("Эустома белая")
    assert stock_name_key("Аспарагус бордовый") != stock_name_key("Аспарагус крашеный")
