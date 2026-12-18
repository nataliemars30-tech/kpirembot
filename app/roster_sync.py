"""Read-only synchronization from the private «График REN» workbook."""
import asyncio
import json
import logging
import os
from datetime import date, timedelta
from urllib.parse import quote

import httpx

from app import db
from app.roster import NAMES, name_key
from app.utils import today

log = logging.getLogger(__name__)
SPREADSHEET = "1tEgwTU_nnGkoN8WCZ2KPH8fUWGTjxaN5WTjl2UUDrNA"
MONTHS = "Январь Февраль Март Апрель Май Июнь Июль Август Сентябрь Октябрь Ноябрь Декабрь".split()
WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")


def parse_month(rows, month):
    if len(rows) < 3:
        raise ValueError("The roster has no employee rows")
    days = {}
    for index, value in enumerate(rows[1][1:], 1):
        try:
            day = month.replace(day=int(value))
        except (ValueError, TypeError):
            continue
        weekday_ok = index < len(rows[0]) and str(rows[0][index]).strip().casefold() == WEEKDAYS[day.weekday()]
        if not weekday_ok:
            log.warning("Roster weekday mismatch on %s (col %s)", day, index)
        names = set()
        for row in rows[2:]:
            name = NAMES.get(name_key(str(row[0]))) if row else None
            mark = str(row[index]).strip().casefold() if (name in ("Аня", "Кристина") and len(row) > index) else ""
            if mark in ("x", "х", "+", "1", "да", "смена"):
                names.add(name)
        days[day] = sorted(names)
    if not days:
        raise ValueError("No dates in the roster")
    return days


async def sync_roster():
    settings = os.getenv("REN_GOOGLE_OAUTH_JSON")
    if not settings:
        return
    try:
        credentials = json.loads(settings)
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post("https://oauth2.googleapis.com/token", data={
                "grant_type": "refresh_token",
                "client_id": credentials["client_id"],
                "client_secret": credentials["client_secret"],
                "refresh_token": credentials["refresh_token"],
            })
            response.raise_for_status()
            headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
            first = date.fromisoformat(today()).replace(day=1)
            for month in (first, (first + timedelta(days=32)).replace(day=1)):
                target = quote(f"'{MONTHS[month.month-1]}'!A1:AF8", safe="")
                payload = await client.get(f"https://sheets.googleapis.com/v4/spreadsheets/{SPREADSHEET}/values/{target}",
                                           headers=headers)
                if payload.status_code == 400:
                    continue
                payload.raise_for_status()
                try:
                    days = parse_month(payload.json().get("values", []), month)
                except ValueError:
                    log.warning("Skipped invalid Google roster month %s", month)
                    continue
                await db.save_roster_days(days)
    except httpx.HTTPStatusError as error:
        log.warning("Google roster refresh rejected: HTTP %s (%s). Using the last verified roster.",
                    error.response.status_code, error.request.url.host)
    except (ValueError, KeyError, httpx.HTTPError):
        log.warning("Google roster refresh failed. Using the last verified roster.")


async def roster_refresh_loop():
    while True:
        await asyncio.sleep(300)
        await sync_roster()
