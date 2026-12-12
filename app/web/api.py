"""FastAPI: раздача Mini App и JSON API для него."""
import logging
from datetime import datetime
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app import db
from app.bot.claude_ai import ai_enabled, ask_claude
from app.kpi import calc_kpi
from app.utils import MSK, today, year_month
from app.web.auth import WebAppUser, validate_init_data

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"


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


def create_app() -> FastAPI:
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
        return {
            "id": u["id"],
            "name": u["name"],
            "role": u["role"],
            "today": today(),
            "florists": [{"id": f["id"], "name": f["name"]} for f in florists] if u["role"] == "director" else [],
            "ai_enabled": ai_enabled(),
        }

    # ── Задачи ────────────────────────────────────────────

    @app.get("/api/tasks")
    async def tasks(date: str | None = None, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        date = date or today()
        rows = await db.get_day_tasks(date, None if u["role"] == "director" else u["id"])
        open_custom = await db.get_open_tasks(None if u["role"] == "director" else u["id"])
        return {
            "date": date,
            "day_tasks": [_task_json(t) for t in rows],
            "open_custom": [_task_json(t) for t in open_custom],
        }

    @app.post("/api/tasks")
    async def create_task(payload: dict, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        if u["role"] != "director":
            raise HTTPException(status_code=403, detail="Только директор")
        title = (payload.get("title") or "").strip()
        if not title:
            raise HTTPException(status_code=400, detail="Пустое название задачи")
        assigned_to = int(payload.get("assigned_to") or 0)
        fl = await db.get_user_by_id(assigned_to)
        if not fl or fl["role"] != "florist":
            raise HTTPException(status_code=400, detail="Флорист не найден")
        difficulty = payload.get("difficulty") or "normal"
        if difficulty not in ("light", "normal", "hard"):
            difficulty = "normal"
        mandatory = bool(payload.get("mandatory"))
        require_photo = bool(payload.get("require_photo"))
        date = payload.get("date") or today()
        time = payload.get("scheduled_time") or "12:00"
        created = []
        for line in title.splitlines():
            line = line.strip()
            if not line:
                continue
            tid = await db.create_custom_task(assigned_to, u["id"], date, time, line,
                                              difficulty, mandatory, require_photo)
            created.append(tid)
        return {"created": created}

    @app.post("/api/tasks/{task_id}/status")
    async def task_status(task_id: int, payload: dict, user: WebAppUser = Depends(current_user)):
        u = await _registered_user(user)
        task = await db.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Задача не найдена")
        action = payload.get("action")
        from app.utils import now_iso
        if action == "done":
            if task["status"] in ("done", "rated"):
                raise HTTPException(status_code=400, detail="Уже выполнена")
            await db.update_task(task_id, status="done", submitted_at=now_iso())
        elif action == "snooze":
            minutes = int(payload.get("minutes") or 30)
            snooze_until = (datetime.now(MSK).timestamp() + minutes * 60)
            from datetime import datetime as _dt
            snooze_str = _dt.fromtimestamp(snooze_until, MSK).strftime("%H:%M")
            await db.update_task(task_id, snoozed_until=snooze_str, sent_at=None)
        elif action == "cancel":
            if u["role"] != "director":
                raise HTTPException(status_code=403, detail="Только директор")
            await db.update_task(task_id, status="cancelled")
        else:
            raise HTTPException(status_code=400, detail="Неизвестное действие")
        return {"ok": True}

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


def _task_json(t: dict) -> dict:
    return {
        "id": t["id"],
        "type": t["type"],
        "title": t.get("title") or t["type"],
        "florist_name": t.get("florist_name", ""),
        "date": t["date"],
        "scheduled_time": t["scheduled_time"],
        "status": t["status"],
        "difficulty": t.get("difficulty") or "normal",
        "mandatory": bool(t.get("mandatory")),
        "require_photo": bool(t.get("require_photo")),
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
