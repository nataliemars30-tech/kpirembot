"""Management access is bound to an approved Telegram account, never a display name."""
from app import db
from app.roster import name_key


async def is_manager(employee):
    if not employee or not employee.get("active", True):
        return False
    if employee["role"] == "director":
        return True
    if not employee.get("telegram_id") or name_key(employee.get("name") or "") != "арсен":
        return False
    trusted = await db.get_setting("arsen_manager_telegram_id")
    return bool(trusted and str(employee.get("telegram_id")) == str(trusted))
