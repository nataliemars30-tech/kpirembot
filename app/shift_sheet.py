"""Synchronise confirmed shift facts to the dedicated Google Sheets tab."""
import json
import logging
import os
from urllib.parse import quote

import httpx

from app import db

log = logging.getLogger(__name__)
SHEET = "1bcLGnUd33LaHoNSuVAwed4kTCSjUhzwNSkcCGHZ7t7w"
TAB = "'Учёт смен и опозданий'"
LATES = {"light": "Тип 1", "heavy": "Тип 2", "medium": "Среднее", "no_show": "Критическое"}


async def sync_shift_sheet():
    config = os.getenv("REN_SHIFT_SHEETS_OAUTH_JSON") or os.getenv("REN_GOOGLE_OAUTH_JSON")
    if not config:
        return
    try:
        oauth = json.loads(config)
        async with db.pool().acquire() as conn:
            rows = await conn.fetch("""
                SELECT s.date,u.name,s.receipt_time,s.closed_at,s.late_type,s.overtime_minutes
                FROM shifts s JOIN users u ON u.id=s.user_id
                WHERE s.open_receipt_photo IS NOT NULL OR s.close_receipt_photo IS NOT NULL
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
            response = await client.get(f"{base}/values/{quote(TAB + '!A6:G', safe='')}", headers=headers)
            response.raise_for_status()
            existing = response.json().get("values", [])
            index = {(str(row[0]), str(row[1])): (number, row)
                     for number, row in enumerate(existing, 6) if len(row) >= 2 and row[0] and row[1]}
            offset = len(existing) + 6
            updates, additions = [], []
            for row in rows:
                key = (row["date"], row["name"])
                values = [*key, row["receipt_time"] or "", row["closed_at"] or "",
                          LATES.get(row["late_type"], ""), row["overtime_minutes"] or 0]
                if key in index:
                    number, previous = index[key]
                    if [str(value) for value in values] != [str(value) for value in previous[:6]]:
                        updates.append({"range": f"{TAB}!A{number}:F{number}", "values": [values]})
                else:
                    additions.append(values)
            if updates:
                response = await client.post(f"{base}/values:batchUpdate", headers=headers,
                                             json={"valueInputOption": "RAW", "data": updates})
                response.raise_for_status()
            if additions:
                target = quote(f"{TAB}!A{offset}:G", safe="")
                response = await client.post(f"{base}/values/{target}:append", headers=headers,
                                             params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
                                             json={"values": additions})
                response.raise_for_status()
    except (httpx.HTTPError, KeyError, ValueError):
        log.warning("Shift journal could not sync to Google Sheets", exc_info=False)
