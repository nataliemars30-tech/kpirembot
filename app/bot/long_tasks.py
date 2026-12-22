"""Shared transfer requests and one-time decisions for bot and Mini App."""
import json
from datetime import date, timedelta
from html import escape

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from app import db
from app.legacy_tasks import active_task_sql, is_builtin_task
from app.roster import name_key
from app.utils import today
from app.bot.message_style import notification, when


async def move(task_id, *, approved, expected_date, employee_id, request_required=False, requested_date=None, decided_by=None):
    target = date.fromisoformat(requested_date) if requested_date else date.fromisoformat(expected_date) + timedelta(days=1)
    if approved:
        staff = await db.get_scheduled_florists(target.isoformat())
        schedule = {}
    else:
        schedule = await db.roster_for_range(target, target + timedelta(days=31))
        staff = schedule.get(target.isoformat(), [])
    async with db.pool().acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(1598794302)")
        task = await conn.fetchrow(f"""
            SELECT t.*,u.name,u.role FROM tasks t JOIN users u ON u.id=t.assigned_to
            WHERE t.id=$1 AND t.date=$2 AND assigned_to=$3 AND NOT rollover_missed
                AND {active_task_sql('t')}
                AND status IN ('pending','in_hour') AND ($4 OR duration_min >= 120) FOR UPDATE OF t
        """, task_id, expected_date, employee_id, requested_date is not None)
        if not task:
            return False
        office = task["role"] == "director" or name_key(task["name"]) == "арсен"
        if not approved and not office:
            next_shift = next(((day, workers) for day, workers in sorted(schedule.items()) if workers), None)
            if next_shift:
                day, staff = next_shift
                target = date.fromisoformat(day)
        ids = [worker["id"] for worker in staff]
        stays = office or employee_id in ids
        recipient = employee_id if stays else (ids[0] if len(ids) == 1 else None)
        if requested_date and recipient is None:
            return False
        if request_required:
            decided = await conn.fetchval("""
                UPDATE task_transfer_requests SET decision='approved', decided_by=$5, decided_at=now(),
                  new_employee_id=$6, carried_at_decision=$7
                WHERE task_id=$1 AND task_date=$2 AND employee_id=$3 AND decision IS NULL
                  AND requested_date IS NOT DISTINCT FROM $4
                  AND (task_snapshot IS NULL OR task_snapshot=$8::jsonb)
                RETURNING task_id
            """, task_id, expected_date, employee_id, requested_date, decided_by, recipient, task.get("carried") or 0, snapshot(task))
            if not decided:
                return False
        if approved:
            if task.get("template_id"):
                existing = await conn.fetchval(
                    "SELECT id FROM tasks WHERE template_id=$1 AND date=$2 AND id<>$3 AND NOT rollover_missed "
                    "AND status <> 'cancelled' "
                    "AND ($4='' OR COALESCE(NULLIF(recurrence_slot,''),scheduled_time,'')=$4) LIMIT 1",
                    task.get("template_id"), target.isoformat(), task_id, task.get('recurrence_slot') or '')
                if existing:
                    await conn.execute(
                        "UPDATE tasks SET assigned_to=COALESCE($2, assigned_to), "
                        "carried=COALESCE(carried,0)+COALESCE($3,0)+1 WHERE id=$1",
                        existing, recipient, task.get("carried") or 0)
                    await conn.execute("""
                        UPDATE tasks SET rollover_missed=true, rollover_penalty=0,
                          status=CASE WHEN mandatory=1 THEN 'missed_mandatory' ELSE 'missed' END
                        WHERE id=$1
                    """, task_id)
                    return True
            if task.get('template_id') and task.get('recurrence_slot'):
                await conn.execute("""
                    INSERT INTO deleted_task_slots(template_id,date,slot) VALUES($1,$2,$3) ON CONFLICT DO NOTHING
                """, task['template_id'], task['date'], task['recurrence_slot'])
            await conn.execute("""
                UPDATE tasks SET date=$2,assigned_to=$3, first_transfer_from=COALESCE(first_transfer_from,date),sent_at=NULL,ack_at=NULL,snoozed_until=NULL,status='pending'
                WHERE id=$1
            """, task_id, target.isoformat(), recipient)
        else:
            if task.get("template_id"):
                existing = await conn.fetchval(
                    "SELECT id FROM tasks WHERE template_id=$1 AND date=$2 AND NOT rollover_missed "
                    "AND status <> 'cancelled' "
                    "AND ($3='' OR COALESCE(NULLIF(recurrence_slot,''),scheduled_time,'')=$3) LIMIT 1",
                    task.get("template_id"), target.isoformat(), task.get('recurrence_slot') or '')
                if existing:
                    await conn.execute(
                        "UPDATE tasks SET carried=COALESCE(carried,0)+1 WHERE id=$1", existing)
                    await conn.execute("""
                        UPDATE tasks SET rollover_missed=true, rollover_penalty=1,
                          status=CASE WHEN mandatory=1 THEN 'missed_mandatory' ELSE 'missed' END
                        WHERE id=$1
                    """, task_id)
                    return True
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
            """, task_id, recipient, target.isoformat())
            await conn.execute("""
                UPDATE tasks SET rollover_missed=true, rollover_penalty=1,
                  status=CASE WHEN mandatory=1 THEN 'missed_mandatory' ELSE 'missed' END
                WHERE id=$1
            """, task_id)
        return True


def snapshot(task):
    fields = ("title", "scheduled_time", "duration_min", "status", "require_photo", "assigned_to", "date")
    return json.dumps({field: task.get(field) for field in fields}, ensure_ascii=False)


class TransferError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


async def request_transfer(bot, task, employee, requested_date, reason):
    task_id = task["id"]
    if task["assigned_to"] != employee["id"]:
        raise TransferError(403, "Запросить перенос может только исполнитель")
    if is_builtin_task(task) or task["status"] not in ("pending", "in_hour") or task.get("rollover_missed") or task["date"] < today():
        raise TransferError(409, "Задача уже изменилась")
    try:
        requested = date.fromisoformat(requested_date)
        if requested.isoformat() <= max(task["date"], today()):
            raise ValueError()
    except (TypeError, ValueError):
        raise TransferError(422, "Выберите дату после текущего срока задачи")
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500:
        raise TransferError(422, "Укажите причину переноса, до 500 символов")
    director = await db.get_director() if bot is not None else None
    if not director or not director.get("telegram_id"):
        raise TransferError(503, "Директор сейчас недоступен для согласования")
    if director["id"] == employee["id"]:
        raise TransferError(403, "Для своей задачи используйте редактирование срока")
    async with db.pool().acquire() as conn, conn.transaction():
        current = await conn.fetchrow("SELECT * FROM tasks WHERE id=$1 FOR UPDATE", task_id)
        if (not current or is_builtin_task(current) or current["assigned_to"] != employee["id"] or current["date"] != task["date"]
                or current["status"] not in ("pending", "in_hour") or current["rollover_missed"]):
            raise TransferError(409, "Задача уже изменилась")
        saved = await conn.fetchval("""
            INSERT INTO task_transfer_requests(task_id,task_date,employee_id,requested_date,reason,task_snapshot)
            VALUES($1,$2,$3,$4,$5,$6::jsonb)
            ON CONFLICT(task_id) DO UPDATE SET task_date=excluded.task_date,
              employee_id=excluded.employee_id, requested_date=excluded.requested_date,
              reason=excluded.reason, task_snapshot=excluded.task_snapshot, decision=NULL, decided_by=NULL, decided_at=NULL,
              new_employee_id=NULL, carried_at_decision=NULL
            WHERE task_transfer_requests.task_date <> excluded.task_date
            RETURNING task_id
        """, task_id, task["date"], employee["id"], requested.isoformat(), reason.strip(), snapshot(current))
    if not saved:
        raise TransferError(409, "Запрос по этой задаче уже отправлен")
    suffix = f"{task_id}:{task['date']}"
    try:
        await bot.send_message(
            director["telegram_id"],
            notification("↪️ Запрос переноса", task["title"] or task["type"],
                         f"{escape(employee['name'])} · {when(task['date'], None)} → {when(requested.isoformat(), None)}\n"
                         f"{escape(reason.strip())}"),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("Разрешить", callback_data=f"longapprove:{suffix}"),
                InlineKeyboardButton("Отклонить", callback_data=f"longdecline:{suffix}"),
            ]]),
        )
    except Exception:
        async with db.pool().acquire() as conn:
            await conn.execute("""
                DELETE FROM task_transfer_requests WHERE task_id=$1 AND task_date=$2
                  AND employee_id=$3 AND decision IS NULL
            """, task_id, task["date"], employee["id"])
        raise TransferError(503, "Не удалось отправить запрос Директору")
