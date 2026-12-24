"""Regression coverage for the REN role matrix at the API boundary."""
import os
import unittest
from contextlib import AsyncExitStack, asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("BOT_TOKEN", "123456:local-check")
os.environ.setdefault("DATABASE_URL", "postgresql://localhost/ren_test")

import httpx

from app.web import api
from app.web.auth import WebAppUser

EMPLOYEES = {
    101: dict(id=1, telegram_id=101, name="Директор", role="director", active=1),
    102: dict(id=2, telegram_id=102, name="Арсен", role="florist", active=1),
    103: dict(id=3, telegram_id=103, name="Аня", role="florist", active=1),
    104: dict(id=4, telegram_id=104, name="Кристина", role="florist", active=1),
    105: dict(id=5, telegram_id=105, name="Арсен", role="florist", active=1),
}
DAY = "2026-12-19"


class RoleAccessTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stack = await self.enterAsyncContext(AsyncExitStack())
        self.actor = 101
        self.task = dict(id=17, assigned_to=3, visibility="all", status="pending", title="Тест",
                         date=DAY, type="custom", scheduled_time="12:00", points=1, mandatory=0)
        async def journal_rows(sql, start=None, end=None, owner=None):
            if "FROM shifts" in sql:
                return [{"user_id": uid} for uid in (3, 4) if owner is None or uid == owner]
            return []

        @asynccontextmanager
        async def acquire():
            yield SimpleNamespace(fetch=journal_rows)

        mocks = dict(
            get_user=AsyncMock(side_effect=EMPLOYEES.get),
            get_setting=AsyncMock(return_value="102"),
            delete_task=AsyncMock(return_value=True),
            get_order=AsyncMock(return_value={"id": 19, "type": "regular", "date": DAY, "time": "11:00", "client": "Тест", "price": 4200, "prepaid": 1000}),
            get_task=AsyncMock(side_effect=lambda *_: dict(self.task)),
            get_user_by_id=AsyncMock(return_value=EMPLOYEES[103]),
            update_task=AsyncMock(return_value=17),
            get_points_stats=AsyncMock(return_value={"total": 0}),
            get_standards_stats=AsyncMock(return_value={}),
            get_shift_points=AsyncMock(return_value=[]),
            pool=lambda: SimpleNamespace(acquire=acquire),
        )
        stack.enter_context(patch.multiple(api.db, **mocks))
        stack.enter_context(patch.object(api, "refresh_sales", AsyncMock(return_value="test")))
        self.complete = stack.enter_context(patch.object(api.task_completion, "complete", AsyncMock(return_value=True)))
        stack.enter_context(patch.object(api.db, "get_tasks_between", AsyncMock(side_effect=lambda *_: [dict(self.task, date="2026-12-10")])))
        stack.enter_context(patch.object(api.db, "get_florists", AsyncMock(return_value=[])))
        stack.enter_context(patch.object(api.db, "roster_for_range", AsyncMock(return_value={})))
        web = api.create_app()
        web.dependency_overrides[api.current_user] = lambda: WebAppUser(id=self.actor)
        self.client = await stack.enter_async_context(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=web), base_url="http://test"
        ))

    async def test_transfer_requires_owner_and_delivers_to_director(self):
        send = AsyncMock()
        web = api.create_app(bot_app=SimpleNamespace(bot=SimpleNamespace(send_message=send)))
        web.dependency_overrides[api.current_user] = lambda: WebAppUser(id=self.actor)
        target = "/api/tasks/17/transfer-request"
        payload = {"date": "2026-12-20", "reason": "Поставка <задержалась>"}

        @asynccontextmanager
        async def transaction():
            yield

        conn = SimpleNamespace(transaction=transaction, fetchrow=AsyncMock(return_value={
            **self.task, "rollover_missed": False,
        }), fetchval=AsyncMock(return_value=17))

        @asynccontextmanager
        async def acquire():
            yield conn

        with patch("app.bot.long_tasks.today", return_value=DAY), \
             patch.object(api.db, "get_director", AsyncMock(return_value=EMPLOYEES[101])), \
             patch.object(api.db, "pool", lambda: SimpleNamespace(acquire=acquire)):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url="http://test") as client:
                self.actor = 104
                self.assertEqual((await client.post(target, json=payload)).status_code, 403)
                send.assert_not_awaited()
                self.actor = 103
                self.assertEqual((await client.post(target, json={**payload, "date": DAY})).status_code, 422)
                response = await client.post(target, json=payload)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(send.await_args.args[0], 101)
                self.assertIn("&lt;задержалась&gt;", send.await_args.args[1])
                self.assertEqual(self.task["date"], DAY)
                conn.fetchval.return_value = None
                self.assertEqual((await client.post(target, json=payload)).status_code, 409)
                send.assert_awaited_once()

    async def test_shift_journal_scope(self):
        for actor, expected in ((101, [3, 4]), (102, [3, 4]), (103, [3]), (104, [4]), (105, [])):
            with self.subTest(actor=actor):
                self.actor = actor
                response = await self.client.get("/api/shift-journal", params={"start": DAY, "end": DAY})
                self.assertEqual(response.status_code, 200)
                self.assertEqual([row["user_id"] for row in response.json()["rows"]], expected)

    async def test_visible_task_is_read_only_for_other_florist(self):
        for actor in (101, 102, 103, 104):
            with self.subTest(actor=actor):
                self.actor = actor
                self.assertEqual((await self.client.get("/api/task/17")).status_code, 200)
                expected = 404 if actor == 104 else 200
                response = await self.client.post("/api/tasks/17/status", json={"action": "done"})
                self.assertEqual(response.status_code, expected)
                if expected == 200:
                    self.assertEqual(self.complete.await_args.args[1]["id"], EMPLOYEES[actor]["id"])
                    self.assertTrue(self.complete.await_args.kwargs["notify"])
                    self.assertFalse(self.complete.await_args.kwargs["rating_buttons"])
        self.task["visibility"] = "private"
        self.actor = 104
        self.assertEqual((await self.client.get("/api/task/17")).status_code, 404)
        self.actor = 102
        self.assertEqual((await self.client.get("/api/task/17")).status_code, 200)

    async def test_task_scope_and_shared_completion(self):
        rows = [dict(self.task, id=uid, assigned_to=uid,
                     visibility="all" if uid == 3 else "private") for uid in range(1, 5)]
        with patch.multiple(api.db,
                            get_day_tasks=AsyncMock(return_value=rows),
                            get_scheduled_florists=AsyncMock(return_value=[]),
                            get_shift_summaries=AsyncMock(return_value=[])), \
             patch.object(api, "approvals_for_day", AsyncMock(return_value=[])):
            for status in ("pending", "done"):
                rows[2]["status"] = status
                for actor, all_ids in ((101, [1, 2, 3, 4]), (102, [1, 2, 3, 4]),
                                       (103, [3]), (104, [3, 4])):
                    self.actor = actor
                    for scope, ids in (("my", [EMPLOYEES[actor]["id"]]), ("all", all_ids)):
                        response = await self.client.get("/api/tasks", params={"date": DAY, "scope": scope})
                        self.assertEqual(response.status_code, 200, response.text)
                        tasks = response.json()["day_tasks"]
                        self.assertEqual([task["id"] for task in tasks], ids)
                        for task in tasks:
                            if task["id"] == 3:
                                self.assertEqual(task["done"], status == "done")

    async def test_required_report_rejects_bypass_and_invalid_image(self):
        from io import BytesIO
        from PIL import Image

        self.task["require_photo"] = 1
        stream = BytesIO()
        Image.new("RGB", (4, 4), "pink").save(stream, "PNG")
        photo = stream.getvalue()
        headers = {"Content-Type": "image/png"}
        self.actor = 104
        self.assertEqual((await self.client.post("/api/tasks/17/report", content=photo, headers=headers)).status_code, 404)
        self.actor = 103
        bypass = await self.client.post("/api/tasks/17/status", json={"action": "done"})
        self.assertEqual(bypass.status_code, 400)
        invalid = await self.client.post("/api/tasks/17/report", content=photo[:16], headers=headers)
        self.assertEqual(invalid.status_code, 415)
        self.complete.assert_not_awaited()

        async def transition(task, employee, *, report, rating_buttons, notify):
            self.assertEqual(employee["id"], 3)
            self.assertEqual(report, ("image/png", photo))
            self.assertTrue(notify)
            self.assertFalse(rating_buttons)
            self.task.update(status="done", report_attachment_id="saved")
            return True

        self.complete.side_effect = transition
        accepted = await self.client.post("/api/tasks/17/report", content=photo, headers=headers)
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.actor = 104
        seen = (await self.client.get("/api/task/17")).json()
        self.assertTrue(seen["done"] and seen["has_report"])
        self.assertFalse(seen["can_complete"])
        self.actor = 103
        duplicate = await self.client.post("/api/tasks/17/report", content=photo, headers=headers)
        self.assertEqual(duplicate.status_code, 409)
        self.complete.assert_awaited_once()

    async def test_report_uses_actual_image_format_not_phone_mime(self):
        from io import BytesIO
        from PIL import Image

        self.task['require_photo'] = 1
        stream = BytesIO()
        Image.new('RGB', (4, 4), 'pink').save(stream, 'PNG')
        photo = stream.getvalue()
        for actor in (101, 102, 103, 104):
            self.actor = actor
            for declared_type in ('application/octet-stream', 'image/jpeg', ''):
                with self.subTest(actor=actor, declared_type=declared_type):
                    response = await self.client.post('/api/tasks/17/report', content=photo,
                        headers={'Content-Type': declared_type})
                    self.assertEqual(response.status_code, 404 if actor == 104 else 200, response.text)
                    if actor != 104:
                        self.assertEqual(self.complete.await_args.kwargs['report'], ('image/png', photo))
        self.actor = 103
        self.complete.reset_mock()
        invalid = await self.client.post('/api/tasks/17/report', content=b'not an image',
                                        headers={'Content-Type': 'image/jpeg'})
        self.assertEqual(invalid.status_code, 415)
        self.complete.assert_not_awaited()

    async def test_interrupted_photo_does_not_complete_task(self):
        from starlette.requests import ClientDisconnect
        from fastapi import HTTPException

        self.task['require_photo'] = 1
        self.actor = 103
        async def broken_stream():
            yield b'partial image'
            raise ClientDisconnect()
        web = api.create_app()
        endpoint = next(route.endpoint for route in web.routes
                        if getattr(route, 'path', '') == '/api/tasks/{task_id}/report' and 'POST' in route.methods)
        with self.assertRaises(HTTPException) as error:
            await endpoint(17, SimpleNamespace(headers={'content-type': 'image/jpeg'}, stream=broken_stream),
                           WebAppUser(id=103))
        self.assertEqual(error.exception.status_code, 400)
        self.assertIn('прервалась', error.exception.detail)
        self.complete.assert_not_awaited()

    async def test_history_and_personal_progress(self):
        for actor, history, progress in ((101, 200, 200), (102, 200, 200), (103, 403, 200),
                                          (104, 403, 403), (105, 403, 403)):
            with self.subTest(actor=actor):
                self.actor = actor
                self.assertEqual((await self.client.get("/api/tasks/17/history")).status_code, history)
                self.assertEqual((await self.client.get("/api/stats", params={"florist_id": 3})).status_code, progress)
        self.actor = 104
        self.assertEqual((await self.client.get("/api/stats", params={"florist_id": 4})).status_code, 200)

    async def test_order_details_and_management(self):
        for actor, deletion in ((101, 200), (102, 200), (103, 403), (104, 403), (105, 403)):
            with self.subTest(actor=actor):
                self.actor = actor
                response = await self.client.get("/api/orders/19")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["client"], "Тест")
                self.assertEqual((await self.client.delete("/api/tasks/17")).status_code, deletion)

    async def test_december_tasks_are_visible_in_calendar(self):
        for actor in (101, 102, 103, 104):
            self.actor = actor
            response = await self.client.get("/api/month", params={"month": "2026-12"})
            self.assertEqual(response.status_code, 200)
            self.assertIn("2026-12-10", response.json()["days"])


    async def test_director_approved_move_keeps_counter_and_reassigns_by_schedule(self):
        self.task.update(template_id=5, carried=0)
        move_mock = AsyncMock(return_value={"moved": True})
        with patch.object(api.db, "move_task_approved", move_mock), \
             patch.object(api.db, "update_task", AsyncMock(return_value=17)) as update_mock, \
             patch.object(api.db, "get_user_by_id", AsyncMock(return_value=EMPLOYEES[103])), \
             patch.object(api.db, "get_scheduled_florists", AsyncMock(return_value=[EMPLOYEES[104]])), \
             patch.object(api.db, "queue_task_assignment", AsyncMock()):
            response = await self.client.put("/api/tasks/17", json={"action": "move_tomorrow"})
            self.assertEqual(response.status_code, 200, response.text)
            move_mock.assert_awaited_once()
            self.assertEqual(move_mock.await_args.args[0], 17)
            self.assertEqual(move_mock.await_args.args[3], 4)
            for call in update_mock.await_args_list:
                self.assertNotIn("carried", call.kwargs)

    async def test_order_without_time_can_be_saved(self):
        create_mock = AsyncMock(return_value=25)
        with patch.object(api.db, "create_order", create_mock):
            response = await self.client.post("/api/orders", json={
                "client": "Иванов Иван", "date": DAY, "time": "", "end_time": "",
                "delivery_mode": "pickup", "amount": 4000, "prepaid": 1000,
            })
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(create_mock.await_args.kwargs["time"], "")

    async def test_florist_can_move_order_forward_and_update_balance(self):
        self.actor = 103
        order = {"id": 19, "type": "regular", "date": DAY, "time": "", "status": "confirmed",
                 "client": "Тест", "prepaid": 1000, "amount": 4000}
        with patch.object(api.db, "get_order", AsyncMock(return_value=order)), \
             patch.object(api.db, "update_order", AsyncMock(return_value=19)) as update_order:
            self.assertEqual((await self.client.post("/api/orders/19/status", json={"status": "assembled"})).status_code, 200)
            self.assertEqual((await self.client.post("/api/orders/19/status", json={"status": "new"})).status_code, 409)
            self.assertEqual((await self.client.put("/api/orders/19", json={"balance": 2500, "balance_paid": True})).status_code, 200)
            self.assertEqual((await self.client.put("/api/orders/19", json={"client": "Чужое"})).status_code, 403)
            self.assertEqual(update_order.await_count, 2)

    async def test_task_without_time_can_be_created(self):
        self.actor = 103
        with patch.object(api.db, "create_custom_task", AsyncMock(return_value=41)) as create_mock, \
             patch.object(api.db, "update_task", AsyncMock(return_value=41)):
            response = await self.client.post("/api/tasks", json={
                "kind": "custom", "title": "Разобрать коробки", "date": DAY,
                "scheduled_time": "", "duration_min": 30,
            })
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(create_mock.await_args.args[3], "")

    async def test_create_and_edit_multiple_checks_preserve_slots(self):
        from datetime import date
        self.actor = 103
        template = {'id':9,'config':'{"times":["11:15","20:00"]}'}
        with patch.object(api.db,'create_template',AsyncMock(return_value=9)) as create, \
             patch.object(api.db,'get_template',AsyncMock(return_value=template)), \
             patch.object(api,'ensure_recurring_range',AsyncMock(return_value=[41,42])) as generate:
            result = await self.client.post('/api/tasks',json={'title':'ТОП-18','date':DAY,
                'scheduled_time':'11:15','mandatory':True,'require_photo':True,
                'recurrence':{'type':'daily','times':['20:00','11:15']}})
            self.assertEqual(result.status_code,200,result.text)
            self.assertEqual(create.await_args.args[3]['times'],['11:15','20:00'])
            self.assertEqual(create.await_args.args[4],'11:15')
            self.assertTrue(create.await_args.kwargs['mandatory'])
            self.assertEqual(result.json()['created'],[41,42])
        self.actor = 101
        self.task.update(template_id=9,recurrence_slot='20:00',scheduled_time='20:00',require_photo=1,
                         recurrence_config='{"times":["11:15","20:00"]}')
        with patch.object(api.db,'revise_template_schedule',AsyncMock()) as revise, \
             patch.object(api.db,'get_template',AsyncMock(return_value=template)), \
             patch.object(api,'ensure_recurring_range',AsyncMock(return_value=[42])) as generate, \
             patch.object(api,'today',return_value=DAY):
            result = await self.client.put('/api/tasks/17',json={'recurrence':{'type':'daily','times':['11:15','21:00']}})
            self.assertEqual(result.status_code,200,result.text)
            api.db.update_task.assert_awaited_with(17,scheduled_time='21:00',recurrence_slot='21:00')
            self.assertEqual(revise.await_args.kwargs['scheduled_time'],'11:15')
            self.assertEqual(generate.await_args.args[1],date.fromisoformat(DAY))

    async def test_duplicate_check_times_do_not_change_task(self):
        for times in (['11:15','11:15'],['24:00','20:00'],[],['11:15']):
            with self.subTest(times=times):
                api.db.update_task.reset_mock()
                result = await self.client.put('/api/tasks/17',json={'recurrence':{'type':'daily','times':times}})
                self.assertEqual(result.status_code,400,result.text)
                api.db.update_task.assert_not_awaited()

    async def test_task_palette_can_be_saved_without_changing_edit_permissions(self):
        colors = (*api.TASK_CARD_COLORS, None)
        with patch.object(api.db, 'create_custom_task', AsyncMock(return_value=41)), \
             patch.object(api.db, 'update_task', AsyncMock(return_value=17)) as update:
            self.actor = 103
            for color in colors:
                with self.subTest(operation='create', color=color):
                    result = await self.client.post('/api/tasks', json={
                        'title': 'Цветная задача', 'date': DAY, 'scheduled_time': '',
                        'duration_min': 30, 'card_color': color,
                    })
                    self.assertEqual(result.status_code, 200, result.text)
                    self.assertEqual(update.await_args.kwargs['card_color'], color)
            for actor in (101, 102, 103, 104):
                self.actor = actor
                for color in colors:
                    with self.subTest(operation='edit', actor=actor, color=color):
                        update.reset_mock()
                        result = await self.client.put('/api/tasks/17', json={'card_color': color})
                        self.assertEqual(result.status_code, 200 if actor in (101, 102) else 403, result.text)
                        if actor in (101, 102):
                            update.assert_awaited_once_with(17, card_color=color)
                        else:
                            update.assert_not_awaited()
            self.actor = 101
            for color in ('pink', 'red', '#ff0000'):
                with self.subTest(forbidden=color):
                    update.reset_mock()
                    result = await self.client.put('/api/tasks/17', json={'card_color': color})
                    self.assertEqual(result.status_code, 400)
                    update.assert_not_awaited()

    async def test_director_can_delete_order(self):
        with patch.object(api.db, "delete_order", AsyncMock(return_value=True)) as delete_mock:
            self.assertEqual((await self.client.delete("/api/orders/19")).status_code, 200)
            delete_mock.assert_awaited_once_with(19)
            self.actor = 103
            self.assertEqual((await self.client.delete("/api/orders/19")).status_code, 403)

    async def test_florist_can_set_actual_minutes(self):
        self.actor = 103
        with patch.object(api.db, "update_task", AsyncMock(return_value=17)) as update_mock:
            response = await self.client.post("/api/tasks/17/status", json={"action": "actual_minutes", "minutes": 45})
            self.assertEqual(response.status_code, 200, response.text)
            update_mock.assert_awaited_with(17, actual_minutes=45)

    async def test_snooze_completed_task_rejected(self):
        self.task["status"] = "done"
        response = await self.client.post("/api/tasks/17/status", json={"action": "snooze", "minutes": 30})
        self.assertEqual(response.status_code, 409)

    async def test_edit_assigns_selected_florist_and_shift_including_day_off(self):
        self.actor = 101
        with patch.object(api.db, 'queue_task_assignment', AsyncMock()) as queue, \
             patch.object(api.db, 'get_user_by_id', AsyncMock(return_value=EMPLOYEES[104])), \
             patch.object(api.db, 'get_scheduled_florists', AsyncMock(return_value=[EMPLOYEES[103]])) as roster:
            response = await self.client.put('/api/tasks/17', json={'assigned_to':4})
            self.assertEqual(response.status_code, 200, response.text)
            api.db.update_task.assert_awaited_with(17, assigned_to=4, assign_mode='fixed')
            queue.assert_awaited_with(17, 4)
            response = await self.client.put('/api/tasks/17', json={'assigned_to':'shift'})
            self.assertEqual(response.status_code, 200, response.text)
            api.db.update_task.assert_awaited_with(17, assigned_to=3, assign_mode='shift')
            roster.assert_awaited_with(DAY)
            roster.return_value = []
            response = await self.client.put('/api/tasks/17', json={'assigned_to':'shift'})
            self.assertEqual(response.status_code, 200, response.text)
            api.db.update_task.assert_awaited_with(17, assigned_to=None, assign_mode='shift')

    async def test_reassigning_repeated_task_preserves_schedule_and_updates_future_owner(self):
        self.actor = 101
        self.task.update(template_id=9, assign_mode='fixed', assigned_to=1)
        template = dict(id=9, config='{"times":["11:15","20:00"]}', assign_mode='shift')
        with patch.object(api.db, 'get_scheduled_florists', AsyncMock(return_value=[EMPLOYEES[104]])), \
             patch.object(api.db, 'revise_template_schedule', AsyncMock()) as revise, \
             patch.object(api.db, 'get_template', AsyncMock(return_value=template)), \
             patch.object(api.db, 'queue_task_assignment', AsyncMock()), \
             patch.object(api, 'ensure_recurring_range', AsyncMock()) as regenerate:
            response = await self.client.put('/api/tasks/17', json={'assigned_to':'shift'})
            self.assertEqual(response.status_code, 200, response.text)
            revise.assert_awaited_once_with(9, DAY, current_task_id=17, assigned_to=4, assign_mode='shift')
            self.assertIs(regenerate.await_args.args[0], template)


    async def test_me_normalizes_florist_alias_for_shift_length(self):
        self.actor = 104
        with patch.object(api.db, 'get_user', AsyncMock(return_value={**EMPLOYEES[104], 'name':'Катя'})), \
             patch.object(api.db, 'get_scheduled_florists', AsyncMock(return_value=[])):
            response = await self.client.get('/api/me')
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['name'], 'Кристина')
            self.assertTrue(response.json()['shift_staff'])


    async def test_order_status_persists_and_manager_can_reverse_but_florist_cannot(self):
        saved = {'id':19, 'type':'wedding', 'date':DAY, 'time':'15:00', 'client':'Тест', 'status':'confirmed'}
        async def update_order(order_id, **fields):
            saved.update(fields)
            return order_id
        with patch.object(api.db, 'get_order', AsyncMock(side_effect=lambda *_: dict(saved))), \
             patch.object(api.db, 'update_order', update_order):
            for actor in (101,102,103,104):
                self.actor = actor
                saved['status'] = 'confirmed'
                response = await self.client.post('/api/orders/19/status', json={'status':'assembled'})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual((await self.client.get('/api/orders/19')).json()['status'], 'assembled')
                reverse = await self.client.post('/api/orders/19/status', json={'status':'confirmed'})
                self.assertEqual(reverse.status_code, 200 if actor in (101,102) else 409)
                self.assertEqual(saved['status'], 'confirmed' if actor in (101,102) else 'assembled')

    async def test_five_order_statuses_persist_for_all_roles_and_sent_is_not_done(self):
        saved = dict(id=19,type='regular',date=DAY,time='15:00',client='Анна',status='new',
                     details='{"delivery_mode":"pickup"}')
        async def save(order_id, **fields):
            saved.update(fields)
            return order_id
        with patch.object(api.db, 'get_order', AsyncMock(side_effect=lambda *_: dict(saved))), \
             patch.object(api.db, 'update_order', save):
            for actor in (101,102,103,104):
                self.actor = actor
                saved['status'] = 'new'
                for status in ('confirmed','assembled','sent','done'):
                    response = await self.client.post('/api/orders/19/status', json={'status':status})
                    self.assertEqual(response.status_code, 200, response.text)
                    read = (await self.client.get('/api/orders/19')).json()
                    self.assertEqual(read['status'], status)
                    self.assertEqual(read['id'], 19)
                    self.assertEqual(read['delivery_mode'], 'pickup')
                response = await self.client.post('/api/orders/19/status', json={'status':'assembled'})
                self.assertEqual(response.status_code, 200 if actor in (101,102) else 409)
                self.assertEqual((await self.client.post('/api/orders/19/status', json={'status':'issued'})).status_code, 400)


class BotRoleAccessTest(unittest.IsolatedAsyncioTestCase):
    async def test_old_admin_task_buttons_check_current_role(self):
        from app.bot import handlers

        for actor, allowed in ((101, True), (102, True), (103, False), (104, False), (105, False)):
            with self.subTest(actor=actor):
                query = SimpleNamespace(data="tkind:standard", from_user=SimpleNamespace(id=actor))
                ctx = SimpleNamespace(user_data={})
                with patch.multiple(handlers.db, get_user=AsyncMock(return_value=EMPLOYEES[actor]),
                                    get_setting=AsyncMock(return_value="102")), \
                     patch.object(handlers, "edit_callback_message", AsyncMock()) as edit, \
                     patch.object(handlers, "unavailable_callback", AsyncMock()) as denied:
                    await handlers.dispatch_callback(SimpleNamespace(callback_query=query), ctx)
                self.assertEqual(edit.await_count, int(allowed))
                self.assertEqual(denied.await_count, int(not allowed))
                self.assertEqual("new_std_step" in ctx.user_data, allowed)

    async def test_order_approval_scope(self):
        from app.bot import order_approvals

        order = {"id": 19, "date": DAY, "status": "new"}
        with patch.object(order_approvals.db, "get_order", AsyncMock(return_value=order)), \
             patch.object(order_approvals.db, "get_setting", AsyncMock(return_value="102")), \
             patch.object(order_approvals, "approval_day", return_value=DAY), \
             patch.object(order_approvals, "approval_assignee", AsyncMock(return_value=3)):
            for actor, allowed in ((101, True), (102, True), (103, True), (104, False), (105, False)):
                with self.subTest(actor=actor):
                    result = await order_approvals.accessible_order(19, EMPLOYEES[actor], DAY)
                    self.assertEqual(result is order, allowed)
