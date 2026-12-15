"""Entry point for the director's test Mini App."""
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from app.bot.handlers import is_director
from app.config import PUBLIC_URL


async def open_test_app(update, context):
    chat, user = update.effective_chat, update.effective_user
    if not chat or not user or chat.type != "private" or chat.id != user.id:
        return
    if not await is_director(user.id):
        await update.effective_message.reply_text("Тестовый Mini App доступен директору.")
        return
    if not PUBLIC_URL.startswith("https://"):
        await update.effective_message.reply_text("Тестовый Mini App пока не настроен.")
        return
    await update.effective_message.reply_text(
        "В тестовом REN можно менять задачи и заказы и проверять прогресс на пробных данных. "
        "Изменения сохраняются в тесте. Для проверки сообщений в этом чате отправь /test_notifications.",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("Открыть тестовый Mini App", web_app=WebAppInfo(url=PUBLIC_URL + "/test/"))
        ]]),
    )
