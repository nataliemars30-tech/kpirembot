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
    "light": "1-я категория (после 10:05 до 10:15 включительно)",
    "heavy": "2-я категория (после 10:15)",
    "medium": "опоздание по старой классификации",
    "no_show": "невыход",
}

def get_late_type(receipt_time_str: str, start_time: str = "10:00") -> str | None:
    """Classify a recorded opening time for reports and legacy callers."""
    from datetime import datetime

    try:
        received = datetime.strptime(receipt_time_str, "%H:%M")
        start = datetime.strptime(start_time, "%H:%M")
    except (TypeError, ValueError):
        return "no_show"
    delay = (received - start).total_seconds() / 60
    if delay <= 5:
        return None
    return "light" if delay <= 15 else "heavy"


def monthly_bonus(points, base_pct):
    cap = 5000 if base_pct >= 95 else 3500 if base_pct >= 85 else 2000 if base_pct >= 75 else 0
    return min(cap, max(0, int(points // 15)) * 500)


def lateness_summary(lates):
    """Treat the old 'medium' interval as category 2 for historical records."""
    return dict(light=lates.get("light", 0),
                heavy=lates.get("heavy", 0) + lates.get("medium", 0),
                no_show=lates.get("no_show", 0))


def premium_from_stats(points, base):
    """Match the progress screen: use the exact ratio and no cap without a Base plan."""
    total = base.get("total", 0)
    pct = base.get("done", 0) * 100 / total if total else 100
    return monthly_bonus(points["total"], pct)


async def calc_kpi(florist_id: int, year_month: str) -> dict:
    tasks = await db.get_month_tasks(year_month, florist_id)
    shifts = await db.get_month_shifts(florist_id, year_month)
    bouquets = await db.get_month_bouquets(year_month, florist_id)
    lates = await db.get_month_lates(florist_id, year_month)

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
    results["lates"] = dict(**lateness_summary(lates), failed=False)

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
                num_shifts=len(shifts), year_month=year_month,
                points=stats, discipline=discipline, points_norm=norm,
                bonus=premium_from_stats(stats, discipline))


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
    lines += [
        "⏰ Опоздания",
        f"  1-я категория: {l['light']}",
        f"  2-я категория: {l['heavy']}",
        *([f"  Невыходы: {l['no_show']}"] if l["no_show"] else []),
        "",
    ]

    overall = "✅ KPI ЗАСЧИТАН" if kpi_data["kpi_passed"] else "❌ KPI НЕ ЗАСЧИТАН"
    m = c.get("mandatory_tasks")
    if m and m["missed"]:
        lines.append(f"🔴 Обязательные задачи: просрочено {m['missed']} — минус в KPI")
    ordinary = c.get("unfinished_tasks")
    if ordinary and ordinary["missed"]:
        lines.append(f"Невыполненные задачи: {ordinary['missed']} — минус в KPI")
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
            f"  Премия по баллам и Базе: {premium_from_stats(p, d)} ₽",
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
