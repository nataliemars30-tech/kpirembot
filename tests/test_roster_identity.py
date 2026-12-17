import os
import unittest
from unittest.mock import AsyncMock, patch
os.environ.setdefault("BOT_TOKEN", "123:test")
os.environ.setdefault("DATABASE_URL", "postgresql://localhost/test")
from app.bot import shifts

class RosterIdentityTests(unittest.IsolatedAsyncioTestCase):
    async def test_shift_matches_bound_employee_after_id_change(self):
        with patch.object(shifts.db, "get_scheduled_florists", AsyncMock(return_value=[
            {"id": 3, "name": "Кристина", "active": 1}
        ])):
            self.assertTrue(await shifts.on_duty({"id": 8, "name": "Кристина", "active": 1}, "2026-12-17"))
            self.assertTrue(await shifts.on_duty({"id": 9, "name": "Катя", "active": 1}, "2026-12-17"))
            self.assertFalse(await shifts.on_duty({"id": 3, "name": "Аня", "active": 1}, "2026-12-17"))
            self.assertFalse(await shifts.on_duty({"id": 3, "name": "Кристина", "active": 0}, "2026-12-17"))
            self.assertTrue(await shifts.test_on_duty("Кристина", "2026-12-17"))
