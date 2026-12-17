"""Точка входа: Telegram-бот (polling) + FastAPI (Mini App) + планировщик в одном процессе."""
import asyncio
import logging
import os

from telegram import Update
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          MessageHandler, filters)

logging.basicConfig(format="%(asctime)s [%(levelname)s] %(name)s: %(message)s", level=logging.INFO)
log = logging.getLogger(__name__)


def build_bot_app() -> Application:
    from app import db
    from app.bot import handlers as h
    from app.bot import notification_pilot
    from app.bot.test_workspace import open_test_app
    from app.bot import shifts
    from app.config import BOT_TOKEN

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", h.start))
    app.add_handler(CommandHandler("florist", h.cmd_florist_profile))
    app.add_handler(CommandHandler("test_florist", h.cmd_test_florist))
    app.add_handler(CallbackQueryHandler(notification_pilot.callback, pattern=r"^renpilot:[0-9a-f]{8}:(15|30|work|done)$"))
    app.add_handler(CommandHandler("test_app", open_test_app))
    app.add_handler(CommandHandler("test_notifications", notification_pilot.start))
    app.add_handler(CommandHandler("stop_test_notifications", notification_pilot.stop))
    app.add_handler(CallbackQueryHandler(h.callback_handler))
    app.add_handler(CommandHandler("arsen", h.cmd_bind_arsen))
    app.add_handler(CommandHandler("myid", h.cmd_myid))
    app.add_handler(CommandHandler("otkryt", h.cmd_otkryt))
    app.add_handler(CommandHandler("zakryt", h.cmd_zakryt))
    app.add_handler(CommandHandler("zadacha", h.cmd_new_task))
    app.add_handler(CommandHandler("ideya", h.cmd_ideya))
    app.add_handler(CommandHandler("seed_demo", h.cmd_seed_demo))
    app.add_handler(CommandHandler("clear_demo", h.cmd_clear_demo))
    app.add_handler(CommandHandler("zadachi", h.cmd_view_tasks))
    app.add_handler(CommandHandler("zakazy", h.cmd_view_orders))
    app.add_handler(CommandHandler("buket", h.cmd_buket))
    app.add_handler(CommandHandler("vitrina", h.cmd_vitrina))
    app.add_handler(CommandHandler("kompoziciya", h.cmd_kompoziciya))
    app.add_handler(CommandHandler("kompozicii", h.cmd_vitrina_kompozicii))
    app.add_handler(CommandHandler("moy_kpi", h.cmd_my_kpi))
    app.add_handler(CommandHandler("vitrina_bukety", h.cmd_manual_vitrina_bukety))
    app.add_handler(CommandHandler("vitrina_komp", h.cmd_manual_vitrina_komp))
    app.add_handler(CommandHandler("flowwow_otchet", h.cmd_manual_flowwow))
    app.add_handler(CommandHandler("otchet", h.cmd_report))
    app.add_handler(CommandHandler("chasy", h.cmd_chasy))
    app.add_handler(CommandHandler("kpi", h.cmd_kpi))
    app.add_handler(CommandHandler("prodazhi", h.cmd_sales))
    app.add_handler(CommandHandler("nastroyki", h.cmd_settings))
    app.add_handler(CommandHandler("pravila", h.cmd_pravila))
    app.add_handler(CommandHandler("reset_users", h.cmd_reset_users))
    app.add_handler(CommandHandler("reset_tasks", h.cmd_reset_tasks))
    app.add_handler(CommandHandler("debug", h.cmd_debug))
    app.add_handler(CommandHandler("test_smena", h.cmd_test_smena))
    app.add_handler(CommandHandler("test_alert", h.cmd_test_alert))
    app.add_handler(CommandHandler("test_vitrina", h.cmd_test_vitrina))
    app.add_handler(CommandHandler("test_komp", h.cmd_test_komp))
    app.add_handler(CommandHandler("test_flowwow", h.cmd_test_flowwow))
    app.add_handler(CommandHandler("test_reminder", h.cmd_test_reminder))
    app.add_handler(MessageHandler(filters.Regex(r"^Открыть смену$"), shifts.start_open))
    app.add_handler(MessageHandler(filters.Regex(r"^Закрыть смену$"), shifts.start_close))
    app.add_handler(MessageHandler(filters.Regex(r"^Фото отправлены$"), shifts.finish_photos))
    app.add_handler(MessageHandler(filters.PHOTO, h.photo_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, h.text_handler))

    async def post_init(application: Application):
        from app.bot.handlers import set_user_commands
        from app.standards import generate_for_date
        from app.utils import today as _today
        n = await generate_for_date(_today())
        if n:
            log.info(f"[standards] при старте создано {n} задач")
        for f in await db.get_florists():
            await set_user_commands(application.bot, f["telegram_id"], "florist")
        director = await db.get_director()
        if director:
            await set_user_commands(application.bot, director["telegram_id"], "director")

    app.post_init = post_init
    return app


async def main():
    from app import db
    await db.init_pool()
    await db.init_db()

    from app.roster_sync import sync_roster, roster_refresh_loop
    from app.task_rollover import roll_unfinished_tasks
    from app.utils import MSK
    from datetime import datetime
    await sync_roster()
    current = datetime.now(MSK)
    if (current.hour, current.minute) >= (0, 5):
        await roll_unfinished_tasks(current.date())
    roster_worker = asyncio.create_task(roster_refresh_loop())

    bot_app = build_bot_app()

    from app.bot.scheduler import setup_scheduler
    scheduler_setup = setup_scheduler(bot_app)
    await bot_app.initialize()
    await bot_app.start()
    await bot_app.updater.start_polling(allowed_updates=Update.ALL_TYPES)
    await scheduler_setup.start()
    log.info("Bot polling started")

    import uvicorn
    from app.web.api import create_app
    web_app = create_app(bot_app)
    port = int(os.environ.get("PORT", 8000))
    config = uvicorn.Config(web_app, host="0.0.0.0", port=port, log_level="info")
    server = uvicorn.Server(config)
    log.info(f"Web server starting on port {port}")

    try:
        await server.serve()
    finally:
        roster_worker.cancel()
        await asyncio.gather(roster_worker, return_exceptions=True)
        await bot_app.updater.stop()
        await bot_app.stop()
        await bot_app.shutdown()
        scheduler_setup.scheduler.shutdown(wait=False)


if __name__ == "__main__":
    asyncio.run(main())
