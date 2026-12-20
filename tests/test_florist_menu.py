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
    from datetime import date

    monkeypatch.setattr(handlers, "today", lambda: DAY)
    own = dict(id=10, date=DAY, assigned_to=3, title="Перебрать <нобилис>", status="pending", type="custom",
               rollover_from=1, carried=1, mandatory=True, scheduled_time="14:00", duration_min=120, urgency="window")
    hidden = dict(own, id=11, assigned_to=4, title="Секрет", visibility="private")
    visible = dict(own, id=12, assigned_to=4, title="Общая", visibility="all", scheduled_time="11:00",
                   urgency="today", rollover_from=None, carried=0)
    assembly = dict(own, id=13, type="order_assembly", title="Сборка заказа")
    tasks = AsyncMock(return_value=[own, hidden, assembly, visible])
    orders = AsyncMock(return_value=[])
    monkeypatch.setattr(handlers.db, "get_day_tasks", tasks)
    monkeypatch.setattr(handlers.db, "get_task_origins", AsyncMock(return_value={
        10: {"original_day": "2026-12-18", "created_day": date(2026, 12, 17)},
    }))
    monkeypatch.setattr(handlers.db, "get_orders", orders)
    monkeypatch.setattr(handlers.db, "get_flowwow_orders", AsyncMock(return_value=[]))
    await handlers.cmd_view_tasks(update, ctx)
    header, shared, personal = update.message.reply_text.await_args_list
    assert header.args == ("<b>Задачи на сегодня (2)</b>",)
    assert shared.args == ("<b>1. 11:00 · Общая</b>\n<i>❗ Сегодня</i>",)
    assert shared.kwargs["reply_markup"] is None
    assert personal.args == ("<b>2. 14:00–16:00 · Перебрать &lt;нобилис&gt;</b>\n"
                             "<i>🌿 Окно · Вчерашняя (создана 17.12, перенесена 1 раз)</i>",)
    buttons = personal.kwargs["reply_markup"].inline_keyboard[0]
    assert [button.text for button in buttons] == ["2. Готово", "2. Перенести"]
    tasks.return_value = [hidden]
    await handlers.cmd_view_tasks(update, ctx)
    assert update.message.reply_text.await_args.args[0] == "📋 На сегодня задач нет."
    await handlers.cmd_view_orders(update, ctx)
    assert update.message.reply_text.await_args.args[0] == "📦 На сегодня заказов нет."
    orders.return_value = [dict(id=12, reminder_source_id="imported", status="new", client="Тест",
                                time="17:00", comment="Без <ленты>")]
    await handlers.cmd_view_orders(update, ctx)
    reply = update.message.reply_text.await_args.args[0]
    assert "💐 Букеты" in reply and "17:00 · Тест" in reply and "Без &lt;ленты&gt;" in reply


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


@pytest.mark.asyncio
async def test_list_buttons_photo_and_transfer_use_same_task(monkeypatch):
    update, ctx = interaction()
    task = dict(id=10, date=DAY, assigned_to=3, status="pending", type="custom", require_photo=True)
    monkeypatch.setattr(handlers, "today", lambda: DAY)
    monkeypatch.setattr(handlers.db, "get_user", AsyncMock(return_value=FLORIST))
    monkeypatch.setattr(handlers.db, "get_task", AsyncMock(return_value=task))
    change = AsyncMock(return_value=True)
    monkeypatch.setattr(handlers.task_completion, "change_open_status", change)
    send_request = AsyncMock()
    monkeypatch.setattr(handlers.long_tasks, "request_transfer", send_request)
    ctx.bot = object()
    update.callback_query = SimpleNamespace(message=update.message, from_user=update.effective_user, answer=AsyncMock(),
                                            data=f"tasklist:done:10:{DAY}")
    await handlers.callback_handler(update, ctx)
    update.callback_query.answer.assert_awaited_once()
    change.assert_awaited_once_with(task, "waiting_photo")
    assert ctx.user_data.pop("pending_custom_task_id") == 10

    update.callback_query.data = f"tasklist:move:10:{DAY}"
    await handlers.callback_handler(update, ctx)
    for text in ("2026-12-20", "Поставка задержалась"):
        update.message.text = text
        await handlers.text_handler(update, ctx)
    send_request.assert_awaited_once_with(ctx.bot, task, FLORIST, "2026-12-20", "Поставка задержалась")
    assert handlers.task_list.TRANSFER_DRAFT not in ctx.user_data


@pytest.mark.asyncio
async def test_transfer_approval_applies_once_and_retains_counter(monkeypatch):
    from contextlib import asynccontextmanager

    task = dict(id=10, date=DAY, name="Аня", role="florist", assigned_to=3,
                status="pending", title="Тест", carried=2)
    conn = SimpleNamespace(execute=AsyncMock(), fetchrow=AsyncMock(return_value=task),
                           fetchval=AsyncMock(side_effect=[10, None]))

    @asynccontextmanager
    async def transaction():
        yield

    @asynccontextmanager
    async def acquire():
        yield conn

    conn.transaction = transaction
    monkeypatch.setattr(handlers.db, "pool", lambda: SimpleNamespace(acquire=acquire))
    monkeypatch.setattr(handlers.db, "get_scheduled_florists", AsyncMock(return_value=[{"id": 4}]))
    kwargs = dict(approved=True, expected_date=DAY, employee_id=3, request_required=True,
                  requested_date="2026-12-20", decided_by=1)
    assert await handlers.long_tasks.move(10, **kwargs)
    assert not await handlers.long_tasks.move(10, **kwargs)
    changes = [call for call in conn.execute.await_args_list if "UPDATE tasks" in call.args[0]]
    assert len(changes) == 1
    assert changes[0].args[1:] == (10, "2026-12-20", 4)
    assert "carried=" not in changes[0].args[0]
    assert conn.fetchval.await_args_list[0].args[5:8] == (1, 4, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("name,role", [("Директор", "director"), ("Арсен", "manager"), ("Аня", "florist"), ("Кристина", "florist")])
async def test_bot_orders_include_flowwow_for_every_registered_role(monkeypatch, name, role):
    update, ctx = interaction()
    monkeypatch.setattr(handlers, "menu_employee", AsyncMock(return_value={"id": 3, "name": name, "role": role}))
    monkeypatch.setattr(handlers, "today", lambda: DAY)
    monkeypatch.setattr(handlers.db, "get_orders", AsyncMock(return_value=[
        {"id": 12, "status": "new", "client": "Обычный", "time": "17:00"},
    ]))
    monkeypatch.setattr(handlers.db, "get_flowwow_orders", AsyncMock(return_value=[{
        "id": 1234, "date": DAY, "delivery_date": DAY, "client_name": "Анна <тест>", "status": 2,
        "time_from": "10:00", "time_to": "11:00", "comment": "Без <ленты>",
        "price_kopecks": 150000, "items_json": "[]",
    }]))
    await handlers.cmd_view_orders(update, ctx)
    text = update.message.reply_text.await_args.args[0]
    assert "10:00–11:00" in text and "Заказ Flowwow №1234" in text
    assert "Анна &lt;тест&gt;" in text and "Без &lt;ленты&gt;" in text
    assert text.index("Flowwow") < text.index("Обычный")
    assert DAY not in text
    assert update.message.reply_text.await_args.kwargs["parse_mode"] == "HTML"
