"""Claude AI — аналитика для директора. Работает только если задан ANTHROPIC_API_KEY."""
import logging
from datetime import datetime

from app import db
from app.config import ANTHROPIC_API_KEY, TIMEZONE
from app.kpi import calc_kpi

log = logging.getLogger(__name__)

_client = None


def _get_client():
    global _client
    if _client is None:
        import anthropic
        _client = anthropic.AsyncAnthropic(api_key=ANTHROPIC_API_KEY)
    return _client


SYSTEM_PROMPT = """Ты — умный помощник директора цветочной студии REN (Санкт-Петербург).
Ты получаешь данные о работе флористов и помогаешь директору анализировать их работу.

Твой стиль: дружелюбный, конкретный, без воды. Отвечай по делу, используй конкретные цифры из данных.
Давай практичные выводы и рекомендации. Пиши по-русски.

Ты знаешь систему KPI студии:
- Витрина букетов (14:00): не более 4 пропусков и 7 «Норм» в месяц
- Витрина композиций (18:00): те же правила
- Flowwow (каждые 2 дня): не более 1 пропуска и 4 «Норм»
- Качество букетов: не более 2 «Плохо» и не более половины «Норм»
- KPI засчитан если все критерии пройдены
"""


def ai_enabled() -> bool:
    return bool(ANTHROPIC_API_KEY)


async def get_context_data() -> str:
    import pytz
    now = datetime.now(pytz.timezone(TIMEZONE))
    ym = now.strftime("%Y-%m")
    florists = await db.get_florists()

    parts = [f"Текущая дата: {now.strftime('%d.%m.%Y')}"]
    for f in florists:
        kpi = await calc_kpi(f["id"], ym)
        tasks = await db.get_month_tasks(ym, f["id"])
        bouquets = await db.get_month_bouquets(ym, f["id"])
        shifts = await db.get_month_shifts(f["id"], ym)

        sold = [b for b in bouquets if b["status"] in ("sold_studio", "sold_flowwow")]
        disassembled = [b for b in bouquets if b["status"] == "disassembled"]

        def count(ttype, rating=None, failed=False):
            if failed:
                return sum(1 for t in tasks if t["type"] == ttype and t["status"] in ("missed", "no"))
            return sum(1 for t in tasks if t["type"] == ttype and t["rating"] == rating)

        parts.append(f"""
--- Флорист: {f['name']} ---
Смен в {ym}: {len(shifts)}
Задачи:
- Витрина букетов: {count('vitrina_bouquets', 2)} отлично, {count('vitrina_bouquets', 1)} норм, {count('vitrina_bouquets', failed=True)} пропусков
- Витрина композиций: {count('vitrina_compositions', 2)} отлично, {count('vitrina_compositions', 1)} норм, {count('vitrina_compositions', failed=True)} пропусков
- Flowwow: {count('flowwow', 2)} отлично, {count('flowwow', 1)} норм, {count('flowwow', failed=True)} пропусков
Букеты:
- Сделано: {len(bouquets)} шт.
- Продано в студии: {sum(1 for b in bouquets if b['sale_channel'] == 'studio')} шт.
- Продано на Flowwow: {sum(1 for b in bouquets if b['sale_channel'] == 'flowwow')} шт.
- Разобрано: {len(disassembled)} шт.
- В витрине сейчас: {sum(1 for b in bouquets if b['status'] == 'in_vitrina')} шт.
- Оценки качества: {sum(1 for b in bouquets if b['director_rating'] == 2)} отлично, {sum(1 for b in bouquets if b['director_rating'] == 1)} норм, {sum(1 for b in bouquets if b['director_rating'] == 0)} плохо
KPI статус: {'ЗАСЧИТАН' if kpi['kpi_passed'] else 'НЕ ЗАСЧИТАН'}""")
    return "\n".join(parts)


async def ask_claude(user_question: str) -> str:
    if not ai_enabled():
        return "AI-аналитика отключена: не задан ANTHROPIC_API_KEY."
    try:
        context = await get_context_data()
        message = await _get_client().messages.create(
            model="claude-sonnet-4-6",
            max_tokens=1000,
            system=SYSTEM_PROMPT,
            messages=[{
                "role": "user",
                "content": f"Данные о работе студии:\n{context}\n\nВопрос директора: {user_question}",
            }],
        )
        return message.content[0].text
    except Exception as e:
        return f"Ошибка при обращении к Claude: {e}"


async def generate_monthly_report(year_month: str) -> str:
    if not ai_enabled():
        return "AI-аналитика отключена: не задан ANTHROPIC_API_KEY."
    try:
        context = await get_context_data()
        message = await _get_client().messages.create(
            model="claude-sonnet-4-6",
            max_tokens=1500,
            system=SYSTEM_PROMPT,
            messages=[{
                "role": "user",
                "content": f"""Данные за {year_month}:
{context}

Напиши итоговый анализ месяца для директора:
1. Общую оценку работы каждого флориста
2. Что шло хорошо
3. Что нужно улучшить
4. Конкретные рекомендации
5. Итог по KPI каждого флориста

Будь конкретной, используй цифры из данных.""",
            }],
        )
        return f"✦ Анализ {year_month} от Claude\n\n" + message.content[0].text
    except Exception as e:
        return f"Ошибка при формировании отчёта: {e}"
