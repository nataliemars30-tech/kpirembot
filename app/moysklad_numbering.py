"""Plain document numbers; Flowwow identity stays in externalCode and description."""
import logging
import re
import json

import httpx

from app import db
from app.utils import today
from app.web.moysklad import API_ROOT, _configured_token, channel_name, shipment_details, showcase_label

log = logging.getLogger(__name__)
_audited = False


def is_flowwow(row, order_ids, demand_ids):
    number = str(row.get('name') or '')
    return (str(row.get('externalCode') or '').casefold().startswith('flowwow:')
            or str(row.get('id')) in demand_ids or number.removeprefix('FW-') in order_ids
            or 'flowwow' in (channel_name(row) or '').casefold()
            or 'flowwow' in str(row.get('description') or '').casefold())


def ordinary_inherited_number(row, order_ids, demand_ids):
    return (str(row.get('moment') or '').startswith('2026-12-23')
            and bool(re.fullmatch(r'FW-[0-9]+', str(row.get('name') or '')))
            and not is_flowwow(row, order_ids, demand_ids)
            and (channel_name(row) in ('Студия', 'Мессенджеры') or bool(showcase_label(row))))


async def repair_inherited_numbers(rows, order_ids, demand_ids):
    """Owner-authorized, date-bounded, name-only correction; keep a durable receipt."""
    candidates = [row for row in rows if ordinary_inherited_number(row, order_ids, demand_ids)]
    if not candidates:
        return
    async with db.pool().acquire() as conn, conn.transaction():
        await conn.execute('SELECT pg_advisory_xact_lock(1598794303)')
        headers = {'Authorization':f'Bearer {_configured_token()}', 'Accept-Encoding':'gzip'}
        async with httpx.AsyncClient(timeout=20) as client:
            snapshot = await demand_snapshot(client, headers)
            for candidate in reversed(candidates):
                receipt_key = f"numbering_repair_20261223_{candidate['id']}"
                if await db.get_setting(receipt_key):
                    # A later manual number change must never trigger this
                    # one-time correction again, even if it restores FW-.
                    continue
                response = await client.get(f"{API_ROOT}entity/demand/{candidate['id']}", headers=headers)
                response.raise_for_status()
                fresh = response.json()
                await shipment_details([fresh])
                if fresh.get('name') != candidate.get('name') or not ordinary_inherited_number(fresh, order_ids, demand_ids):
                    continue
                name = next_plain_name(snapshot)
                receipt = {'id':fresh['id'], 'old_name':fresh['name'], 'new_name':name}
                # Persist the plan independently BEFORE the external mutation;
                # retry also re-reads the live name, so it cannot rename twice.
                await db.set_setting(receipt_key, json.dumps(receipt))
                update = await client.put(f"{API_ROOT}entity/demand/{fresh['id']}",
                                          headers=headers, json={'name':name})
                update.raise_for_status()
                check = await client.get(f"{API_ROOT}entity/demand/{fresh['id']}", headers=headers)
                check.raise_for_status()
                if check.json().get('name') != name:
                    raise ValueError('Number correction readback mismatch')
                snapshot.append({'name':name})
                log.info('MoySklad ordinary shipment number corrected id=%s old=%s new=%s',
                         fresh['id'], fresh['name'], name)


async def demand_snapshot(client, headers, organization=None):
    rows = []
    params = {'limit':1000, 'offset':0, 'order':'created,desc'}
    if organization:
        params['filter'] = f'organization={organization}'
    while True:
        response = await client.get(f'{API_ROOT}entity/demand', params=params, headers=headers)
        response.raise_for_status()
        page = response.json()
        batch = page.get('rows')
        if not isinstance(batch, list):
            raise ValueError('Invalid demand numbering response')
        rows.extend(batch)
        total = (page.get('meta') or {}).get('size')
        if (isinstance(total, int) and len(rows) >= total) or (total is None and len(batch) < 1000):
            return rows
        if not batch or len(rows) >= 50000:
            raise ValueError('Incomplete demand numbering snapshot')
        params['offset'] += len(batch)


def next_plain_name(rows):
    numbers = [str(row.get('name') or '') for row in rows]
    plain = [name for name in numbers if re.fullmatch(r'[0-9]+', name)]
    if not plain:
        return '00001'
    last = max(plain, key=lambda value: (int(value), len(value)))
    return str(int(last) + 1).zfill(len(last))


async def next_demand_name(client, headers, organization):
    href = ((organization or {}).get('meta') or {}).get('href')
    return next_plain_name(await demand_snapshot(client, headers, href))


async def audit_current_numbering():
    """Audit provenance, then apply the explicitly authorized date-bounded repair."""
    global _audited
    if _audited or not _configured_token():
        return
    try:
        headers = {'Authorization':f'Bearer {_configured_token()}', 'Accept-Encoding':'gzip'}
        async with httpx.AsyncClient(timeout=20) as client:
            rows = await demand_snapshot(client, headers)
        async with db.pool().acquire() as conn:
            linked = await conn.fetch('SELECT id,ms_demand_id FROM flowwow_orders')
        order_ids = {str(row['id']) for row in linked}
        demand_ids = {str(row['ms_demand_id']) for row in linked if row['ms_demand_id']}
        current = [row for row in rows if str(row.get('moment') or '').startswith(today())
                   and re.fullmatch(r'FW-[0-9]+', str(row.get('name') or ''))]
        await shipment_details(current)
        items = []
        for row in current:
            number = row['name']
            channel = channel_name(row)
            identity = (str(row.get('externalCode') or '').casefold().startswith('flowwow:')
                        or row['id'] in demand_ids or number[3:] in order_ids
                        or 'flowwow' in (channel or '').casefold()
                        or 'flowwow' in str(row.get('description') or '').casefold())
            code = str(row.get('externalCode') or '')
            code_class = 'flowwow' if code.casefold().startswith('flowwow:') else 'other' if code else 'empty'
            items.append({'id':row['id'], 'number':number, 'external_code_class':code_class,
                          'channel':channel, 'protected_flowwow':identity})
        log.info('MoySklad numbering read-only audit next_plain=%s current=%s', next_plain_name(rows), items)
        await repair_inherited_numbers(current, order_ids, demand_ids)
        _audited = True
    except Exception as error:
        log.warning('MoySklad numbering audit unavailable (%s)', type(error).__name__)
