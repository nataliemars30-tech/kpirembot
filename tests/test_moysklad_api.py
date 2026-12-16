import os
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

from app.web import moysklad

SHIPMENT_ID = "f50725aa-a9b4-43c6-bc75-73e644bbd240"
OWNER_ID = "c9073fda-8a64-4881-89b7-314d5167ef9f"
PREFIX = "/api/integrations/moysklad"


class MoySkladAPITest(unittest.TestCase):
    def setUp(self):
        async def current_user(x_init_data: str = Header(default="")):
            if not x_init_data:
                raise HTTPException(401)
            return x_init_data

        async def registered_user(role):
            return {"role": role}

        app = FastAPI()
        app.include_router(moysklad.shipment_router(current_user, registered_user))
        self.client = TestClient(app)
        self.director = {"X-Init-Data": "director"}
        self.calls = []
        self.response_status = 200
        self.async_client = httpx.AsyncClient

    def transport(self, request):
        self.calls.append(request)
        if self.response_status != 200:
            return httpx.Response(self.response_status, text="private upstream response")
        if request.url.path.endswith("/positions"):
            return httpx.Response(200, json={"meta": {"size": 1}, "rows": [{
                "id": "test-item",
                "assortment": {"meta": {"href": f"https://api.moysklad.ru/product/{OWNER_ID}"}},
                "quantity": 2, "price": 450000, "discount": 5,
            }]})
        return httpx.Response(200, json={"meta": {"size": 2}, "rows": [{
            "id": SHIPMENT_ID,
            "name": "00001",
            "moment": "2026-12-14 11:10:00.000",
            "created": "2026-12-14 11:12:00.000",
            "sum": 900000,
            "applicable": True,
            "owner": {"meta": {"href": f"https://api.moysklad.ru/employee/{OWNER_ID}"}},
            "agent": {"name": "Private customer"},
            "customerOrder": {"name": "0412", "salesChannel": {"name": "Flowwow"}},
        }]})

    def client_factory(self, **kwargs):
        return self.async_client(transport=httpx.MockTransport(self.transport), **kwargs)

    def test_auth_and_missing_configuration(self):
        url = f"{PREFIX}/shipments?day=2026-12-14"
        with patch.dict(os.environ, {"MOYSKLAD_TOKEN": ""}):
            self.assertEqual(self.client.get(url).status_code, 401)
            self.assertEqual(self.client.get(url, headers={"X-Init-Data": "florist"}).status_code, 403)
            self.assertEqual(self.client.get(url, headers=self.director).status_code, 503)
        self.assertEqual(self.calls, [])

    def test_shipments_fields_paging_and_filter(self):
        with patch.dict(os.environ, {"MOYSKLAD_TOKEN": "fixture"}), patch.object(
            moysklad.httpx, "AsyncClient", side_effect=self.client_factory
        ):
            response = self.client.get(f"{PREFIX}/shipments?day=2026-12-14&limit=1", headers=self.director)
        self.assertEqual(response.status_code, 200)
        row = response.json()["rows"][0]
        self.assertEqual(row["owner_id"], OWNER_ID)
        self.assertNotEqual(row["document_time"], row["created_at"])
        self.assertNotIn("agent", row)
        self.assertTrue(response.json()["has_more"])
        self.assertEqual(self.calls[0].headers["Authorization"], "Bearer fixture")
        self.assertEqual(self.calls[0].url.path, "/api/remap/1.2/entity/demand")
        self.assertEqual(parse_qs(self.calls[0].url.query.decode())["filter"], [
            "moment>=2026-12-14 00:00:00;moment<2026-12-15 00:00:00"
        ])

    def test_shipment_points_and_channel_fields(self):
        for price, score in [(199999, .25), (200000, .5), (400000, 1),
                             (1000000, 2), (2000000, 2), (3700000, 3)]:
            self.assertEqual(moysklad.shipment_points(price), score)
        for price, minutes in [(199999, 15), (200000, 30), (400000, 60),
                               (1000000, 120), (2000000, 120), (3000000, 180)]:
            self.assertEqual(moysklad.estimated_minutes(price), minutes)
        self.assertEqual(moysklad.channel_name({"attributes": [
            {"name": "Канал продаж", "value": {"name": "Студия"}}
        ]}), "Студия")
        with patch.dict(os.environ, {"MOYSKLAD_TOKEN": "fixture"}), patch.object(
            moysklad.httpx, "AsyncClient", side_effect=self.client_factory
        ):
            response = self.client.get(f"{PREFIX}/shipments?day=2026-12-14", headers=self.director)
        row = response.json()["rows"][0]
        self.assertEqual((row["channel"], row["order_number"], row["points"]), ("Flowwow", "0412", 1))

    def test_positions_and_upstream_auth_error(self):
        url = f"{PREFIX}/shipments/{SHIPMENT_ID}/positions"
        with patch.dict(os.environ, {"MOYSKLAD_TOKEN": "fixture"}), patch.object(
            moysklad.httpx, "AsyncClient", side_effect=self.client_factory
        ):
            response = self.client.get(url, headers=self.director)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["rows"][0]["unit_price_kopecks"], 450000)
            self.assertFalse(response.json()["has_more"])
            self.response_status = 403
            denied = self.client.get(url, headers=self.director)
            self.assertEqual(denied.status_code, 502)
            self.assertNotIn("private upstream response", denied.text)


if __name__ == "__main__":
    unittest.main()
