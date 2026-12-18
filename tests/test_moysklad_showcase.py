import os
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

import httpx
from fastapi import HTTPException

os.environ.setdefault("BOT_TOKEN", "123:test")
os.environ.setdefault("DATABASE_URL", "postgresql://localhost/test")

from app import showcase
from app.web import moysklad

BOUQUET_STATE = str(UUID(int=1))
COMPOSITION_STATE = str(UUID(int=2))
SHIPMENT_ID = str(UUID(int=3))


class ShowcaseShipmentTests(unittest.IsolatedAsyncioTestCase):
    async def test_composition_lookup_with_normalized_states_and_number(self):
        for bouquet, composition in (
            ("БУКЕТ-ВИТРИНА", "КОМПОЗИЦИЯ-ВИТРИНА"),
            ("Букет_витрина", "Композиция__витрина"),
            ("  букет  витрина  ", " композиция  витрина "),
            ("букет витирина", "композиция витирина"),
        ):
            with self.subTest(bouquet=bouquet, composition=composition):
                def respond(request):
                    if request.url.path.endswith("/metadata"):
                        return httpx.Response(200, json={"states": [
                            {"id": BOUQUET_STATE, "name": bouquet},
                            {"id": COMPOSITION_STATE, "name": composition},
                        ]})
                    is_composition = COMPOSITION_STATE in request.url.params["filter"]
                    return httpx.Response(200, json={"rows": [{
                        "id": SHIPMENT_ID, "name": "03526", "created": "2026-12-17 11:30:00.000",
                        "sum": 500000, "attributes": [{"name": "Себестоимость", "value": 2500}],
                    }] if is_composition else []})

                client = httpx.AsyncClient
                conn = SimpleNamespace(execute=AsyncMock())
                @asynccontextmanager
                async def acquire():
                    yield conn
                with patch.dict(os.environ, {
                    "MOYSKLAD_TOKEN": "fixture",
                    "MOYSKLAD_SHOWCASE_BOUQUET_STATE": "",
                    "MOYSKLAD_SHOWCASE_COMPOSITION_STATE": "",
                    "MOYSKLAD_SHOWCASE_COST_ATTRIBUTE": "Себестоимость",
                }), patch.object(moysklad.httpx, "AsyncClient", side_effect=lambda **kw: client(
                    transport=httpx.MockTransport(respond), **kw
                )), patch.object(showcase.db, "pool", return_value=SimpleNamespace(acquire=acquire)):
                    rows = await moysklad.showcase_shipments()
                    self.assertEqual(rows[0]["category"], "composition")
                    self.assertEqual(rows[0]["cost_kopecks"], 250000)
                    self.assertEqual(await showcase.select_photo_shipment("3526", "composition"), SHIPMENT_ID)
                    self.assertEqual(await showcase.select_photo_shipment("№ 03526", "composition"), SHIPMENT_ID)
                    self.assertIsNone(await showcase.select_photo_shipment("3526", "bouquet"))
                self.assertEqual(conn.execute.await_count, 2)
                self.assertEqual(conn.execute.await_args.args[1:4], (UUID(SHIPMENT_ID), "composition", "03526"))

    async def test_ambiguous_status_does_not_select_an_arbitrary_id(self):
        with patch.dict(os.environ, {
            "MOYSKLAD_SHOWCASE_BOUQUET_STATE": "",
            "MOYSKLAD_SHOWCASE_COMPOSITION_STATE": "",
        }), patch.object(moysklad, "_read_json", AsyncMock(return_value={"states": [
            {"id": BOUQUET_STATE, "name": "БУКЕТ-ВИТРИНА"},
            {"id": str(UUID(int=4)), "name": "букет_витрина"},
            {"id": COMPOSITION_STATE, "name": "композиция витрина"},
        ]})), patch.object(moysklad, "_read_collection", AsyncMock()) as collection:
            with self.assertRaises(HTTPException) as error:
                await moysklad.showcase_shipments()
        self.assertEqual(error.exception.status_code, 503)
        collection.assert_not_awaited()

    async def test_configured_state_ids_skip_metadata_lookup(self):
        with patch.dict(os.environ, {
            "MOYSKLAD_SHOWCASE_BOUQUET_STATE": BOUQUET_STATE,
            "MOYSKLAD_SHOWCASE_COMPOSITION_STATE": COMPOSITION_STATE,
        }), patch.object(moysklad, "_read_json", AsyncMock()) as metadata, patch.object(
            moysklad, "_read_collection", AsyncMock(return_value={"rows": []})
        ):
            self.assertEqual(await moysklad.showcase_shipments(), [])
        metadata.assert_not_awaited()

    async def test_duplicate_normalized_numbers_are_not_selected(self):
        row = {"id": SHIPMENT_ID, "number": "03526", "category": "composition"}
        with patch.object(moysklad, "showcase_shipments", AsyncMock(return_value=[
            row, {**row, "id": str(UUID(int=4)), "number": "3526"},
        ])), patch.object(showcase.db, "pool", side_effect=AssertionError("Ambiguous match wrote to DB")):
            self.assertIsNone(await showcase.select_photo_shipment("3526", "composition"))
