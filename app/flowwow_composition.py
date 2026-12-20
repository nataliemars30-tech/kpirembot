"""Resolve Flowwow recipes to stocked MoySklad products before creating a demand."""
import json
import hashlib
import logging
from pathlib import Path
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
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
        raise MissingRecipe("В карточке Flowwow не заполнен состав")
    result = []
    for component in components:
        name = str(component.get("name") or "").strip()
        if not name or component.get("measure") != 1:
            raise RuntimeError("Состав Flowwow должен содержать наименования и количество в штуках")
        result.append((name, positive_count(component.get("val") if component.get("val") is not None else component.get("quantity"))))
    return result


async def stocked_product(client, name, headers):
    response = await client.get(f"{API_ROOT}entity/product",
                                params={"search": name, "limit": 100, "filter": "archived=false"},
                                headers=headers)
    response.raise_for_status()
    payload = response.json()
    rows = payload.get("rows") or []
    if payload.get("meta", {}).get("size", len(rows)) > len(rows):
        raise UnmatchedComponent("Слишком много совпадений номенклатуры для компонента состава")
    matches = [row for row in rows if normalized_name(row.get("name", "")) == normalized_name(name)
               and not row.get("archived")]
    if len(matches) != 1:
        raise UnmatchedComponent(f"Компонент «{name[:120]}»: в МойСклад найдено точных совпадений {len(matches)}")
    product = matches[0]
    meta = product.get("meta") or {}
    if meta.get("type") != "product" or not str(meta.get("href", "")).startswith(f"{API_ROOT}entity/product/"):
        raise RuntimeError("Компонент состава не является складским товаром МойСклад")
    return product



async def unresolved_service(client, name, headers):
    code = "fw-unmatched:" + hashlib.sha256(normalized_name(name).encode()).hexdigest()[:24]
    response = await client.get(f"{API_ROOT}entity/service",
                                params={"filter": f"externalCode={code}", "limit": 2}, headers=headers)
    response.raise_for_status()
    rows = response.json().get("rows") or []
    if len(rows) > 1:
        raise RuntimeError("Дубли служебной позиции несопоставленного состава")
    if rows:
        return rows[0]
    response = await client.post(f"{API_ROOT}entity/service", headers=headers, json={
        "name": f"Сопоставить: {name}"[:255], "externalCode": code,
        "description": "Компонент Flowwow не сопоставлен со складским товаром. Требует замены в отгрузке. Остатки не списаны.",
    })
    response.raise_for_status()
    return response.json()


def priced_positions(components, total_kopecks):
    """Allocate the existing order total without changing it or duplicating stock quantities."""
    if type(total_kopecks) is not int or total_kopecks < 0:
        raise RuntimeError("Неверная сумма заказа Flowwow")
    weights = []
    for product, quantity in components:
        prices = [Decimal(str(price.get("value", 0))) for price in product.get("salePrices", [])]
        weight = next((price for price in prices if price.is_finite() and price > 0), Decimal(1))
        weights.append(weight * quantity)
    total_weight = sum(weights)
    if not components or total_weight <= 0:
        raise RuntimeError("Не удалось распределить сумму заказа по составу")
    allocations = [int((Decimal(total_kopecks) * weight / total_weight).to_integral_value(rounding=ROUND_FLOOR))
                   for weight in weights]
    for index in range(total_kopecks - sum(allocations)):
        allocations[index % len(allocations)] += 1
    positions = []
    for (product, quantity), amount in zip(components, allocations):
        unit_price, extra = divmod(amount, quantity)
        # Separate the units receiving one extra kopeck to preserve the exact document total.
        for count, price in ((quantity - extra, unit_price), (extra, unit_price + 1)):
            if count:
                positions.append({"quantity": count, "price": price, "assortment": {"meta": product["meta"]}})
    return positions


async def demand_positions(client: httpx.AsyncClient, order, *, shop_id, flowwow_headers, moysklad_headers, unresolved=None):
    items = json.loads(order.get("items_json") or "[]")
    if not items:
        raise RuntimeError("В заказе Flowwow отсутствуют товары")
    counts = {}
    names = {}
    missing_recipes = []
    for item in items:
        multiplier = positive_count(item.get("count"))
        try:
            components = await recipe(client, item, shop_id, flowwow_headers)
        except MissingRecipe:
            if unresolved is None:
                raise
            missing_recipes.append((item.get("name") or "Товар Flowwow", multiplier))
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
            product = await unresolved_service(client, names[key], moysklad_headers)
            unresolved.append(names[key])
        components.append((product, quantity))
    for name, quantity in missing_recipes:
        label = f"Нет состава: {name}"
        service = await unresolved_service(client, label, moysklad_headers)
        unresolved.append(label)
        components.append((service, quantity))
    return priced_positions(components, order["price_kopecks"])
