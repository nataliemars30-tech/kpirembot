"""Archive missed work and put one actionable copy on the next date."""
from datetime import date, timedelta

from app import db
from app.legacy_tasks import active_task_sql
from app.roster import name_key


async def roll_unfinished_tasks(current: date) -> int:
    yesterday = current - timedelta(days=1)
    # First activation processes the preceding day, not the historical archive.
    await db.set_setting_if_missing("rollover_start", yesterday.isoformat())
    start = await db.get_setting("rollover_start")
    schedules = await db.roster_for_range(date.fromisoformat(start), current + timedelta(days=31))
    work_days = [day for day, employees in sorted(schedules.items()) if employees]

    async with db.pool().acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(1598794302)")
        count = 0
        while True:
            rows = await conn.fetch(f"""
                SELECT id FROM tasks WHERE date >= $1 AND date < $2 AND NOT rollover_missed
                    AND {active_task_sql()}
                    AND status IN ('pending','in_hour','waiting_photo','waiting_reason','missed','no','missed_mandatory')
                ORDER BY date, id LIMIT 500
            """, start, current.isoformat())
            if not rows:
                break
            for row in rows:
                task = await conn.fetchrow(f"""
                    SELECT t.*, u.name, u.role FROM tasks t LEFT JOIN users u ON t.assigned_to=u.id
                    WHERE t.id=$1 AND NOT t.rollover_missed
                        AND {active_task_sql('t')}
                        AND t.status IN ('pending','in_hour','waiting_photo','waiting_reason','missed','no','missed_mandatory')
                    FOR UPDATE OF t
                """, row["id"])
                if not task:
                    continue
                next_day = (date.fromisoformat(task["date"]) + timedelta(days=1)).isoformat()
                original = task["assigned_to"]
                stays_with_owner = task["role"] == "director" or name_key(task["name"] or "") == "арсен"
                if not stays_with_owner:
                    next_day = next((day for day in work_days if day >= next_day), next_day)
                recipients = [worker["id"] for worker in schedules.get(next_day, [])]
                assignee = original if stays_with_owner or original in recipients else (
                    recipients[0] if len(recipients) == 1 else None
                )
                # Preserve a missed occurrence for reports, while the new card keeps its existing settings.
                existing_id = None
                if task.get("template_id"):
                    existing_id = await conn.fetchval(
                        "SELECT id FROM tasks WHERE template_id=$1 AND date=$2 AND NOT rollover_missed "
                        "AND status <> 'cancelled' "
                        "AND ($3='' OR COALESCE(NULLIF(recurrence_slot,''),scheduled_time,'')=$3) LIMIT 1",
                        task.get("template_id"), next_day, task.get('recurrence_slot') or '')
                    if existing_id:
                        await conn.execute(
                            "UPDATE tasks SET carried=COALESCE(carried,0)+1 WHERE id=$1", existing_id)
                if not existing_id:
                    await conn.execute("""
                    INSERT INTO tasks (
                        type,assigned_to,date,scheduled_time,title,created_by,difficulty,mandatory,require_photo,
                        kind,category,points,assign_mode,duration_min,visibility,carried,reminder_minutes,
                        attachment_id,urgency,card_color,duration_scored,comment,rollover_from,status,template_id,recurrence_slot
                    )
                    SELECT type,$2,$3,scheduled_time,title,created_by,difficulty,mandatory,require_photo,
                        kind,category,points,assign_mode,duration_min,visibility,COALESCE(carried,0)+1,reminder_minutes,
                        attachment_id,urgency,card_color,duration_scored,comment,id,'pending',template_id,recurrence_slot
                    FROM tasks WHERE id=$1 ON CONFLICT (rollover_from) DO NOTHING
                """, task["id"], assignee, next_day)
                await conn.execute("""
                    UPDATE tasks SET rollover_missed=true, rollover_penalty=1,
                        status=CASE WHEN mandatory=1 THEN 'missed_mandatory' ELSE 'missed' END
                    WHERE id=$1
                """, task["id"])
                count += 1
        return count
