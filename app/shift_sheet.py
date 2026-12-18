"""Synchronise confirmed shift facts to the dedicated Google Sheets tab."""
import asyncio
import json
import logging
import os
from datetime import time
from urllib.parse import quote

import httpx

from app import db

log = logging.getLogger(__name__)
SHEET = "1bcLGnUd33LaHoNSuVAwed4kTCSjUhzwNSkcCGHZ7t7w"
TAB = "'Учёт смен и опозданий'"
LATES = {"light": "Тип 1", "heavy": "Тип 2", "medium": "Среднее", "no_show": "Критическое"}


_sync_lock = asyncio.Lock()


def warn_missing_google_access():
    roster = os.getenv("REN_GOOGLE_OAUTH_JSON")
    journal = os.getenv("REN_SHIFT_SHEETS_OAUTH_JSON") or roster
    if not roster:
        log.warning("Google roster access is not configured: set REN_GOOGLE_OAUTH_JSON.")
    if not journal:
        log.warning("Google shift journal access is not configured: set REN_SHIFT_SHEETS_OAUTH_JSON.")



def shift_values(row):
    opened = row["receipt_time"] or ""
    late_type = row["late_type"]
    late_minutes = ""
    if opened:
        clock = time.fromisoformat(opened)
        late_minutes = row.get("late_minutes")
        if late_minutes is None:
            late_minutes = max(0, clock.hour * 60 + clock.minute - 600) if late_type else 0
    closed = row["report_step"] == "done"
    return [
        row["date"], row["name"], opened, late_minutes,
        (row["closed_at"] or "") if closed else "",
        LATES.get(late_type, late_type or "Нет") if opened else "",
        (row["overtime_minutes"] or 0) if closed else "",
    ]


async def sync_shift_sheet():
    async with _sync_lock:
        await _sync_shift_sheet()


async def _sync_shift_sheet():
    config = os.getenv("REN_SHIFT_SHEETS_OAUTH_JSON") or os.getenv("REN_GOOGLE_OAUTH_JSON")
    if not config:
        return
    try:
        oauth = json.loads(config)
        async with db.pool().acquire() as conn:
            rows = await conn.fetch("""
                SELECT s.date,u.name,s.receipt_time,s.closed_at,s.late_type,s.late_minutes,s.overtime_minutes,s.report_step
                FROM shifts s JOIN users u ON u.id=s.user_id
                WHERE s.open_receipt_photo IS NOT NULL OR (s.close_receipt_photo IS NOT NULL AND s.report_step = 'done')
                ORDER BY s.date,u.name
            """)
        if not rows:
            return
        async with httpx.AsyncClient(timeout=20) as client:
            token = await client.post("https://oauth2.googleapis.com/token", data={
                "grant_type": "refresh_token", "client_id": oauth["client_id"],
                "client_secret": oauth["client_secret"], "refresh_token": oauth["refresh_token"],
            })
            token.raise_for_status()
            headers = {"Authorization": f"Bearer {token.json()['access_token']}"}
            base = f"https://sheets.googleapis.com/v4/spreadsheets/{SHEET}"
            response = await client.get(f"{base}/values/{quote(TAB + '!B6:H', safe='')}", headers=headers)
            response.raise_for_status()
            existing = response.json().get("values", [])
            index = {(str(row[0]), str(row[1])): (number, row)
                     for number, row in enumerate(existing, 6) if len(row) >= 2 and row[0] and row[1]}
            updates, additions = [], []
            for row in rows:
                key = (row["date"], row["name"])
                values = shift_values(row)
                if key in index:
                    number, previous = index[key]
                    if [str(value) for value in values] != [str(value) for value in (previous + [""] * 7)[:7]]:
                        updates.append({"range": f"{TAB}!B{number}:H{number}", "values": [values]})
                else:
                    additions.append(values)
            if updates:
                response = await client.post(f"{base}/values:batchUpdate", headers=headers,
                                             json={"valueInputOption": "RAW", "data": updates})
                response.raise_for_status()
            if additions:
                target = quote(f"{TAB}!B5:H", safe="")
                response = await client.post(f"{base}/values/{target}:append", headers=headers,
                                             params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
                                             json={"values": additions})
                response.raise_for_status()
    except httpx.HTTPStatusError as error:
        log.warning("Shift journal Google API rejected request: HTTP %s (%s)",
                    error.response.status_code, error.request.url.host)
    except (httpx.HTTPError, KeyError, ValueError):
        log.warning("Shift journal could not sync to Google Sheets", exc_info=False)
