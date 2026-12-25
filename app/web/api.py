"""FastAPI: раздача Mini App и JSON API для него."""
import asyncio
import base64
import binascii
import json
import re
import logging
from io import BytesIO

from PIL import Image
from starlette.requests import ClientDisconnect
from contextlib import asynccontextmanager, suppress
from datetime import date as _date, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from app import db
from app.bot import notification_pilot
from app.bot.claude_ai import ai_enabled, ask_claude
from app.kpi import calc_kpi, premium_from_stats
from app.lateness import monthly as monthly_lateness
from app.order_workflow import order_status, order_status_label, ORDER_STATUSES, approval_assignee, approvals_for_day
from app.sales_accounting import refresh_sales
from app.bot import task_completion
from app.bot.task_completion import DONE_STATUSES
from app.bot.message_style import notification, when
from app.access import is_manager
from app.roster import NAMES, name_key, studio_team
from app.standards import describe_template, ensure_recurring_range, repeat_times
from app.utils import MSK, now_iso, now_time, today, year_month
from app.web.auth import WebAppUser, validate_init_data
from app.web.test_workspace import TestWorkspace
from app.web.moysklad import connection_status, estimated_minutes, shipment_router

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"

OPEN_STATUSES = ("pending", "in_hour")
TASK_CARD_COLORS = ("yellow", "orange", "green", "turquoise", "blue", "purple", "gray", "neutral")


async def current_user(x_init_data: str = Header(default="", alias="X-Init-Data")) -> WebAppUser:
    user = validate_init_data(x_init_data)
    if user is None:
        raise HTTPException(status_code=401, detail="Invalid Telegram initData")
    return user


async def _registered_user(tg_user: WebAppUser) -> dict:
    user = await db.get_user(tg_user.id)
    if not user or not user.get("active", True):
        raise HTTPException(status_code=403, detail="Нет доступа к REN")
    return user


def _kind_label(t: dict) -> str:
    k = t.get("kind") or ("standard" if t.get("type") == "standard" else "custom")
    return {"standard": "стандарт", "custom": "разовая", "adhoc": "внеплановая",
            "project": "проект", "kaizen": "кайдзен"}.get(k, k)


def _task_json(t: dict, employee: dict, manager: bool) -> dict:
    k = t.get("kind") or ("standard" if t.get("type") == "standard" else "custom")
    repeat_days = None
    if t.get("recurrence_kind") == "interval":
        try:
            days = json.loads(t.get("recurrence_config") or "{}").get("days")
            if type(days) is int and days > 0:
                repeat_days = days
        except (ValueError, AttributeError, TypeError):
            pass
    completion_unavailable = None
    try:
        recurrence_times = json.loads(t.get('recurrence_config') or '{}').get('times') or []
    except (ValueError, AttributeError):
        recurrence_times = []
    if t["status"] in DONE_STATUSES:
        completion_unavailable = "Задача уже выполнена."
    elif not manager and t["assigned_to"] != employee["id"]:
        completion_unavailable = "Чужая задача доступна только для просмотра."
    elif t.get("rollover_missed"):
        completion_unavailable = "Задача перенесена. Откройте её в новом дне."
    elif not task_completion.can_complete(t):
        completion_unavailable = "Задачу нельзя завершить в её текущем статусе."
    return {
        "can_request_transfer": (t.get("assigned_to") == employee["id"] and employee.get("role") != "director"
                                 and t["status"] in OPEN_STATUSES and not t.get("rollover_missed")
                                 and t["date"] >= today()),
        "id": t["id"],
        "type": t["type"],
        "kind": k,
        "kind_label": _kind_label(t),
        "comment": t.get("comment") or "",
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
        "actual_minutes": t.get("actual_minutes"),
        "visibility": t.get("visibility") or "all",
        "carried": t.get("carried") or 0,
        "template_id": t.get("template_id"),
        "repeat_days": repeat_days,
        "recurrence_kind": t.get("recurrence_kind"),
        "recurrence_times": recurrence_times,
        "recurrence_slot": t.get('recurrence_slot') or '',
        "assign_mode": t.get("assign_mode"),
        "urgency": t.get("urgency"), "card_color": t.get("card_color"),
        "move_limit": db.task_move_limit(t),
        "from_yesterday": bool(t.get("rollover_from")),
        "needs_assignee": t.get("assigned_to") is None,
        "has_attachment": bool(t.get("attachment_id")),
        "has_report": bool(t.get("report_attachment_id") or t.get("photo_file_id")),
        "can_complete": completion_unavailable is None,
        "completion_unavailable": completion_unavailable,
        "reminder_minutes": t.get("reminder_minutes"),
        "done": t["status"] in DONE_STATUSES,
    }


def staff_name(name: str) -> str:
    return NAMES.get(name_key(name), name)


def duration_points(minutes: int) -> float:
    for limit, points in ((15, .25), (30, .5), (60, 1), (120, 2)):
        if minutes <= limit:
            return points
    return round(minutes / 60, 2)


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


def validate_report_image(content: bytes, media_type: str):
    try:
        with Image.open(BytesIO(content), formats=("JPEG", "PNG", "WEBP")) as image:
            actual_type = Image.MIME[image.format]
            if image.width * image.height > 25_000_000:
                raise ValueError
            image.load()
            return actual_type
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise HTTPException(415, "Не удалось открыть фото JPG, PNG или WebP") from None


async def visible_task(task_id: int, user: WebAppUser, *, employee=None):
    employee = employee or await _registered_user(user)
    task = await db.get_task(task_id)
    if not task or (not await is_manager(employee) and task["assigned_to"] != employee["id"] and task.get("visibility") != "all"):
        raise HTTPException(404, "Задача не найдена")
    return task


def _is_overdue(t: dict) -> bool:
    if t["status"] not in ("pending", "in_hour", "waiting_photo"):
        return False
    try:
        if not t.get("scheduled_time"):
            return t["date"] < today()
        return t["date"] < today() or (
            t["date"] == today() and t["scheduled_time"] < now_time()
        )
    except TypeError:
        return False


def create_app(bot_app=None, *, test_mode=False) -> FastAPI:
    sales_requests: set[_date] = set()
    sales_wakeup = asyncio.Event()
    sales_status: dict[_date, str] = {}

    def request_sales_refresh(day: _date):
        if test_mode:
            return "test"
        month = day.replace(day=1)
        if month > _date.fromisoformat(today()):
            return "future"
        if getattr(app.state, "moysklad", None) == "unconfigured":
            return "unconfigured"
        if len(sales_requests) < 12:
            sales_requests.add(month)
            sales_wakeup.set()
        return sales_status.get(month, "stale")

    async def sync_sales_loop(app):
        current_month = _date.fromisoformat(today()).replace(day=1)
        sales_requests.add(current_month)
        while True:
            while sales_requests:
                month = min(sales_requests)
                try:
                    sales_status[month] = await refresh_sales(month)
                    if month == _date.fromisoformat(today()).replace(day=1):
                        app.state.sales_sync = sales_status[month]
                    if len(sales_status) > 24:
                        sales_status.pop(next(iter(sales_status)))
                except Exception:
                    log.exception("Background sales sync failed")
                finally:
                    sales_requests.discard(month)
            sales_wakeup.clear()
            try:
                await asyncio.wait_for(sales_wakeup.wait(), timeout=300)
            except TimeoutError:
                sales_requests.add(_date.fromisoformat(today()).replace(day=1))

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
        manager = await is_manager(u)
        florists = studio_team(await db.get_florists())
        on_shift = await db.get_scheduled_florists(today())
        return {
            "id": u["id"],
            "name": staff_name(u["name"]),
            "role": "director" if manager else u["role"],
            "assistant_manager": u["role"] != "director" and manager,
            "shift_staff": staff_name(u["name"]) in ("Аня", "Кристина"),
            "today": today(),
            **({"test_sample_date": await db.get_setting("test_sample_date")} if test_mode else {}),
            "florists": [{"id": f["id"], "name": f["name"],
                          "shift_staff": f["name"] in ("Аня", "Кристина")}
                         for f in florists] if manager else [],
            "on_shift": [f["name"] for f in on_shift],
            "ai_enabled": ai_enabled(),
        }

    # ── Задачи (день) ─────────────────────────────────────

    @routes.get("/api/showcase/due")
    async def showcase_due(date: _date, user: WebAppUser = Depends(current_user)):
        await _registered_user(user)
        from app.showcase import day_items
        return {"rows": await day_items(date.isoformat())}

    @routes.post("/api/showcase/{shipment_id}/photos")
    async def upload_showcase_photos(shipment_id: UUID, request: Request, user: WebAppUser = Depends(current_user)):
        await _registered_user(user)
        from app.showcase import save_photos
        body = bytearray()
        try:
            async for chunk in request.stream():
                if len(body) + len(chunk) > 25 * 1024 * 1024:
                    raise HTTPException(413, "Выберите не больше 6 фото до 3 МБ каждое")
                body.extend(chunk)
        except ClientDisconnect:
            raise HTTPException(400, "Загрузка прервалась. Отправьте фото ещё раз") from None
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            raise HTTPException(422, "Не удалось прочитать фотографии") from None
        if not isinstance(payload, dict) or not isinstance(payload.get("photos"), list) or not 1 <= len(payload["photos"]) <= 6:
            raise HTTPException(422, "Выберите от 1 до 6 фотографий")
        if type(payload.get("replace", False)) is not bool:
            raise HTTPException(422, "Проверьте режим загрузки")
        count = payload.get("expected_count")
        if count is not None and (type(count) is not int or not 0 <= count <= 6):
            raise HTTPException(422, "Проверьте количество фотографий")
        photos = []
        for encoded in payload["photos"]:
            if not isinstance(encoded, str) or len(encoded) > 4 * 1024 * 1024:
                raise HTTPException(413, "Фото должно быть до 3 МБ")
            try:
                content = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error):
                raise HTTPException(415, "Не удалось прочитать фото") from None
            media_type = await asyncio.to_thread(validate_report_image, content, "")
            photos.append((media_type, content))
        photo_count = await save_photos(shipment_id, photos, replace=payload.get("replace", False), expected_count=count)
        return {"ok": True, "photo_count": photo_count}

    @routes.get("/api/showcase/{shipment_id}/photos/{index}")
    async def showcase_photo(shipment_id: UUID, index: str, user: WebAppUser = Depends(current_user)):
        from io import BytesIO
        from zipfile import ZipFile
        from fastapi.responses import Response
        await _registered_user(user)
        async with db.pool().acquire() as conn:
            photos = await conn.fetchval("SELECT photos FROM showcase_tracking WHERE shipment_id=$1", shipment_id)
        if not photos:
            raise HTTPException(404, "Фото не найдено")
        from app.showcase import photo_content
        async def original(file_id):
            return await photo_content(file_id, bot_app.bot if bot_app else None)
        if index == "all" and len(photos) == 6:
            archive = BytesIO()
            with ZipFile(archive, "w") as bundle:
                for number, (media_type, content) in enumerate(await asyncio.gather(*(original(p) for p in photos)), 1):
                    ext = {"image/png": "png", "image/webp": "webp"}.get(media_type, "jpg")
                    bundle.writestr(f"{number}.{ext}", content)
            return Response(archive.getvalue(), media_type="application/zip", headers={"Cache-Control": "private, no-store"})
        if not index.isdecimal() or len(index) > 1 or not 0 <= int(index) < len(photos):
            raise HTTPException(404, "Фото не найдено")
        media_type, content = await original(photos[int(index)])
        return Response(content, media_type=media_type, headers={"Cache-Control": "private, no-store"})

    @routes.get("/api/shift-journal")
    async def shift_journal(start: _date, end: _date, user: WebAppUser = Depends(current_user)):
        employee = await _registered_user(user)
        employee_filter = None if await is_manager(employee) else employee["id"]
        if not 0 <= (end - start).days <= 92:
            raise HTTPException(422, "Выберите период не длиннее 93 дней")
        async with db.pool().acquire() as conn:
            rows = await conn.fetch("""
                SELECT s.date, u.name, s.receipt_time, s.closed_at, s.late_type, s.late_minutes, s.overtime_minutes
                FROM shifts s JOIN users u ON u.id=s.user_id
                WHERE s.date BETWEEN $1 AND $2 AND ($3::integer IS NULL OR s.user_id=$3)
                ORDER BY s.date DESC, u.name
            """, start.isoformat(), end.isoformat(), employee_filter)
        return {"rows": [dict(row) for row in rows]}

    @routes.get("/api/tasks")
    async def tasks(date: str | None = None, scope: str = "all", user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        date = date or today()
        try:
            date = _date.fromisoformat(date).isoformat()
        except ValueError:
            raise HTTPException(status_code=400, detail="Выберите корректную дату")
        manager = await is_manager(u)
        fid = None if manager else u["id"]
        if scope not in ("all", "my"):
            raise HTTPException(status_code=400, detail="Неизвестный список задач")
        rows = await db.get_day_tasks(date, u["id"]) if scope == "my" else await db.get_day_tasks(date)
        if scope == "my":
            rows = [task for task in rows if task["assigned_to"] == u["id"]]
        elif fid is not None:
            rows = [task for task in rows if task["assigned_to"] == fid or task.get("visibility") == "all"]

        day_tasks = []
        open_custom = []
        for t in rows:
            tj = _task_json(t, u, manager)
            tj["overdue"] = _is_overdue(t)
            (open_custom if (tj["kind"] in ("custom", "standard") and tj["status"] in OPEN_STATUSES and t["date"] != date)
             else day_tasks).append(tj)

        # квадранты для разовых/стандартов дня
        now_ones = [t for t in day_tasks if t["kind"] in ("custom", "standard", "project")]
        quadrants = {"now": [], "today": [], "later": []}
        for t in now_ones:
            if t["overdue"] or (t["mandatory"] and t["scheduled_time"] and t["scheduled_time"] <= now_time()):
                quadrants["now"].append(t)
            elif t["difficulty"] == "light":
                quadrants["later"].append(t)
            else:
                quadrants["today"].append(t)

        # брифинг
        standards_today = [t for t in now_ones if t["kind"] == "standard" and t["status"] in OPEN_STATUSES]
        points_open = sum(t["points"] for t in now_ones if t["status"] in OPEN_STATUSES)
        ym = year_month()
        pts, disc, on_shift, approvals, reports = await asyncio.gather(
            db.get_points_stats(ym, u["id"]), db.get_standards_stats(ym, u["id"]),
            db.get_scheduled_florists(date), approvals_for_day(date, u),
            db.get_shift_summaries(date, fid),
        )
        briefing = {
            "standards": [t["title"] for t in standards_today],
            "open_count": len([t for t in now_ones if t["status"] in OPEN_STATUSES]),
            "points_open": points_open,
            "discipline": disc,
            "rating": pts["total"],
        }
        response = {"date": date, "shift_ids": [f["id"] for f in on_shift],
                    "day_tasks": day_tasks, "open_custom": open_custom,
                    "quadrants": quadrants, "briefing": briefing}
        response["order_approvals"] = [item for item in approvals if item["assignee"] == u["id"]] if scope == "my" else approvals
        response["shift_reports"] = reports
        if await is_manager(u):
            pilot = notification_pilot.get_pilot(bot_app, user.id)
            if pilot and (snapshot := pilot.snapshot())["date"] == date:
                response["notification_test"] = snapshot
        return response

    @routes.post("/api/notification-test/complete")
    async def complete_notification_test(payload: dict, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        pilot = notification_pilot.get_pilot(bot_app, user.id) if await is_manager(u) else None
        if not pilot or pilot.token != payload.get("token"):
            raise HTTPException(status_code=404, detail="Эта проверка завершилась.")
        await notification_pilot.complete(bot_app, user.id, pilot)
        return pilot.snapshot()

    @routes.post("/api/tasks")
    async def create_task(payload: dict, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        if not await is_manager(u):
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
            raw_clock = payload.get("scheduled_time")
            if raw_clock:
                hour, minute = map(int, raw_clock.split(":"))
                time_s = datetime(2000, 1, 1, hour, minute).strftime("%H:%M")
            else:
                time_s = ""
            duration = int(payload.get("duration_min") or 30)
            if not 1 <= duration <= 660:
                raise ValueError()
        except (ValueError, TypeError):
            raise HTTPException(400, "Проверьте дату, время и длительность задачи")

        difficulty = payload.get("difficulty") or "normal"
        points_map = {"light": 1, "normal": 2, "hard": 3}
        if difficulty not in points_map:
            difficulty = "normal"
        urgency = payload.get("urgency")
        if urgency is not None and urgency not in ("today", "important", "window"):
            raise HTTPException(400, "Выберите срочность")
        card_color = payload.get("card_color")
        if card_color is not None and card_color not in TASK_CARD_COLORS:
            raise HTTPException(400, "Выберите цвет карточки")
        visibility = "private" if payload.get("visibility") == "private" else "all"
        reminder_minutes = task_reminders(payload) if "reminder_minutes" in payload else None
        recur = payload.get("recurrence")
        if recur is not None and not isinstance(recur, dict):
            raise HTTPException(400, "Проверьте настройки повтора")
        if recur and 'times' in recur:
            try:
                recur = {**recur, 'times': repeat_times(recur['times'])}
            except ValueError as error:
                raise HTTPException(400, str(error)) from None
            time_s = recur['times'][0]
        comment = str(payload.get("comment") or "").strip()[:2000]
        if recur or kind == "standard":
            rec = recur or {}
            rtype = rec.get("type") or "daily"
            cfg = {"start_date": start.isoformat()}
            if 'times' in rec:
                cfg['times'] = rec['times']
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
                           "created_by": u["id"], "duration_min": duration, "duration_scored": True, "visibility": visibility,
                           "difficulty": difficulty, "reminder_minutes": reminder_minutes,
                           "urgency": urgency, "card_color": card_color, "comment": comment,
                           "attachment_id": await store_task_photo(payload.get("attachment"))}
            tid = await db.create_template(
                title, payload.get("category") or "общее", rtype, cfg, time_s,
                duration_points(duration), assign_mode, assigned_to,
                bool(payload.get("require_photo")), mandatory=kind == "standard" or bool(payload.get("mandatory")))
            template = await db.get_template(tid)
            created = await ensure_recurring_range(template, max(start, _date.fromisoformat(today())), 62)
            return {"created": created, "template": tid}

        if kind == "adhoc":
            pts = int(payload.get("points") or (await db.get_setting("adhoc_points", "2")))
            assigned_to = assigned_to or u["id"]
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
                     attachment_id=attachment, urgency=urgency, card_color=card_color, comment=comment)
        created = []
        for line in title.splitlines():
            line = line.strip()
            if not line:
                continue
            tid = await db.create_custom_task(assigned_to, u["id"], date_s, time_s, line,
                                              difficulty, bool(payload.get("mandatory")),
                                              bool(payload.get("require_photo")))
            await db.update_task(tid, kind="custom", points=duration_points(duration), duration_scored=True,
                                 category=payload.get("category") or "общее",
                                 assign_mode=assign_mode, **extra)
            if assigned_to and assigned_to != u["id"]:
                await db.queue_task_assignment(tid, assigned_to)
            created.append(tid)
        return {"created": created}

    @routes.get("/api/task/{task_id}")
    async def task_by_id(task_id: int, user: WebAppUser = Depends(current_user)):
        employee = await _registered_user(user)
        return _task_json(await visible_task(task_id, user, employee=employee), employee, await is_manager(employee))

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
        if not await is_manager(await _registered_user(user)):
            raise HTTPException(403, "История изменений доступна руководителям")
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
    async def delete_task(task_id: int, following: bool = False, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        if not await is_manager(u):
            raise HTTPException(status_code=403, detail="Удаление доступно только директору")
        if not await db.delete_task(task_id, following=following):
            raise HTTPException(status_code=404, detail="Задача не найдена")
        return {"ok": True}

    @routes.put("/api/tasks/{task_id}")
    async def edit_task(task_id: int, payload: dict, user: WebAppUser = Depends(current_user)):
        """Редактирование/перенос задачи — только директор (директорский контур)."""
        u = await _registered_user(user)
        if not await is_manager(u):
            raise HTTPException(status_code=403, detail="Редактирование — только для директора")
        task = await db.get_task(task_id)
        if not task or task.get("rollover_missed"):
            raise HTTPException(status_code=404, detail="Задача не найдена")
        recurrence = payload.get("recurrence")
        if isinstance(recurrence, dict) and 'times' in recurrence:
            try:
                recurrence = {**recurrence, 'times': repeat_times(recurrence['times'])}
            except ValueError as error:
                raise HTTPException(400, str(error)) from None
        if "recurrence" in payload and recurrence is not None:
            if not isinstance(recurrence, dict) or recurrence.get("type") not in ("daily", "weekdays", "interval", "monthdays"):
                raise HTTPException(400, "Проверьте период повтора")
            if recurrence["type"] == "interval" and (type(recurrence.get("days")) is not int or not 1 <= recurrence["days"] <= 365):
                raise HTTPException(400, "Интервал повтора от 1 до 365 дней")
        kw = {}
        target_date = None
        if payload.get("action") == "move_tomorrow":
            try:
                y, m, d = map(int, task["date"].split("-"))
                target_date = (_date(y, m, d) + timedelta(days=1)).isoformat()
            except ValueError:
                raise HTTPException(status_code=400, detail="Неверная дата")
        else:
            if payload.get("title"):
                kw["title"] = payload["title"].strip()
            if payload.get("date") and payload["date"] != task["date"]:
                target_date = payload["date"]
            if "scheduled_time" in payload:
                kw["scheduled_time"] = payload["scheduled_time"] or ""
            if payload.get("assigned_to"):
                target = payload["assigned_to"]
                if target == "shift":
                    staff = await db.get_scheduled_florists(target_date or task["date"])
                    kw.update(assign_mode="shift", assigned_to=staff[0]["id"] if staff else None)
                else:
                    try:
                        target_id = int(target)
                    except (TypeError, ValueError):
                        raise HTTPException(400, "Выберите исполнителя") from None
                    fl = await db.get_user_by_id(target_id)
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
                if task["status"] not in DONE_STATUSES:
                    kw["points"] = duration_points(duration)
                    kw["duration_scored"] = True
            if payload.get("urgency") in ("today", "important", "window"):
                kw["urgency"] = payload["urgency"]
            if "comment" in payload:
                kw["comment"] = str(payload["comment"] or "").strip()[:2000]
            if "card_color" in payload:
                color = payload["card_color"]
                if color is not None and color not in TASK_CARD_COLORS:
                    raise HTTPException(400, "Выберите цвет карточки")
                kw["card_color"] = color
            if payload.get("category"):
                kw["category"] = str(payload["category"])[:100]
            for key in ("mandatory", "require_photo"):
                if key in payload:
                    kw[key] = int(bool(payload[key]))
            if "reminder_minutes" in payload:
                kw["reminder_minutes"] = task_reminders(payload)
            if payload.get("attachment"):
                kw["attachment_id"] = await store_task_photo(payload["attachment"])
            if payload.get("visibility") in ("all", "private"):
                kw["visibility"] = payload["visibility"]
        assignee = kw.get("assigned_to", task["assigned_to"])
        if target_date:
            owner = await db.get_user_by_id(task["assigned_to"]) if task["assigned_to"] else None
            office = owner and (owner["role"] == "director" or staff_name(owner["name"]) == "Арсен")
            if office or payload.get("assigned_to"):
                recipient = assignee
            else:
                staff = await db.get_scheduled_florists(target_date)
                recipient = staff[0]["id"] if staff else assignee
            if kw:
                await db.update_task(task_id, **kw)
            if not await db.move_task_approved(task_id, target_date, kw.get("scheduled_time"), recipient):
                raise HTTPException(409, "Перенос уже выполнен или задача изменилась")
            assignee = recipient
        elif kw:
            await db.update_task(task_id, **kw)
        if "recurrence" in payload:
            updated = await db.get_task(task_id)
            await edit_task_recurrence(updated, recurrence)
        elif task.get("template_id") and "assigned_to" in kw and (
                kw["assigned_to"] != task.get("assigned_to") or kw["assign_mode"] != task.get("assign_mode")):
            # Keep the existing recurrence/times, but do not generate tomorrow's
            # checks for the old owner after an explicit reassignment.
            await db.revise_template_schedule(task["template_id"], target_date or task["date"],
                current_task_id=task_id, assigned_to=kw["assigned_to"], assign_mode=kw["assign_mode"])
            template = await db.get_template(task["template_id"])
            await ensure_recurring_range(template,
                max(_date.fromisoformat(target_date or task["date"]), _date.fromisoformat(today())), 62)
        if assignee and assignee != task["assigned_to"] and assignee != u["id"]:
            await db.queue_task_assignment(task_id, assignee)
        elif any(key in kw and kw[key] != task.get(key) for key in
                 ("date", "scheduled_time", "title", "duration_min", "comment", "require_photo", "attachment_id")):
            moved = any(key in kw and kw[key] != task.get(key) for key in ("date", "scheduled_time"))
            await notify_change(assignee, u["id"], "↪️ Задача перенесена" if moved else "✏️ Задача обновлена",
                                kw.get("title", task["title"]),
                                when(kw.get("date", task["date"]), kw.get("scheduled_time", task["scheduled_time"])))
        return {"ok": True}

    async def edit_task_recurrence(task, recurrence):
        template_id = task.get("template_id")
        if recurrence is None:
            if template_id:
                await db.revise_template_schedule(template_id, task["date"], active=0)
                await db.update_task(task["id"], template_id=None)
            return
        kind = recurrence["type"]
        config = {"start_date": task["date"]}
        times = recurrence.get('times')
        if times:
            config['times'] = times
            slot = task.get('recurrence_slot') or task['scheduled_time']
            old_times = json.loads(task.get('recurrence_config') or '{}').get('times') or []
            if task['scheduled_time'] in times:
                slot = task['scheduled_time']
            elif slot not in times:
                slot = times[min(old_times.index(slot), len(times)-1)] if slot in old_times else times[0]
            await db.update_task(task['id'], scheduled_time=slot, recurrence_slot=slot)
            task.update(scheduled_time=slot, recurrence_slot=slot)
        elif task.get('recurrence_slot'):
            await db.update_task(task['id'], recurrence_slot='')
        if kind == "interval":
            config["days"] = recurrence["days"]
        if kind == "weekdays":
            days = recurrence.get("weekdays") or list(range(5))
            if not days or not set(days) <= set(range(7)):
                raise HTTPException(400, "Проверьте дни недели")
            config["weekdays"] = sorted(set(days))
        if kind == "monthdays":
            nums = recurrence.get("monthdays") or [1]
            if not all(1 <= int(n) <= 31 for n in nums):
                raise HTTPException(400, "Проверьте числа месяца")
            config["monthdays"] = sorted({int(n) for n in nums})
        config["task"] = {key: task.get(key) for key in (
            "kind", "created_by", "duration_min", "duration_scored", "visibility", "difficulty", "reminder_minutes",
            "urgency", "card_color", "attachment_id", "comment")}
        config["task"]["attachment_id"] = str(task["attachment_id"]) if task.get("attachment_id") else None
        fields = dict(title=task["title"], category=task.get("category") or "общее", kind=kind,
                      scheduled_time=times[0] if times else task["scheduled_time"], points=task["points"],
                      assign_mode=task.get("assign_mode") or "fixed", assigned_to=task["assigned_to"],
                      require_photo=bool(task["require_photo"]), mandatory=bool(task["mandatory"]))
        if template_id:
            await db.revise_template_schedule(template_id, task["date"], current_task_id=task['id'], **{
                **fields, "config": json.dumps(config, ensure_ascii=False),
                "require_photo": int(fields["require_photo"]), "mandatory": int(fields["mandatory"])})
        else:
            template_id = await db.create_template(**fields, config=config)
            await db.update_task(task["id"], template_id=template_id)
        start = max(_date.fromisoformat(task["date"]) + timedelta(days=0 if times else 1), _date.fromisoformat(today()))
        await ensure_recurring_range(await db.get_template(template_id), start, 62)

    # ── Заказы (канбан) ───────────────────────────────────

    @routes.get("/api/orders")
    async def orders(date_from: str | None = None, date_to: str | None = None,
                     user: WebAppUser = Depends(current_user)):
        await _registered_user(user)
        date_from = date_from or today()
        date_to = date_to or (_date.fromisoformat(date_from) + timedelta(days=7)).isoformat()
        rows = await db.get_orders(date_from, date_to)
        from app.flowwow import to_api_order
        fw_rows = await db.get_flowwow_orders(date_from, date_to)
        combined = [_order_json(o) for o in rows] + [to_api_order(o) for o in fw_rows]
        combined.sort(key=lambda o: (o["date"], o.get("time") or "99:99"))
        return {"orders": combined}

    @routes.post("/api/flowwow/sync")
    async def flowwow_sync_now(user: WebAppUser = Depends(current_user)):
        from app.flowwow import configured, sync_flowwow_orders
        if not await is_manager(await _registered_user(user)):
            raise HTTPException(status_code=403, detail="Только руководитель")
        if not configured():
            return {"ok": False, "detail": "Flowwow ещё не подключён (нет FLOWWOW_TOKEN/SHOP_ID)"}
        count = await sync_flowwow_orders()
        return {"ok": True, "updated": count}

    @routes.get("/api/orders/{order_id}")
    async def order_by_id(order_id: int, user: WebAppUser = Depends(current_user)):
        await _registered_user(user)
        order = await db.get_order(order_id)
        if not order:
            raise HTTPException(status_code=404, detail="Заказ не найден")
        return _order_json(order)

    @routes.delete("/api/orders/{order_id}")
    async def delete_order(order_id: int, user: WebAppUser = Depends(current_user)):
        if not await is_manager(await _registered_user(user)):
            raise HTTPException(status_code=403, detail="Удаление заказа доступно директору")
        if not await db.delete_order(order_id):
            raise HTTPException(status_code=404, detail="Заказ не найден")
        return {"ok": True}

    @routes.post("/api/orders/import/reminders")
    async def import_reminders(payload: dict, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        if not await is_manager(u):
            raise HTTPException(403, "Только директор")
        reminders = payload.get("orders")
        if not isinstance(reminders, list) or not 1 <= len(reminders) <= 200:
            raise HTTPException(400, "Передайте от 1 до 200 записей в поле orders")
        prepared = []
        for index, record in enumerate(reminders, 1):
            try:
                if not isinstance(record, dict):
                    raise ValueError()
                source_id = str(record.get("id") or "").strip()
                title = str(record.get("title") or "").strip()
                date_text = _date.fromisoformat(record["date"]).isoformat()
                time_text = record.get("time")
                if not source_id or not title or len(source_id) > 512:
                    raise ValueError()
                if time_text:
                    time_text = datetime.strptime(time_text, "%H:%M").strftime("%H:%M")
                prepared.append((source_id, title, date_text, time_text, record))
            except (TypeError, ValueError, KeyError) as err:
                raise HTTPException(400, f"Строка {index}: нужны id, title, дата ГГГГ-ММ-ДД и при наличии время ЧЧ:ММ") from err
        created, duplicates, needs_time = [], [], []
        for source_id, title, date_text, time_text, record in prepared:
            order_id = await db.create_order(
                date_text, time_text or "", "wedding" if record.get("type") == "wedding" or re.search(
                    r"\bсвадебн\w*\b", f"{title} {record.get('notes') or ''}", re.IGNORECASE) else "regular",
                title, phone=record.get("phone") or "", delivery=record.get("delivery") or "",
                composition=record.get("composition") or "", comment=record.get("notes") or "",
                reminder_source_id=source_id, reminder_original=record)
            if order_id is None:
                duplicates.append(source_id)
            else:
                created.append(order_id)
                if not time_text:
                    needs_time.append(order_id)
        async with db.pool().acquire() as conn:
            dates = await conn.fetch("""
                SELECT date, count(*) AS count FROM orders
                WHERE reminder_source_id = ANY($1::text[]) GROUP BY date ORDER BY date
            """, [item[0] for item in prepared])
        return {"created": created, "duplicates": duplicates, "needs_time": needs_time,
                "dates": [dict(row) for row in dates]}

    async def notify_change(assignee, actor_id, heading, title, detail):
        if test_mode or bot_app is None or not assignee or assignee == actor_id:
            return
        from app.bot.scheduler import can_notify_worker
        try:
            employee = await db.get_user_by_id(assignee)
            if await can_notify_worker(employee) and employee.get("telegram_id"):
                await bot_app.bot.send_message(employee["telegram_id"], notification(heading, title, detail),
                                               parse_mode="HTML")
        except Exception:
            log.exception("Could not deliver change notification")

    @routes.post("/api/orders/{order_id}/status")
    async def set_order_status(order_id: int, payload: dict, user: WebAppUser = Depends(current_user)):
        employee = await _registered_user(user)
        order = await db.get_order(order_id)
        if order is None:
            raise HTTPException(404, "Заказ не найден")
        status = order_status(payload["status"]) if payload.get("status") else None
        if status not in ORDER_STATUSES:
            raise HTTPException(400, "Выберите статус заказа")
        if not await is_manager(employee):
            flow = list(ORDER_STATUSES)
            current_status = order_status(order.get("status"))
            if flow.index(status) <= flow.index(current_status):
                raise HTTPException(409, "Статус заказа уже изменился")
        changed = await db.update_order(order_id, status=status)
        if not changed:
            raise HTTPException(409, "Заказ уже изменился или удалён. Обновите карточку.")
        if not test_mode and bot_app is not None and status != order_status(order.get("status")):
            recipient = await approval_assignee(order)
            await notify_change(recipient, employee["id"], "📦 Статус заказа изменён",
                                f"Заказ №{order_id} · {order['client']}",
                                f"{order_status_label(status, order)} · {when(order['date'], order.get('time'))}")
        return {"ok": True, "status": status}

    def order_schedule(payload, current=None):
        current = current or {}
        try:
            day = _date.fromisoformat(payload.get("date", current.get("date") or today())).isoformat()
            raw_time = payload.get("time", current.get("time", "15:00"))
            clock = datetime.strptime(raw_time, "%H:%M").strftime("%H:%M") if raw_time else ""
        except (ValueError, TypeError) as err:
            raise HTTPException(400, "Проверьте дату и время заказа") from err
        if not clock and payload.get("reminder_minutes", current.get("reminder_minutes")) is not None:
            raise HTTPException(400, "Для напоминания укажите время заказа")
        return day, clock

    def order_photos(refs):
        if not isinstance(refs, list) or len(refs) > 10:
            raise HTTPException(400, "Можно прикрепить до 10 фото")
        for ref in refs:
            if not isinstance(ref, str):
                raise HTTPException(400, "Некорректное фото")
            if ref.startswith(("https://", "/static/test-bouquet-")):
                continue
            prefix, sep, encoded = ref.partition(",")
            if not sep or prefix not in ("data:image/jpeg;base64", "data:image/png;base64", "data:image/webp;base64") or len(encoded) > 2_666_672:
                raise HTTPException(400, "Поддерживаются JPG, PNG и WebP до 2 МБ")
            try:
                content = base64.b64decode(encoded, validate=True)
            except ValueError as err:
                raise HTTPException(400, "Некорректное фото") from err
            valid = {
                "data:image/jpeg;base64": content.startswith(b"\xff\xd8\xff"),
                "data:image/png;base64": content.startswith(b"\x89PNG\r\n\x1a\n"),
                "data:image/webp;base64": content.startswith(b"RIFF") and content[8:12] == b"WEBP",
            }
            if not valid[prefix] or len(content) > 2_000_000:
                raise HTTPException(400, "Некорректное фото")
        return refs

    def order_details(payload, clock, current=None):
        current = current or {}
        saved = current.get("details") or {}
        saved = json.loads(saved) if isinstance(saved, str) else dict(saved)
        fields = ("end_time", "first_name", "last_name", "delivery_mode", "address",
                  "boutonniere", "boutonniere_note", "transport_kit", "balance", "balance_paid")
        if not any(key in payload for key in fields):
            return None
        details = {**saved, **{key: payload[key] for key in fields if key in payload}}
        try:
            if clock and ("end_time" in payload or "time" in payload) and details.get("end_time"):
                start = datetime.strptime(clock, "%H:%M")
                end = datetime.strptime(details["end_time"], "%H:%M")
                if (end - start).total_seconds() < 3600:
                    raise ValueError()
        except (ValueError, KeyError, TypeError) as err:
            raise HTTPException(400, "Интервал заказа должен быть не меньше часа") from err
        if details.get("delivery_mode") == "delivery" and not str(details.get("address") or "").strip():
            raise HTTPException(400, "Укажите адрес доставки")
        balance = details.get("balance")
        if balance is not None and (type(balance) is not int or balance < 0):
            raise HTTPException(400, "Укажите корректный остаток")
        if balance != saved.get("balance") and "balance_paid" not in payload:
            details["balance_paid"] = False
        return details

    async def order_options(payload):
        options = {}
        if "assigned_to" in payload:
            try:
                target = int(payload["assigned_to"]) if payload["assigned_to"] else None
            except (TypeError, ValueError) as err:
                raise HTTPException(400, "Проверьте исполнителя") from err
            if target and not await db.get_user_by_id(target):
                raise HTTPException(400, "Сотрудник не найден")
            options["assigned_to"] = target
        if "status" in payload:
            if not payload["status"] or order_status(payload["status"]) not in ORDER_STATUSES:
                raise HTTPException(400, "Выберите статус заказа")
            options["status"] = order_status(payload["status"])
        if "reminder_minutes" in payload:
            minutes = payload["reminder_minutes"]
            if minutes is not None and (type(minutes) is not int or not 0 <= minutes <= 10080):
                raise HTTPException(400, "Введите число минут от 0 до 10080")
            options["reminder_minutes"] = minutes
        return options

    @routes.post("/api/orders")
    async def create_order(payload: dict, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        if not await is_manager(u):
            raise HTTPException(status_code=403, detail="Только директор")
        client = (payload.get("client") or "").strip()
        if not client:
            raise HTTPException(status_code=400, detail="Укажите клиента")
        day, clock = order_schedule(payload)
        details = order_details(payload, clock)
        oid = await db.create_order(
            date=day,
            time=clock,
            otype="wedding" if payload.get("type") == "wedding" else "regular",
            client=client,
            phone=payload.get("phone", ""),
            delivery=payload.get("delivery") or "Самовывоз · Студия",
            refs=order_photos(payload.get("refs") or []),
            composition=payload.get("composition", ""),
            has_card=bool(payload.get("has_card")),
            card_text=payload.get("card_text", ""),
            call_note=payload.get("call_note", ""),
            comment=payload.get("comment", ""),
            budget_mode=payload.get("budget_mode") or "exact",
            amount=int(payload.get("amount") or 0),
            amount_max=int(payload["amount_max"]) if payload.get("amount_max") else None,
            prepaid=int(payload.get("prepaid") or 0), details=details, **{k: v for k, v in (await order_options(payload)).items() if k != "status"})
        return {"id": oid}

    @routes.put("/api/orders/{order_id}")
    async def edit_order(order_id: int, payload: dict, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        manager = await is_manager(u)
        if not manager and not set(payload) <= {"balance", "balance_paid"}:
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
            kw["refs"] = json.dumps(order_photos(payload["refs"]), ensure_ascii=False)
        if payload.get("has_card") is not None:
            kw["has_card"] = 1 if payload["has_card"] else 0
        if payload.get("amount") is not None:
            kw["amount"] = int(payload["amount"])
        if payload.get("amount_max") is not None:
            kw["amount_max"] = int(payload["amount_max"]) or None
        if payload.get("prepaid") is not None:
            kw["prepaid"] = int(payload["prepaid"])
        kw.update(await order_options(payload))
        if any(key in payload for key in ("date", "time", "reminder_minutes")):
            day, clock = order_schedule(payload, order)
            kw.update(date=day, time=clock)
        details = order_details(payload, kw.get("time", order["time"]), order)
        if details is not None:
            kw["details"] = json.dumps(details, ensure_ascii=False)
        if kw:
            await db.update_order(order_id, **kw)
        return {"ok": True}

    # ── Продажи за день ───────────────────────────────────

    @routes.get("/api/sales")
    async def sales_day(date: _date | None = None, month: str | None = None,
                        user: WebAppUser = Depends(current_user)):
        employee = await _registered_user(user)
        florist_id = None if await is_manager(employee) else employee["id"]
        if month and not date:
            return {"month": month, **await db.get_month_sales(month, florist_id)}
        date = date or _date.fromisoformat(today())
        sync = request_sales_refresh(date)
        if sync not in ("unconfigured", "test"):
            rows = await db.get_moysklad_sales_for_day(date, florist_id)
            sales = [{
                "id": str(row["id"]), "kind": "Отгрузка", "number": row["number"],
                "florist_id": row["florist_id"], "florist_name": staff_name(row["florist_name"] or ""),
                "price": row["amount_kopecks"] / 100, "points": float(row["points"]),
                "minutes": estimated_minutes(row["amount_kopecks"]), "channel": row["channel"], "source": "moysklad",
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
        if not await is_manager(u) and u["id"] != florist_id:
            raise HTTPException(status_code=403, detail="Нельзя смотреть чужую статистику")
        ym = month or year_month()
        try:
            start = _date.fromisoformat(ym + "-01")
        except ValueError:
            raise HTTPException(400, "Формат месяца: ГГГГ-ММ")
        sync = request_sales_refresh(start)
        pts, base, shift_points, fl = await asyncio.gather(
            db.get_points_stats(ym, florist_id), db.get_standards_stats(ym, florist_id),
            db.get_shift_points(florist_id, ym), db.get_user_by_id(florist_id),
        )
        return {"florist": staff_name(fl["name"]) if fl else "?", "month": ym,
                "points": pts, "base": base, "bonus": premium_from_stats(pts, base),
                "shifts": shift_points, "sales_sync": sync,
                "lateness": await monthly_lateness(fl, ym)}

    @routes.post("/api/tasks/{task_id}/transfer-request")
    async def request_task_transfer(task_id: int, payload: dict, user: WebAppUser = Depends(current_user)):
        employee = await _registered_user(user)
        task = await visible_task(task_id, user, employee=employee)
        from app.bot.long_tasks import TransferError, request_transfer
        try:
            await request_transfer(bot_app.bot if not test_mode and bot_app else None, task, employee,
                                   payload.get("date"), payload.get("reason"))
        except TransferError as error:
            raise HTTPException(error.status, error.message) from error
        return {"ok": True}

    @routes.post("/api/tasks/{task_id}/status")
    async def task_status(task_id: int, payload: dict, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        task = await db.get_task(task_id)
        if not task or (not await is_manager(u) and task["assigned_to"] != u["id"]):
            raise HTTPException(status_code=404, detail="Задача не найдена")
        if task.get("rollover_missed"):
            raise HTTPException(409, "Задача перенесена. Откройте её в новом дне.")
        action = payload.get("action")
        if action == "done":
            if task["status"] in DONE_STATUSES:
                raise HTTPException(status_code=400, detail="Уже выполнена")
            if task.get("require_photo"):
                raise HTTPException(status_code=400, detail="Для этой задачи нужен фотоотчёт")
            if not await task_completion.complete(task, u, rating_buttons=task_completion.TASK_RATINGS_ENABLED, notify=not test_mode):
                raise HTTPException(409, "Задача уже изменилась. Откройте её заново.")
        elif action == "snooze":
            if task["status"] in DONE_STATUSES:
                raise HTTPException(status_code=409, detail="Задача уже выполнена")
            minutes = int(payload.get("minutes") or 30)
            snooze_str = (datetime.now(MSK) + timedelta(minutes=minutes)).strftime("%H:%M")
            await db.update_task(task_id, snoozed_until=snooze_str, sent_at=None)
        elif action == "actual_minutes":
            try:
                minutes = int(payload.get("minutes"))
            except (TypeError, ValueError):
                raise HTTPException(400, "Укажите число минут")
            if not 1 <= minutes <= 1440:
                raise HTTPException(400, "Фактическое время: от 1 до 1440 минут")
            await db.update_task(task_id, actual_minutes=minutes)
        elif action == "cancel":
            if not await is_manager(u):
                raise HTTPException(status_code=403, detail="Только директор")
            if not await task_completion.change_open_status(task, "cancelled"):
                raise HTTPException(409, "Задача уже изменилась. Откройте её заново.")
        else:
            raise HTTPException(status_code=400, detail="Неизвестное действие")
        pts = await db.get_points_stats(year_month(), task["assigned_to"] or 0)
        return {"ok": True, "rating_total": pts["total"]}

    @routes.post("/api/tasks/{task_id}/report")
    async def submit_task_report(task_id: int, request: Request, user: WebAppUser = Depends(current_user)):
        employee = await _registered_user(user)
        task = await db.get_task(task_id)
        if not task or (task["assigned_to"] != employee["id"] and not await is_manager(employee)):
            raise HTTPException(404, "Задача не найдена")
        if not task.get("require_photo") or not task_completion.can_complete(task):
            raise HTTPException(409, "Фотоотчёт для этой задачи сейчас недоступен")
        media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        content = bytearray()
        try:
            async for chunk in request.stream():
                if len(content) + len(chunk) > 10 * 1024 * 1024:
                    raise HTTPException(413, "Фото должно быть до 10 МБ")
                content.extend(chunk)
        except ClientDisconnect:
            raise HTTPException(400, "Загрузка фото прервалась. Выберите фото и отправьте ещё раз.") from None
        photo = bytes(content)
        media_type = await asyncio.to_thread(validate_report_image, photo, media_type)
        if not await task_completion.complete(task, employee, report=(media_type, photo),
                                              rating_buttons=task_completion.TASK_RATINGS_ENABLED, notify=not test_mode):
            raise HTTPException(409, "Задача уже изменилась. Откройте её заново.")
        return {"ok": True}

    if test_mode:
        routes.add_api_route("/api/tasks/{task_id}/test-photo", submit_task_report, methods=["POST"])

    @routes.get("/api/tasks/{task_id}/report")
    async def task_report(task_id: int, user: WebAppUser = Depends(current_user)):
        task = await visible_task(task_id, user)
        headers = {"Cache-Control": "private, no-store"}
        if task.get("report_attachment_id"):
            async with db.pool().acquire() as conn:
                report = await conn.fetchrow("SELECT media_type,content FROM task_attachments WHERE id=$1",
                                             task["report_attachment_id"])
            if report:
                return Response(report["content"], media_type=report["media_type"], headers=headers)
        if task.get("photo_file_id") and bot_app:
            photo = await bot_app.bot.get_file(task["photo_file_id"])
            return Response(bytes(await photo.download_as_bytearray()), media_type="image/jpeg", headers=headers)
        raise HTTPException(404, "Фотоотчёт не найден")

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
        manager = await is_manager(u)
        fid = florist_id if manager else None
        rows = await db.get_tasks_between(first.isoformat(), last.isoformat(), fid)
        days: dict[str, list] = {}
        for t in rows:
            if not manager and t["assigned_to"] != u["id"] and t.get("visibility") != "all":
                continue
            tj = _task_json(t, u, manager)
            tj["overdue"] = _is_overdue(t)
            tj["future_occurrence"] = t.get("next_occurrence_id") not in (None, t["id"])
            days.setdefault(t["date"], []).append(tj)
        done = sum(1 for ts in days.values() for t in ts if t["done"])
        total = sum(len(ts) for ts in days.values())
        team = studio_team(await db.get_florists())
        schedule = await db.roster_for_range(first, last, team)
        shift_days = {day: [f["id"] for f in entries] for day, entries in schedule.items()}
        return {"month": ym, "days": days, "done": done, "total": total, "shift_days": shift_days,
                "florists": [{"id": f["id"], "name": f["name"]} for f in team]
                if manager else []}

    # ── Стандарты (v6) ────────────────────────────────────

    @routes.get("/api/standards")
    async def standards(month: str | None = None, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        ym = month or year_month()
        manager = await is_manager(u)
        async def template_rows():
            async with db.pool().acquire() as conn:
                return await conn.fetch("""
                    SELECT t.*, u.name AS assignee_name, coalesce(p.total,0) AS progress_total,
                           coalesce(p.done,0) AS progress_done
                    FROM task_templates t LEFT JOIN users u ON u.id=t.assigned_to
                    LEFT JOIN (
                        SELECT template_id, count(*) AS total,
                               count(*) FILTER (WHERE status IN ('done','rated','submitted')) AS done
                        FROM tasks WHERE template_id IS NOT NULL AND date LIKE $1 AND status != 'cancelled'
                            AND date <= to_char(now() AT TIME ZONE 'Europe/Moscow','YYYY-MM-DD')
                        GROUP BY template_id
                    ) p ON p.template_id=t.id
                    WHERE t.active=1 ORDER BY t.id
                """, f"{ym}%")
        rows, disc, ideas = await asyncio.gather(
            template_rows(), db.get_standards_stats(ym, None if manager else u["id"]), db.get_ideas(),
        )
        templates = []
        for record in rows:
            t = dict(record)
            total, done = t["progress_total"], t["progress_done"]
            prog = {"total": total, "done": done, "pct": round(done / total * 100) if total else 0}
            assignee = staff_name(t["assignee_name"]) if t["assignee_name"] else None
            templates.append({
                "id": t["id"], "title": t["title"], "category": t.get("category") or "общее",
                "schedule": describe_template(t), "points": t.get("points") or 1,
                "assign_mode": t.get("assign_mode") or "shift", "assignee": assignee,
                "progress": prog,
            })
        return {"month": ym, "discipline": disc, "templates": templates,
                "ideas": [{"id": i["id"], "text": i["text"], "author": i.get("author", ""),
                           "status": i["status"], "points": i.get("points", 2)} for i in ideas],
                "is_director": manager}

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
        try:
            _date.fromisoformat(ym + "-01")
        except ValueError:
            raise HTTPException(400, "Формат месяца: ГГГГ-ММ")

        async def employee_report(employee):
            kpi_data, lateness_data = await asyncio.gather(
                calc_kpi(employee["id"], ym), monthly_lateness(employee, ym),
            )
            return {"florist": employee["name"], **kpi_data, "lateness": lateness_data}

        staff = await db.get_florists() if await is_manager(u) else [u]
        result = []
        for offset in range(0, len(staff), 4):
            result.extend(await asyncio.gather(*(employee_report(f) for f in staff[offset:offset + 4])))
        return {"month": ym, "florists": result}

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
        if test_mode or not await is_manager(u):
            raise HTTPException(status_code=403, detail="Этот запрос доступен в рабочем режиме директора")
        question = (payload.get("question") or "").strip()
        if not question:
            raise HTTPException(status_code=400, detail="Пустой вопрос")
        return {"answer": await ask_claude(question)}

    app.include_router(routes)
    return app


def _order_json(o: dict) -> dict:
    raw = o.get("details") or {}
    details = json.loads(raw) if isinstance(raw, str) else raw
    return {
        **details,
        "id": o["id"], "date": o["date"], "time": o.get("time") if o.get("reminder_source_id") else (o.get("time") or "15:00"),
        "status": order_status(o.get("status")), "assigned_to": o.get("assigned_to"),
        "reminder_minutes": o.get("reminder_minutes"),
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
