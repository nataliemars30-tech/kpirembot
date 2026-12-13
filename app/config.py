import os
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
PUBLIC_URL = os.environ.get("PUBLIC_URL", "http://localhost:8000").rstrip("/")
DATABASE_URL = os.environ.get("DATABASE_URL", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
TIMEZONE = os.environ.get("TIMEZONE", "Europe/Moscow")

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN не задан — добавьте его в переменные окружения")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL не задан — добавьте его в переменные окружения")

# Состояния диалога регистрации
REGISTER_NAME = 0
