"""Atomically complete tasks and queue their director notification."""
import logging
from datetime import datetime
from uuid import uuid4

from telegram import InputFile

from app import db
from app.legacy_tasks import active_task_sql, is_builtin_task
from app.bot import keyboards
from app.bot.message_style import notification, when
from app.utils import MSK, today

log = logging.getLogger(__name__)

# Temporarily paused by the owner; completion/photo delivery remains enabled.
TASK_RATINGS_ENABLED = False

DONE_STATUSES = ("done", "rated", "submitted", "ack")
COMPLETABLE_STATUSES = ("pending", "in_hour", "waiting_photo")
REPORT_EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}


def can_complete(task):
    return not is_builtin_task(task) and not task.get("rollover_missed") and (
        task["status"] in COMPLETABLE_STATUSES
        or (task["status"] == "missed" and task["date"] == today())
    )


async def change_open_status(task, status):
    if not can_complete(task):
        return False
    async with db.pool().acquire() as conn:
        return bool(await conn.fetchval(f"""
            UPDATE tasks SET status=$5
            WHERE id=$1 AND NOT rollover_missed AND status=$2 AND date=$3
              AND {active_task_sql()}
              AND assigned_to IS NOT DISTINCT FROM $4::integer
            RETURNING id
        """, task["id"], task["status"], task["date"], task["assigned_to"], status))


async def complete(task, actor, *, photo=None, report=None, submitted=False, rating_buttons=True, notify=True):
    if not can_complete(task):
        return False
    rating_buttons = bool(rating_buttons and TASK_RATINGS_ENABLED)
    now = datetime.now(MSK)
    report_id = uuid4() if report else None
    async with db.pool().acquire() as conn, conn.transaction():
        if report:
            await conn.execute("INSERT INTO task_attachments (id,media_type,content) VALUES ($1,$2,$3)",
                               report_id, *report)
        updated = await conn.fetchrow(f"""
            UPDATE tasks SET status=$2,submitted_at=$3,photo_file_id=COALESCE($4, photo_file_id),
                             report_attachment_id=COALESCE($8,report_attachment_id)
            WHERE id=$1 AND NOT rollover_missed AND status=$5 AND date=$6
                AND {active_task_sql()}
                AND assigned_to IS NOT DISTINCT FROM $7::integer
                AND ($4::text IS NOT NULL OR $8::uuid IS NOT NULL OR coalesce(require_photo,0)=0)
                AND ($8::uuid IS NULL OR coalesce(require_photo,0)<>0)
            RETURNING id,title,type
        """, task["id"], "submitted" if submitted else "done", now.isoformat(), photo,
            task["status"], task["date"], task["assigned_to"], report_id)
        if not updated:
            if report_id:
                await conn.execute("DELETE FROM task_attachments WHERE id=$1", report_id)
            return False
        if notify:
            from app.kpi import TASK_LABELS
            await conn.execute("""
                INSERT INTO task_completion_delivery(task_id,title,actor_name,completed_at,photo_id,rating_buttons,report_attachment_id)
                VALUES($1,$2,$3,$4,$5,$6,$7) ON CONFLICT(task_id) DO NOTHING
            """, updated["id"], updated["title"] or TASK_LABELS.get(updated["type"], "Задача"),
                actor["name"], now, photo, rating_buttons, report_id)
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
            markup = keyboards.rating_kb(row["task_id"]) if TASK_RATINGS_ENABLED and row["rating_buttons"] else None
            if markup:
                text += "\nОцените выполнение задачи."
            try:
                if row["photo_id"]:
                    message = await bot.send_photo(director["telegram_id"], photo=row["photo_id"],
                                                   caption=text, parse_mode="HTML", reply_markup=markup)
                elif row.get("report_attachment_id"):
                    attachment = await conn.fetchrow(
                        "SELECT media_type,content FROM task_attachments WHERE id=$1", row["report_attachment_id"])
                    extension = REPORT_EXTENSIONS[attachment["media_type"]]
                    document = InputFile(attachment["content"], filename=f"photo.{extension}")
                    message = await bot.send_document(director["telegram_id"], document=document,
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
                log.info("Task completion delivered: task=%s rating_buttons=%s", row["task_id"], bool(markup))
                if markup:
                    await conn.execute("UPDATE tasks SET director_msg_id=$2 WHERE id=$1", row["task_id"], message.message_id)
