"""FastAPI: раздача Mini App и JSON API для него."""
import json
import logging
from datetime import date as _date, datetime, timedelta
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app import db
from app.bot.claude_ai import ai_enabled, ask_claude
from app.bot.task_completion import notify_completion
from app.bot.task_reminders import answer_reminder, reminder_state
from app.kpi import calc_kpi
from app.standards import describe_template, generate_for_date
from app.utils import MSK, now_iso, now_time, today, year_month
from app.web.auth import WebAppUser, validate_init_data

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"

DONE_STATUSES = ("done", "rated", "submitted", "ack")
OPEN_STATUSES = ("pending", "in_hour")
LEGACY_PHOTO_TASKS = ("vitrina_bouquets", "vitrina_compositions", "flowwow")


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


async def _visible_task(task_id: int, employee: dict) -> dict:
    task = await db.get_task(task_id)
    if not task or (employee["role"] != "director" and task["assigned_to"] != employee["id"]):
        raise HTTPException(status_code=404, detail="Задача не найдена")
    return task


def _kind_label(t: dict) -> str:
    k = t.get("kind") or ("standard" if t.get("type") == "standard" else "custom")
    return {"standard": "стандарт", "custom": "разовая", "adhoc": "внеплановая",
            "project": "проект", "kaizen": "кайдзен"}.get(k, k)


def _task_json(t: dict) -> dict:
    k = t.get("kind") or ("standard" if t.get("type") == "standard" else "custom")
    reminder = reminder_state(t)
    return {
        "id": t["id"],
        "type": t["type"],
        "kind": k,
        "kind_label": _kind_label(t),
        "category": t.get("category") or "общее",
        "title": t.get("title") or t["type"],
        "florist_id": t.get("assigned_to"),
        "florist_name": t.get("florist_name", ""),
        "date": t["date"],
        "scheduled_time": t["scheduled_time"],
        "status": t["status"],
        "difficulty": t.get("difficulty") or "normal",
        "points": t.get("points") or 0,
        "mandatory": bool(t.get("mandatory")),
        "require_photo": bool(t.get("require_photo")) or t["type"] in LEGACY_PHOTO_TASKS or t["status"] == "waiting_photo",
        "duration_min": t.get("duration_min") or 30,
        "visibility": t.get("visibility") or "all",
        "carried": t.get("carried") or 0,
        "template_id": t.get("template_id"),
        "done": t["status"] in DONE_STATUSES,
        "in_work": t["status"] == "pending" and bool(reminder.get("started_at")),
        "remind_at": reminder.get("due") if t["status"] == "pending" and reminder.get("phase") == "snoozed" else None,
    }


def _is_overdue(t: dict) -> bool:
    if t["status"] not in ("pending", "in_hour", "waiting_photo"):
        return False
    try:
        return (t["date"], t["scheduled_time"]) < (today(), now_time())
    except TypeError:
        return False


def create_app(bot=None) -> FastAPI:
    app = FastAPI(title="REN Florist App", docs_url=None, redoc_url=None)

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/")
    async def index():
        return FileResponse(STATIC_DIR / "index.html")

    # ── Общее ─────────────────────────────────────────────

    @app.get("/api/me")
    async def me(user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        florists = await db.get_florists()
        on_shift = await db.get_scheduled_florists(today())
        return {
            "id": u["id"],
            "name": u["name"],
            "role": u["role"],
            "today": today(),
            "florists": [{"id": f["id"], "name": f["name"],
                          "schedule_start": f.get("schedule_start_date")}
                         for f in florists] if u["role"] == "director" else [],
            "on_shift": [f["name"] for f in on_shift],
            "ai_enabled": ai_enabled(),
        }

    # ── Задачи (день) ─────────────────────────────────────

    @app.get("/api/tasks")
    async def tasks(date: str | None = None, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        date = date or today()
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
        return {"date": date, "day_tasks": day_tasks, "open_custom": open_custom,
                "quadrants": quadrants, "briefing": briefing}

    @app.post("/api/tasks")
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
            if not fl or fl["role"] != "florist":
                raise HTTPException(status_code=400, detail="Флорист не найден")

        if kind == "standard":
            rec = payload.get("recurrence") or {}
            rtype = rec.get("type") or "daily"
            if rtype == "interval":
                days = int(rec.get("days") or 3)
                cfg = {"days": max(1, min(days, 30))}
            elif rtype == "monthdays":
                cfg = {"monthdays": [int(n) for n in rec.get("monthdays", [1]) if str(n).isdigit() and 1 <= int(n) <= 31] or [1]}
            elif rtype == "weekdays":
                cfg = {"weekdays": [int(n) for n in rec.get("weekdays", [0]) if 0 <= int(n) <= 6]}
            else:
                rtype, cfg = "daily", {}
            tid = await db.create_template(
                title, payload.get("category") or "общее", rtype, cfg,
                payload.get("scheduled_time") or "12:00",
                int(payload.get("points") or 1), assign_mode, assigned_to,
                bool(payload.get("require_photo")), mandatory=True)
            created = await generate_for_date(today())
            return {"created": [tid], "template": True, "generated_today": created}

        if kind == "adhoc":
            pts = int(payload.get("points") or (await db.get_setting("adhoc_points", "2")))
            async with db.pool().acquire() as conn:
                await conn.execute(
                    "INSERT INTO tasks (type, kind, assigned_to, created_by, date, scheduled_time, title, "
                    "status, points, submitted_at, difficulty) "
                    "VALUES ('custom', 'adhoc', $1, $2, $3, $4, $5, 'done', $6, $7, 'normal')",
                    assigned_to, u["id"], today(), now_time(), title, pts, now_iso())
            return {"created": [], "adhoc": True}

        # разовая
        difficulty = payload.get("difficulty") or "normal"
        if difficulty not in ("light", "normal", "hard"):
            difficulty = "normal"
        points_map = {"light": 1, "normal": 2, "hard": 3}
        date_s = payload.get("date") or today()
        if assign_mode == "shift":
            scheduled = await db.get_scheduled_florists(date_s)
            if not scheduled:
                raise HTTPException(status_code=400,
                                    detail=f"По графику на {date_s} никто не работает — выбери флориста")
            assigned_to = scheduled[0]["id"]
        time_s = payload.get("scheduled_time") or "12:00"
        extra = dict(
            duration_min=int(payload.get("duration_min") or 30),
            visibility="private" if payload.get("visibility") == "private" else "all",
        )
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

    @app.get("/api/task/{task_id}")
    async def task_by_id(task_id: int, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        task = await _visible_task(task_id, u)
        return _task_json(task)

    @app.put("/api/tasks/{task_id}")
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
                      status="pending", sent_at=None, snoozed_until=None, reminder_state=None, ack_at=None)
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
                    if not fl or fl["role"] != "florist":
                        raise HTTPException(status_code=400, detail="Флорист не найден")
                    kw.update(assigned_to=fl["id"], assign_mode="fixed")
            if payload.get("visibility") in ("all", "private"):
                kw["visibility"] = payload["visibility"]
        if task["status"] == "pending" and any(
            field in kw and kw[field] != task[field] for field in ("date", "scheduled_time", "assigned_to")
        ):
            kw.update(reminder_state=None, sent_at=None, snoozed_until=None, ack_at=None)
        if kw:
            await db.update_task(task_id, **kw)
        return {"ok": True}

    # ── Заказы (канбан) ───────────────────────────────────

    @app.get("/api/orders")
    async def orders(date_from: str | None = None, date_to: str | None = None,
                     user: WebAppUser = Depends(current_user)):
        await _registered_user(user)
        date_from = date_from or today()
        date_to = date_to or (_date.fromisoformat(date_from) + timedelta(days=7)).isoformat()
        rows = await db.get_orders(date_from, date_to)
        return {"orders": [_order_json(o) for o in rows]}

    @app.post("/api/orders")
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

    @app.put("/api/orders/{order_id}")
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

    @app.get("/api/sales")
    async def sales_day(date: str | None = None, user: WebAppUser = Depends(current_user)):
        await _registered_user(user)
        rows = await db.get_sales_for_date(date or today())
        return {"date": date or today(), "sales": [
            {"id": r["id"], "kind": r["kind_name"], "florist_id": r["florist_id"],
             "florist_name": r["florist_name"], "price": r["price"]} for r in rows]}

    # ── Статистика флориста для дашборда премии ───────────

    @app.get("/api/stats")
    async def stats(florist_id: int, month: str | None = None,
                    user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        if u["role"] != "director" and u["id"] != florist_id:
            raise HTTPException(status_code=403, detail="Нельзя смотреть чужую статистику")
        ym = month or year_month()
        pts = await db.get_points_stats(ym, florist_id)
        base = await db.get_standards_stats(ym, florist_id)
        shifts = await db.get_shift_points(florist_id, ym)
        fl = await db.get_user_by_id(florist_id)
        return {"florist": fl["name"] if fl else "?", "month": ym,
                "points": pts, "base": base, "shifts": shifts}

    @app.post("/api/tasks/{task_id}/status")
    async def task_status(task_id: int, payload: dict, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        task = await _visible_task(task_id, u)
        action = payload.get("action")
        if action == "done":
            if task["status"] not in DONE_STATUSES:
                assignee_id = None if u["role"] == "director" else u["id"]
                completed = await db.complete_task(task_id, assignee_id, now_iso())
                if completed:
                    task = completed
                    if bot:
                        await notify_completion(bot, task, update_original=True)
                else:
                    task = await _visible_task(task_id, u)
                    if task["status"] not in DONE_STATUSES:
                        detail = "Закройте задачу с фото в Telegram" if (
                            _task_json(task)["require_photo"]
                        ) else "Задачу нельзя закрыть в текущем статусе"
                        raise HTTPException(status_code=409, detail=detail)
        elif action == "snooze":
            minutes = payload.get("minutes", 30)
            state = answer_reminder(task, "snooze", datetime.now(MSK), minutes)
            if task["type"] not in ("custom", "standard") or not state or not await db.change_task_reminder(task, json.dumps(state)):
                raise HTTPException(status_code=409, detail="Эту задачу сейчас нельзя отложить")
            task = {**task, "reminder_state": json.dumps(state)}
        elif action == "cancel":
            if u["role"] != "director":
                raise HTTPException(status_code=403, detail="Только директор")
            await db.update_task(task_id, status="cancelled")
        else:
            raise HTTPException(status_code=400, detail="Неизвестное действие")
        pts = await db.get_points_stats(year_month(), task["assigned_to"] or 0)
        return {"ok": True, "rating_total": pts["total"], "task": _task_json(task)}

    # ── Месяц (календарь v4) ──────────────────────────────

    @app.get("/api/month")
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
        return {"month": ym, "days": days, "done": done, "total": total,
                "florists": [{"id": f["id"], "name": f["name"]} for f in await db.get_florists()]
                if u["role"] == "director" else []}

    # ── Стандарты (v6) ────────────────────────────────────

    @app.get("/api/standards")
    async def standards(month: str | None = None, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        ym = month or year_month()
        templates = []
        for t in await db.get_templates(active_only=True):
            prog = await db.get_template_progress(t["id"], ym)
            assignee = None
            if t.get("assigned_to"):
                fl = await db.get_user_by_id(t["assigned_to"])
                assignee = fl["name"] if fl else None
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

    @app.post("/api/kaizen")
    async def kaizen(payload: dict, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        text = (payload.get("text") or "").strip()
        if not text:
            raise HTTPException(status_code=400, detail="Пустая идея")
        idea_id = await db.create_idea(u["id"], text)
        return {"ok": True, "id": idea_id}

    # ── KPI ───────────────────────────────────────────────

    @app.get("/api/kpi")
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

    @app.get("/api/vitrina")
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

    @app.get("/api/sales")
    async def sales(month: str | None = None, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        ym = month or year_month()
        data = await db.get_month_sales(ym, None if u["role"] == "director" else u["id"])
        return {"month": ym, **data}

    # ── Фото из Telegram (прокси через Bot API) ───────────

    @app.get("/api/photo/{file_id}")
    async def photo(file_id: str, user: WebAppUser = Depends(current_user)):
        await _registered_user(user)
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

    @app.post("/api/ai")
    async def ai(payload: dict, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        if u["role"] != "director":
            raise HTTPException(status_code=403, detail="Только директор")
        question = (payload.get("question") or "").strip()
        if not question:
            raise HTTPException(status_code=400, detail="Пустой вопрос")
        return {"answer": await ask_claude(question)}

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
