"""Слой доступа к данным (asyncpg).

Схема совместима со старой базой REN Bot: при желании можно подключить
существующую PostgreSQL — init_db() доведёт её до актуального состояния.
"""
import urllib.parse
import json
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta

import asyncpg

from app.config import DATABASE_URL
from app.legacy_tasks import LEGACY_TASK_TYPES, active_task_sql, is_builtin_task
from app.roster import NAMES, name_key, confirmed_staff, studio_team

log = logging.getLogger(__name__)

_pool: asyncpg.Pool | None = None
_request_pool: ContextVar[asyncpg.Pool | None] = ContextVar('request_pool', default=None)

# Лимиты параметров asyncpg — обрезаем IN-списки
_STATUSES_OPEN = ("pending", "in_hour", "missed", "waiting_photo")
_STATUSES_DONE = ("done", "rated", "submitted", "ack")
_STATUSES_FAIL = ("no", "missed", "missed_mandatory")
_STATUSES_SOLD = ("sold_studio", "sold_flowwow", "sold_discount")


def connection_options() -> dict:
    p = urllib.parse.urlparse(DATABASE_URL)
    if p.scheme not in ("postgres", "postgresql") or not p.hostname or not p.path.strip("/"):
        raise RuntimeError("DATABASE_URL должна указывать на сервер и базу PostgreSQL")
    return dict(
        host=p.hostname,
        port=p.port or 5432,
        user=p.username,
        password=p.password,
        database=p.path.lstrip("/"),
    )


async def init_pool():
    global _pool
    if _pool is None:
        _pool = await asyncpg.create_pool(min_size=1, max_size=10, **connection_options())
    return _pool


@contextmanager
def use_pool(request_pool: asyncpg.Pool):
    token = _request_pool.set(request_pool)
    try:
        yield
    finally:
        _request_pool.reset(token)


def pool() -> asyncpg.Pool:
    if (request_pool := _request_pool.get()) is not None:
        return request_pool
    assert _pool is not None, "init_pool() не вызван"
    return _pool


def row_to_dict(r: asyncpg.Record | None) -> dict | None:
    return dict(r) if r is not None else None


# ── Инициализация схемы ────────────────────────────────────

async def init_db():
    async with pool().acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id SERIAL PRIMARY KEY,
                telegram_id BIGINT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'florist',
                active INTEGER DEFAULT 1,
                created_at TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS')),
                schedule_start_date TEXT
            )""")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS shifts (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id),
                date TEXT NOT NULL,
                started_at TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS')),
                open_receipt_photo TEXT,
                receipt_time TEXT,
                late_type TEXT,
                close_receipt_photo TEXT,
                fridge_photo1 TEXT,
                fridge_photo2 TEXT,
                closed_at TEXT,
                worked_minutes INTEGER,
                overtime_minutes INTEGER DEFAULT 0,
                UNIQUE(user_id, date)
            )""")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                id SERIAL PRIMARY KEY,
                type TEXT NOT NULL,
                assigned_to INTEGER REFERENCES users(id),
                date TEXT NOT NULL,
                scheduled_time TEXT NOT NULL,
                status TEXT DEFAULT 'pending',
                photo_file_id TEXT,
                submitted_at TEXT,
                in_hour_at TEXT,
                no_reason TEXT,
                rating INTEGER,
                rated_at TEXT,
                florist_msg_id BIGINT,
                director_msg_id BIGINT,
                title TEXT,
                created_by INTEGER,
                difficulty TEXT DEFAULT 'normal',
                sent_at TEXT,
                mandatory INTEGER DEFAULT 0,
                snoozed_until TEXT,
                reason_3h_sent INTEGER DEFAULT 0,
                task_reason TEXT,
                reason_rating TEXT,
                require_photo INTEGER DEFAULT 0,
                ack_at TEXT,
                ack_alert_sent INTEGER DEFAULT 0
            )""")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS bouquets (
                id SERIAL PRIMARY KEY,
                florist_id INTEGER NOT NULL REFERENCES users(id),
                photo_file_id TEXT,
                cost INTEGER NOT NULL DEFAULT 0,
                price INTEGER NOT NULL,
                status TEXT DEFAULT 'in_vitrina',
                director_rating INTEGER,
                created_at TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS')),
                checked_at TEXT,
                sold_at TEXT,
                sale_channel TEXT,
                sold_price INTEGER,
                disassembled_at TEXT,
                sent_4day INTEGER DEFAULT 0,
                sent_6day INTEGER DEFAULT 0
            )""")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS compositions (
                id SERIAL PRIMARY KEY,
                florist_id INTEGER NOT NULL REFERENCES users(id),
                photo_file_id TEXT,
                cost INTEGER NOT NULL DEFAULT 0,
                price INTEGER NOT NULL,
                status TEXT DEFAULT 'in_vitrina',
                director_rating INTEGER,
                created_at TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS')),
                sold_at TEXT,
                sale_channel TEXT,
                sold_price INTEGER,
                disassembled_at TEXT,
                sent_4day INTEGER DEFAULT 0
            )""")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )""")

        # Шаблоны повторяющихся задач (стандарты 5S)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS task_templates (
                id SERIAL PRIMARY KEY,
                title TEXT NOT NULL,
                category TEXT DEFAULT 'общее',
                kind TEXT NOT NULL DEFAULT 'daily',
                config TEXT DEFAULT '{}',
                scheduled_time TEXT DEFAULT '12:00',
                points INTEGER DEFAULT 1,
                assign_mode TEXT DEFAULT 'shift',
                assigned_to INTEGER REFERENCES users(id),
                require_photo INTEGER DEFAULT 0,
                mandatory INTEGER DEFAULT 1,
                active INTEGER DEFAULT 1,
                last_run_date TEXT,
                created_at TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS'))
            )""")

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS deleted_task_occurrences (
                template_id INTEGER NOT NULL REFERENCES task_templates(id) ON DELETE CASCADE,
                date TEXT NOT NULL,
                PRIMARY KEY (template_id, date)
            )""")

        # Идеи кайдзен от флористов
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS kaizen_ideas (
                id SERIAL PRIMARY KEY,
                user_id INTEGER REFERENCES users(id),
                text TEXT NOT NULL,
                status TEXT DEFAULT 'pending',
                points INTEGER DEFAULT 2,
                created_at TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS'))
            )""")

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS flowwow_orders (
                id INTEGER PRIMARY KEY,
                shop_id INTEGER,
                status INTEGER NOT NULL,
                delivery_date TEXT NOT NULL,
                time_from TEXT DEFAULT '',
                time_to TEXT DEFAULT '',
                delivery_type TEXT DEFAULT '',
                address TEXT DEFAULT '',
                client_name TEXT NOT NULL,
                phone TEXT DEFAULT '',
                comment TEXT DEFAULT '',
                card_text TEXT DEFAULT '',
                photo_url TEXT,
                price_kopecks INTEGER DEFAULT 0,
                items_json TEXT DEFAULT '[]',
                assigned_to INTEGER REFERENCES users(id),
                ms_demand_id TEXT,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )""")

        # Заказы (канбан): свадебные/обычные, бюджет, предоплата, референсы
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id SERIAL PRIMARY KEY,
                date TEXT NOT NULL,
                time TEXT DEFAULT '15:00',
                type TEXT DEFAULT 'regular',
                client TEXT NOT NULL,
                phone TEXT DEFAULT '',
                delivery TEXT DEFAULT 'Самовывоз · Студия',
                refs TEXT DEFAULT '[]',
                composition TEXT DEFAULT '',
                has_card INTEGER DEFAULT 0,
                card_text TEXT DEFAULT '',
                call_note TEXT DEFAULT '',
                comment TEXT DEFAULT '',
                budget_mode TEXT DEFAULT 'exact',
                amount INTEGER DEFAULT 0,
                amount_max INTEGER,
                prepaid INTEGER DEFAULT 0,
                created_at TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS'))
            )""")

        # Миграции — добавляем колонки, если старая БД их ещё не имеет
        migrations = [
            "ALTER TABLE shifts ADD COLUMN IF NOT EXISTS open_receipt_photo TEXT",
            "ALTER TABLE shifts ADD COLUMN IF NOT EXISTS receipt_time TEXT",
            "ALTER TABLE shifts ADD COLUMN IF NOT EXISTS fridge_album TEXT",
            "ALTER TABLE shifts ADD COLUMN IF NOT EXISTS late_minutes INTEGER",
            "ALTER TABLE shifts ADD COLUMN IF NOT EXISTS late_type TEXT",
            "ALTER TABLE shifts ADD COLUMN IF NOT EXISTS close_receipt_photo TEXT",
            "ALTER TABLE shifts ADD COLUMN IF NOT EXISTS fridge_photo1 TEXT",
            "ALTER TABLE shifts ADD COLUMN IF NOT EXISTS fridge_photo2 TEXT",
            "ALTER TABLE shifts ADD COLUMN IF NOT EXISTS closed_at TEXT",
            "ALTER TABLE shifts ADD COLUMN IF NOT EXISTS worked_minutes INTEGER",
            "ALTER TABLE shifts ADD COLUMN IF NOT EXISTS overtime_minutes INTEGER DEFAULT 0",
            "ALTER TABLE bouquets ADD COLUMN IF NOT EXISTS cost INTEGER DEFAULT 0",
            "ALTER TABLE bouquets ADD COLUMN IF NOT EXISTS sold_price INTEGER",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS schedule_start_date TEXT",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS title TEXT",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS created_by INTEGER",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS difficulty TEXT DEFAULT 'normal'",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS sent_at TEXT",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS mandatory INTEGER DEFAULT 0",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS snoozed_until TEXT",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS reason_3h_sent INTEGER DEFAULT 0",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS task_reason TEXT",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS reason_rating TEXT",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS require_photo INTEGER DEFAULT 0",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS ack_at TEXT",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS ack_alert_sent INTEGER DEFAULT 0",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS kind TEXT DEFAULT 'custom'",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS category TEXT",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS points INTEGER DEFAULT 0",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS template_id INTEGER",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS recurrence_slot TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS rollover_missed BOOLEAN NOT NULL DEFAULT false",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS assign_mode TEXT DEFAULT 'fixed'",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS duration_min INTEGER DEFAULT 30",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS visibility TEXT DEFAULT 'all'",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS carried INTEGER DEFAULT 0",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS actual_minutes INTEGER",
        ]
        for sql in migrations:
            await conn.execute(sql)

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS deleted_task_slots (
                template_id INTEGER NOT NULL REFERENCES task_templates(id) ON DELETE CASCADE,
                date TEXT NOT NULL, slot TEXT NOT NULL,
                PRIMARY KEY(template_id,date,slot)
            );
            CREATE INDEX IF NOT EXISTS idx_tasks_template_slot ON tasks(template_id,date,recurrence_slot);
            ALTER TABLE tasks ADD COLUMN IF NOT EXISTS reminder_minutes INTEGER[];
            ALTER TABLE tasks ADD COLUMN IF NOT EXISTS comment TEXT;
            ALTER TABLE tasks ADD COLUMN IF NOT EXISTS attachment_id UUID;
            CREATE TABLE IF NOT EXISTS task_attachments (
                id UUID PRIMARY KEY, media_type TEXT NOT NULL, content BYTEA NOT NULL
            );
            ALTER TABLE tasks ADD COLUMN IF NOT EXISTS report_attachment_id UUID REFERENCES task_attachments(id);
            CREATE TABLE IF NOT EXISTS task_completion_delivery (
                task_id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                actor_name TEXT NOT NULL,
                completed_at TIMESTAMPTZ NOT NULL,
                photo_id TEXT,
                rating_buttons BOOLEAN NOT NULL DEFAULT false,
                delivered_at TIMESTAMPTZ,
                retry_after TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            ALTER TABLE task_completion_delivery ADD COLUMN IF NOT EXISTS report_attachment_id UUID REFERENCES task_attachments(id);
            CREATE TABLE IF NOT EXISTS task_assignment_delivery (
                task_id INTEGER PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
                employee_id INTEGER NOT NULL,
                requested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                delivered_at TIMESTAMPTZ
            );
            ALTER TABLE task_assignment_delivery ADD COLUMN IF NOT EXISTS task_date TEXT;
            ALTER TABLE task_assignment_delivery ADD COLUMN IF NOT EXISTS delivery_kind TEXT NOT NULL DEFAULT 'new';
            CREATE TABLE IF NOT EXISTS task_reminder_delivery (
                task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                scheduled TEXT NOT NULL, offset_minutes INTEGER NOT NULL,
                PRIMARY KEY (task_id, scheduled, offset_minutes)
            );
            CREATE TABLE IF NOT EXISTS task_history (
                id BIGSERIAL PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                changed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                before_values JSONB, after_values JSONB NOT NULL
            );
            CREATE INDEX IF NOT EXISTS task_history_task_id ON task_history (task_id, id);
            CREATE OR REPLACE FUNCTION record_ren_task_change() RETURNS TRIGGER AS $$
            DECLARE
                ignored TEXT[] := ARRAY['sent_at','florist_msg_id','director_msg_id',
                    'ack_alert_sent','reason_3h_sent','photo_file_id'];
                old_data JSONB;
                new_data JSONB := to_jsonb(NEW) - ignored;
            BEGIN
                IF TG_OP = 'UPDATE' THEN
                    old_data := to_jsonb(OLD) - ignored;
                    IF old_data = new_data THEN RETURN NEW; END IF;
                END IF;
                INSERT INTO task_history (task_id, before_values, after_values)
                  VALUES (NEW.id, old_data, new_data);
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql SET search_path FROM CURRENT;
            DO $$
            BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_trigger
                              WHERE tgrelid = 'tasks'::regclass AND tgname = 'ren_task_change') THEN
                    CREATE TRIGGER ren_task_change AFTER INSERT OR UPDATE ON tasks
                    FOR EACH ROW EXECUTE FUNCTION record_ren_task_change();
                END IF;
            END $$;
        """)

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS moysklad_sales (
                id UUID PRIMARY KEY, sale_day DATE NOT NULL, moment TEXT NOT NULL,
                number TEXT NOT NULL, channel TEXT, amount_kopecks BIGINT NOT NULL,
                points NUMERIC(10,2) NOT NULL, minutes INTEGER NOT NULL,
                florist_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                seen_at TIMESTAMPTZ NOT NULL
            );
            CREATE INDEX IF NOT EXISTS moysklad_sales_by_day ON moysklad_sales (sale_day, florist_id);
            CREATE TABLE IF NOT EXISTS moysklad_sales_sync (
                month DATE PRIMARY KEY, refreshed_at TIMESTAMPTZ NOT NULL
            );
        """)

        await conn.execute("""
            ALTER TABLE tasks ADD COLUMN IF NOT EXISTS urgency TEXT;
            ALTER TABLE tasks ADD COLUMN IF NOT EXISTS card_color TEXT;
            ALTER TABLE orders ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'new';
            ALTER TABLE orders ADD COLUMN IF NOT EXISTS assigned_to INTEGER REFERENCES users(id) ON DELETE SET NULL;
            ALTER TABLE orders ADD COLUMN IF NOT EXISTS reminder_minutes INTEGER;
            ALTER TABLE orders ADD COLUMN IF NOT EXISTS reminder_sent_for TEXT;
            ALTER TABLE orders ADD COLUMN IF NOT EXISTS details JSONB NOT NULL DEFAULT '{}'::jsonb;
            UPDATE orders SET status='assembled' WHERE status='in_progress';
            UPDATE orders SET status='done' WHERE status='delivered';
            DO $$
            BEGIN
                IF (SELECT atttypid FROM pg_attribute
                    WHERE attrelid = 'tasks'::regclass AND attname = 'points') <> 'float8'::regtype THEN
                    ALTER TABLE tasks ALTER COLUMN points TYPE DOUBLE PRECISION;
                END IF;
                IF (SELECT atttypid FROM pg_attribute
                    WHERE attrelid = 'task_templates'::regclass AND attname = 'points') <> 'float8'::regtype THEN
                    ALTER TABLE task_templates ALTER COLUMN points TYPE DOUBLE PRECISION;
                END IF;
            END $$;
            ALTER TABLE tasks ADD COLUMN IF NOT EXISTS duration_scored BOOLEAN NOT NULL DEFAULT false;
            ALTER TABLE orders ADD COLUMN IF NOT EXISTS reminder_source_id TEXT;
            ALTER TABLE orders ADD COLUMN IF NOT EXISTS reminder_original JSONB;
            CREATE UNIQUE INDEX IF NOT EXISTS orders_reminder_source ON orders(reminder_source_id);
        """)

        await conn.execute("""
            ALTER TABLE shifts ADD COLUMN IF NOT EXISTS report_step TEXT;
            ALTER TABLE shifts ADD COLUMN IF NOT EXISTS close_received_at TIMESTAMPTZ;
            ALTER TABLE shifts ADD COLUMN IF NOT EXISTS close_receipt_album TEXT;
            ALTER TABLE shifts ADD COLUMN IF NOT EXISTS close_receipt_message_id BIGINT;
            CREATE TABLE IF NOT EXISTS shift_report_photos (
                user_id INTEGER NOT NULL, date TEXT NOT NULL, stage TEXT NOT NULL,
                message_id BIGINT NOT NULL, file_id TEXT NOT NULL,
                PRIMARY KEY (user_id,date,message_id),
                FOREIGN KEY (user_id,date) REFERENCES shifts(user_id,date) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS ren_schedule_days (
                day DATE PRIMARY KEY, names TEXT[] NOT NULL
            );
            CREATE TABLE IF NOT EXISTS showcase_tracking (
                shipment_id UUID PRIMARY KEY,
                category TEXT NOT NULL,
                number TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL,
                photos TEXT[] NOT NULL DEFAULT '{}',
                action TEXT,
                reason TEXT,
                extended BOOLEAN NOT NULL DEFAULT false,
                remind_at TIMESTAMPTZ
            );
            ALTER TABLE showcase_tracking ADD COLUMN IF NOT EXISTS price_kopecks BIGINT;
            ALTER TABLE showcase_tracking ADD COLUMN IF NOT EXISTS cost_kopecks BIGINT;
            ALTER TABLE showcase_tracking ADD COLUMN IF NOT EXISTS extended_at TIMESTAMPTZ;
            ALTER TABLE showcase_tracking ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMPTZ;
            ALTER TABLE showcase_tracking ADD COLUMN IF NOT EXISTS reacted_at TIMESTAMPTZ;
            ALTER TABLE showcase_tracking ADD COLUMN IF NOT EXISTS reacted_by INTEGER;
            ALTER TABLE showcase_tracking ADD COLUMN IF NOT EXISTS active_on_shelf BOOLEAN NOT NULL DEFAULT false;
            CREATE TABLE IF NOT EXISTS showcase_photo_files (
                id UUID PRIMARY KEY,
                shipment_id UUID NOT NULL REFERENCES showcase_tracking(shipment_id) ON DELETE CASCADE,
                media_type TEXT NOT NULL,
                content BYTEA NOT NULL
            );
            CREATE TABLE IF NOT EXISTS task_transfer_requests (
                task_id INTEGER PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
                task_date TEXT NOT NULL,
                employee_id INTEGER NOT NULL,
                decision TEXT
            );
            ALTER TABLE task_transfer_requests ADD COLUMN IF NOT EXISTS requested_date TEXT;
            ALTER TABLE task_transfer_requests ADD COLUMN IF NOT EXISTS reason TEXT;
            ALTER TABLE tasks ADD COLUMN IF NOT EXISTS rollover_penalty INTEGER;
            ALTER TABLE tasks ADD COLUMN IF NOT EXISTS first_transfer_from TEXT;
            ALTER TABLE task_transfer_requests ADD COLUMN IF NOT EXISTS task_snapshot JSONB;
            ALTER TABLE task_transfer_requests ADD COLUMN IF NOT EXISTS decided_by INTEGER;
            ALTER TABLE task_transfer_requests ADD COLUMN IF NOT EXISTS decided_at TIMESTAMPTZ;
            ALTER TABLE task_transfer_requests ADD COLUMN IF NOT EXISTS new_employee_id INTEGER;
            ALTER TABLE task_transfer_requests ADD COLUMN IF NOT EXISTS carried_at_decision INTEGER;
            CREATE TABLE IF NOT EXISTS shift_notifications (
                user_id INTEGER NOT NULL, date TEXT NOT NULL, kind TEXT NOT NULL,
                PRIMARY KEY (user_id,date,kind)
            );
            ALTER TABLE shift_notifications ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT now();
            ALTER TABLE tasks ADD COLUMN IF NOT EXISTS rollover_from INTEGER;
            ALTER TABLE tasks ADD COLUMN IF NOT EXISTS rollover_missed BOOLEAN NOT NULL DEFAULT false;
            CREATE UNIQUE INDEX IF NOT EXISTS tasks_one_rollover ON tasks(rollover_from);
        """)

        defaults = {
            "vitrina_bouquets_time":     "14:00",
            "min_vitrina_bouquets":      "6",
            "vitrina_compositions_time": "18:00",
            "flowwow_time":              "15:00",
            "shift_start_time":          "10:00",
            "timeout_minutes":           "30",
            "bouquet_check_days":        "4",
            "bouquet_max_days":          "6",
            "composition_check_days":    "4",
            "standard_shift_hours":      "12",
            "flowwow_start_date":        datetime.now().strftime("%Y-%m-%d"),
            "kpi_vitrina_max_skips":     "4",
            "kpi_vitrina_max_norm":      "7",
            "kpi_flowwow_max_skips":     "1",
            "kpi_flowwow_max_norm":      "4",
            "kpi_bouquet_max_bad":       "2",
            "overhead_pct":              "25",
            "monthly_points_norm":       "40",
            "adhoc_points":              "2",
            "kaizen_points":             "2",
        }
        await conn.executemany(
            "INSERT INTO settings (key, value) VALUES ($1, $2) ON CONFLICT (key) DO NOTHING",
            list(defaults.items()),
        )


# ── Настройки ──────────────────────────────────────────────

async def set_setting_if_missing(key: str, value: str):
    async with pool().acquire() as conn:
        await conn.execute("INSERT INTO settings (key,value) VALUES ($1,$2) ON CONFLICT (key) DO NOTHING", key, value)


async def get_setting(key: str, default=None):
    async with pool().acquire() as conn:
        row = await conn.fetchrow("SELECT value FROM settings WHERE key = $1", key)
    return row["value"] if row else default


async def set_setting(key: str, value):
    async with pool().acquire() as conn:
        await conn.execute(
            "INSERT INTO settings (key, value) VALUES ($1, $2) "
            "ON CONFLICT (key) DO UPDATE SET value = $2",
            key, str(value))


async def get_all_settings() -> dict:
    async with pool().acquire() as conn:
        rows = await conn.fetch("SELECT key, value FROM settings")
    return {r["key"]: r["value"] for r in rows}


# ── Пользователи ───────────────────────────────────────────

async def get_user(telegram_id: int) -> dict | None:
    async with pool().acquire() as conn:
        return row_to_dict(await conn.fetchrow(
            "SELECT * FROM users WHERE telegram_id = $1", telegram_id))


async def get_user_by_id(user_id: int) -> dict | None:
    async with pool().acquire() as conn:
        return row_to_dict(await conn.fetchrow("SELECT * FROM users WHERE id = $1", user_id))


async def create_user(telegram_id: int, name: str, role: str = "florist"):
    async with pool().acquire() as conn:
        await conn.execute(
            "INSERT INTO users (telegram_id, name, role) VALUES ($1, $2, $3) "
            "ON CONFLICT (telegram_id) DO NOTHING", telegram_id, name, role)


async def update_user(user_id: int, **kwargs):
    if not kwargs:
        return
    sets = ", ".join(f"{k} = ${i + 1}" for i, k in enumerate(kwargs))
    async with pool().acquire() as conn:
        await conn.execute(f"UPDATE users SET {sets} WHERE id = ${len(kwargs) + 1}",
                           *kwargs.values(), user_id)


async def get_director() -> dict | None:
    async with pool().acquire() as conn:
        return row_to_dict(await conn.fetchrow(
            "SELECT * FROM users WHERE role = 'director' LIMIT 1"))


async def get_florists(active_only: bool = True) -> list:
    q = "SELECT * FROM users WHERE role = 'florist'"
    if active_only:
        q += " AND active = 1"
    q += " ORDER BY id"
    async with pool().acquire() as conn:
        return [dict(r) for r in await conn.fetch(q)]


# ── Смены ──────────────────────────────────────────────────

async def start_shift(user_id: int, date: str) -> bool:
    async with pool().acquire() as conn:
        r = await conn.execute(
            "INSERT INTO shifts (user_id, date) VALUES ($1, $2) "
            "ON CONFLICT (user_id, date) DO NOTHING", user_id, date)
    return r == "INSERT 0 1"


async def update_shift(user_id: int, date: str, **kwargs):
    sets = ", ".join(f"{k} = ${i + 1}" for i, k in enumerate(kwargs))
    async with pool().acquire() as conn:
        await conn.execute(
            f"UPDATE shifts SET {sets} WHERE user_id = ${len(kwargs) + 1} AND date = ${len(kwargs) + 2}",
            *kwargs.values(), user_id, date)


async def get_shift(user_id: int, date: str) -> dict | None:
    async with pool().acquire() as conn:
        return row_to_dict(await conn.fetchrow(
            "SELECT * FROM shifts WHERE user_id = $1 AND date = $2", user_id, date))


async def has_shift(user_id: int, date: str) -> bool:
    return await get_shift(user_id, date) is not None


async def has_receipt(user_id: int, date: str) -> bool:
    shift = await get_shift(user_id, date)
    return bool(shift and shift.get("open_receipt_photo"))


async def has_shift_closed(user_id: int, date: str) -> bool:
    shift = await get_shift(user_id, date)
    return bool(shift and shift.get("closed_at"))


async def get_shift_summaries(date_str: str, user_id: int | None):
    async with pool().acquire() as conn:
        rows = await conn.fetch("""
            SELECT s.user_id, u.name, s.receipt_time, s.late_type, s.late_minutes, s.closed_at, s.overtime_minutes, s.report_step,
                count(p.message_id) FILTER (WHERE p.stage='fridge') AS fridge_count,
                count(p.message_id) FILTER (WHERE p.stage='display') AS display_count
            FROM shifts s JOIN users u ON u.id=s.user_id
            LEFT JOIN shift_report_photos p ON p.user_id=s.user_id AND p.date=s.date
            WHERE s.date=$1 AND ($2::integer IS NULL OR s.user_id=$2)
            GROUP BY s.id,u.name ORDER BY u.name
        """, date_str, user_id)
    return [dict(row) for row in rows]


async def get_working_florists(date: str) -> list:
    planned = await get_scheduled_florists(date)
    async with pool().acquire() as conn:
        ids = await conn.fetch("""
            SELECT user_id FROM shifts WHERE date=$1 AND open_receipt_photo IS NOT NULL AND closed_at IS NULL
        """, date)
    active = {row["user_id"] for row in ids}
    return [member for member in planned if member["id"] in active]


async def get_month_shifts(user_id: int, year_month: str) -> list:
    async with pool().acquire() as conn:
        return [dict(r) for r in await conn.fetch(
            "SELECT * FROM shifts WHERE user_id = $1 AND date LIKE $2",
            user_id, f"{year_month}%")]


async def get_month_lates(user_id: int, year_month: str) -> dict:
    async with pool().acquire() as conn:
        rows = await conn.fetch(
            "SELECT late_type, COUNT(*) AS cnt FROM shifts "
            "WHERE user_id = $1 AND date LIKE $2 AND late_type IS NOT NULL "
            "GROUP BY late_type", user_id, f"{year_month}%")
    result = {"light": 0, "medium": 0, "heavy": 0, "no_show": 0}
    for r in rows:
        if r["late_type"] in result:
            result[r["late_type"]] = r["cnt"]
    return result


def is_scheduled_today(florist: dict, date_str: str) -> bool:
    """Return whether the employee is scheduled for a florist shift."""
    day = date.fromisoformat(date_str)
    key = name_key(florist["name"])
    name = NAMES.get(key)
    if name == "Арсен" or key == "флорист":
        return False
    planned = confirmed_staff(day)
    if planned is not None:
        return name in planned
    start = florist.get("schedule_start_date")
    return bool(start and day >= date.fromisoformat(start)
                and (day - date.fromisoformat(start)).days % 4 < 2)


async def save_roster_days(days: dict):
    team = studio_team(await get_florists())
    assignments = []
    for day, names in days.items():
        worker = next((person for person in team if person['name'] in names), None)
        if worker:
            assignments.append({'day':day.isoformat(), 'employee':worker['id']})
    async with pool().acquire() as conn, conn.transaction():
        await conn.executemany("""
            INSERT INTO ren_schedule_days(day,names) VALUES($1,$2)
            ON CONFLICT(day) DO UPDATE SET names=excluded.names
        """, list(days.items()))
        if assignments:
            # Previously generated shift checks can have no owner while the
            # future roster is blank. Fill them once the verified roster arrives;
            # fixed, accepted, sent and completed records remain untouched.
            await conn.execute("""
                WITH wanted AS (
                    SELECT * FROM jsonb_to_recordset($1::jsonb) AS x(day text,employee integer)
                ), assigned AS (
                    UPDATE tasks t SET assigned_to=w.employee FROM wanted w
                    WHERE t.date=w.day AND t.assigned_to IS NULL AND t.assign_mode='shift'
                      AND t.status='pending' AND t.sent_at IS NULL AND t.ack_at IS NULL
                      AND NOT t.rollover_missed AND t.type IN ('custom','standard')
                      AND t.date>=to_char(now() AT TIME ZONE 'Europe/Moscow','YYYY-MM-DD')
                    RETURNING t.id,t.assigned_to,t.date,t.rollover_from,t.first_transfer_from,t.carried
                )
                INSERT INTO task_assignment_delivery(task_id,employee_id,task_date,delivery_kind)
                SELECT id,assigned_to,date,
                  CASE WHEN rollover_from IS NOT NULL OR first_transfer_from IS NOT NULL OR COALESCE(carried,0)>0
                    THEN 'transfer' ELSE 'new' END FROM assigned
                WHERE date=to_char(now() AT TIME ZONE 'Europe/Moscow','YYYY-MM-DD')
                ON CONFLICT(task_id) DO UPDATE SET employee_id=excluded.employee_id,
                  task_date=excluded.task_date,delivery_kind=excluded.delivery_kind,
                  requested_at=now(),delivered_at=NULL
            """, json.dumps(assignments))


async def roster_for_range(start: date, end: date, team: list[dict] | None = None) -> dict:
    team = studio_team(team if team is not None else await get_florists())
    async with pool().acquire() as conn:
        overrides = {row["day"]: row["names"] for row in await conn.fetch(
            "SELECT day,names FROM ren_schedule_days WHERE day BETWEEN $1 AND $2", start, end)}
    shifts = {}
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        names = overrides.get(day)
        shifts[day.isoformat()] = [
            worker for worker in team
            if (worker["name"] in names if names is not None else is_scheduled_today(worker, day.isoformat()))
        ]
    return shifts


async def get_scheduled_florists(date_str: str) -> list:
    day = date.fromisoformat(date_str)
    return (await roster_for_range(day, day))[date_str]


# ── Задачи ─────────────────────────────────────────────────

async def create_task(task_type, assigned_to, date, scheduled_time) -> int:
    if task_type in LEGACY_TASK_TYPES:
        raise ValueError('Старые встроенные задачи отключены. Используйте новый шаблон.')
    async with pool().acquire() as conn:
        row = await conn.fetchrow(
            "INSERT INTO tasks (type, assigned_to, date, scheduled_time) "
            "VALUES ($1, $2, $3, $4) RETURNING id",
            task_type, assigned_to, date, scheduled_time)
    return row["id"]


async def create_custom_task(assigned_to, created_by, date, scheduled_time, title,
                             difficulty="normal", mandatory=False, require_photo=False, *,
                             category=None, assign_mode="fixed", points=0, duration_scored=False) -> int:
    async with pool().acquire() as conn:
        row = await conn.fetchrow(
            "INSERT INTO tasks (type, assigned_to, date, scheduled_time, title, created_by, "
            "difficulty, mandatory, require_photo, category, assign_mode, points, duration_scored, status) "
            "VALUES ('custom', $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, 'pending') RETURNING id",
            assigned_to, date, scheduled_time, title, created_by, difficulty,
            1 if mandatory else 0, 1 if require_photo else 0, category, assign_mode, points, duration_scored)
    return row["id"]


async def get_task(task_id: int) -> dict | None:
    async with pool().acquire() as conn:
        return row_to_dict(await conn.fetchrow(f"""
            SELECT t.*, tt.kind AS recurrence_kind, tt.config AS recurrence_config
            FROM tasks t LEFT JOIN task_templates tt ON tt.id = t.template_id WHERE t.id=$1
                AND {active_task_sql('t', keep_completed=True)}
        """, task_id))


async def delete_task(task_id: int, following: bool = False) -> bool:
    async with pool().acquire() as conn, conn.transaction():
        if following:
            task = await conn.fetchrow(
                "SELECT template_id, date, scheduled_time FROM tasks WHERE id=$1 AND NOT rollover_missed", task_id)
            if task is None or task["template_id"] is None:
                return False
            await conn.execute("UPDATE task_templates SET active=0 WHERE id=$1", task["template_id"])
            await conn.execute(
                "DELETE FROM tasks WHERE template_id=$1 AND (date > $2 OR "
                "(date=$2 AND (scheduled_time,id) >= ($3,$4)))",
                task["template_id"], task["date"], task["scheduled_time"], task_id)
            return True
        task = await conn.fetchrow(
            "DELETE FROM tasks WHERE id = $1 AND NOT rollover_missed RETURNING template_id, date, recurrence_slot", task_id)
        if task is None:
            return False
        if task["template_id"]:
            if task.get('recurrence_slot'):
                await conn.execute("""
                    INSERT INTO deleted_task_slots(template_id,date,slot) VALUES($1,$2,$3)
                    ON CONFLICT DO NOTHING
                """, task['template_id'], task['date'], task['recurrence_slot'])
                return True
            await conn.execute("""
                INSERT INTO deleted_task_occurrences (template_id, date)
                SELECT id, $2 FROM task_templates WHERE id = $1
                ON CONFLICT DO NOTHING
            """, task["template_id"], task["date"])
        return True


async def move_task_with_limit(task_id: int, expected_date: str, **fields) -> bool:
    async with pool().acquire() as conn, conn.transaction():
        row = await conn.fetchrow("SELECT * FROM tasks WHERE id=$1 AND NOT rollover_missed FOR UPDATE", task_id)
        if not row or is_builtin_task(row) or row["date"] != expected_date:
            return False
        limit = task_move_limit(dict(row))
        carried = row["carried"] or 0
        if limit is not None and carried >= limit:
            return False
        fields["carried"] = carried + 1
        sets = ", ".join(f"{key} = ${index}" for index, key in enumerate(fields, 1))
        await conn.execute(f"UPDATE tasks SET {sets} WHERE id = ${len(fields) + 1}", *fields.values(), task_id)
        return True


async def move_task_approved(task_id: int, new_date: str, new_time: str | None = None,
                             recipient_id: int | None = None) -> dict | None:
    """Согласованный перенос руководителем: счётчик не растёт, дубль повтора не создаётся."""
    async with pool().acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(1598794302)")
        task = await conn.fetchrow("SELECT * FROM tasks WHERE id=$1 AND NOT rollover_missed FOR UPDATE", task_id)
        if not task or is_builtin_task(task) or task["date"] == new_date:
            return None
        if task["template_id"]:
            existing = await conn.fetchrow(
                "SELECT id, carried FROM tasks WHERE template_id=$1 AND date=$2 AND id<>$3 "
                "AND NOT rollover_missed AND status <> 'cancelled' "
                "AND ($4='' OR COALESCE(NULLIF(recurrence_slot,''),scheduled_time,'')=$4)",
                task["template_id"], new_date, task_id, task.get('recurrence_slot') or '')
            if existing:
                await conn.execute("""
                    UPDATE tasks SET assigned_to=COALESCE($2, assigned_to),
                        scheduled_time=COALESCE($3, scheduled_time),
                        carried=COALESCE(carried,0)+$4
                    WHERE id=$1
                """, existing["id"], recipient_id, new_time, (task["carried"] or 0) + 1)
                await conn.execute("""
                    UPDATE tasks SET rollover_missed=true, rollover_penalty=0,
                        status=CASE WHEN mandatory=1 THEN 'missed_mandatory' ELSE 'missed' END
                    WHERE id=$1
                """, task_id)
                return {"merged_into": existing["id"]}
        if task.get('template_id') and task.get('recurrence_slot'):
            await conn.execute("""
                INSERT INTO deleted_task_slots(template_id,date,slot) VALUES($1,$2,$3) ON CONFLICT DO NOTHING
            """, task['template_id'], task['date'], task['recurrence_slot'])
        await conn.execute("""
            UPDATE tasks SET date=$2, assigned_to=COALESCE($3, assigned_to),
                scheduled_time=COALESCE($4, scheduled_time),
                first_transfer_from=COALESCE(first_transfer_from, date),
                sent_at=NULL, ack_at=NULL, snoozed_until=NULL, status='pending'
            WHERE id=$1
        """, task_id, new_date, recipient_id, new_time)
        return {"moved": True}


async def get_existing_template_occurrence(template_id: int, date_str: str) -> int | None:
    async with pool().acquire() as conn:
        return await conn.fetchval(
            "SELECT id FROM tasks WHERE template_id=$1 AND date=$2 AND NOT rollover_missed "
            "AND status <> 'cancelled' LIMIT 1", template_id, date_str)


async def update_task(task_id: int, **kwargs):
    sets = ", ".join(f"{k} = ${i + 1}" for i, k in enumerate(kwargs))
    async with pool().acquire() as conn:
        return await conn.fetchval(
            f"UPDATE tasks SET {sets} WHERE id = ${len(kwargs) + 1} AND NOT rollover_missed "
            f"AND {active_task_sql(keep_completed=True)} RETURNING id",
            *kwargs.values(), task_id)


async def get_pending_task(user_id: int, task_type: str, date: str) -> dict | None:
    async with pool().acquire() as conn:
        return row_to_dict(await conn.fetchrow(
            "SELECT * FROM tasks WHERE assigned_to = $1 AND type = $2 AND date = $3 "
            f"AND status = 'pending' AND {active_task_sql()}", user_id, task_type, date))


async def get_incomplete_task(user_id: int, task_type: str, date: str) -> dict | None:
    async with pool().acquire() as conn:
        return row_to_dict(await conn.fetchrow(
            f"SELECT * FROM tasks WHERE assigned_to = $1 AND type = $2 AND date = $3 "
            f"AND status IN {_STATUSES_OPEN} AND {active_task_sql()}", user_id, task_type, date))


async def get_month_tasks(year_month: str, florist_id: int | None = None) -> list:
    q = ("SELECT t.*, u.name AS florist_name FROM tasks t "
         "JOIN users u ON t.assigned_to = u.id "
         "WHERE t.date LIKE $1 AND u.role = 'florist'")
    params: list = [f"{year_month}%"]
    if florist_id:
        q += " AND t.assigned_to = $2"
        params.append(florist_id)
    async with pool().acquire() as conn:
        return [dict(r) for r in await conn.fetch(q, *params)]


async def get_day_tasks(date: str, florist_id: int | None = None) -> list:
    q = ("SELECT t.*, u.name AS florist_name, tt.kind AS recurrence_kind, tt.config AS recurrence_config FROM tasks t "
         "LEFT JOIN users u ON t.assigned_to = u.id "
         "LEFT JOIN task_templates tt ON tt.id = t.template_id WHERE t.date = $1 AND NOT t.rollover_missed "
         f"AND {active_task_sql('t', keep_completed=True)}")
    params: list = [date]
    if florist_id:
        q += " AND t.assigned_to = $2"
        params.append(florist_id)
    q += " ORDER BY t.scheduled_time"
    async with pool().acquire() as conn:
        return [dict(r) for r in await conn.fetch(q, *params)]


async def get_task_origins(task_ids: list[int]) -> dict:
    if not task_ids:
        return {}
    async with pool().acquire() as conn:
        rows = await conn.fetch("""
            WITH RECURSIVE lineage AS (
                SELECT id AS leaf, id, rollover_from, date, first_transfer_from, 0 AS depth
                FROM tasks WHERE id=ANY($1::integer[])
                UNION ALL
                SELECT l.leaf, t.id, t.rollover_from, t.date, t.first_transfer_from, l.depth+1
                FROM lineage l JOIN tasks t ON t.id=l.rollover_from
                WHERE l.depth < 100
            )
            SELECT DISTINCT ON (l.leaf) l.leaf, COALESCE(l.first_transfer_from, h.original_day, l.date) AS original_day,
                h.created_day
            FROM lineage l LEFT JOIN LATERAL (
                SELECT after_values->>'date' AS original_day,
                       (changed_at AT TIME ZONE 'Europe/Moscow')::date AS created_day
                FROM task_history WHERE task_id=l.id AND before_values IS NULL ORDER BY id LIMIT 1
            ) h ON true
            ORDER BY l.leaf, l.depth DESC
        """, task_ids)
    return {row["leaf"]: dict(row) for row in rows}


async def get_day_custom_tasks(date: str, florist_id: int | None = None) -> list:
    q = "SELECT * FROM tasks WHERE type = 'custom' AND date = $1"
    params: list = [date]
    if florist_id:
        q += " AND assigned_to = $2"
        params.append(florist_id)
    async with pool().acquire() as conn:
        return [dict(r) for r in await conn.fetch(q, *params)]


async def get_mandatory_misses(month: str, employee_id: int) -> int:
    async with pool().acquire() as conn:
        return await conn.fetchval("""
            SELECT count(*) FROM tasks WHERE assigned_to=$1 AND date LIKE $2 AND status='missed_mandatory'
        """, employee_id, month + "%")


async def get_rollover_misses(month: str, employee_id: int) -> int:
    async with pool().acquire() as conn:
        return await conn.fetchval("""
            SELECT count(*) FROM tasks WHERE assigned_to=$1 AND date LIKE $2
               AND rollover_missed AND status != 'missed_mandatory'
        """, employee_id, month + "%")


async def get_month_custom_tasks(year_month: str, florist_id: int | None = None) -> list:
    q = "SELECT * FROM tasks WHERE type = 'custom' AND date LIKE $1"
    params: list = [f"{year_month}%"]
    if florist_id:
        q += " AND assigned_to = $2"
        params.append(florist_id)
    async with pool().acquire() as conn:
        return [dict(r) for r in await conn.fetch(q, *params)]


async def get_open_tasks(florist_id: int | None = None) -> list:
    q = ("SELECT t.*, u.name AS florist_name FROM tasks t "
         "JOIN users u ON t.assigned_to = u.id "
         f"WHERE t.type IN ('custom','standard') AND t.status IN ('pending', 'in_hour')")
    params: list = []
    if florist_id:
        q += " AND t.assigned_to = $1"
        params.append(florist_id)
    q += " ORDER BY t.date, t.scheduled_time"
    async with pool().acquire() as conn:
        return [dict(r) for r in await conn.fetch(q, *params)]


async def get_due_custom_tasks(date_str: str, time_str: str) -> list:
    """Разовые задачи, время которых наступило и которые ещё не отправлены."""
    async with pool().acquire() as conn:
        return [dict(r) for r in await conn.fetch(
            "SELECT * FROM tasks WHERE type IN ('custom','standard') AND date = $1 AND sent_at IS NULL "
            "AND scheduled_time <> '' AND scheduled_time <= $2 AND status = 'pending' AND (reminder_minutes IS NULL OR snoozed_until IS NOT NULL) "
            "AND (snoozed_until IS NULL OR snoozed_until <= $2)", date_str, time_str)]


async def get_pending_sent_custom_tasks(date_str: str) -> list:
    async with pool().acquire() as conn:
        return [dict(r) for r in await conn.fetch(
            "SELECT * FROM tasks WHERE type IN ('custom','standard') AND date = $1 "
            "AND status = 'pending' AND sent_at IS NOT NULL AND reminder_minutes IS NULL", date_str)]


async def get_explicit_task_reminders(now: datetime) -> list:
    local = now.replace(tzinfo=None)
    async with pool().acquire() as conn:
        return [dict(row) for row in await conn.fetch(f"""
            SELECT t.*, u.telegram_id, r.minutes AS offset_minutes,
                t.date || ' ' || t.scheduled_time AS scheduled,
                (t.date || ' ' || t.scheduled_time)::timestamp - make_interval(mins => r.minutes) AS due
            FROM tasks t JOIN users u ON t.assigned_to = u.id
            CROSS JOIN LATERAL unnest(t.reminder_minutes) AS r(minutes)
            WHERE t.date BETWEEN $2 AND $3 AND t.status = 'pending' AND u.active = 1
              AND {active_task_sql('t')}
              AND (t.date || ' ' || t.scheduled_time)::timestamp - make_interval(mins => r.minutes)
                  BETWEEN $1::timestamp - interval '1 day' AND $1
              AND (t.date || ' ' || t.scheduled_time)::timestamp >= $1::timestamp - interval '1 hour'
              AND NOT EXISTS (
                SELECT 1 FROM task_reminder_delivery d WHERE d.task_id = t.id
                  AND d.scheduled = t.date || ' ' || t.scheduled_time AND d.offset_minutes = r.minutes
              )
            ORDER BY due
        """, local, str((local - timedelta(days=1)).date()), str((local + timedelta(days=1)).date()))]


async def claim_task_reminder(task: dict) -> bool:
    async with pool().acquire() as conn:
        return bool(await conn.fetchval(f"""
            INSERT INTO task_reminder_delivery (task_id, scheduled, offset_minutes)
            SELECT id, $2, $3 FROM tasks WHERE id = $1 AND status = 'pending'
               AND {active_task_sql()}
               AND date || ' ' || scheduled_time = $2 AND $3 = ANY(reminder_minutes)
            ON CONFLICT DO NOTHING RETURNING task_id
        """, task["id"], task["scheduled"], task["offset_minutes"]))


async def release_task_reminder(task: dict):
    async with pool().acquire() as conn:
        await conn.execute("""
            DELETE FROM task_reminder_delivery WHERE task_id = $1 AND scheduled = $2 AND offset_minutes = $3
        """, task["id"], task["scheduled"], task["offset_minutes"])


async def get_missed_mandatory_tasks(date_str: str) -> list:
    async with pool().acquire() as conn:
        return [dict(r) for r in await conn.fetch(
            "SELECT * FROM tasks WHERE type IN ('custom','standard') AND mandatory = 1 AND date = $1 "
            "AND status IN ('pending', 'in_hour')", date_str)]


async def get_unrated_tasks(hours: int = 24) -> list:
    async with pool().acquire() as conn:
        return [dict(r) for r in await conn.fetch(
            "SELECT t.*, u.telegram_id AS florist_tg, u.name AS florist_name "
            "FROM tasks t JOIN users u ON t.assigned_to = u.id "
            "WHERE t.status = 'submitted' AND t.submitted_at IS NOT NULL "
            "AND t.submitted_at::timestamp < now() - ($1 || ' hours')::interval", str(hours))]


async def get_timed_out_tasks(date_str: str, timeout_minutes: int) -> list:
    async with pool().acquire() as conn:
        return [dict(r) for r in await conn.fetch(
            "SELECT t.*, u.name AS florist_name FROM tasks t "
            "JOIN users u ON t.assigned_to = u.id "
            f"WHERE t.status = 'pending' AND t.date = $1 AND {active_task_sql('t')} "
            "AND t.type NOT IN ('custom','standard') "
            "AND t.scheduled_time ~ '^[0-2][0-9]:[0-5][0-9]$' "
            "AND (t.date || ' ' || t.scheduled_time)::timestamp "
            "<= now() - ($2 || ' minutes')::interval", date_str, str(timeout_minutes))]


async def repair_false_task_timeouts(day):
    """Restore only today's new tasks closed by the obsolete pending timeout."""
    marker = 'false_task_timeout_repair_20261224'
    async with pool().acquire() as conn, conn.transaction():
        await conn.execute('SELECT pg_advisory_xact_lock(1598794305)')
        if await conn.fetchval('SELECT value FROM settings WHERE key=$1', marker):
            return []
        rows = await conn.fetch(f"""
            UPDATE tasks t SET status='pending'
            WHERE t.date=$1 AND t.type IN ('custom','standard') AND t.status='missed'
              AND NOT t.rollover_missed AND {active_task_sql('t')}
              AND t.no_reason IS NULL AND t.submitted_at IS NULL
              AND t.photo_file_id IS NULL AND t.report_attachment_id IS NULL
              AND EXISTS (
                SELECT 1 FROM task_history h WHERE h.task_id=t.id
                  AND h.before_values->>'status'='pending' AND h.after_values->>'status'='missed'
                  AND NOT EXISTS (
                    SELECT 1 FROM jsonb_each(h.before_values) b
                    WHERE b.key<>'status' AND h.after_values->b.key IS DISTINCT FROM b.value
                  )
              )
            RETURNING t.id,t.title,t.assigned_to,t.scheduled_time
        """, day)
        restored = [dict(row) for row in rows]
        await conn.execute('INSERT INTO settings(key,value) VALUES($1,$2)', marker,
                           json.dumps(restored, ensure_ascii=False))
    log.info('Restored obsolete-timeout tasks date=%s tasks=%s', day, restored)
    return restored


# ── Букеты ─────────────────────────────────────────────────

async def create_bouquet(florist_id: int, photo_file_id: str, cost: int, price: int) -> int:
    async with pool().acquire() as conn:
        row = await conn.fetchrow(
            "INSERT INTO bouquets (florist_id, photo_file_id, cost, price) "
            "VALUES ($1, $2, $3, $4) RETURNING id", florist_id, photo_file_id, cost, price)
    return row["id"]


async def get_bouquet(bouquet_id: int) -> dict | None:
    async with pool().acquire() as conn:
        return row_to_dict(await conn.fetchrow(
            "SELECT b.*, u.name AS florist_name FROM bouquets b "
            "JOIN users u ON b.florist_id = u.id WHERE b.id = $1", bouquet_id))


async def update_bouquet(bouquet_id: int, **kwargs):
    sets = ", ".join(f"{k} = ${i + 1}" for i, k in enumerate(kwargs))
    async with pool().acquire() as conn:
        await conn.execute(f"UPDATE bouquets SET {sets} WHERE id = ${len(kwargs) + 1}",
                           *kwargs.values(), bouquet_id)


async def count_active_bouquets() -> int:
    async with pool().acquire() as conn:
        return await conn.fetchval("SELECT COUNT(*) FROM bouquets WHERE status = 'in_vitrina'")


async def get_active_bouquets(florist_id: int | None = None) -> list:
    q = ("SELECT b.*, u.name AS florist_name FROM bouquets b "
         "JOIN users u ON b.florist_id = u.id WHERE b.status = 'in_vitrina'")
    params: list = []
    if florist_id:
        q += " AND b.florist_id = $1"
        params.append(florist_id)
    q += " ORDER BY b.created_at"
    async with pool().acquire() as conn:
        return [dict(r) for r in await conn.fetch(q, *params)]


async def get_bouquets_for_check(days: int, field: str) -> list:
    assert field in ("sent_4day", "sent_6day")
    async with pool().acquire() as conn:
        return [dict(r) for r in await conn.fetch(
            f"SELECT b.*, u.name AS florist_name, u.telegram_id AS florist_tg "
            f"FROM bouquets b JOIN users u ON b.florist_id = u.id "
            f"WHERE b.status = 'in_vitrina' "
            f"AND b.created_at::date = CURRENT_DATE - $1 AND b.{field} = 0", days)]


async def get_month_bouquets(year_month: str, florist_id: int | None = None) -> list:
    q = ("SELECT b.*, u.name AS florist_name FROM bouquets b "
         "JOIN users u ON b.florist_id = u.id WHERE b.created_at LIKE $1")
    params: list = [f"{year_month}%"]
    if florist_id:
        q += " AND b.florist_id = $2"
        params.append(florist_id)
    async with pool().acquire() as conn:
        return [dict(r) for r in await conn.fetch(q, *params)]


async def get_day_stats(florist_id: int, date: str) -> dict:
    """Движение витрины за день: создано/продано/разобрано."""
    async with pool().acquire() as conn:
        new_b = await conn.fetchval(
            "SELECT COUNT(*) FROM bouquets WHERE florist_id = $1 AND created_at LIKE $2",
            florist_id, f"{date}%")
        new_c = await conn.fetchval(
            "SELECT COUNT(*) FROM compositions WHERE florist_id = $1 AND created_at LIKE $2",
            florist_id, f"{date}%")
        sold_studio = await conn.fetchval(
            "SELECT COUNT(*) FROM bouquets WHERE florist_id = $1 AND sold_at LIKE $2 "
            "AND sale_channel = 'studio'", florist_id, f"{date}%")
        sold_fw = await conn.fetchval(
            "SELECT COUNT(*) FROM bouquets WHERE florist_id = $1 AND sold_at LIKE $2 "
            "AND sale_channel = 'flowwow'", florist_id, f"{date}%")
        disasm_b = await conn.fetchval(
            "SELECT COUNT(*) FROM bouquets WHERE florist_id = $1 AND disassembled_at LIKE $2",
            florist_id, f"{date}%")
        disasm_c = await conn.fetchval(
            "SELECT COUNT(*) FROM compositions WHERE florist_id = $1 AND disassembled_at LIKE $2",
            florist_id, f"{date}%")
    return dict(new_b=new_b, new_c=new_c, sold_studio=sold_studio, sold_fw=sold_fw,
                disasm_b=disasm_b, disasm_c=disasm_c)


# ── Композиции ─────────────────────────────────────────────

async def create_composition(florist_id: int, photo_file_id: str, cost: int, price: int) -> int:
    async with pool().acquire() as conn:
        row = await conn.fetchrow(
            "INSERT INTO compositions (florist_id, photo_file_id, cost, price) "
            "VALUES ($1, $2, $3, $4) RETURNING id", florist_id, photo_file_id, cost, price)
    return row["id"]


async def get_composition(composition_id: int) -> dict | None:
    async with pool().acquire() as conn:
        return row_to_dict(await conn.fetchrow(
            "SELECT c.*, u.name AS florist_name FROM compositions c "
            "JOIN users u ON c.florist_id = u.id WHERE c.id = $1", composition_id))


async def update_composition(composition_id: int, **kwargs):
    sets = ", ".join(f"{k} = ${i + 1}" for i, k in enumerate(kwargs))
    async with pool().acquire() as conn:
        await conn.execute(f"UPDATE compositions SET {sets} WHERE id = ${len(kwargs) + 1}",
                           *kwargs.values(), composition_id)


async def count_active_compositions() -> int:
    async with pool().acquire() as conn:
        return await conn.fetchval("SELECT COUNT(*) FROM compositions WHERE status = 'in_vitrina'")


async def get_active_compositions(florist_id: int | None = None) -> list:
    q = ("SELECT c.*, u.name AS florist_name FROM compositions c "
         "JOIN users u ON c.florist_id = u.id WHERE c.status = 'in_vitrina'")
    params: list = []
    if florist_id:
        q += " AND c.florist_id = $1"
        params.append(florist_id)
    q += " ORDER BY c.created_at"
    async with pool().acquire() as conn:
        return [dict(r) for r in await conn.fetch(q, *params)]


async def get_compositions_for_check(days: int, field: str = "sent_4day") -> list:
    assert field == "sent_4day"
    async with pool().acquire() as conn:
        return [dict(r) for r in await conn.fetch(
            "SELECT c.*, u.name AS florist_name, u.telegram_id AS florist_tg "
            "FROM compositions c JOIN users u ON c.florist_id = u.id "
            "WHERE c.status = 'in_vitrina' "
            "AND c.created_at::date = CURRENT_DATE - $1 AND c.sent_4day = 0", days)]


async def get_month_compositions(year_month: str, florist_id: int | None = None) -> list:
    q = ("SELECT c.*, u.name AS florist_name FROM compositions c "
         "JOIN users u ON c.florist_id = u.id WHERE c.created_at LIKE $1")
    params: list = [f"{year_month}%"]
    if florist_id:
        q += " AND c.florist_id = $2"
        params.append(florist_id)
    async with pool().acquire() as conn:
        return [dict(r) for r in await conn.fetch(q, *params)]


# ── Сводные данные для отчётов ─────────────────────────────

async def get_month_sales(year_month: str, florist_id: int | None = None) -> dict:
    """Продажи и прибыль за месяц по всем флористам или одному."""
    result = {"revenue": 0, "profit": 0, "by_florist": []}
    florists = [await get_user_by_id(florist_id)] if florist_id else await get_florists()
    pct = int(await get_setting("overhead_pct", "25") or 25)
    for f in florists:
        if not f:
            continue
        bouquets = await get_month_bouquets(year_month, f["id"])
        compositions = await get_month_compositions(year_month, f["id"])
        rev = profit = 0
        for item in bouquets + compositions:
            if item["status"] in _STATUSES_SOLD:
                sp = item.get("sold_price") or item.get("price") or 0
                sc = item.get("cost") or 0
                rev += sp
                profit += sp - sc - int(sc * pct / 100)
        result["revenue"] += rev
        result["profit"] += profit
        result["by_florist"].append(dict(name=f["name"], revenue=rev, profit=profit))
    return result


# ── Шаблоны повторений (стандарты) ─────────────────────────

async def create_template(title, category, kind, config, scheduled_time,
                          points, assign_mode, assigned_to=None,
                          require_photo=False, mandatory=True) -> int:
    import json
    async with pool().acquire() as conn:
        row = await conn.fetchrow(
            "INSERT INTO task_templates (title, category, kind, config, scheduled_time, "
            "points, assign_mode, assigned_to, require_photo, mandatory) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) RETURNING id",
            title, category, kind, json.dumps(config), scheduled_time, points,
            assign_mode, assigned_to, 1 if require_photo else 0, 1 if mandatory else 0)
    return row["id"]


async def get_template(template_id: int) -> dict | None:
    async with pool().acquire() as conn:
        return row_to_dict(await conn.fetchrow(
            "SELECT * FROM task_templates WHERE id = $1", template_id))


async def get_templates(active_only: bool = True) -> list:
    q = "SELECT * FROM task_templates"
    if active_only:
        q += " WHERE active = 1"
    q += " ORDER BY id"
    async with pool().acquire() as conn:
        return [dict(r) for r in await conn.fetch(q)]


async def update_template(template_id: int, **kwargs):
    if not kwargs:
        return
    sets = ", ".join(f"{k} = ${i + 1}" for i, k in enumerate(kwargs))
    async with pool().acquire() as conn:
        await conn.execute(
            f"UPDATE task_templates SET {sets} WHERE id = ${len(kwargs) + 1}",
            *kwargs.values(), template_id)


async def revise_template_schedule(template_id: int, from_day: str, *, current_task_id=None, **fields):
    async with pool().acquire() as conn, conn.transaction():
        await conn.fetchval("SELECT id FROM task_templates WHERE id=$1 FOR UPDATE", template_id)
        sets = ", ".join(f"{key} = ${index}" for index, key in enumerate(fields, 1))
        await conn.execute(f"UPDATE task_templates SET {sets} WHERE id=${len(fields)+1}",
                           *fields.values(), template_id)
        await conn.execute("""
            DELETE FROM tasks WHERE template_id=$1 AND (date>$2 OR
              (date=$2 AND recurrence_slot<>'' AND id<>$3 AND
                (date>to_char(now() AT TIME ZONE 'Europe/Moscow','YYYY-MM-DD') OR
                 scheduled_time>to_char(now() AT TIME ZONE 'Europe/Moscow','HH24:MI')))) AND status='pending'
              AND sent_at IS NULL AND ack_at IS NULL AND rollover_from IS NULL AND first_transfer_from IS NULL AND COALESCE(carried,0)=0
              AND NOT EXISTS (SELECT 1 FROM task_reminder_delivery d WHERE d.task_id=tasks.id)
        """, template_id, from_day, current_task_id)


async def has_task_for_template(template_id: int, date_str: str, slot: str | None = None) -> bool:
    async with pool().acquire() as conn:
        return await conn.fetchval(
            """SELECT 1 FROM tasks WHERE template_id = $1 AND date = $2
                 AND ($3::text IS NULL OR COALESCE(NULLIF(recurrence_slot,''),scheduled_time,'')=$3)
               UNION ALL
               SELECT 1 FROM deleted_task_occurrences WHERE template_id = $1 AND date = $2
               UNION ALL
               SELECT 1 FROM deleted_task_slots WHERE template_id=$1 AND date=$2
                 AND ($3::text IS NULL OR slot=$3)
               LIMIT 1""",
            template_id, date_str, slot) is not None


async def create_task_instance(template: dict, date_str: str, assignee_id: int) -> int | None:
    """Insert a recurring occurrence, serialized with other writers for the same template."""
    import json
    from uuid import UUID

    config = json.loads(template.get("config") or "{}")
    details = config.get("task") or {}
    kind = details.get("kind", "standard")
    attachment_id = UUID(details["attachment_id"]) if details.get("attachment_id") else None
    async with pool().acquire() as conn, conn.transaction():
        if not await conn.fetchval("SELECT id FROM task_templates WHERE id = $1 AND active=1 AND config=$2 FOR UPDATE", template["id"], template["config"]):
            return None
        task_id = await conn.fetchval("""
            INSERT INTO tasks (type, kind, title, category, assigned_to, date, scheduled_time,
                status, points, template_id, assign_mode, require_photo, mandatory, created_by,
                duration_min, visibility, difficulty, reminder_minutes, attachment_id, urgency, card_color, duration_scored, comment,recurrence_slot)
            SELECT $1,$1,$2,$3,$4,$5,$6,'pending',$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,$21,COALESCE($22,'')
            WHERE NOT EXISTS (SELECT 1 FROM tasks WHERE template_id = $8 AND date = $5
                AND ($22::text IS NULL OR COALESCE(NULLIF(recurrence_slot,''),scheduled_time,'')=$22))
              AND NOT EXISTS (SELECT 1 FROM deleted_task_occurrences WHERE template_id = $8 AND date = $5)
              AND NOT EXISTS (SELECT 1 FROM deleted_task_slots WHERE template_id=$8 AND date=$5
                AND ($22::text IS NULL OR slot=$22))
            RETURNING id
        """, kind, template["title"], template.get("category") or "общее", assignee_id,
            date_str, template["scheduled_time"], template.get("points") or 1, template["id"],
            template.get("assign_mode") or "shift", template.get("require_photo") or 0,
            template["mandatory"], details.get("created_by"), details.get("duration_min", 30),
            details.get("visibility", "all"), details.get("difficulty", "normal"),
            details.get("reminder_minutes"), attachment_id, details.get("urgency"), details.get("card_color"),
            bool(details.get("duration_scored")), details.get("comment"), template.get('_occurrence_slot'))
        if task_id:
            await conn.execute("""
                INSERT INTO task_assignment_delivery(task_id,employee_id,task_date,delivery_kind)
                SELECT $1,$2,$3,'new' WHERE $3=to_char(now() AT TIME ZONE 'Europe/Moscow','YYYY-MM-DD')
                ON CONFLICT(task_id) DO NOTHING
            """, task_id, assignee_id, date_str)
        return task_id


async def get_tasks_between(date_from: str, date_to: str, florist_id: int | None = None) -> list:
    """Все задачи (всех видов) в диапазоне дат — для календаря месяца."""
    q = (
        "SELECT t.*, u.name AS florist_name, tt.kind AS recurrence_kind, tt.config AS recurrence_config, upcoming.id AS next_occurrence_id FROM tasks t "
        "LEFT JOIN users u ON t.assigned_to = u.id "
        "LEFT JOIN task_templates tt ON tt.id=t.template_id "
        "LEFT JOIN LATERAL (SELECT next.id FROM tasks next "
        "WHERE next.template_id=t.template_id AND NOT next.rollover_missed "
        "AND next.status NOT IN ('done','rated','submitted','ack','cancelled') "
        "ORDER BY next.date, next.scheduled_time, next.id LIMIT 1) upcoming ON t.template_id IS NOT NULL "
        "WHERE t.date >= $1 AND t.date <= $2 AND t.type != 'flowwow_copy' AND NOT t.rollover_missed "
        f"AND {active_task_sql('t', keep_completed=True)}"
    )
    params: list = [date_from, date_to]
    if florist_id:
        q += " AND t.assigned_to = $3"
        params.append(florist_id)
    q += " ORDER BY t.date, t.scheduled_time"
    async with pool().acquire() as conn:
        return [dict(r) for r in await conn.fetch(q, *params)]


async def get_template_progress(template_id: int, year_month: str) -> dict:
    async with pool().acquire() as conn:
        row = await conn.fetchrow(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN status IN ('done','rated','submitted') THEN 1 ELSE 0 END) AS done "
            "FROM tasks WHERE template_id = $1 AND date LIKE $2 AND status != 'cancelled' "
            "AND date <= to_char(now() AT TIME ZONE 'Europe/Moscow', 'YYYY-MM-DD')",
            template_id, f"{year_month}%")
    total = row["total"] or 0
    done = row["done"] or 0
    return {"total": total, "done": done,
            "pct": round(done / total * 100) if total else 0}


async def get_standards_stats(year_month: str, florist_id: int | None = None) -> dict:
    """Дисциплина месяца: выполнено стандартов из назначенных."""
    q = ("SELECT COUNT(*) AS total, "
         "SUM(CASE WHEN status IN ('done','rated','submitted') THEN 1 ELSE 0 END) AS done "
         "FROM tasks WHERE mandatory = 1 AND assigned_to IS NOT NULL AND date LIKE $1 AND status != 'cancelled' "
         "AND date <= to_char(now() AT TIME ZONE 'Europe/Moscow', 'YYYY-MM-DD')")
    params: list = [f"{year_month}%"]
    if florist_id:
        q += " AND assigned_to = $2"
        params.append(florist_id)
    async with pool().acquire() as conn:
        row = await conn.fetchrow(q, *params)
    total = row["total"] or 0
    done = row["done"] or 0
    return {"total": total, "done": done,
            "pct": round(done / total * 100) if total else 0}


# Use the same task credits in the monthly summary and in the shift chart.
_TASK_CREDIT = """CASE
    WHEN rollover_missed AND rollover_penalty IS NOT NULL THEN -rollover_penalty
    WHEN status = 'missed_mandatory' THEN -3
    WHEN rollover_missed THEN -GREATEST(COALESCE(points, 0), 0)
    WHEN status NOT IN ('done','rated','submitted') THEN 0
    WHEN duration_scored AND COALESCE(reason_rating, '') NOT IN ('normal','norm','ok')
      AND (date || ' ' || scheduled_time || ':00') < COALESCE(submitted_at, '')
      AND CASE WHEN submitted_at ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}$'
                 AND scheduled_time ~ '^[0-9]{2}:[0-9]{2}$'
        THEN submitted_at::timestamp > (date || ' ' || scheduled_time)::timestamp
               + make_interval(mins => COALESCE(duration_min,30)) ELSE false END THEN 0
    WHEN kind IN ('custom','standard','project','adhoc') OR type = 'standard' THEN COALESCE(points, 0)
    ELSE 0 END"""


async def get_points_stats(year_month: str, florist_id: int) -> dict:
    month = date.fromisoformat(year_month + "-01")
    async with pool().acquire() as conn:
        row = await conn.fetchrow(f"""
            WITH credits AS (
                SELECT ({_TASK_CREDIT}) AS pts,
                    CASE WHEN mandatory = 1 OR type = 'standard' THEN 'standard'
                         WHEN kind = 'adhoc' THEN 'adhoc' ELSE 'custom' END AS category
                FROM tasks WHERE assigned_to = $1 AND date LIKE $2
            )
            SELECT
                COALESCE(SUM(pts) FILTER (WHERE pts > 0 AND category = 'custom'), 0) AS custom,
                COALESCE(SUM(pts) FILTER (WHERE pts > 0 AND category = 'standard'), 0) AS standard,
                COALESCE(SUM(pts) FILTER (WHERE pts > 0 AND category = 'adhoc'), 0) AS adhoc,
                -COALESCE(SUM(pts) FILTER (WHERE pts < 0), 0) AS penalty
            FROM credits
        """, florist_id, f"{year_month}%")
        kaizen = await conn.fetchval(
            """SELECT COALESCE(SUM(points),0) FROM kaizen_ideas
               WHERE user_id = $1 AND status = 'accepted' AND created_at LIKE $2""",
            florist_id, f"{year_month}%")
        sales = await conn.fetchval("""
            SELECT COALESCE(SUM(points), 0) FROM moysklad_sales
            WHERE florist_id = $1 AND sale_day >= $2 AND sale_day < $2 + interval '1 month'
        """, florist_id, month)
    result = {**dict(row), "kaizen": kaizen, "sales": float(sales)}
    result["total"] = result["custom"] + result["standard"] + result["adhoc"] + kaizen + float(sales) - result["penalty"]
    return result


# ── Кайдзен-идеи ───────────────────────────────────────────

async def create_idea(user_id: int, text: str) -> int:
    async with pool().acquire() as conn:
        row = await conn.fetchrow(
            "INSERT INTO kaizen_ideas (user_id, text) VALUES ($1, $2) RETURNING id",
            user_id, text)
    return row["id"]


async def get_ideas(status: str | None = None) -> list:
    q = ("SELECT k.*, u.name AS author FROM kaizen_ideas k "
         "JOIN users u ON k.user_id = u.id")
    params: list = []
    if status:
        q += " WHERE k.status = $1"
        params.append(status)
    q += " ORDER BY k.id DESC LIMIT 20"
    async with pool().acquire() as conn:
        return [dict(r) for r in await conn.fetch(q, *params)]


async def update_idea(idea_id: int, **kwargs):
    if not kwargs:
        return
    sets = ", ".join(f"{k} = ${i + 1}" for i, k in enumerate(kwargs))
    async with pool().acquire() as conn:
        await conn.execute(f"UPDATE kaizen_ideas SET {sets} WHERE id = ${len(kwargs) + 1}",
                           *kwargs.values(), idea_id)


# ── Заказы ─────────────────────────────────────────────────

async def get_orders(date_from: str, date_to: str) -> list:
    import json
    async with pool().acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM orders WHERE date >= $1 AND date <= $2 ORDER BY date, time",
            date_from, date_to)
    result = []
    for r in rows:
        d = dict(r)
        try:
            d["refs"] = json.loads(d.get("refs") or "[]")
        except Exception:
            d["refs"] = []
        result.append(d)
    return result


async def create_order(date, time, otype, client, phone="", delivery="Самовывоз · Студия",
                       refs=None, composition="", has_card=False, card_text="",
                       call_note="", comment="", budget_mode="exact",
                       amount=0, amount_max=None, prepaid=0, status="new", assigned_to=None,
                       reminder_minutes=None, reminder_source_id=None, reminder_original=None, details=None) -> int | None:
    import json
    async with pool().acquire() as conn:
        row = await conn.fetchrow(
            "INSERT INTO orders (date, time, type, client, phone, delivery, refs, composition, "
            "has_card, card_text, call_note, comment, budget_mode, amount, amount_max, prepaid, "
            "status, assigned_to, reminder_minutes, reminder_source_id, reminder_original, details) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,$21,$22) "
            "ON CONFLICT (reminder_source_id) DO NOTHING RETURNING id",
            date, time, otype, client, phone, delivery,
            json.dumps(refs or []), composition,
            1 if has_card else 0, card_text, call_note, comment,
            budget_mode, amount, amount_max, prepaid, status, assigned_to,
            reminder_minutes, reminder_source_id,
            json.dumps(reminder_original, ensure_ascii=False) if reminder_original is not None else None,
            json.dumps(details or {}, ensure_ascii=False))
    return row["id"] if row else None


async def get_order(order_id: int) -> dict | None:
    import json
    async with pool().acquire() as conn:
        d = row_to_dict(await conn.fetchrow("SELECT * FROM orders WHERE id = $1", order_id))
    if d:
        try:
            d["refs"] = json.loads(d.get("refs") or "[]")
        except Exception:
            d["refs"] = []
    return d


async def upsert_flowwow_order(order: dict) -> bool:
    async with pool().acquire() as conn:
        previous = await conn.fetchrow("SELECT status, price_kopecks FROM flowwow_orders WHERE id=$1", order["id"])
        await conn.execute("""
            INSERT INTO flowwow_orders (
                id, shop_id, status, delivery_date, time_from, time_to, delivery_type, address,
                client_name, phone, comment, card_text, photo_url, price_kopecks, items_json, assigned_to
            ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16)
            ON CONFLICT (id) DO UPDATE SET status=excluded.status, delivery_date=excluded.delivery_date,
                time_from=excluded.time_from, time_to=excluded.time_to, delivery_type=excluded.delivery_type,
                address=excluded.address, client_name=excluded.client_name, phone=excluded.phone,
                comment=excluded.comment, card_text=excluded.card_text, photo_url=excluded.photo_url,
                price_kopecks=excluded.price_kopecks, items_json=excluded.items_json,
                assigned_to=excluded.assigned_to, updated_at=now()
        """, order["id"], order.get("shop_id"), order["status"], order["delivery_date"],
            order.get("time_from") or "", order.get("time_to") or "", order.get("delivery_type") or "",
            order.get("address") or "", order["client_name"], order.get("phone") or "",
            order.get("comment") or "", order.get("card_text") or "", order.get("photo_url"),
            order.get("price_kopecks") or 0, order.get("items_json") or "[]", order.get("assigned_to"))
    return previous is None or previous["status"] != order["status"]


async def get_flowwow_demand_ids(order_ids: list[int]) -> dict[int, str]:
    """Persistent creation history; deleted remote documents keep their links."""
    if not order_ids:
        return {}
    async with pool().acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, ms_demand_id FROM flowwow_orders WHERE id = ANY($1::integer[]) AND ms_demand_id IS NOT NULL",
            order_ids)
    return {row["id"]: row["ms_demand_id"] for row in rows if row["ms_demand_id"]}


async def set_flowwow_demand_id(order_id: int, demand_id: str):
    async with pool().acquire() as conn:
        await conn.execute("UPDATE flowwow_orders SET ms_demand_id=$2 WHERE id=$1", order_id, demand_id)


async def get_flowwow_orders(date_from: str, date_to: str) -> list[dict]:
    async with pool().acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM flowwow_orders WHERE delivery_date >= $1 AND delivery_date <= $2 ORDER BY delivery_date, time_from",
            date_from, date_to)
    return [dict(r) for r in rows]


async def delete_order(order_id: int) -> bool:
    async with pool().acquire() as conn:
        return bool(await conn.fetchval("DELETE FROM orders WHERE id=$1 RETURNING id", order_id))


async def update_order(order_id: int, **kwargs):
    if not kwargs:
        return
    sets = ", ".join(f"{k} = ${i + 1}" for i, k in enumerate(kwargs))
    async with pool().acquire() as conn:
        return await conn.fetchval(f"UPDATE orders SET {sets} WHERE id = ${len(kwargs) + 1} RETURNING id",
                           *kwargs.values(), order_id)


async def confirm_new_order(order_id: int) -> bool:
    async with pool().acquire() as conn:
        return bool(await conn.fetchval(
            "UPDATE orders SET status='confirmed' WHERE id=$1 AND status='new' RETURNING id", order_id))


async def due_order_reminders(now: datetime) -> list[dict]:
    local = now.replace(tzinfo=None)
    async with pool().acquire() as conn:
        return [dict(row) for row in await conn.fetch("""
            SELECT *, date || ' ' || time || '/' || reminder_minutes::text AS reminder_key
            FROM orders WHERE reminder_minutes IS NOT NULL AND time != '' AND status NOT IN ('done','delivered')
              AND date BETWEEN $2 AND $3
              AND (date || ' ' || NULLIF(time, ''))::timestamp - make_interval(mins => reminder_minutes)
                <= $1::timestamp
              AND (date || ' ' || NULLIF(time, ''))::timestamp >= $1::timestamp - interval '15 minutes'
              AND reminder_sent_for IS DISTINCT FROM date || ' ' || time || '/' || reminder_minutes::text
        """, local, str((local-timedelta(days=1)).date()), str((local+timedelta(days=7)).date()))]


async def claim_order_reminder(order: dict) -> bool:
    async with pool().acquire() as conn:
        return bool(await conn.fetchval("""
            UPDATE orders SET reminder_sent_for = $2 WHERE id = $1 AND status NOT IN ('done','delivered')
               AND date || ' ' || time || '/' || reminder_minutes::text = $2
               AND reminder_sent_for IS DISTINCT FROM $2 RETURNING id
        """, order["id"], order["reminder_key"]))


async def release_order_reminder(order: dict):
    async with pool().acquire() as conn:
        await conn.execute("UPDATE orders SET reminder_sent_for = NULL WHERE id = $1 AND reminder_sent_for = $2",
                           order["id"], order["reminder_key"])


def task_move_limit(task: dict) -> int | None:
    import re
    if task.get("mandatory") and re.search(r"топ[\s‑–-]*18", task.get("title","").casefold()):
        return 0
    urgency = task.get("urgency")
    if not urgency:
        urgency = "today" if task.get("mandatory") or task.get("difficulty") == "hard" else (
            "window" if task.get("difficulty") == "light" else "important")
    return {"today": 0, "important": 1, "window": 3}.get(urgency, 1)


# ── Продажи и стата для премии ─────────────────────────────

SOLD_STATUSES = ("sold_studio", "sold_flowwow", "sold_discount")


async def get_sales_for_date(date_str: str) -> list:
    """Продажи за день: букеты и композиции с ценой и флористом."""
    async with pool().acquire() as conn:
        rows = await conn.fetch(
            "SELECT b.id, 'Букет' AS kind_name, u.id AS florist_id, u.name AS florist_name, "
            "COALESCE(b.sold_price, b.price) AS price "
            "FROM bouquets b JOIN users u ON b.florist_id = u.id "
            "WHERE b.sold_at LIKE $1 AND b.status = ANY($2) "
            "UNION ALL "
            "SELECT c.id, 'Композиция', u.id, u.name, COALESCE(c.sold_price, c.price) "
            "FROM compositions c JOIN users u ON c.florist_id = u.id "
            "WHERE c.sold_at LIKE $1 AND c.status = ANY($2) "
            "ORDER BY 5 DESC",
            f"{date_str}%", list(SOLD_STATUSES))
    return [dict(r) for r in rows]


async def get_shift_points(florist_id: int, year_month: str) -> list:
    """Daily totals from the same three sources as the monthly progress."""
    month = date.fromisoformat(year_month + "-01")
    async with pool().acquire() as conn:
        rows = await conn.fetch(f"""
            WITH credits AS (
                SELECT date AS day, ({_TASK_CREDIT}) AS pts FROM tasks
                WHERE assigned_to = $1 AND date LIKE $2
                UNION ALL
                SELECT left(created_at, 10), points FROM kaizen_ideas
                WHERE user_id = $1 AND status = 'accepted' AND created_at LIKE $2
                UNION ALL
                SELECT sale_day::text, points FROM moysklad_sales
                WHERE florist_id = $1 AND sale_day >= $3 AND sale_day < $3 + interval '1 month'
            )
            SELECT day AS date, SUM(pts) AS pts FROM credits WHERE pts != 0
            GROUP BY day ORDER BY day
        """, florist_id, f"{year_month}%", month)
    return [{"date": row["date"], "pts": float(row["pts"])} for row in rows]


async def moysklad_last_sync(month: date) -> datetime | None:
    async with pool().acquire() as conn:
        return await conn.fetchval("SELECT refreshed_at FROM moysklad_sales_sync WHERE month = $1", month)


async def replace_moysklad_sales(start: date, end: date, observed: datetime, rows: list[tuple]) -> None:
    async with pool().acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(1598794301)")
        current = await conn.fetchval("SELECT refreshed_at FROM moysklad_sales_sync WHERE month = $1", start)
        if current and current >= observed:
            return
        await conn.executemany("""
            INSERT INTO moysklad_sales
                (id, sale_day, moment, number, channel, amount_kopecks, points, minutes, florist_id, seen_at)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
            ON CONFLICT (id) DO UPDATE SET sale_day=excluded.sale_day, moment=excluded.moment,
                number=excluded.number, channel=COALESCE(excluded.channel,moysklad_sales.channel),
                amount_kopecks=excluded.amount_kopecks, points=excluded.points,
                minutes=excluded.minutes, florist_id=excluded.florist_id, seen_at=excluded.seen_at
                WHERE moysklad_sales.seen_at <= excluded.seen_at
        """, [(*row, observed) for row in rows])
        await conn.execute("""
            DELETE FROM moysklad_sales WHERE sale_day >= $1 AND sale_day < $2 AND seen_at <= $3
               AND NOT (id = ANY($4::uuid[]))
        """, start, end, observed, [row[0] for row in rows])
        await conn.execute("""
            INSERT INTO moysklad_sales_sync (month, refreshed_at) VALUES ($1,$2)
            ON CONFLICT (month) DO UPDATE SET refreshed_at=excluded.refreshed_at
        """, start, observed)


async def get_moysklad_sales_for_day(day: date, florist_id: int | None = None) -> list[dict]:
    async with pool().acquire() as conn:
        return [dict(row) for row in await conn.fetch("""
            SELECT s.*, u.name AS florist_name FROM moysklad_sales s
            LEFT JOIN users u ON u.id = s.florist_id AND u.active = 1
            WHERE s.sale_day = $1 AND ($2::integer IS NULL OR u.id = $2)
            ORDER BY s.moment, s.id
        """, day, florist_id)]


async def queue_task_assignment(task_id, employee_id):
    async with pool().acquire() as conn:
        await conn.execute(f"""
            INSERT INTO task_assignment_delivery(task_id, employee_id, task_date, delivery_kind)
            SELECT id,$2,date,CASE WHEN rollover_from IS NOT NULL OR first_transfer_from IS NOT NULL OR COALESCE(carried,0)>0
                THEN 'transfer' ELSE 'new' END FROM tasks WHERE id=$1 AND {active_task_sql()}
            ON CONFLICT(task_id) DO UPDATE SET employee_id=excluded.employee_id,
                task_date=excluded.task_date, delivery_kind=excluded.delivery_kind,
                requested_at=now(), delivered_at=NULL
        """, task_id, employee_id)


async def prepare_standard_assignments(day):
    """Repair today's missing recurring notices without resetting delivered/accepted tasks."""
    async with pool().acquire() as conn:
        result = await conn.execute(f"""
            INSERT INTO task_assignment_delivery(task_id,employee_id,task_date,delivery_kind)
            SELECT t.id,t.assigned_to,t.date,'new' FROM tasks t
            WHERE t.date=$1 AND t.template_id IS NOT NULL AND t.type IN ('custom','standard')
              AND t.assigned_to IS NOT NULL AND t.status='pending' AND t.ack_at IS NULL
              AND NOT t.rollover_missed AND COALESCE(t.carried,0)=0
              AND t.rollover_from IS NULL AND t.first_transfer_from IS NULL
              AND {active_task_sql('t')}
            ON CONFLICT(task_id) DO NOTHING
        """, day)
    return int(result.rsplit(' ', 1)[-1]) if isinstance(result, str) else 0


async def repair_top18_shift_assignment(day):
    """One owner-approved correction; later manual edits remain authoritative."""
    marker = 'top18_shift_assignment_20261223'
    names = ['топ18', 'top18']
    changed = []
    async with pool().acquire() as conn, conn.transaction():
        await conn.execute('SELECT pg_advisory_xact_lock(1598794304)')
        if await conn.fetchval('SELECT value FROM settings WHERE key=$1', marker):
            return []
        templates = await conn.fetch("""
            SELECT id FROM task_templates WHERE active=1
              AND regexp_replace(lower(title),'[^a-zа-я0-9]','','g')=ANY($1::text[])
        """, names)
        ids = [row['id'] for row in templates]
        rows = await conn.fetch("""
            SELECT id,date,assigned_to,assign_mode,rollover_from,first_transfer_from,carried FROM tasks
            WHERE (template_id=ANY($1::integer[]) OR
              regexp_replace(lower(title),'[^a-zа-я0-9]','','g')=ANY($2::text[]))
              AND date>=$3 AND status='pending' AND NOT rollover_missed
              AND type IN ('custom','standard')
        """, ids, names, day)
        roster = {}
        for date_str in {row['date'] for row in rows}:
            staff = await get_scheduled_florists(date_str)
            roster[date_str] = staff[0]['id'] if staff else None
        await conn.execute("UPDATE task_templates SET assign_mode='shift',assigned_to=NULL WHERE id=ANY($1::integer[])", ids)
        for row in rows:
            recipient = roster[row['date']]
            if row['assigned_to'] == recipient and row['assign_mode'] == 'shift':
                continue
            await conn.execute("""
                UPDATE tasks SET assign_mode='shift',assigned_to=$2,
                  ack_at=CASE WHEN assigned_to IS DISTINCT FROM $2 THEN NULL ELSE ack_at END,
                  sent_at=CASE WHEN assigned_to IS DISTINCT FROM $2 THEN NULL ELSE sent_at END,
                  snoozed_until=CASE WHEN assigned_to IS DISTINCT FROM $2 THEN NULL ELSE snoozed_until END
                WHERE id=$1 AND status='pending' AND NOT rollover_missed
            """, row['id'], recipient)
            if row['date'] == day and recipient and recipient != row['assigned_to']:
                delivery_kind = 'transfer' if (row.get('rollover_from') or row.get('first_transfer_from')
                                                or row.get('carried')) else 'new'
                await conn.execute("""
                    INSERT INTO task_assignment_delivery(task_id,employee_id,task_date,delivery_kind)
                    VALUES($1,$2,$3,$4) ON CONFLICT(task_id) DO UPDATE SET
                      employee_id=excluded.employee_id,task_date=excluded.task_date,
                      delivery_kind=excluded.delivery_kind,
                      requested_at=now(),delivered_at=NULL
                """, row['id'], recipient, day, delivery_kind)
            changed.append({'id':row['id'],'date':row['date'], 'old':row['assigned_to'],'new':recipient})
        await conn.execute('INSERT INTO settings(key,value) VALUES($1,$2)', marker,
                           json.dumps({'templates':ids,'changed':changed}, ensure_ascii=False))
    log.info('TOP18 shift assignment correction templates=%s changed=%s', ids, changed)
    return changed


async def prepare_transferred_assignments(day):
    """Recover every transfer path, including recurrence merges and restarts."""
    staff = await get_scheduled_florists(day)
    ids = [worker["id"] for worker in staff]
    if not ids:
        return 0
    sole = ids[0] if len(ids) == 1 else None
    async with pool().acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(1598794302)")
        rows = await conn.fetch(f"""
            WITH targets AS (
                UPDATE tasks t SET assigned_to=CASE WHEN t.assigned_to=ANY($2::integer[])
                    THEN t.assigned_to ELSE $3 END
                WHERE (t.assigned_to IS NULL OR EXISTS (
                    SELECT 1 FROM users u WHERE u.id=t.assigned_to AND u.role='florist'
                    AND lower(trim(u.name))<>'арсен')) AND t.date=$1 AND t.status='pending'
                    AND NOT t.rollover_missed AND {active_task_sql('t')}
                    AND (t.rollover_from IS NOT NULL OR t.first_transfer_from IS NOT NULL OR COALESCE(t.carried,0)>0)
                    AND (t.assigned_to=ANY($2::integer[]) OR $3::integer IS NOT NULL)
                RETURNING t.id,t.assigned_to,t.date
            )
            INSERT INTO task_assignment_delivery(task_id,employee_id,task_date,delivery_kind)
            SELECT id,assigned_to,date,'transfer' FROM targets WHERE true
            ON CONFLICT(task_id) DO UPDATE SET employee_id=excluded.employee_id,
                task_date=excluded.task_date, delivery_kind='transfer', requested_at=now(), delivered_at=NULL
            WHERE task_assignment_delivery.task_date IS DISTINCT FROM excluded.task_date
                OR task_assignment_delivery.employee_id<>excluded.employee_id
                OR task_assignment_delivery.delivery_kind<>'transfer'
            RETURNING task_id
        """, day, ids, sole)
        changed = [row["task_id"] for row in rows]
        if changed:
            await conn.execute("""
                UPDATE tasks SET ack_at=NULL,sent_at=NULL,snoozed_until=NULL
                WHERE id=ANY($1::integer[]) AND date=$2 AND status='pending'
            """, changed, day)
        return len(changed)


async def assignment_delivered_for_day(task_id, employee_id, day):
    async with pool().acquire() as conn:
        return bool(await conn.fetchval("""
            SELECT 1 FROM task_assignment_delivery WHERE task_id=$1 AND employee_id=$2
                AND task_date=$3 AND delivery_kind='transfer' AND delivered_at IS NOT NULL
        """, task_id, employee_id, day))


async def get_unacknowledged_task_alerts(date_str):
    async with pool().acquire() as conn:
        return [dict(row) for row in await conn.fetch(f"""
            SELECT t.*, q.delivered_at AS assignment_delivered_at
            FROM tasks t LEFT JOIN task_assignment_delivery q
                ON q.task_id=t.id AND q.employee_id=t.assigned_to
                    AND (q.task_date IS NULL OR q.task_date=t.date)
            WHERE (t.type IN ('custom','standard') OR q.delivery_kind='transfer') AND t.status='pending'
              AND {active_task_sql('t')}
              AND NOT t.rollover_missed AND t.ack_at IS NULL AND t.snoozed_until IS NULL
              AND (t.date=$1 AND t.sent_at IS NOT NULL OR t.date >= $1 AND q.delivered_at IS NOT NULL)
        """, date_str)]


async def task_repeat_progress(user_id, day, prefix):
    async with pool().acquire() as conn:
        return await conn.fetchrow("""
            SELECT count(*) AS repeats, max(created_at) AS last_repeat
            FROM shift_notifications WHERE user_id=$1 AND date=$2 AND kind LIKE $3
        """, user_id, day, prefix + "%")
