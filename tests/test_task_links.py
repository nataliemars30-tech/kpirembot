import os
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

os.environ.setdefault("BOT_TOKEN", "123:test-token")
os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost/test")

from app.bot import keyboards
from app.web import api
from app.web.auth import WebAppUser


class TaskLinksTest(unittest.TestCase):
    def setUp(self):
        self.task = {
            "id": 42, "type": "custom", "title": "ТОП-18", "assigned_to": 7,
            "status": "pending", "date": "2026-12-14", "scheduled_time": "11:00",
        }
        self.employee = {"id": 7, "role": "florist"}
        self.bot = object()
        app = api.create_app(bot=self.bot)
        app.dependency_overrides[api.current_user] = lambda: WebAppUser(id=100)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.complete = AsyncMock(side_effect=self.change_status)
        self.notify = AsyncMock()
        for obj, name, mock in [
            (api.db, "get_user", AsyncMock(side_effect=lambda _: self.employee)),
            (api.db, "get_task", AsyncMock(side_effect=lambda _: self.task.copy())),
            (api.db, "complete_task", self.complete),
            (api.db, "get_points_stats", AsyncMock(return_value={"total": 0})),
            (api, "notify_completion", self.notify),
        ]:
            p = patch.object(obj, name, mock)
            p.start()
            self.addCleanup(p.stop)

    def change_status(self, task_id, employee_id, completed_at):
        if self.task.get("require_photo") or self.task["status"] in api.DONE_STATUSES:
            return None
        self.task["status"] = "done"
        return self.task.copy()

    def test_chat_button_targets_specific_task(self):
        with patch.object(keyboards, "PUBLIC_URL", "https://example.test/ren?source=chat"):
            for markup in [
                keyboards.custom_task_kb(42, require_photo=True),
                keyboards.task_response_kb(42, "vitrina_bouquets"),
                keyboards.task_after_hour_kb(42, "flowwow"),
            ]:
                url = markup.inline_keyboard[-1][0].web_app.url
                self.assertEqual(parse_qs(urlsplit(url).query), {"source": ["chat"], "task": ["42"]})
        with patch.object(keyboards, "PUBLIC_URL", "http://localhost:8000"):
            markup = keyboards.custom_task_kb(42)
            self.assertTrue(all(not button.web_app for row in markup.inline_keyboard for button in row))

    def test_other_employee_cannot_read_or_change_task(self):
        self.employee["id"] = 8
        self.assertEqual(self.client.get("/api/task/42").status_code, 404)
        self.assertEqual(self.client.post("/api/tasks/42/status", json={"action": "done"}).status_code, 404)
        self.complete.assert_not_awaited()

    def test_open_then_complete_and_retry(self):
        self.assertEqual(self.client.get("/api/task/42").json()["title"], "ТОП-18")
        for _ in range(2):
            response = self.client.post("/api/tasks/42/status", json={"action": "done"})
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json()["task"]["done"])
        self.complete.assert_awaited_once()
        self.notify.assert_awaited_once()
        self.assertTrue(self.client.get("/api/task/42").json()["done"])

    def test_photo_task_stays_open(self):
        self.task["require_photo"] = 1
        self.assertTrue(self.client.get("/api/task/42").json()["require_photo"])
        response = self.client.post("/api/tasks/42/status", json={"action": "done"})
        self.assertEqual(response.status_code, 409)
        self.assertFalse(self.client.get("/api/task/42").json()["done"])
        self.notify.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
