"""Repair one verified open task assignment; dry-run unless explicitly applied.

Run only from an authorized operator environment. Verify both profile IDs
and the target Telegram ID from approved staff records, never from a name alone.
This does not merge accounts, change history, close tasks or send messages.
"""
import argparse
import asyncio
import json

import asyncpg

from app import db
from app.bot.task_completion import can_complete
from app.roster import NAMES, name_key
from app.utils import today


async def repair_task_owner(conn, task_id, old_id, new_id, telegram_id, *, apply=False):
    if old_id == new_id:
        raise ValueError("Исходный и целевой профили одинаковые.")
    async with conn.transaction(readonly=not apply):
        if apply:
            await conn.execute("SELECT pg_advisory_xact_lock(1598794317)")
        profiles = await conn.fetch(
            "SELECT id, name, role, active, telegram_id FROM users WHERE id=ANY($1::int[]) ORDER BY id"
            + (" FOR UPDATE" if apply else ""), [old_id, new_id])
        by_id = {p["id"]: p for p in profiles}
        old, new = by_id.get(old_id), by_id.get(new_id)
        if not old or not new or old["role"] != "florist" or new["role"] != "florist":
            raise ValueError("Оба профиля должны принадлежать сотруднику с ролью флориста.")
        if not new["active"] or new["telegram_id"] != telegram_id:
            raise ValueError("Целевой активный профиль не соответствует подтверждённому Telegram.")
        name = NAMES.get(name_key(old["name"]))
        if name not in ("Аня", "Кристина") or NAMES.get(name_key(new["name"])) != name:
            raise ValueError("Профили не соответствуют одному сменному сотруднику.")
        task = await conn.fetchrow(
            "SELECT id, title, date, assigned_to, status, rollover_missed FROM tasks WHERE id=$1"
            + (" FOR UPDATE" if apply else ""), task_id)
        if not task or task["date"] != today() or task["assigned_to"] != old_id or not can_complete(dict(task)):
            raise ValueError("Задача не является доступной к завершению задачей этого профиля на сегодня.")
        if apply:
            await conn.execute("UPDATE tasks SET assigned_to=$1 WHERE id=$2", new_id, task_id)
        return {"task": task_id, "title": task["title"], "date": task["date"],
                "from_profile": old_id, "to_profile": new_id, "applied": apply}


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", required=True, type=int)
    parser.add_argument("--from-profile", required=True, type=int)
    parser.add_argument("--to-profile", required=True, type=int)
    parser.add_argument("--verified-telegram", required=True, type=int)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    connection = await asyncpg.connect(**db.connection_options())
    try:
        result = await repair_task_owner(connection, args.task, args.from_profile,
                                         args.to_profile, args.verified_telegram, apply=args.apply)
        print(json.dumps(result, ensure_ascii=False))
    finally:
        await connection.close()


if __name__ == "__main__":
    asyncio.run(main())
