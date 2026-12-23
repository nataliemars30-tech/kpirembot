"""Read native profit cost only when the report isolates one shipment."""
import asyncio
import logging
from collections import OrderedDict
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from datetime import datetime, timedelta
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
    """Never infer actual cost from current buy prices or an aggregate of documents."""
    shipment_id = _reference_id(shipment)
    if not shipment_id or shipment.get('applicable') is False:
        return None
    try:
        moment = datetime.fromisoformat(shipment['moment']).replace(microsecond=0)
        start = moment.strftime('%Y-%m-%d %H:%M:%S')
        end = (moment + timedelta(seconds=1)).strftime('%Y-%m-%d %H:%M:%S')
        filters = []
        for field in ('organization', 'store', 'agent'):
            ref = _reference_id(shipment.get(field))
            if not ref:
                return None
            kind = 'counterparty' if field == 'agent' else field
            filters.append((field, f'{API_ROOT}entity/{kind}/{ref}'))
        context = ';'.join(f'{key}={value}' for key, value in filters)
        # Use a conservative inclusive window: a neighbour at either endpoint
        # makes the report ambiguous regardless of upstream time semantics.
        neighbours = await cached(('isolation', context, start, end), lambda: collection(
            'entity/demand', {'filter':f'{context};applicable=true;moment>={start};moment<={end}'}))
        if len(neighbours) != 1 or _reference_id(neighbours[0]) != shipment_id:
            return None
        positions = await cached(('positions', shipment_id, shipment.get('updated')),
            lambda: collection(f'entity/demand/{shipment_id}/positions', {}))
        quantities = {}
        for position in positions:
            quantity = amount(position.get('quantity'))
            assortment = position.get('assortment') or {}
            kind = (assortment.get('meta') or {}).get('type')
            ref = _reference_id(assortment)
            if quantity is None or quantity <= 0 or not ref or kind not in ('product', 'service'):
                return None
            key = (kind, ref)
            quantities[key] = quantities.get(key, Decimal(0)) + quantity
        if not quantities:
            return None
        report_filter = ';'.join(f'{"counterparty" if key == "agent" else key}={value}'
                                 for key, value in filters)
        rows = await cached(('profit', shipment_id, shipment.get('updated'), context, start, end),
            lambda: collection('report/profit/byproduct', {
                'filter':f'entityType=demand;{report_filter}', 'momentFrom':start, 'momentTo':end}))
        reported = {}
        total = Decimal(0)
        for row in rows:
            assortment = row.get('assortment') or {}
            key = ((assortment.get('meta') or {}).get('type'), _reference_id(assortment))
            quantity, cost = amount(row.get('sellQuantity')), amount(row.get('sellCostSum'))
            if key not in quantities or quantity is None or quantity <= 0 or cost is None or cost < 0:
                return None
            reported[key] = reported.get(key, Decimal(0)) + quantity
            total += cost
        if reported != quantities:
            return None
        result = int(total.quantize(Decimal(1), rounding=ROUND_HALF_UP))
        if shipment_id not in _audited:
            log.info('Showcase verified native profit cost shipment=%s cost_kopecks=%s components=%s',
                     shipment_id, result, len(quantities))
            if len(_audited) < 512:
                _audited.add(shipment_id)
        return result
    except (HTTPException, ValueError, TypeError, KeyError) as error:
        log.warning('Showcase cost unavailable for shipment %s (%s)', shipment_id, type(error).__name__)
        return None
