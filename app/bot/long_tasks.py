"""One-time decision and carryover of a long task."""
from datetime import date, timedelta

from app import db
from app.roster import name_key


async def move(task_id, *, approved, expected_date, employee_id, request_required=False, requested_date=None):
    target = date.fromisoformat(requested_date) if requested_date else date.fromisoformat(expected_date) + timedelta(days=1)
    staff = await db.get_scheduled_florists(target.isoformat())
    async with db.pool().acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(1598794302)")
        task = await conn.fetchrow("""
            SELECT t.*,u.name,u.role FROM tasks t JOIN users u ON u.id=t.assigned_to
            WHERE t.id=$1 AND t.date=$2 AND assigned_to=$3 AND NOT rollover_missed
                AND status IN ('pending','in_hour') AND ($4 OR duration_min >= 120) FOR UPDATE OF t
        """, task_id, expected_date, employee_id, requested_date is not None)
        if not task:
            return False
        if request_required:
            decided = await conn.fetchval("""
                UPDATE task_transfer_requests SET decision='approved'
                WHERE task_id=$1 AND task_date=$2 AND employee_id=$3 AND decision IS NULL
                  AND requested_date IS NOT DISTINCT FROM $4
                RETURNING task_id
            """, task_id, expected_date, employee_id, requested_date)
            if not decided:
                return False
        ids = [worker["id"] for worker in staff]
        stays = task["role"] == "director" or name_key(task["name"]) == "арсен" or employee_id in ids
        recipient = employee_id if stays else (ids[0] if len(ids) == 1 else None)
        if approved:
            await conn.execute("""
                UPDATE tasks SET date=$2,assigned_to=$3,sent_at=NULL,ack_at=NULL,snoozed_until=NULL,status='pending'
                WHERE id=$1
            """, task_id, target.isoformat(), recipient)
        else:
            await conn.execute("""
                INSERT INTO tasks (
                    type,assigned_to,date,scheduled_time,title,created_by,difficulty,mandatory,require_photo,
                    kind,category,points,assign_mode,duration_min,visibility,carried,reminder_minutes,
                    attachment_id,urgency,card_color,duration_scored,comment,rollover_from,status
                )
                SELECT type,$2,$3,scheduled_time,title,created_by,difficulty,mandatory,require_photo,
                    kind,category,points,assign_mode,duration_min,visibility,carried,reminder_minutes,
                    attachment_id,urgency,card_color,duration_scored,comment,id,'pending'
                FROM tasks WHERE id=$1 ON CONFLICT (rollover_from) DO NOTHING
            """, task_id, recipient, target.isoformat())
            await conn.execute("""
                UPDATE tasks SET rollover_missed=true,
                  status=CASE WHEN mandatory=1 THEN 'missed_mandatory' ELSE 'missed' END
                WHERE id=$1
            """, task_id)
        return True
