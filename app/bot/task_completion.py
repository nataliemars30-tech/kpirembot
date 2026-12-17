"""Atomically complete tasks and queue their director notification."""
import logging
from datetime import datetime

from app import db
from app.bot import keyboards
from app.bot.message_style import notification, when
from app.utils import MSK

log = logging.getLogger(__name__)


async def complete(task, actor, *, photo=None, submitted=False, rating_buttons=False, notify=True):
    now = datetime.now(MSK)
    async with db.pool().acquire() as conn, conn.transaction():
        updated = await conn.fetchrow("""
            UPDATE tasks SET status=$2,submitted_at=$3,photo_file_id=COALESCE($4, photo_file_id)
            WHERE id=$1 AND NOT rollover_missed AND status=$5 AND date=$6
                AND status NOT IN ('done', 'submitted', 'rated', 'cancelled')
                AND assigned_to IS NOT DISTINCT FROM $7::integer
                AND ($4::text IS NOT NULL OR coalesce(require_photo,0)=0)
            RETURNING id,title,type
        """, task["id"], "submitted" if submitted else "done", now.isoformat(), photo,
            task["status"], task["date"], task["assigned_to"])
        if not updated:
            return False
        if notify:
            from app.kpi import TASK_LABELS
            await conn.execute("""
                INSERT INTO task_completion_delivery(task_id,title,actor_name,completed_at,photo_id,rating_buttons)
                VALUES($1,$2,$3,$4,$5,$6) ON CONFLICT(task_id) DO NOTHING
            """, updated["id"], updated["title"] or TASK_LABELS.get(updated["type"], "Задача"),
                actor["name"], now, photo, rating_buttons)
    return True


async def deliver(bot):
    director = await db.get_director()
    if not director or not director.get("telegram_id"):
        return
    async with db.pool().acquire() as conn, conn.transaction():
        rows = await conn.fetch("""
            SELECT * FROM task_completion_delivery
            WHERE delivered_at IS NULL AND retry_after <= now()
            ORDER BY completed_at LIMIT 10 FOR UPDATE SKIP LOCKED
        """)
        for row in rows:
            completed = row["completed_at"].astimezone(MSK)
            text = notification("✅ Задача выполнена", f"{row['actor_name']} · {row['title']}",
                                when(completed.date().isoformat(), completed.strftime("%H:%M")))
            markup = keyboards.rating_kb(row["task_id"]) if row["rating_buttons"] else None
            try:
                if row["photo_id"]:
                    message = await bot.send_photo(director["telegram_id"], photo=row["photo_id"],
                                                   caption=text, parse_mode="HTML", reply_markup=markup)
                else:
                    message = await bot.send_message(director["telegram_id"], text, parse_mode="HTML", reply_markup=markup)
            except Exception:
                log.exception("Task completion notification failed: %s", row["task_id"])
                await conn.execute("""
                    UPDATE task_completion_delivery SET retry_after=now()+interval '1 minute' WHERE task_id=$1
                """, row["task_id"])
            else:
                await conn.execute("UPDATE task_completion_delivery SET delivered_at=now() WHERE task_id=$1", row["task_id"])
                if row["rating_buttons"]:
                    await conn.execute("UPDATE tasks SET director_msg_id=$2 WHERE id=$1", row["task_id"], message.message_id)
