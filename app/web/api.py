"""FastAPI: раздача Mini App и JSON API для него."""
import asyncio
import base64
import binascii
import json
import logging
from contextlib import asynccontextmanager, suppress
from datetime import date as _date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from app import db
from app.bot import notification_pilot
from app.bot.claude_ai import ai_enabled, ask_claude
from app.kpi import calc_kpi
from app.sales_accounting import refresh_sales
from app.roster import NAMES, name_key, studio_team
from app.standards import describe_template, ensure_recurring_range
from app.utils import MSK, now_iso, now_time, today, year_month
from app.web.auth import WebAppUser, validate_init_data
from app.web.test_workspace import TestWorkspace
from app.web.moysklad import connection_status, estimated_minutes, shipment_router

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"

DONE_STATUSES = ("done", "rated", "submitted", "ack")
OPEN_STATUSES = ("pending", "in_hour")


async def current_user(x_init_data: str = Header(default="", alias="X-Init-Data")) -> WebAppUser:
    user = validate_init_data(x_init_data)
    if user is None:
        raise HTTPException(status_code=401, detail="Invalid Telegram initData")
    return user


async def _registered_user(tg_user: WebAppUser) -> dict:
    user = await db.get_user(tg_user.id)
    if not user:
        raise HTTPException(status_code=403, detail="Зарегистрируйтесь через бота: /start")
    return user


def _kind_label(t: dict) -> str:
    k = t.get("kind") or ("standard" if t.get("type") == "standard" else "custom")
    return {"standard": "стандарт", "custom": "разовая", "adhoc": "внеплановая",
            "project": "проект", "kaizen": "кайдзен"}.get(k, k)


def _task_json(t: dict) -> dict:
    k = t.get("kind") or ("standard" if t.get("type") == "standard" else "custom")
    return {
        "id": t["id"],
        "type": t["type"],
        "kind": k,
        "kind_label": _kind_label(t),
        "category": t.get("category") or "общее",
        "title": t.get("title") or t["type"],
        "florist_id": t.get("assigned_to"),
        "florist_name": staff_name(t.get("florist_name") or ""),
        "date": t["date"],
        "scheduled_time": t["scheduled_time"],
        "status": t["status"],
        "difficulty": t.get("difficulty") or "normal",
        "points": t.get("points") or 0,
        "mandatory": bool(t.get("mandatory")),
        "require_photo": bool(t.get("require_photo")),
        "duration_min": t.get("duration_min") or 30,
        "visibility": t.get("visibility") or "all",
        "carried": t.get("carried") or 0,
        "template_id": t.get("template_id"),
        "has_attachment": bool(t.get("attachment_id")),
        "reminder_minutes": t.get("reminder_minutes"),
        "done": t["status"] in DONE_STATUSES,
    }


def staff_name(name: str) -> str:
    return NAMES.get(name_key(name), name)


def task_reminders(payload: dict) -> list[int]:
    offsets = payload.get("reminder_minutes", [])
    if not isinstance(offsets, list) or len(offsets) > 2 or any(
        type(minutes) is not int or not 0 <= minutes <= 1440 for minutes in offsets
    ):
        raise HTTPException(400, "Укажите до двух напоминаний от 0 до 1440 минут")
    if len(set(offsets)) != len(offsets):
        raise HTTPException(400, "Время напоминаний должно отличаться")
    return sorted(offsets, reverse=True)


async def store_task_photo(photo) -> str | None:
    if photo is None:
        return None
    if not isinstance(photo, str) or len(photo) > 4_000_000:
        raise HTTPException(413, "Фото должно быть до 3 МБ")
    try:
        content = base64.b64decode(photo, validate=True)
    except (ValueError, binascii.Error):
        raise HTTPException(400, "Не удалось прочитать фото") from None
    if content.startswith(b"\xff\xd8\xff"):
        media_type = "image/jpeg"
    elif content.startswith(b"\x89PNG\r\n\x1a\n"):
        media_type = "image/png"
    elif content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        media_type = "image/webp"
    else:
        raise HTTPException(415, "Выберите фото JPG, PNG или WebP")
    attachment_id = uuid4()
    async with db.pool().acquire() as conn:
        await conn.execute("INSERT INTO task_attachments (id, media_type, content) VALUES ($1,$2,$3)",
                           attachment_id, media_type, content)
    return str(attachment_id)


async def visible_task(task_id: int, user: WebAppUser):
    employee = await _registered_user(user)
    task = await db.get_task(task_id)
    if not task or (employee["role"] != "director" and task["assigned_to"] != employee["id"]):
        raise HTTPException(404, "Задача не найдена")
    return task


def _is_overdue(t: dict) -> bool:
    if t["status"] not in ("pending", "in_hour", "waiting_photo"):
        return False
    try:
        return (t["date"], t["scheduled_time"]) < (today(), now_time())
    except TypeError:
        return False


def create_app(bot_app=None, *, test_mode=False) -> FastAPI:
    async def sync_sales_loop(app):
        while True:
            app.state.sales_sync = await refresh_sales(_date.fromisoformat(today()))
            await asyncio.sleep(300)

    @asynccontextmanager
    async def lifespan(app):
        worker = None
        if not test_mode:
            app.state.moysklad, app.state.moysklad_channels = await connection_status()
            if app.state.moysklad != "unconfigured":
                worker = asyncio.create_task(sync_sales_loop(app))
        try:
            yield
        finally:
            if worker:
                worker.cancel()
                with suppress(asyncio.CancelledError):
                    await worker

    app = FastAPI(title="REN Florist App", docs_url=None, redoc_url=None, lifespan=lifespan)

    if not test_mode:
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
        app.mount("/test", create_app(bot_app, test_mode=True))
        app.include_router(shipment_router(current_user, _registered_user))

    @app.get("/")
    async def index():
        return FileResponse(STATIC_DIR / "index.html", headers={
            "X-REN-Notification-Pilot": "2",
            "X-REN-Mini-App": "test" if test_mode else "live",
            **({
                "X-REN-MoySklad": getattr(app.state, "moysklad", "unknown"),
                "X-REN-MoySklad-Channels": getattr(app.state, "moysklad_channels", "unknown"),
                "X-REN-Sales-Sync": getattr(app.state, "sales_sync", "pending"),
            } if not test_mode else {}),
            "Cache-Control": "no-cache",
        })

    workspace = TestWorkspace() if test_mode else None

    async def test_database(user: WebAppUser = Depends(current_user)):
        live_user = await _registered_user(user)
        if live_user["role"] != "director":
            raise HTTPException(status_code=403, detail="Тест доступен только директору.")
        async with workspace.open(user.id):
            yield

    routes = APIRouter(dependencies=[Depends(test_database)] if test_mode else [])

    # ── Общее ─────────────────────────────────────────────

    @routes.get("/api/me")
    async def me(user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        florists = studio_team(await db.get_florists())
        on_shift = [f for f in florists if db.is_scheduled_today(f, today())]
        return {
            "id": u["id"],
            "name": staff_name(u["name"]),
            "role": u["role"],
            "today": today(),
            **({"test_sample_date": await db.get_setting("test_sample_date")} if test_mode else {}),
            "florists": [{"id": f["id"], "name": f["name"],
                          "shift_staff": f["name"] in ("Аня", "Кристина")}
                         for f in florists] if u["role"] == "director" else [],
            "on_shift": [f["name"] for f in on_shift],
            "ai_enabled": ai_enabled(),
        }

    # ── Задачи (день) ─────────────────────────────────────

    @routes.get("/api/tasks")
    async def tasks(date: str | None = None, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        date = date or today()
        try:
            date = _date.fromisoformat(date).isoformat()
        except ValueError:
            raise HTTPException(status_code=400, detail="Выберите корректную дату")
        fid = None if u["role"] == "director" else u["id"]
        rows = await db.get_day_tasks(date, fid)

        day_tasks = []
        open_custom = []
        for t in rows:
            tj = _task_json(t)
            tj["overdue"] = _is_overdue(t)
            (open_custom if (tj["kind"] in ("custom", "standard") and tj["status"] in OPEN_STATUSES and t["date"] != date)
             else day_tasks).append(tj)

        # квадранты для разовых/стандартов дня
        now_ones = [t for t in day_tasks if t["kind"] in ("custom", "standard", "project")]
        quadrants = {"now": [], "today": [], "later": []}
        for t in now_ones:
            if t["overdue"] or (t["mandatory"] and t["scheduled_time"] <= now_time()):
                quadrants["now"].append(t)
            elif t["difficulty"] == "light":
                quadrants["later"].append(t)
            else:
                quadrants["today"].append(t)

        # брифинг
        standards_today = [t for t in now_ones if t["kind"] == "standard" and t["status"] in OPEN_STATUSES]
        points_open = sum(t["points"] for t in now_ones if t["status"] in OPEN_STATUSES)
        pts = await db.get_points_stats(year_month(), u["id"])
        disc = await db.get_standards_stats(year_month(), u["id"])
        briefing = {
            "standards": [t["title"] for t in standards_today],
            "open_count": len([t for t in now_ones if t["status"] in OPEN_STATUSES]),
            "points_open": points_open,
            "discipline": disc,
            "rating": pts["total"],
        }
        on_shift = await db.get_scheduled_florists(date)
        response = {"date": date, "shift_ids": [f["id"] for f in on_shift],
                    "day_tasks": day_tasks, "open_custom": open_custom,
                    "quadrants": quadrants, "briefing": briefing}
        if u["role"] == "director":
            pilot = notification_pilot.get_pilot(bot_app, user.id)
            if pilot and (snapshot := pilot.snapshot())["date"] == date:
                response["notification_test"] = snapshot
        return response

    @routes.post("/api/notification-test/complete")
    async def complete_notification_test(payload: dict, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        pilot = notification_pilot.get_pilot(bot_app, user.id) if u["role"] == "director" else None
        if not pilot or pilot.token != payload.get("token"):
            raise HTTPException(status_code=404, detail="Эта проверка завершилась.")
        await notification_pilot.complete(bot_app, user.id, pilot)
        return pilot.snapshot()

    @routes.post("/api/tasks")
    async def create_task(payload: dict, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        if u["role"] != "director":
            # флорист может ставить только себе
            payload["assigned_to"] = u["id"]
        title = (payload.get("title") or "").strip()
        if not title:
            raise HTTPException(status_code=400, detail="Пустое название задачи")

        kind = payload.get("kind") or "custom"
        target = payload.get("assigned_to")
        if target == "shift":
            assign_mode, assigned_to = "shift", None
        else:
            assign_mode = "fixed"
            assigned_to = int(target) if target else u["id"]
            fl = await db.get_user_by_id(assigned_to)
            if not fl or (fl["role"] != "florist" and assigned_to != u["id"]):
                raise HTTPException(status_code=400, detail="Флорист не найден")

        try:
            start = _date.fromisoformat(payload.get("date") or today())
            hour, minute = map(int, (payload.get("scheduled_time") or "12:00").split(":"))
            time_s = datetime(2000, 1, 1, hour, minute).strftime("%H:%M")
            duration = int(payload.get("duration_min") or 30)
            if not 1 <= duration <= 660:
                raise ValueError()
        except (ValueError, TypeError):
            raise HTTPException(400, "Проверьте дату, время и длительность задачи")

        difficulty = payload.get("difficulty") or "normal"
        points_map = {"light": 1, "normal": 2, "hard": 3}
        if difficulty not in points_map:
            difficulty = "normal"
        visibility = "private" if payload.get("visibility") == "private" else "all"
        reminder_minutes = task_reminders(payload) if "reminder_minutes" in payload else None
        recur = payload.get("recurrence")
        if recur or kind == "standard":
            rec = recur or {}
            rtype = rec.get("type") or "daily"
            cfg = {"start_date": start.isoformat()}
            try:
                if rtype == "interval":
                    cfg["days"] = int(rec.get("days") or 2)
                    if not 1 <= cfg["days"] <= 365:
                        raise ValueError()
                elif rtype == "weekdays":
                    cfg["weekdays"] = sorted({int(n) for n in rec.get("weekdays", range(5))})
                    if not cfg["weekdays"] or not set(cfg["weekdays"]) <= set(range(7)):
                        raise ValueError()
                elif rtype == "monthdays":
                    cfg["monthdays"] = sorted({int(n) for n in rec.get("monthdays", [1])})
                    if not cfg["monthdays"] or not all(1 <= n <= 31 for n in cfg["monthdays"]):
                        raise ValueError()
                elif rtype != "daily":
                    raise ValueError()
            except (TypeError, ValueError):
                raise HTTPException(400, "Проверьте период повтора")
            cfg["task"] = {"kind": "standard" if kind == "standard" or payload.get("mandatory") else "custom",
                           "created_by": u["id"], "duration_min": duration, "visibility": visibility,
                           "difficulty": difficulty, "reminder_minutes": reminder_minutes,
                           "attachment_id": await store_task_photo(payload.get("attachment"))}
            tid = await db.create_template(
                title, payload.get("category") or "общее", rtype, cfg, time_s,
                points_map[difficulty], assign_mode, assigned_to,
                bool(payload.get("require_photo")), mandatory=kind == "standard" or bool(payload.get("mandatory")))
            template = await db.get_template(tid)
            created = await ensure_recurring_range(template, max(start, _date.fromisoformat(today())), 62)
            return {"created": created, "template": tid}

        if kind == "adhoc":
            pts = int(payload.get("points") or (await db.get_setting("adhoc_points", "2")))
            async with db.pool().acquire() as conn:
                await conn.execute(
                    "INSERT INTO tasks (type, kind, assigned_to, created_by, date, scheduled_time, title, "
                    "status, points, submitted_at, difficulty) "
                    "VALUES ('custom', 'adhoc', $1, $2, $3, $4, $5, 'done', $6, $7, 'normal')",
                    assigned_to, u["id"], today(), now_time(), title, pts, now_iso())
            return {"created": [], "adhoc": True}

        date_s = start.isoformat()
        if assign_mode == "shift":
            scheduled = await db.get_scheduled_florists(date_s)
            if not scheduled:
                raise HTTPException(400, f"На {date_s} смена не указана. Выберите сотрудника.")
            assigned_to = scheduled[0]["id"]
        attachment = await store_task_photo(payload.get("attachment"))
        extra = dict(duration_min=duration, visibility=visibility, reminder_minutes=reminder_minutes,
                     attachment_id=attachment)
        created = []
        for line in title.splitlines():
            line = line.strip()
            if not line:
                continue
            tid = await db.create_custom_task(assigned_to, u["id"], date_s, time_s, line,
                                              difficulty, bool(payload.get("mandatory")),
                                              bool(payload.get("require_photo")))
            await db.update_task(tid, kind="custom", points=points_map.get(difficulty, 2),
                                 category=payload.get("category") or "общее",
                                 assign_mode=assign_mode, **extra)
            created.append(tid)
        return {"created": created}

    @routes.get("/api/task/{task_id}")
    async def task_by_id(task_id: int, user: WebAppUser = Depends(current_user)):
        return _task_json(await visible_task(task_id, user))

    @routes.get("/api/tasks/{task_id}/attachment")
    async def task_attachment(task_id: int, user: WebAppUser = Depends(current_user)):
        task = await visible_task(task_id, user)
        async with db.pool().acquire() as conn:
            photo = await conn.fetchrow("SELECT media_type, content FROM task_attachments WHERE id=$1",
                                        task["attachment_id"])
        if photo is None:
            raise HTTPException(404, "Фото не найдено")
        return Response(photo["content"], media_type=photo["media_type"], headers={"Cache-Control": "private, no-store"})

    @routes.get("/api/tasks/{task_id}/history")
    async def task_history(task_id: int, user: WebAppUser = Depends(current_user)):
        await visible_task(task_id, user)
        async with db.pool().acquire() as conn:
            rows = await conn.fetch("""
                SELECT changed_at, before_values, after_values FROM task_history
                WHERE task_id = $1 ORDER BY id DESC LIMIT 100
            """, task_id)
            everyone = await conn.fetch("SELECT id, name FROM users")
        names = {u["id"]: staff_name(u["name"]) for u in everyone}
        keys = ("title", "date", "scheduled_time", "duration_min", "assigned_to", "status",
                "visibility", "reminder_minutes", "attachment_id", "difficulty", "mandatory", "snoozed_until")
        history = []
        for row in rows:
            before = json.loads(row["before_values"]) if row["before_values"] else None
            after = json.loads(row["after_values"])
            if before is None:
                history.append({"at": row["changed_at"], "created": True, "changes": {}})
                continue
            changes = {}
            for key in keys:
                if before.get(key) != after.get(key):
                    values = [before.get(key), after.get(key)]
                    if key == "assigned_to":
                        values = [names.get(v) for v in values]
                    if key == "attachment_id":
                        values = list(map(bool, values))
                    changes[key] = values
            if changes:
                history.append({"at": row["changed_at"], "changes": changes})
        return {"history": history}

    @routes.delete("/api/tasks/{task_id}")
    async def delete_task(task_id: int, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        if u["role"] != "director":
            raise HTTPException(status_code=403, detail="Удаление доступно только директору")
        if not await db.delete_task(task_id):
            raise HTTPException(status_code=404, detail="Задача не найдена")
        return {"ok": True}

    @routes.put("/api/tasks/{task_id}")
    async def edit_task(task_id: int, payload: dict, user: WebAppUser = Depends(current_user)):
        """Редактирование/перенос задачи — только директор (директорский контур)."""
        u = await _registered_user(user)
        if u["role"] != "director":
            raise HTTPException(status_code=403, detail="Редактирование — только для директора")
        task = await db.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Задача не найдена")
        kw = {}
        if payload.get("action") == "move_tomorrow":
            try:
                y, m, d = map(int, task["date"].split("-"))
                new_date = (_date(y, m, d) + timedelta(days=1)).isoformat()
            except ValueError:
                raise HTTPException(status_code=400, detail="Неверная дата")
            kw.update(date=new_date, carried=(task.get("carried") or 0) + 1,
                      status="pending", sent_at=None, snoozed_until=None)
        else:
            if payload.get("title"):
                kw["title"] = payload["title"].strip()
            if payload.get("date"):
                if task["date"] != payload["date"]:
                    kw["carried"] = (task.get("carried") or 0) + 1
                kw["date"] = payload["date"]
            if payload.get("scheduled_time"):
                kw["scheduled_time"] = payload["scheduled_time"]
            if payload.get("assigned_to"):
                target = payload["assigned_to"]
                if target == "shift":
                    kw["assign_mode"] = "shift"
                else:
                    fl = await db.get_user_by_id(int(target))
                    if not fl or (fl["role"] != "florist" and fl["id"] != u["id"]):
                        raise HTTPException(status_code=400, detail="Флорист не найден")
                    kw.update(assigned_to=fl["id"], assign_mode="fixed")
            if "duration_min" in payload:
                try:
                    duration = int(payload["duration_min"])
                except (TypeError, ValueError):
                    raise HTTPException(status_code=400, detail="Укажите длительность в минутах")
                if not 1 <= duration <= 660:
                    raise HTTPException(status_code=400, detail="Длительность от 1 до 660 минут")
                kw["duration_min"] = duration
            if "reminder_minutes" in payload:
                kw["reminder_minutes"] = task_reminders(payload)
            if payload.get("attachment"):
                kw["attachment_id"] = await store_task_photo(payload["attachment"])
            if payload.get("visibility") in ("all", "private"):
                kw["visibility"] = payload["visibility"]
        if kw:
            await db.update_task(task_id, **kw)
        return {"ok": True}

    # ── Заказы (канбан) ───────────────────────────────────

    @routes.get("/api/orders")
    async def orders(date_from: str | None = None, date_to: str | None = None,
                     user: WebAppUser = Depends(current_user)):
        await _registered_user(user)
        date_from = date_from or today()
        date_to = date_to or (_date.fromisoformat(date_from) + timedelta(days=7)).isoformat()
        rows = await db.get_orders(date_from, date_to)
        return {"orders": [_order_json(o) for o in rows]}

    @routes.get("/api/orders/{order_id}")
    async def order_by_id(order_id: int, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        if u["role"] != "director":
            raise HTTPException(status_code=403, detail="Только директор")
        order = await db.get_order(order_id)
        if not order:
            raise HTTPException(status_code=404, detail="Заказ не найден")
        return _order_json(order)

    @routes.post("/api/orders")
    async def create_order(payload: dict, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        if u["role"] != "director":
            raise HTTPException(status_code=403, detail="Только директор")
        client = (payload.get("client") or "").strip()
        if not client:
            raise HTTPException(status_code=400, detail="Укажите клиента")
        oid = await db.create_order(
            date=payload.get("date") or today(),
            time=payload.get("time") or "15:00",
            otype="wedding" if payload.get("type") == "wedding" else "regular",
            client=client,
            phone=payload.get("phone", ""),
            delivery=payload.get("delivery") or "Самовывоз · Студия",
            refs=payload.get("refs") or [],
            composition=payload.get("composition", ""),
            has_card=bool(payload.get("has_card")),
            card_text=payload.get("card_text", ""),
            call_note=payload.get("call_note", ""),
            comment=payload.get("comment", ""),
            budget_mode=payload.get("budget_mode") or "exact",
            amount=int(payload.get("amount") or 0),
            amount_max=int(payload["amount_max"]) if payload.get("amount_max") else None,
            prepaid=int(payload.get("prepaid") or 0))
        return {"id": oid}

    @routes.put("/api/orders/{order_id}")
    async def edit_order(order_id: int, payload: dict, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        if u["role"] != "director":
            raise HTTPException(status_code=403, detail="Только директор")
        order = await db.get_order(order_id)
        if not order:
            raise HTTPException(status_code=404, detail="Заказ не найден")
        import json
        kw = {}
        for k in ("date", "time", "client", "phone", "delivery", "composition",
                  "card_text", "call_note", "comment", "budget_mode"):
            if payload.get(k) is not None:
                kw[k] = payload[k]
        if payload.get("type") in ("wedding", "regular"):
            kw["type"] = payload["type"]
        if payload.get("refs") is not None:
            kw["refs"] = json.dumps(payload["refs"], ensure_ascii=False)
        if payload.get("has_card") is not None:
            kw["has_card"] = 1 if payload["has_card"] else 0
        if payload.get("amount") is not None:
            kw["amount"] = int(payload["amount"])
        if payload.get("amount_max") is not None:
            kw["amount_max"] = int(payload["amount_max"]) or None
        if payload.get("prepaid") is not None:
            kw["prepaid"] = int(payload["prepaid"])
        if kw:
            await db.update_order(order_id, **kw)
        return {"ok": True}

    # ── Продажи за день ───────────────────────────────────

    @routes.get("/api/sales")
    async def sales_day(date: _date | None = None, month: str | None = None,
                        user: WebAppUser = Depends(current_user)):
        employee = await _registered_user(user)
        florist_id = None if employee["role"] == "director" else employee["id"]
        if month and not date:
            return {"month": month, **await db.get_month_sales(month, florist_id)}
        date = date or _date.fromisoformat(today())
        sync = "test" if test_mode else await refresh_sales(date)
        if sync not in ("unconfigured", "test"):
            rows = await db.get_moysklad_sales_for_day(date, florist_id)
            sales = [{
                "id": str(row["id"]), "kind": "Отгрузка", "number": row["number"],
                "florist_id": row["florist_id"], "florist_name": staff_name(row["florist_name"] or ""),
                "price": row["amount_kopecks"] / 100, "points": float(row["points"]),
                "minutes": row["minutes"], "channel": row["channel"], "source": "moysklad",
            } for row in rows]
        else:
            rows = await db.get_sales_for_date(date.isoformat())
            sales = [{
                "id": row["id"], "kind": row["kind_name"], "number": str(row["id"]),
                "florist_id": row["florist_id"], "florist_name": staff_name(row["florist_name"]),
                "price": row["price"], "minutes": estimated_minutes(row["price"] * 100),
                "source": "local",
            } for row in rows if florist_id is None or row["florist_id"] == florist_id]
        return {"date": date.isoformat(), "sales": sales, "sync": sync}

    # ── Статистика флориста для дашборда премии ───────────

    @routes.get("/api/stats")
    async def stats(florist_id: int, month: str | None = None,
                    user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        if u["role"] != "director" and u["id"] != florist_id:
            raise HTTPException(status_code=403, detail="Нельзя смотреть чужую статистику")
        ym = month or year_month()
        try:
            start = _date.fromisoformat(ym + "-01")
        except ValueError:
            raise HTTPException(400, "Формат месяца: ГГГГ-ММ")
        sync = "test" if test_mode else await refresh_sales(start)
        pts = await db.get_points_stats(ym, florist_id)
        base = await db.get_standards_stats(ym, florist_id)
        shifts = await db.get_shift_points(florist_id, ym)
        fl = await db.get_user_by_id(florist_id)
        return {"florist": staff_name(fl["name"]) if fl else "?", "month": ym,
                "points": pts, "base": base, "shifts": shifts, "sales_sync": sync}

    @routes.post("/api/tasks/{task_id}/status")
    async def task_status(task_id: int, payload: dict, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        task = await db.get_task(task_id)
        if not task or (u["role"] != "director" and task["assigned_to"] != u["id"]):
            raise HTTPException(status_code=404, detail="Задача не найдена")
        action = payload.get("action")
        if action == "done":
            if task["status"] in ("done", "rated"):
                raise HTTPException(status_code=400, detail="Уже выполнена")
            if task.get("require_photo"):
                raise HTTPException(status_code=400, detail="Для этой задачи нужен фотоотчёт")
            await db.update_task(task_id, status="done", submitted_at=now_iso())
        elif action == "snooze":
            minutes = int(payload.get("minutes") or 30)
            snooze_str = (datetime.now(MSK) + timedelta(minutes=minutes)).strftime("%H:%M")
            await db.update_task(task_id, snoozed_until=snooze_str, sent_at=None)
        elif action == "cancel":
            if u["role"] != "director":
                raise HTTPException(status_code=403, detail="Только директор")
            await db.update_task(task_id, status="cancelled")
        else:
            raise HTTPException(status_code=400, detail="Неизвестное действие")
        pts = await db.get_points_stats(year_month(), task["assigned_to"] or 0)
        return {"ok": True, "rating_total": pts["total"]}

    if test_mode:
        @routes.post("/api/tasks/{task_id}/test-photo")
        async def submit_test_photo(task_id: int, request: Request):
            task = await db.get_task(task_id)
            if not task or not task.get("require_photo"):
                raise HTTPException(status_code=404, detail="Задача с фотоотчётом не найдена")
            formats = {
                "image/jpeg": (0, b"\xff\xd8\xff"),
                "image/png": (0, b"\x89PNG\r\n\x1a\n"),
                "image/webp": (8, b"WEBP"),
                "image/heic": (4, b"ftyp"),
                "image/heif": (4, b"ftyp"),
            }
            signature = formats.get(request.headers.get("content-type"))
            if not signature:
                raise HTTPException(status_code=415, detail="Выберите фото JPG, PNG, WebP или HEIC")
            total, header = 0, bytearray()
            async for chunk in request.stream():
                total += len(chunk)
                if total > 10 * 1024 * 1024:
                    raise HTTPException(status_code=413, detail="Фото должно быть до 10 МБ")
                header.extend(chunk[:max(0, 16 - len(header))])
            offset, marker = signature
            if not header[offset:].startswith(marker):
                raise HTTPException(status_code=415, detail="Не удалось распознать формат фото")
            async with db.pool().acquire() as conn:
                await conn.execute("""
                    UPDATE tasks SET status = 'submitted', submitted_at = $1
                    WHERE id = $2 AND status IN ('pending','in_hour','waiting_photo')
                """, now_iso(), task_id)
            return {"ok": True}

    # ── Месяц (календарь v4) ──────────────────────────────

    @routes.get("/api/month")
    async def month(month: str | None = None, florist_id: int | None = None,
                    user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        ym = month or year_month()
        try:
            y, m = map(int, ym.split("-"))
            first = _date(y, m, 1)
            if m == 12:
                last = _date(y, 12, 31)
            else:
                last = _date(y, m + 1, 1) - timedelta(days=1)
        except ValueError:
            raise HTTPException(status_code=400, detail="Формат месяца: YYYY-MM")
        fid = florist_id if (u["role"] == "director" and florist_id) else \
            (None if u["role"] == "director" else u["id"])
        rows = await db.get_tasks_between(first.isoformat(), last.isoformat(), fid)
        days: dict[str, list] = {}
        for t in rows:
            tj = _task_json(t)
            tj["overdue"] = _is_overdue(t)
            days.setdefault(t["date"], []).append(tj)
        done = sum(1 for ts in days.values() for t in ts if t["done"])
        total = sum(len(ts) for ts in days.values())
        team = studio_team(await db.get_florists())
        shift_days = {}
        for offset in range((last - first).days + 1):
            day = (first + timedelta(days=offset)).isoformat()
            shift_days[day] = [f["id"] for f in team if db.is_scheduled_today(f, day)]
        return {"month": ym, "days": days, "done": done, "total": total, "shift_days": shift_days,
                "florists": [{"id": f["id"], "name": f["name"]} for f in team]
                if u["role"] == "director" else []}

    # ── Стандарты (v6) ────────────────────────────────────

    @routes.get("/api/standards")
    async def standards(month: str | None = None, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        ym = month or year_month()
        templates = []
        for t in await db.get_templates(active_only=True):
            prog = await db.get_template_progress(t["id"], ym)
            assignee = None
            if t.get("assigned_to"):
                fl = await db.get_user_by_id(t["assigned_to"])
                assignee = staff_name(fl["name"]) if fl else None
            templates.append({
                "id": t["id"], "title": t["title"], "category": t.get("category") or "общее",
                "schedule": describe_template(t), "points": t.get("points") or 1,
                "assign_mode": t.get("assign_mode") or "shift", "assignee": assignee,
                "progress": prog,
            })
        disc = await db.get_standards_stats(ym, None if u["role"] == "director" else u["id"])
        ideas = await db.get_ideas()
        return {"month": ym, "discipline": disc, "templates": templates,
                "ideas": [{"id": i["id"], "text": i["text"], "author": i.get("author", ""),
                           "status": i["status"], "points": i.get("points", 2)} for i in ideas],
                "is_director": u["role"] == "director"}

    @routes.post("/api/kaizen")
    async def kaizen(payload: dict, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        text = (payload.get("text") or "").strip()
        if not text:
            raise HTTPException(status_code=400, detail="Пустая идея")
        idea_id = await db.create_idea(u["id"], text)
        return {"ok": True, "id": idea_id}

    # ── KPI ───────────────────────────────────────────────

    @routes.get("/api/kpi")
    async def kpi(month: str | None = None, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        ym = month or year_month()
        if u["role"] == "director":
            result = []
            for f in await db.get_florists():
                k = await calc_kpi(f["id"], ym)
                result.append({"florist": f["name"], **k})
            return {"month": ym, "florists": result}
        k = await calc_kpi(u["id"], ym)
        return {"month": ym, "florists": [{"florist": u["name"], **k}]}

    # ── Витрина ───────────────────────────────────────────

    @routes.get("/api/vitrina")
    async def vitrina(user: WebAppUser = Depends(current_user)):
        await _registered_user(user)
        bouquets = await db.get_active_bouquets()
        compositions = await db.get_active_compositions()
        now = datetime.now(MSK)

        def age(created_at):
            try:
                c = datetime.fromisoformat(str(created_at))
                if c.tzinfo is None:
                    c = MSK.localize(c)
            except Exception:
                return 0
            return (now - c).days

        return {
            "bouquets": [_item_json(b, age(b["created_at"])) for b in bouquets],
            "compositions": [_item_json(c, age(c["created_at"])) for c in compositions],
            "total_bouquets": len(bouquets),
            "total_compositions": len(compositions),
        }

    # ── Продажи ───────────────────────────────────────────

    # ── Фото из Telegram (прокси через Bot API) ───────────

    @routes.get("/api/photo/{file_id}")
    async def photo(file_id: str, user: WebAppUser = Depends(current_user)):
        await _registered_user(user)
        if test_mode:
            raise HTTPException(status_code=404, detail="Фото из Telegram доступны в рабочем режиме")
        import httpx
        from fastapi.responses import Response
        from app.config import BOT_TOKEN
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(f"https://api.telegram.org/bot{BOT_TOKEN}/getFile",
                                 params={"file_id": file_id})
            data = r.json()
            if not data.get("ok"):
                raise HTTPException(status_code=404, detail="Фото не найдено")
            path = data["result"]["file_path"]
            img = await client.get(f"https://api.telegram.org/file/bot{BOT_TOKEN}/{path}")
        return Response(content=img.content, media_type="image/jpeg")

    # ── AI ────────────────────────────────────────────────

    @routes.post("/api/ai")
    async def ai(payload: dict, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        if test_mode or u["role"] != "director":
            raise HTTPException(status_code=403, detail="Этот запрос доступен в рабочем режиме директора")
        question = (payload.get("question") or "").strip()
        if not question:
            raise HTTPException(status_code=400, detail="Пустой вопрос")
        return {"answer": await ask_claude(question)}

    app.include_router(routes)
    return app


def _order_json(o: dict) -> dict:
    return {
        "id": o["id"], "date": o["date"], "time": o.get("time") or "15:00",
        "type": o.get("type") or "regular",
        "type_label": "Свадебный" if o.get("type") == "wedding" else "Обычный",
        "client": o["client"], "phone": o.get("phone") or "",
        "delivery": o.get("delivery") or "",
        "refs": o.get("refs") or [],
        "composition": o.get("composition") or "",
        "has_card": bool(o.get("has_card")),
        "card_text": o.get("card_text") or "",
        "call_note": o.get("call_note") or "",
        "comment": o.get("comment") or "",
        "budget_mode": o.get("budget_mode") or "exact",
        "amount": o.get("amount") or 0,
        "amount_max": o.get("amount_max"),
        "prepaid": o.get("prepaid") or 0,
    }


def _item_json(item: dict, days: int) -> dict:
    return {
        "id": item["id"],
        "kind": "bouquet",
        "florist_name": item.get("florist_name", ""),
        "price": item.get("price") or 0,
        "cost": item.get("cost") or 0,
        "days": days,
        "photo_file_id": item.get("photo_file_id"),
        "status": item.get("status"),
    }
