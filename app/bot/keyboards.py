from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from app.config import PUBLIC_URL


def miniapp_kb():
    """Кнопка открытия Mini App."""
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("📱 Открыть приложение", web_app=WebAppInfo(url=PUBLIC_URL))
    ]])


def _task_link_row(task_id):
    url = urlsplit(PUBLIC_URL)
    if url.scheme != "https" or not url.netloc:
        return []
    query = [(key, value) for key, value in parse_qsl(url.query, keep_blank_values=True) if key != "task"]
    query.append(("task", str(task_id)))
    link = urlunsplit(url._replace(query=urlencode(query)))
    return [[InlineKeyboardButton("📱 Открыть задачу", web_app=WebAppInfo(url=link))]]


def task_kind_kb(is_director=True):
    """Выбор вида задачи."""
    buttons = [
        [InlineKeyboardButton("📋 Разовая задача", callback_data="tkind:custom")],
        [InlineKeyboardButton("🔄 Стандарт (постоянная, по расписанию)", callback_data="tkind:standard")],
    ]
    if is_director:
        buttons.append([InlineKeyboardButton("⚡ Внеплановая (уже сделано — засчитать баллы)",
                                             callback_data="tkind:adhoc")])
    return InlineKeyboardMarkup(buttons)


def task_target_kb(florists):
    """Кому: конкретный флорист или тому, кто в смене."""
    buttons = [[InlineKeyboardButton("👥 Кто в смене (по графику)", callback_data="ttarget:shift")]]
    for f in florists:
        buttons.append([InlineKeyboardButton(f"👤 {f['name']}", callback_data=f"ttarget:{f['id']}")])
    return InlineKeyboardMarkup(buttons)


def std_recurrence_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 Каждая смена (ежедневно)", callback_data="trec:daily")],
        [InlineKeyboardButton("🔁 Каждые N дней (например, вода 3–5)", callback_data="trec:interval")],
        [InlineKeyboardButton("📅 Числа месяца (например, 1 и 15)", callback_data="trec:monthdays")],
        [InlineKeyboardButton("📆 Дни недели (например, пн и чт)", callback_data="trec:weekdays")],
    ])


def std_points_kb():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("1 балл", callback_data="tstdpts:1"),
        InlineKeyboardButton("2 балла", callback_data="tstdpts:2"),
    ]])


def std_category_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🧹 Уборка и обслуживание", callback_data="tstdcat:уборка"),
         InlineKeyboardButton("💧 Вода", callback_data="tstdcat:вода")],
        [InlineKeyboardButton("🎨 Контент", callback_data="tstdcat:контент"),
         InlineKeyboardButton("📦 Инвентаризация", callback_data="tstdcat:инвентаризация")],
        [InlineKeyboardButton("🔄 Ежедневные проверки", callback_data="tstdcat:ежедневные"),
         InlineKeyboardButton("📋 Общее", callback_data="tstdcat:общее")],
    ])


def task_response_kb(task_id, task_type):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Сделано", callback_data=f"task_done:{task_id}:{task_type}")],
        [InlineKeyboardButton("⏳ Буду готово через час", callback_data=f"task_hour:{task_id}:{task_type}")],
        [InlineKeyboardButton("❌ Не готово", callback_data=f"task_no:{task_id}:{task_type}")],
    ] + _task_link_row(task_id))


def task_after_hour_kb(task_id, task_type):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Готово!", callback_data=f"task_done:{task_id}:{task_type}")],
        [InlineKeyboardButton("❌ Не готово", callback_data=f"task_no:{task_id}:{task_type}")],
    ] + _task_link_row(task_id))


def task_florist_pick_kb(florists):
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(f["name"], callback_data=f"tflorist:{f['id']}")] for f in florists])


def task_difficulty_kb():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🌱 Когда-нибудь", callback_data="tdiff:light"),
        InlineKeyboardButton("⭐️ Обычная", callback_data="tdiff:normal"),
        InlineKeyboardButton("❗️ Срочная", callback_data="tdiff:hard"),
    ]])


def task_mandatory_kb():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("❗️ Да, день в день", callback_data="tmand:yes"),
        InlineKeyboardButton("Нет, гибко", callback_data="tmand:no"),
    ]])


def task_date_kb():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("Сегодня", callback_data="tdate:today"),
        InlineKeyboardButton("Завтра", callback_data="tdate:tomorrow"),
    ]])


def task_photo_confirm_kb():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("📷 Нужно фото", callback_data="tphoto:yes"),
        InlineKeyboardButton("✅ Без фото", callback_data="tphoto:no"),
    ]])


def custom_task_kb(task_id, require_photo=False, *, available_snoozes=(15, 30), work_started=False):
    done_cb = f"mtask_done_photo:{task_id}" if require_photo else f"mtask_done:{task_id}"
    done_label = "📷 Отправить фото" if require_photo else "✅ Выполнено"
    actions = [InlineKeyboardButton(done_label, callback_data=done_cb)]
    if not work_started:
        actions.insert(0, InlineKeyboardButton("В работе", callback_data=f"mtask_work:{task_id}"))
    rows = [actions]
    if available_snoozes:
        rows.insert(0, [InlineKeyboardButton(f"Отложить на {minutes} мин",
                                             callback_data=f"mtask_snooze:{minutes}:{task_id}")
                         for minutes in available_snoozes])
    return InlineKeyboardMarkup(rows + _task_link_row(task_id))


def rating_kb(task_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("💩 Плохо", callback_data=f"rate:0:{task_id}"),
        InlineKeyboardButton("👌 Норм", callback_data=f"rate:1:{task_id}"),
        InlineKeyboardButton("❤️‍🔥 Отлично", callback_data=f"rate:2:{task_id}"),
    ]])


def bouquet_rating_kb(bouquet_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("💩 Плохо", callback_data=f"brate:0:{bouquet_id}"),
        InlineKeyboardButton("👌 Норм", callback_data=f"brate:1:{bouquet_id}"),
        InlineKeyboardButton("❤️‍🔥 Отлично", callback_data=f"brate:2:{bouquet_id}"),
    ]])


def bouquet_status_kb(bouquet_id):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ В студии", callback_data=f"bsell:studio:{bouquet_id}"),
            InlineKeyboardButton("🏷 Со скидкой", callback_data=f"bsell:discount:{bouquet_id}"),
        ],
        [InlineKeyboardButton("🛍 Flowwow", callback_data=f"bsell:flowwow:{bouquet_id}")],
        [InlineKeyboardButton("🔄 Пересобран", callback_data=f"breassemble:{bouquet_id}")],
        [InlineKeyboardButton("🗑 Разобрать", callback_data=f"bdisassemble:{bouquet_id}")],
    ])


def bouquet_check_kb(bouquet_id):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ В студии", callback_data=f"bsell:studio:{bouquet_id}"),
            InlineKeyboardButton("🏷 Со скидкой", callback_data=f"bsell:discount:{bouquet_id}"),
        ],
        [InlineKeyboardButton("🛍 Flowwow", callback_data=f"bsell:flowwow:{bouquet_id}")],
        [InlineKeyboardButton("👍 Проверен — всё хорошо", callback_data=f"bcheck:{bouquet_id}")],
        [InlineKeyboardButton("🗑 Разобрать", callback_data=f"bdisassemble:{bouquet_id}")],
    ])


def composition_rating_kb(composition_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("💩 Плохо", callback_data=f"crate:0:{composition_id}"),
        InlineKeyboardButton("👌 Норм", callback_data=f"crate:1:{composition_id}"),
        InlineKeyboardButton("❤️‍🔥 Отлично", callback_data=f"crate:2:{composition_id}"),
    ]])


def composition_status_kb(composition_id):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ В студии", callback_data=f"csell:studio:{composition_id}"),
            InlineKeyboardButton("🏷 Со скидкой", callback_data=f"csell:discount:{composition_id}"),
        ],
        [InlineKeyboardButton("🛍 Flowwow", callback_data=f"csell:flowwow:{composition_id}")],
        [InlineKeyboardButton("🔄 Пересобрана", callback_data=f"creassemble:{composition_id}")],
        [InlineKeyboardButton("🗑 Разобрать", callback_data=f"cdisassemble:{composition_id}")],
    ])


def composition_check_kb(composition_id):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ В студии", callback_data=f"csell:studio:{composition_id}"),
            InlineKeyboardButton("🏷 Со скидкой", callback_data=f"csell:discount:{composition_id}"),
        ],
        [InlineKeyboardButton("🛍 Flowwow", callback_data=f"csell:flowwow:{composition_id}")],
        [InlineKeyboardButton("🔴 Разобрать", callback_data=f"cdisassemble:{composition_id}")],
    ])


def settings_main_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🕐 Время напоминаний", callback_data="settings:times")],
        [InlineKeyboardButton("📏 Пороги KPI", callback_data="settings:kpi")],
        [InlineKeyboardButton("🌹 Срок годности букета", callback_data="settings:bouquet")],
        [InlineKeyboardButton("💼 Накладные расходы %", callback_data="setval:overhead_pct")],
        [InlineKeyboardButton("⏱ Время ожидания ответа", callback_data="setval:timeout_minutes")],
        [InlineKeyboardButton("👤 Флористы и график", callback_data="settings:florists")],
        [InlineKeyboardButton("🏆 Норма баллов в месяц", callback_data="setval:monthly_points_norm")],
    ])


def settings_times_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🌸 Витрина букетов", callback_data="setval:vitrina_bouquets_time")],
        [InlineKeyboardButton("🎋 Витрина композиций", callback_data="setval:vitrina_compositions_time")],
        [InlineKeyboardButton("🛍 Flowwow", callback_data="setval:flowwow_time")],
        [InlineKeyboardButton("🚀 Начало смены", callback_data="setval:shift_start_time")],
        [InlineKeyboardButton("« Назад", callback_data="settings:main")],
    ])


def settings_kpi_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Опоздания — лёгкие, макс", callback_data="setval:kpi_late_light_max")],
        [InlineKeyboardButton("Опоздания — средние, макс", callback_data="setval:kpi_late_medium_max")],
        [InlineKeyboardButton("Опоздания — серьёзные, макс", callback_data="setval:kpi_late_heavy_max")],
        [InlineKeyboardButton("« Назад", callback_data="settings:main")],
    ])


def settings_bouquet_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("День проверки (сейчас 4)", callback_data="setval:bouquet_check_days")],
        [InlineKeyboardButton("День разбора (сейчас 6)", callback_data="setval:bouquet_max_days")],
        [InlineKeyboardButton("Композиции — день разбора", callback_data="setval:composition_check_days")],
        [InlineKeyboardButton("« Назад", callback_data="settings:main")],
    ])


SETTING_LABELS = {
    "vitrina_bouquets_time":     "время витрины букетов (напр. 14:00)",
    "vitrina_compositions_time": "время витрины композиций (напр. 18:00)",
    "flowwow_time":              "время Flowwow (напр. 15:00)",
    "shift_start_time":          "время начала смены (напр. 10:00)",
    "timeout_minutes":           "минуты ожидания до закрытия задачи (напр. 30)",
    "kpi_late_light_max":        "макс лёгких опозданий (напр. 4)",
    "kpi_late_medium_max":       "макс средних опозданий (напр. 3)",
    "kpi_late_heavy_max":        "макс серьёзных опозданий (напр. 2)",
    "bouquet_check_days":        "день проверки букета (напр. 4)",
    "bouquet_max_days":          "день разбора букета (напр. 6)",
    "composition_check_days":    "день разбора композиции (напр. 4)",
    "overhead_pct":              "процент накладных расходов (напр. 25)",
    "monthly_points_norm":       "норма баллов в месяц (напр. 40)",
}


def settings_florists_kb(florists):
    buttons = []
    for f in florists:
        status = "Активна" if f["active"] else "Неактивна"
        buttons.append([InlineKeyboardButton(
            f"{'✅' if f['active'] else '❌'} {f['name']} — {status}",
            callback_data=f"florist_toggle:{f['id']}")])
        buttons.append([InlineKeyboardButton(
            f"📅 График {f['name']}", callback_data=f"florist_schedule:{f['id']}")])
    buttons.append([InlineKeyboardButton("« Назад", callback_data="settings:main")])
    return InlineKeyboardMarkup(buttons)


def flowwow_copy_kb(task_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Сделано", callback_data=f"fcopy:done:{task_id}"),
        InlineKeyboardButton("⏰ Через 15 мин", callback_data=f"fcopy:later:{task_id}"),
        InlineKeyboardButton("❌ Нет", callback_data=f"fcopy:no:{task_id}"),
    ]])


def vitrina_shortage_kb(florist_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Собрала", callback_data=f"shortage:done:{florist_id}"),
        InlineKeyboardButton("⏰ Через час", callback_data=f"shortage:hour:{florist_id}"),
        InlineKeyboardButton("❌ Не из чего", callback_data=f"shortage:nostock:{florist_id}"),
    ]])


def director_shortage_kb(florist_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("👍 Понятно", callback_data=f"shortage_dir:ok:{florist_id}"),
        InlineKeyboardButton("👎 Замечание", callback_data=f"shortage_dir:warn:{florist_id}"),
    ]])


def close_shift_kb(florist_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🔒 Закрыть смену", callback_data=f"close_shift:{florist_id}")
    ]])


def shift_rate_kb(florist_id, date_str):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔥 Огонь!", callback_data=f"shift_rate:fire:{florist_id}:{date_str}"),
            InlineKeyboardButton("👍 Хорошо", callback_data=f"shift_rate:good:{florist_id}:{date_str}"),
        ],
        [
            InlineKeyboardButton("😐 Нормально", callback_data=f"shift_rate:ok:{florist_id}:{date_str}"),
            InlineKeyboardButton("😤 Плохо", callback_data=f"shift_rate:bad:{florist_id}:{date_str}"),
        ],
    ])


def ask_reason_kb(task_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("❓ Спросить почему", callback_data=f"ask_reason:{task_id}"),
        InlineKeyboardButton("🔕 Игнорировать", callback_data=f"ask_skip:{task_id}"),
    ]])


def late_ack_kb(florist_id, late_min):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("👀 Ознакомлена", callback_data=f"late_ack:{florist_id}:{late_min}")
    ]])


def task_ack_kb(task_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Ознакомлена", callback_data=f"task_ack:{task_id}")
    ]])


def idea_rate_kb(idea_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Принять (+2 б.)", callback_data=f"idea:accept:{idea_id}"),
        InlineKeyboardButton("❌ Отклонить", callback_data=f"idea:reject:{idea_id}"),
    ]])
