"""Read document cost from MoySklad stock-operation reports, never sale prices."""
import asyncio
import logging
from collections import OrderedDict
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from time import monotonic

from fastapi import HTTPException

from app.web.moysklad import API_ROOT, _configured_token, _read_collection, _reference_id

log = logging.getLogger(__name__)
_cache = OrderedDict()
_inflight = {}
_gate = asyncio.Semaphore(4)
_audited = set()


def amount(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except InvalidOperation:
        return None


async def cached(key, loader):
    key = (_configured_token(), *key)
    if key in _cache and monotonic() - _cache[key][0] < 300:
        _cache.move_to_end(key)
        return _cache[key][1]
    if key not in _inflight:
        _inflight[key] = asyncio.create_task(loader())
    task = _inflight[key]
    try:
        value = await task
        _cache[key] = (monotonic(), value)
        while len(_cache) > 128:
            _cache.popitem(last=False)
        return value
    finally:
        if _inflight.get(key) is task:
            _inflight.pop(key, None)


async def collection(path, params):
    rows = []
    for offset in range(0, 10000, 1000):
        async with _gate:
            page = await _read_collection(path, {**params, 'limit':1000, 'offset':offset})
        rows.extend(page['rows'])
        total = (page.get('meta') or {}).get('size')
        if (isinstance(total, int) and len(rows) >= total) or (total is None and len(page['rows']) < 1000):
            return rows
        if not page['rows']:
            break
    raise ValueError('Incomplete MoySklad cost report')


async def shipment_cost(shipment):
    """All components must have a matching operation; incomplete costs stay unknown."""
    shipment_id = _reference_id(shipment)
    if not shipment_id or shipment.get('applicable') is False:
        return None
    try:
        positions = await cached(('positions', shipment_id, shipment.get('updated')),
            lambda: collection(f'entity/demand/{shipment_id}/positions', {}))
        if not positions:
            return None
        quantities = {}
        service_cost = Decimal(0)
        for position in positions:
            quantity = amount(position.get('quantity'))
            assortment = position.get('assortment') or {}
            meta = assortment.get('meta') or {}
            kind = meta.get('type')
            ref = _reference_id(assortment)
            if quantity is None or quantity <= 0 or not ref:
                return None
            if kind == 'service':
                cost = amount(position.get('cost'))
                if cost is None or cost < 0:
                    return None
                service_cost += cost * quantity
            elif kind in ('product', 'variant', 'consignment'):
                key = (kind, ref)
                quantities[key] = quantities.get(key, Decimal(0)) + quantity
            else:
                return None

        async def component(key, expected_quantity):
            kind, ref = key
            href = f'{API_ROOT}entity/{kind}/{ref}'
            rows = await cached(('operations', kind, ref),
                lambda: collection('report/byoperations/stock', {'filter':f'assortment={href}'}))
            matching = [row for row in rows if _reference_id(row.get('operation')) == shipment_id
                        and (row.get('operation', {}).get('meta') or {}).get('type') == 'demand']
            movements = [(amount(row.get('stock')), amount(row.get('sumCost'))) for row in matching]
            audit_key = (shipment_id, kind, ref)
            if audit_key not in _audited:
                log.info('Showcase native cost evidence shipment=%s component=%s quantity=%s movements=%s',
                         shipment_id, ref, expected_quantity, [(str(qty), str(cost)) for qty, cost in movements])
                if len(_audited) < 512:
                    _audited.add(audit_key)
            if not movements or any(qty is None or cost is None or qty >= 0 for qty, cost in movements):
                return None
            if sum((-qty for qty, _ in movements), Decimal(0)) != expected_quantity:
                return None
            return sum((abs(cost) for _, cost in movements), Decimal(0))

        costs = await asyncio.gather(*(component(key, qty) for key, qty in quantities.items()))
        if any(cost is None for cost in costs):
            return None
        return int((service_cost + sum(costs, Decimal(0))).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    except (HTTPException, ValueError, TypeError, KeyError) as error:
        log.warning('Showcase cost unavailable for shipment %s (%s)', shipment_id, type(error).__name__)
        return None
