"""Расчёт KPI флористов и форматирование отчётов."""
from app import db

RATING_LABELS = {0: "👎 Плохо", 1: "👌 Норм", 2: "⭐ Отлично", None: "—"}

TASK_LABELS = {
    "vitrina_bouquets":     "Витрина готовых букетов",
    "vitrina_compositions": "Витрина готовых композиций",
    "flowwow":              "Flowwow",
    "flowwow_copy":         "Копирование букетов на Flowwow",
    "custom":               "Разовая задача",
}

LATE_LABELS = {
    "light":   "лёгкое (10:05–10:15)",
    "medium":  "опоздание (10:15–10:30)",
    "heavy":   "серьёзное (10:30–11:00)",
    "no_show": "критическое (после 11:00)",
}

FINE_AMOUNT = 2000  # ₽


def get_late_type(receipt_time_str: str, start_time: str = "10:00") -> str | None:
    """Классификация опоздания по времени фото чека.

    Дедлайн = start_time + 5 минут (как в старой версии: смена с 10:00,
    вовремя — до 10:05 включительно).
    """
    from datetime import datetime, timedelta, time as dtime
    try:
        t = datetime.strptime(receipt_time_str, "%H:%M")
        start = datetime.strptime(start_time, "%H:%M")
    except ValueError:
        return "no_show"
    deadline = (start + timedelta(minutes=5)).time()
    if t.time() <= deadline:
        return None
    if t.time() <= (start + timedelta(minutes=15)).time():
        return "light"
    if t.time() <= (start + timedelta(minutes=30)).time():
        return "medium"
    if t.time() <= (start + timedelta(minutes=60)).time():
        return "heavy"
    return "no_show"


def late_fine(lates: dict, max_light: int, max_medium: int, max_heavy: int) -> tuple[bool, int]:
    """(KPI провален по опозданиям, сумма штрафа). Единая логика для бота и отчётов."""
    if lates.get("no_show", 0) >= 1:
        return True, FINE_AMOUNT * lates["no_show"]
    if lates.get("heavy", 0) >= max_heavy:
        return True, FINE_AMOUNT
    if lates.get("medium", 0) >= max_medium:
        return True, FINE_AMOUNT
    if lates.get("light", 0) >= max_light:
        return True, FINE_AMOUNT
    return False, 0


async def calc_kpi(florist_id: int, year_month: str) -> dict:
    tasks = await db.get_month_tasks(year_month, florist_id)
    shifts = await db.get_month_shifts(florist_id, year_month)
    bouquets = await db.get_month_bouquets(year_month, florist_id)
    lates = await db.get_month_lates(florist_id, year_month)

    max_light = int(await db.get_setting("kpi_late_light_max", "4") or 4)
    max_medium = int(await db.get_setting("kpi_late_medium_max", "3") or 3)
    max_heavy = int(await db.get_setting("kpi_late_heavy_max", "2") or 2)

    results = {}

    # ── Регламентные отчёты: витрина букетов / композиций / Flowwow ──
    for ttype in ("vitrina_bouquets", "vitrina_compositions", "flowwow"):
        tt = [t for t in tasks if t["type"] == ttype]
        total = len(tt)
        skips = sum(1 for t in tt if t["status"] in ("missed", "no"))
        excellent = sum(1 for t in tt if t["rating"] == 2)
        norm = sum(1 for t in tt if t["rating"] == 1)
        bad = sum(1 for t in tt if t["rating"] == 0)
        rated = excellent + norm + bad

        skip_fail = skips >= 4
        if rated > 0:
            pct_bad = bad / rated * 100
            pct_exc = excellent / rated * 100
            if pct_bad >= 30:
                quality = "bad"
            elif pct_exc >= 80:
                quality = "excellent"
            else:
                quality = "norm"
        else:
            quality = "norm"

        failed = skip_fail or quality == "bad"
        results[ttype] = dict(total=total, skips=skips, excellent=excellent, norm=norm,
                              bad=bad, rated=rated, skip_fail=skip_fail,
                              quality=quality, failed=failed)

    # ── Качество букетов ──
    rated_b = [b for b in bouquets if b["director_rating"] is not None]
    total_b = len(rated_b)
    bad_b = sum(1 for b in rated_b if b["director_rating"] == 0)
    norm_b = sum(1 for b in rated_b if b["director_rating"] == 1)
    good_b = sum(1 for b in rated_b if b["director_rating"] == 2)

    if total_b > 0:
        pct_bad_b = bad_b / total_b * 100
        pct_exc_b = good_b / total_b * 100
        if pct_bad_b >= 30:
            b_quality = "bad"
        elif pct_exc_b >= 80:
            b_quality = "excellent"
        else:
            b_quality = "norm"
    else:
        b_quality = "norm"

    results["bouquet_quality"] = dict(total=total_b, bad=bad_b, norm=norm_b,
                                      excellent=good_b, quality=b_quality,
                                      failed=b_quality == "bad")

    # ── Опоздания ──
    late_kpi_fail, fine = late_fine(lates, max_light, max_medium, max_heavy)
    results["lates"] = dict(light=lates.get("light", 0), medium=lates.get("medium", 0),
                            heavy=lates.get("heavy", 0), no_show=lates.get("no_show", 0),
                            failed=late_kpi_fail, fine=fine,
                            max_light=max_light, max_medium=max_medium,
                            max_heavy=max_heavy)

    # ── Обязательные задачи ──
    missed_mandatory = await db.get_mandatory_misses(year_month, florist_id)
    results["mandatory_tasks"] = dict(missed=missed_mandatory,
                                      failed=missed_mandatory > 0)

    missed_tasks = await db.get_rollover_misses(year_month, florist_id)
    results["unfinished_tasks"] = dict(missed=missed_tasks, failed=missed_tasks > 0)

    kpi_passed = not any(v["failed"] for v in results.values())
    stats = await db.get_points_stats(year_month, florist_id)
    discipline = await db.get_standards_stats(year_month, florist_id)
    norm = int(await db.get_setting("monthly_points_norm", "40") or 40)
    return dict(criteria=results, kpi_passed=kpi_passed,
                num_shifts=len(shifts), year_month=year_month, late_fine=fine,
                points=stats, discipline=discipline, points_norm=norm)


def _quality_emoji(q: str) -> str:
    return {"excellent": "⭐", "norm": "👌", "bad": "👎"}.get(q, "—")


def format_custom_tasks_stats(tasks: list, weights: dict | None = None) -> str:
    total = len(tasks)
    if total == 0:
        return "📋 Разовые задачи: не ставились"
    done = sum(1 for t in tasks if t["status"] in ("done", "rated"))
    no = sum(1 for t in tasks if t["status"] == "no")
    pct = round(done / total * 100)
    weights = weights or {}
    points = sum(weights.get(t.get("difficulty") or "normal", 1)
                 for t in tasks if t["status"] in ("done", "rated"))
    return (f"📋 Разовые задачи:\n"
            f"  Поставлено: {total} · Выполнено: {done} ({pct}%) · Не выполнено: {no}\n"
            f"  Баллы с учётом сложности: {points}")


def format_kpi(florist_name: str, kpi_data: dict, custom_stats: str = "") -> str:
    c = kpi_data["criteria"]
    lines = [
        f"📊 KPI · {florist_name} · {kpi_data['year_month']}",
        f"Смен отработано: {kpi_data['num_shifts']}",
        "",
    ]

    for ttype, label in [
        ("vitrina_bouquets",     "🌸 Витрина букетов"),
        ("vitrina_compositions", "🎋 Витрина композиций"),
        ("flowwow",              "🛍 Flowwow"),
    ]:
        r = c[ttype]
        st = "❌ Не пройден" if r["failed"] else "✅ Пройден"
        qe = _quality_emoji(r["quality"])
        lines += [
            label,
            f"  Отчётов: {r['total']} · Пропусков: {r['skips']}/3",
            f"  Оценки: {r['excellent']} отл / {r['norm']} норм / {r['bad']} плохо {qe}",
            f"  {st}",
            "",
        ]

    b = c["bouquet_quality"]
    bs = "❌ Не пройден" if b["failed"] else "✅ Пройден"
    lines += [
        "🌹 Качество букетов",
        f"  Оценено: {b['total']} — {b['excellent']} отл / {b['norm']} норм / {b['bad']} плохо {_quality_emoji(b['quality'])}",
        f"  {bs}",
        "",
    ]

    l = c["lates"]
    ls = "❌ Не пройден" if l["failed"] else "✅ Пройден"
    lines += [
        "⏰ Опоздания",
        f"  Лёгкие: {l['light']}/{l['max_light'] - 1} допустимых",
        f"  Средние: {l['medium']}/{l['max_medium'] - 1} допустимых",
        f"  Серьёзные: {l['heavy']}/{l['max_heavy'] - 1} допустимых",
        f"  {ls}" + (f" · Штраф: —{l['fine']:,} ₽".replace(",", " ") if l["fine"] else ""),
        "",
    ]

    overall = "✅ KPI ЗАСЧИТАН" if kpi_data["kpi_passed"] else "❌ KPI НЕ ЗАСЧИТАН"
    m = c.get("mandatory_tasks")
    if m and m["missed"]:
        lines.append(f"🔴 Обязательные задачи: просрочено {m['missed']} — минус в KPI")
    ordinary = c.get("unfinished_tasks")
    if ordinary and ordinary["missed"]:
        lines.append(f"Невыполненные задачи: {ordinary['missed']} — минус в KPI")
    if kpi_data.get("late_fine"):
        overall += f"\n❗ Штраф за опоздания: —{kpi_data['late_fine']:,} ₽".replace(",", " ")
    lines.append(f"{'—' * 16}\n{overall}")

    # Баллы и дисциплина (стандарты 5S + рейтинг)
    if kpi_data.get("points") is not None:
        p = kpi_data["points"]
        d = kpi_data.get("discipline") or {}
        lines += [
            "",
            "🏆 Баллы и дисциплина",
            f"  Стандарты: {d.get('done', 0)}/{d.get('total', 0)} · дисциплина {d.get('pct', 0)}%",
            f"  Разовые и проекты: {p['custom']} б.",
            f"  Внеплановые: +{p['adhoc']} б. · Кайдзен: +{p['kaizen']} б.",
            f"  Штрафы: {(-abs(float(p['penalty'])) if p['penalty'] else 0.0):.1f} б.",
            f"  Рейтинг: {p['total']} б. (норма {kpi_data.get('points_norm', 40)})",
        ]
    if custom_stats:
        lines += ["", custom_stats]
    return "\n".join(lines)


def format_sales_report(items: list, title: str, overhead_pct: int = 25) -> str:
    sold = [b for b in items if b["status"] in ("sold_studio", "sold_flowwow", "sold_discount")]
    dis = [b for b in items if b["status"] == "disassembled"]
    studio = [b for b in sold if b.get("sale_channel") == "studio"]
    flowwow = [b for b in sold if b.get("sale_channel") == "flowwow"]
    discount = [b for b in sold if b.get("sale_channel") == "discount"]

    def sp(b): return b.get("sold_price") or b.get("price") or 0
    def sc(b): return b.get("cost") or 0

    total_revenue = sum(sp(b) for b in sold)
    total_cost = sum(sc(b) for b in sold)
    overhead = int(total_cost * overhead_pct / 100)
    profit = total_revenue - total_cost - overhead

    lines = [f"💰 {title}", "",
             f"В студии:   {len(studio)} шт. → {sum(sp(b) for b in studio):,} ₽".replace(",", " "),
             f"Со скидкой: {len(discount)} шт. → {sum(sp(b) for b in discount):,} ₽".replace(",", " "),
             f"Flowwow:    {len(flowwow)} шт. → {sum(sp(b) for b in flowwow):,} ₽".replace(",", " "),
             f"Разобрано:  {len(dis)} шт.", "",
             f"Выручка:       {total_revenue:,} ₽".replace(",", " "),
             f"Себестоимость: {total_cost:,} ₽".replace(",", " "),
             f"Накладные {overhead_pct}%: {overhead:,} ₽".replace(",", " "),
             f"Прибыль:       {profit:,} ₽".replace(",", " ")]
    return "\n".join(lines)
