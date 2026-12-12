"""Проверка подлинности Telegram Mini App (WebApp) по initData."""
import hashlib
import hmac
import json
import urllib.parse
from dataclasses import dataclass

from app.config import BOT_TOKEN


@dataclass
class WebAppUser:
    id: int
    first_name: str = ""
    last_name: str = ""
    username: str = ""
    language_code: str = ""


def validate_init_data(init_data: str) -> WebAppUser | None:
    """Валидирует подпись initData и возвращает пользователя. None — если подпись неверна."""
    try:
        parsed = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
    except Exception:
        return None
    received_hash = parsed.pop("hash", None)
    if not received_hash:
        return None

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calculated = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated, received_hash):
        return None

    user_json = parsed.get("user")
    if not user_json:
        return None
    try:
        u = json.loads(user_json)
    except json.JSONDecodeError:
        return None
    return WebAppUser(
        id=int(u["id"]),
        first_name=u.get("first_name", ""),
        last_name=u.get("last_name", ""),
        username=u.get("username", ""),
        language_code=u.get("language_code", ""),
    )
