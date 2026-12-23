"""Plain document numbers; Flowwow identity stays in externalCode and description."""
import logging
import re

import httpx

from app import db
from app.utils import today
from app.web.moysklad import API_ROOT, _configured_token, channel_name, shipment_details

log = logging.getLogger(__name__)
_audited = False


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
    """One read-only inventory per process, no automatic edits to existing documents."""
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
        _audited = True
    except Exception as error:
        log.warning('MoySklad numbering audit unavailable (%s)', type(error).__name__)
