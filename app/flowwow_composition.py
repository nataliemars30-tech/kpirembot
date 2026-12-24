"""Resolve Flowwow recipes to stocked MoySklad products before creating a demand."""
import json
import logging
import re
from pathlib import Path
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import unicodedata

import httpx

from app.web.moysklad import API_ROOT

log = logging.getLogger(__name__)


class MissingRecipe(RuntimeError):
    pass


class UnmatchedComponent(RuntimeError):
    pass


FLOWWOW_PRODUCTS = "https://apis.flowwow.com/apiseller/products"


def positive_count(value):
    try:
        count = Decimal(str(value))
    except InvalidOperation:
        raise RuntimeError("Неверное количество в составе Flowwow") from None
    if not count.is_finite() or count <= 0 or count != count.to_integral_value():
        raise RuntimeError("Количество цветов и упаковки должно быть целым положительным числом")
    return int(count)


def normalized_name(value):
    return " ".join(unicodedata.normalize("NFKC", str(value)).casefold().split())


async def recipe(client, item, shop_id, flowwow_headers):
    offer_id, product_id = item.get("offer_id"), item.get("product_id")
    if not offer_id and not product_id:
        raise MissingRecipe("У товара заказа нет offerId/productId для получения состава")
    query = {"shopId": shop_id}
    query.update({"offerIds": [offer_id]} if offer_id else {"productIds": [product_id]})
    response = await client.post(FLOWWOW_PRODUCTS, json=query, headers=flowwow_headers)
    response.raise_for_status()
    items = response.json().get("items") or []
    matches = [product for product in items if
               (product.get("offerId") == offer_id if offer_id else product.get("productId") == product_id)]
    if len(matches) != 1:
        raise MissingRecipe("Flowwow не вернул однозначную карточку заказанного товара")
    product = matches[0]
    components = product.get("consist") or (product.get("properties") or {}).get("consist")
    if not components:
        snapshots = json.loads(Path(__file__).with_name("flowwow_recipes.json").read_text())
        components = snapshots.get(str(product.get("productId")))
        if components:
            item["_saved_recipe"] = True
            log.info("Flowwow product %s uses saved mini-bot recipe", product.get("productId"))
    if not isinstance(components, list) or not components:
        raise MissingRecipe("В ответе API Flowwow нет состава товара")
    result = []
    for component in components:
        name = str(component.get("name") or "").strip()
        if not name or component.get("measure") != 1:
            raise RuntimeError("Состав Flowwow должен содержать наименования и количество в штуках")
        result.append((name, positive_count(component.get("val") if component.get("val") is not None else component.get("quantity"))))
    return result


# Technical name expansions from markeplace_bot/platform_rules.py TOKEN_MAP.
# Keep cultivar, colour and size: generic Eda groups are not stock identities.
_STOCK_TOKENS = {
    "хрз": "хризантема", "гвзд": "гвоздика", "горт": "гортензия",
    "гортензи": "гортензия", "альстр": "альстромерия", "герб": "гербера",
    "тюльп": "тюльпан", "эуст": "эустома", "эвк": "эвкалипт",
    "рз": "роза", "роз": "роза", "пионвидн": "пионовидная",
    "пионовидн": "пионовидная", "маттиол": "маттиола", "матиол": "маттиола",
    "ранункул": "ранункулюс", "гипсоф": "гипсофила", "дельфин": "дельфиниум",
    "гладиол": "гладиолус", "диант": "диантус", "гвозд": "гвоздика",
    "твид": "твидия", "клемат": "клематис", "франц": "французская",
    "куст": "кустовая", "однг": "одноголовая", "nina": "нина",
    "veggie": "вегги", "лизиантус": "эустома",
}


# Same-cultivar spelling/name variants from the marketplace catalogue, verified
# against existing MoySklad names. Never map a whole Eda flower group to stock.
_STOCK_NAME_ALIASES = {
    "гиперикум": "гиперекум",
    "вегги роза пионовидная": "роза однг вегги",
    "роза ред тренсеттер": "роза куст ред тренсеттер",
    "роза французская красная nina": "роза франц нина",
}


def stock_name_key(value):
    name = normalized_name(value).replace("ё", "е")
    name = _STOCK_NAME_ALIASES.get(name, name)
    words = re.findall(r"[\w]+", name)
    return tuple(sorted(_STOCK_TOKENS.get(word, word) for word in words))


async def stock_catalogue(client, headers):
    cached = getattr(client, "_ren_stock_catalogue", None)
    if cached is not None:
        return cached
    rows = []
    while True:
        response = await client.get(f"{API_ROOT}entity/product",
                                    params={"limit": 1000, "offset": len(rows), "filter": "archived=false"},
                                    headers=headers)
        response.raise_for_status()
        payload = response.json()
        page = payload.get("rows") or []
        rows.extend(page)
        if not page or len(rows) >= payload.get("meta", {}).get("size", len(rows)):
            break
    client._ren_stock_catalogue = rows
    return rows


async def stocked_product(client, name, headers):
    response = await client.get(f"{API_ROOT}entity/product",
                                params={"search": name, "limit": 100, "filter": "archived=false"},
                                headers=headers)
    response.raise_for_status()
    payload = response.json()
    rows = payload.get("rows") or []
    matches = [row for row in rows if normalized_name(row.get("name", "")) == normalized_name(name)
               and not row.get("archived")]
    if len(matches) != 1 or payload.get("meta", {}).get("size", len(rows)) > len(rows):
        rows = await stock_catalogue(client, headers)
        matches = [row for row in rows if stock_name_key(row.get("name", "")) == stock_name_key(name)
                   and not row.get("archived")]
    if len(matches) != 1:
        roots = {word[:3] for word in stock_name_key(name) if len(word) >= 4}
        candidates = [row for row in rows if any(word[:3] in roots for word in stock_name_key(row.get("name", "")))]
        key_words = set(stock_name_key(name))
        candidates.sort(key=lambda row: -len(key_words & set(stock_name_key(row.get("name", "")))))
        log.info("Flowwow stock name candidates %s: %s", name, json.dumps([{
            "id": row.get("id"), "name": row.get("name"),
            "prices": [price.get("value") for price in row.get("salePrices", [])],
        } for row in candidates[:30]], ensure_ascii=False))
        raise UnmatchedComponent(f"Компонент «{name[:120]}»: в МойСклад найдено однозначных совпадений {len(matches)}")
    product = matches[0]
    meta = product.get("meta") or {}
    if meta.get("type") != "product" or not str(meta.get("href", "")).startswith(f"{API_ROOT}entity/product/"):
        raise RuntimeError("Компонент состава не является складским товаром МойСклад")
    return product



def priced_positions(components, total_kopecks):
    """Preserve catalogue prices and quantities. Only discounts may adjust the total."""
    if total_kopecks is not None and (type(total_kopecks) is not int or total_kopecks < 0):
        raise RuntimeError("Неверная сумма заказа Flowwow")
    merged = {}
    for product, quantity in components:
        href = product["meta"]["href"]
        if href in merged:
            merged[href][1] += quantity
        else:
            merged[href] = [product, quantity]
    positions = []
    for product, quantity in merged.values():
        prices = [Decimal(str(price.get("value", 0))) for price in product.get("salePrices", [])]
        price = next((value for value in prices if value.is_finite() and value > 0), None)
        if price is None:
            raise RuntimeError("У существующего товара нет исходной цены продажи. Требуется выбор цены.")
        positions.append({"quantity": quantity, "price": float(price), "assortment": {"meta": product["meta"]}})
    if total_kopecks is None:
        return [{**position, "discount": 0.0} for position in positions]
    base = sum(Decimal(str(position["price"])) * position["quantity"] for position in positions)
    if base <= 0 or total_kopecks > base:
        raise RuntimeError("Итог Flowwow нельзя получить скидкой к исходным ценам. Требуется решение владельца.")
    line_bases = [Decimal(str(position["price"])) * position["quantity"] for position in positions]
    amounts = [int(Decimal(total_kopecks) * value / base) for value in line_bases]
    for index in range(total_kopecks - sum(amounts)):
        amounts[index % len(amounts)] += 1
    for position, line_base, amount in zip(positions, line_bases, amounts):
        discount = ((line_base - amount) * 100 / line_base).quantize(Decimal("0.00000001"))
        actual = (line_base * (1 - discount / 100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        if actual != amount or not 0 <= discount <= 100:
            raise RuntimeError("Округление скидки не даёт точный итог. Цены не изменены; требуется согласование.")
        position["discount"] = float(discount)
    return positions


async def available_components(client, components, store, headers, unresolved):
    """Keep whole components only when present and available on the target store."""
    merged = {}
    for product, quantity in components:
        href = product['meta']['href']
        if href in merged:
            merged[href][1] += quantity
        else:
            merged[href] = [product, quantity]
    if not merged:
        return []
    store_href = (store.get('meta') or {}).get('href')
    if not store_href or not store_href.startswith(API_ROOT + 'entity/store/'):
        raise RuntimeError('Не указан склад для проверки остатков')
    filter_value = ';'.join([f'store={store_href}', 'stockMode=all', 'quantityMode=all',
                             *(f'product={href}' for href in merged)])
    rows = []
    for offset in range(0, 10000, 1000):
        response = await client.get(API_ROOT + 'report/stock/all', headers=headers,
                                    params={'filter':filter_value,'limit':1000,'offset':offset})
        response.raise_for_status()
        payload = response.json()
        page = payload.get('rows')
        if not isinstance(page, list):
            raise RuntimeError('МойСклад не вернул проверяемый отчёт остатков')
        rows.extend(page)
        total = (payload.get('meta') or {}).get('size')
        if (isinstance(total, int) and len(rows) >= total) or (total is None and len(page) < 1000):
            break
        if not page:
            raise RuntimeError('Отчёт остатков получен не полностью')
    else:
        raise RuntimeError('Отчёт остатков получен не полностью')
    stocks = {}
    for row in rows:
        href = str((row.get('meta') or {}).get('href') or '').split('?', 1)[0]
        if href not in merged:
            continue
        try:
            stock, quantity = Decimal(str(row['stock'])), Decimal(str(row['quantity']))
        except (KeyError, InvalidOperation):
            raise RuntimeError('В отчёте отсутствует проверяемое количество') from None
        if not stock.is_finite() or not quantity.is_finite() or href in stocks:
            raise RuntimeError('В отчёте неоднозначные остатки товара')
        stocks[href] = min(stock, quantity)
    kept = []
    for href, (product, quantity) in merged.items():
        if stocks.get(href, Decimal(0)) < quantity:
            reason = f'{product["name"]} × {quantity} шт.: не списано: недостаточно остатка'
            if unresolved is None:
                raise UnmatchedComponent(reason)
            unresolved.append(reason)
            log.info('Flowwow component omitted for insufficient store stock product=%s required=%s available=%s',
                     href.rsplit('/',1)[-1], quantity, stocks.get(href, 0))
        else:
            kept.append((product, quantity))
    return kept


async def demand_positions(client: httpx.AsyncClient, order, *, shop_id, flowwow_headers, moysklad_headers, unresolved=None, store=None):
    items = json.loads(order.get("items_json") or "[]")
    if not items:
        if unresolved is None:
            raise MissingRecipe("В заказе Flowwow отсутствуют товары")
        unresolved.append("Flowwow не передал товары заказа; цветы и упаковка не списаны")
        return []
    counts = {}
    names = {}
    for item in items:
        multiplier = positive_count(item.get("count"))
        try:
            components = await recipe(client, item, shop_id, flowwow_headers)
        except MissingRecipe as error:
            if unresolved is None:
                raise
            label = str(item.get('name') or item.get('offer_id') or item.get('product_id') or 'товар')[:200]
            unresolved.append(f"Не получен состав «{label}» × {multiplier}: {error}; цветы и упаковка не списаны")
            continue
        if item.get("_saved_recipe"):
            order["saved_recipe"] = True
        for name, quantity in components:
            key = normalized_name(name)
            counts[key] = counts.get(key, 0) + quantity * multiplier
            names[key] = name
    components = []
    for key, quantity in counts.items():
        try:
            product = await stocked_product(client, names[key], moysklad_headers)
        except UnmatchedComponent:
            if unresolved is None:
                raise
            unresolved.append(f"{names[key]} × {quantity} шт.")
            continue
        components.append((product, quantity))
    if store is not None:
        components = await available_components(client, components, store, moysklad_headers, unresolved)
    # An incomplete recipe must never inflate the matched products to the payout.
    return priced_positions(components, None if unresolved else order["price_kopecks"])
