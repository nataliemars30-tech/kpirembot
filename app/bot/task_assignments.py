"""Transfer acceptance belongs to the target day and the opened scheduled shift."""
from app import db
from app.roster import name_key
from app.utils import today
from app.bot import shifts


def is_transferred(task):
    return bool(task.get("rollover_from") or task.get("first_transfer_from") or task.get("carried"))


def is_shift_employee(worker):
    return worker.get("role") == "florist" and name_key(worker.get("name") or "") != "арсен"


async def transfer_ready(task, worker):
    if not is_transferred(task) or not is_shift_employee(worker):
        return True
    if task["date"] != today() or not await shifts.on_duty(worker, task["date"]):
        return False
    shift = await db.get_shift(worker["id"], task["date"])
    return bool(shift and shift.get("open_receipt_photo") and not shift.get("closed_at"))


async def regular_reminder_ready(task, worker):
    if not is_transferred(task) or not is_shift_employee(worker):
        return True
    if task.get("status") == "in_hour":
        # Starting work in Mini App is also an explicit response on the new day.
        return await transfer_ready(task, worker)
    return (bool(task.get("ack_at")) and await transfer_ready(task, worker)
            and await db.assignment_delivered_for_day(task["id"], worker["id"], task["date"]))
