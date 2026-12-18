"""Reply-keyboard flow for creating a task in the shared task table."""
import re
from html import escape

from telegram import ReplyKeyboardMarkup

from app import db
from app.bot import shifts
from app.utils import today

DRAFT = "florist_task_draft"
TEMPLATES = (("Холодильник / Витрина", "Поставка / Заготовки"),
             ("Уборка / Хозчасть", "Своя задача"))
TITLES = {
    "Холодильник / Витрина": ("Проверить холодильник", "Обновить витрину"),
    "Поставка / Заготовки": ("Принять поставку", "Подготовить заготовки"),
    "Уборка / Хозчасть": ("Убрать рабочее место", "Проверить расходники"),
}
CANCEL = "Отмена"


async def prompt(message, text, rows):
    await message.reply_text(text, parse_mode="HTML",
                             reply_markup=ReplyKeyboardMarkup([*rows, [CANCEL]], resize_keyboard=True))


async def start(update, ctx, user):
    if user["role"] != "florist" or not await shifts.on_duty(user, today()):
        await update.message.reply_text("Задачу можно добавить в свой рабочий день.", parse_mode="HTML")
        return
    ctx.user_data[DRAFT] = {"step": "type", "day": today()}
    await prompt(update.message, "Выбери категорию задачи.", list(TEMPLATES))


async def advance(update, ctx, user, text):
    draft = ctx.user_data[DRAFT]
    message = update.message
    if text == CANCEL or draft["day"] != today():
        ctx.user_data.pop(DRAFT, None)
        await message.reply_text("Добавление задачи отменено.", parse_mode="HTML", reply_markup=shifts.keyboard())
        return
    step = draft["step"]
    if step == "type":
        if text in TITLES:
            draft.update(step="template", category=text)
            return await prompt(message, "Выбери шаблон.", [TITLES[text]])
        if text == "Своя задача":
            draft.update(step="title", category="общее")
            return await prompt(message, "Напиши короткое название задачи.", [])
        return await prompt(message, "Выбери категорию задачи.", list(TEMPLATES))
    if step in ("title", "template"):
        if step == "template" and text not in TITLES[draft["category"]]:
            return await prompt(message, "Выбери шаблон.", [TITLES[draft["category"]]])
        if not text or len(text) > 160 or "\n" in text:
            return await prompt(message, "Напиши название в одну строку, до 160 символов.", [])
        draft.update(step="target", title=text)
        return await prompt(message, "Кому назначить задачу?", [["Себе", "В смену"]])
    if step == "target":
        if text not in ("Себе", "В смену"):
            return await prompt(message, "Кому назначить задачу?", [["Себе", "В смену"]])
        draft.update(step="mark", mode="shift" if text == "В смену" else "fixed")
        return await prompt(message, "Выбери пометку.", [["Обычная", "База"]])
    if step == "mark":
        if text not in ("Обычная", "База"):
            return await prompt(message, "Выбери пометку.", [["Обычная", "База"]])
        draft.update(step="time", mandatory=text == "База")
        return await prompt(message, "Выбери время, напиши ЧЧ:ММ или пропусти.",
                            [["12:00", "15:00", "18:00"], ["Пропустить"]])
    if text != "Пропустить" and not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", text):
        return await prompt(message, "Укажи время в формате ЧЧ:ММ или пропусти.", [["Пропустить"]])
    day = draft["day"]
    if user["role"] != "florist" or not await shifts.on_duty(user, day):
        ctx.user_data.pop(DRAFT, None)
        await message.reply_text("Задачу можно добавить в свой рабочий день.",
                                 parse_mode="HTML", reply_markup=shifts.keyboard())
        return
    target = user["id"]
    if draft["mode"] == "shift":
        roster = await db.get_scheduled_florists(day)
        if not roster:
            await message.reply_text("В графике нет сотрудника на сегодня.", parse_mode="HTML")
            return
        target = roster[0]["id"]
    clock = "" if text == "Пропустить" else text
    task_id = await db.create_custom_task(target, user["id"], day, clock, draft["title"],
                                mandatory=draft["mandatory"], category=draft["category"],
                                assign_mode=draft["mode"], points=0.5, duration_scored=True)
    ctx.user_data.pop(DRAFT, None)
    if target != user["id"]:
        await db.queue_task_assignment(task_id, target)
    label = "База · " if draft["mandatory"] else ""
    deadline = f" (до {clock})" if clock else ""
    await message.reply_text(f"✅ Задача добавлена на сегодня.\n{label}<b>{escape(draft['title'])}</b>{deadline}",
                             parse_mode="HTML", reply_markup=shifts.keyboard())
