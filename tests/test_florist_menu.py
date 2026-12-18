from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.bot import florist_tasks, handlers, keyboards, shifts
from app.kpi import monthly_bonus

DAY = "2026-12-19"
FLORIST = {"id": 3, "telegram_id": 103, "name": "Аня", "role": "florist", "active": True}


def interaction():
    message = SimpleNamespace(reply_text=AsyncMock(), text="")
    chat = SimpleNamespace(id=103, type="private")
    return SimpleNamespace(message=message, effective_message=message, effective_chat=chat,
                           effective_user=SimpleNamespace(id=103)), SimpleNamespace(user_data={})


@pytest.mark.asyncio
@pytest.mark.parametrize("choices,title,target,clock,mode,base", [
    (["Холодильник / Витрина", "Проверить холодильник", "Себе", "База", "12:00"],
     "Проверить холодильник", 3, "12:00", "fixed", True),
    (["Своя задача", "Собрать <букет>", "В смену", "Обычная", "Пропустить"],
     "Собрать <букет>", 4, "", "shift", False),
])
async def test_create_from_keyboard(monkeypatch, choices, title, target, clock, mode, base):
    update, ctx = interaction()
    monkeypatch.setattr(handlers.db, "get_user", AsyncMock(return_value=FLORIST))
    monkeypatch.setattr(florist_tasks, "today", lambda: DAY)
    monkeypatch.setattr(shifts, "on_duty", AsyncMock(return_value=True))
    monkeypatch.setattr(handlers.db, "get_scheduled_florists", AsyncMock(return_value=[{"id": 4}]))
    save = AsyncMock(return_value=10)
    queue = AsyncMock()
    monkeypatch.setattr(handlers.db, "create_custom_task", save)
    monkeypatch.setattr(handlers.db, "queue_task_assignment", queue)
    for text in [keyboards.NEW_TASK, *choices]:
        update.message.text = text
        await handlers.text_handler(update, ctx)
    assert save.await_args.args == (target, 3, DAY, clock, title)
    assert save.await_args.kwargs["mandatory"] is base
    assert save.await_args.kwargs["assign_mode"] == mode
    if mode == "shift":
        queue.assert_awaited_once_with(10, 4)
    else:
        queue.assert_not_awaited()
    reply = update.message.reply_text.await_args.args[0]
    assert ("База" in reply) is base and "<букет>" not in reply
    assert florist_tasks.DRAFT not in ctx.user_data


@pytest.mark.asyncio
async def test_list_visibility_and_empty_states(monkeypatch):
    update, ctx = interaction()
    monkeypatch.setattr(handlers.db, "get_user", AsyncMock(return_value=FLORIST))
    own = dict(assigned_to=3, title="Перебрать нобилис", status="pending", type="custom",
               rollover_from=1, mandatory=True, scheduled_time="10:30")
    hidden = dict(own, assigned_to=4, title="Секрет", visibility="private")
    visible = dict(own, assigned_to=4, title="Общая", visibility="all")
    tasks = AsyncMock(return_value=[own, hidden, visible])
    orders = AsyncMock(return_value=[])
    monkeypatch.setattr(handlers.db, "get_day_tasks", tasks)
    monkeypatch.setattr(handlers.db, "get_orders", orders)
    await handlers.cmd_view_tasks(update, ctx)
    reply = update.message.reply_text.await_args.args[0]
    assert "Вчерашняя задача · База · <b>Перебрать нобилис</b> (с 10:30)" in reply
    assert "Общая" in reply and "Секрет" not in reply and "<i>" not in reply
    tasks.return_value = [hidden]
    await handlers.cmd_view_tasks(update, ctx)
    assert update.message.reply_text.await_args.args[0] == "📋 На сегодня задач нет."
    await handlers.cmd_view_orders(update, ctx)
    assert update.message.reply_text.await_args.args[0] == "📦 На сегодня заказов нет."
    orders.return_value = [dict(id=12, reminder_source_id="imported", status="new", client="Тест",
                                time="17:00", comment="Без <ленты>")]
    await handlers.cmd_view_orders(update, ctx)
    reply = update.message.reply_text.await_args.args[0]
    assert "№12" in reply and "17:00" in reply and "Без &lt;ленты&gt;" in reply


@pytest.mark.parametrize("points,pct,expected", [(14, 95, 0), (15, 95, 500), (160, 95, 5000),
                                                (150, 85, 3500), (150, 75, 2000), (150, 74, 0)])
def test_monthly_bonus(points, pct, expected):
    assert monthly_bonus(points, pct) == expected


def test_task_without_clock_is_not_overdue_on_same_day(monkeypatch):
    from app.web import api

    monkeypatch.setattr(api, "today", lambda: DAY)
    monkeypatch.setattr(api, "now_time", lambda: "15:00")
    assert not api._is_overdue(dict(status="pending", date=DAY, scheduled_time=""))
    assert api._is_overdue(dict(status="pending", date="2026-12-18", scheduled_time=""))


def test_lateness_categories_do_not_charge_money():
    from app.kpi import lateness_summary

    assert lateness_summary({"light": 6, "medium": 2, "heavy": 4, "no_show": 1}) == {
        "light": 6, "heavy": 6, "no_show": 1,
    }


@pytest.mark.parametrize("done,total,expected", [(189, 200, 3500), (190, 200, 5000),
                                                 (169, 200, 2000), (0, 0, 5000)])
def test_premium_uses_exact_base_ratio(done, total, expected):
    from app.kpi import premium_from_stats

    assert premium_from_stats({"total": 150}, {"done": done, "total": total}) == expected
