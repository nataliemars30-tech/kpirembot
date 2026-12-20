"""Reminder policy for scheduled custom tasks and standards."""
import json
from datetime import datetime, timedelta

from app.utils import MSK

LIMIT = 10
REMINDER_INTERVAL = timedelta(minutes=15)


def reminder_state(task):
    value = task.get("reminder_state")
    return json.loads(value) if value else {}


def _when(now, delay):
    return (now + delay).isoformat(timespec="seconds")


def snooze_choices(task):
    state = reminder_state(task)
    if state.get("phase") in ("snoozed", "working") or state.get("snooze_count", 0) >= 2:
        return ()
    budget = 30 if (task.get("duration_min") or 30) <= 30 else 60
    spent = state.get("snooze_minutes", 0)
    return tuple(minutes for minutes in (15, 30) if spent + minutes <= budget)


def answer_reminder(task, action, now, minutes=None):
    state = reminder_state(task)
    if action == "snooze":
        if minutes not in snooze_choices(task):
            return None
        due = now + timedelta(minutes=minutes)
        if due.date() != now.date():
            return None
        return {**state, "phase": "snoozed", "due": due.isoformat(timespec="seconds"),
                "count": 0, "last_snooze": minutes, "snooze_count": state.get("snooze_count", 0) + 1,
                "snooze_minutes": state.get("snooze_minutes", 0) + minutes}
    if action == "work":
        if state.get("started_at"):
            return None
        delay = timedelta(minutes=max(1, task.get("duration_min") or 30))
        return {**state, "phase": "working", "due": _when(now, delay), "count": 0,
                "started_at": now.isoformat(timespec="seconds")}
    if action == "ack":
        return {**state, "phase": "paused", "due": None}
    return None


def next_delivery(task, now):
    """Return a message kind and its next persisted state, or no delivery."""
    state = reminder_state(task)
    if not state:
        if task.get("ack_at"):
            return None
        if sent := task.get("sent_at"):
            try:
                first = datetime.fromisoformat(sent)
                if first.tzinfo is None:
                    first = MSK.localize(first)
            except ValueError:
                first = now - REMINDER_INTERVAL
            state = {"phase": "waiting", "count": 1, "due": _when(first, REMINDER_INTERVAL)}
        else:
            return "initial", {"phase": "waiting", "count": 1, "due": _when(now, REMINDER_INTERVAL)}
    if not state.get("due") or datetime.fromisoformat(state["due"]) > now:
        return None
    phase = state["phase"]
    if phase == "waiting" and state["count"] >= LIMIT:
        kind = "stop" if state.get("alerted") else "director"
        return kind, {**state, "phase": "escalated", "due": None, "alerted": True}
    kind = {"snoozed": "snoozed", "working": "work_finished"}.get(phase, "retry")
    return kind, {**state, "phase": "waiting", "count": state.get("count", 0) + 1,
                  "due": _when(now, REMINDER_INTERVAL)}
