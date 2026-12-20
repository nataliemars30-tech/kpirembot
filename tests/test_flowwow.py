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
