"""Общие helpers: время по МСК, форматирование."""
from datetime import datetime

import pytz

MSK = pytz.timezone("Europe/Moscow")


def today() -> str:
    return datetime.now(MSK).date().isoformat()


def now_iso() -> str:
    return datetime.now(MSK).strftime("%Y-%m-%d %H:%M:%S")


def now_time() -> str:
    return datetime.now(MSK).strftime("%H:%M")


def year_month() -> str:
    return datetime.now(MSK).strftime("%Y-%m")


def time_diff_minutes(start_str: str, end_str: str) -> int | None:
    try:
        sh, sm = map(int, start_str.split(":"))
        eh, em = map(int, end_str.split(":"))
    except Exception:
        return None
    diff = (eh * 60 + em) - (sh * 60 + sm)
    if diff < 0:
        diff += 24 * 60
    return diff


def fmt_minutes(minutes: int) -> str:
    h, m = divmod(minutes, 60)
    return f"{h}ч {m}мин" if m else f"{h}ч"


def fmt_money(amount: int) -> str:
    return f"{amount:,} ₽".replace(",", " ")
