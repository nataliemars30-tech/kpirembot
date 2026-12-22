"""Retire built-in task generators without deleting historical work or points."""
import argparse
import asyncio
import json

LEGACY_TASK_TYPES = ('vitrina_bouquets', 'vitrina_compositions', 'flowwow', 'flowwow_copy')
HISTORY_STATUSES = ('done', 'rated', 'submitted', 'ack')


def is_builtin_task(task):
    return bool(task and task.get('type') in LEGACY_TASK_TYPES and task.get('template_id') is None)


def active_task_sql(alias='', *, keep_completed=False):
    """Only constant task codes are interpolated; names/titles are never selectors."""
    if alias and not alias.isidentifier():
        raise ValueError('Invalid SQL alias')
    prefix = f'{alias}.' if alias else ''
    types = ','.join(repr(value) for value in LEGACY_TASK_TYPES)
    condition = f'{prefix}type IN ({types}) AND {prefix}template_id IS NULL'
    if keep_completed:
        statuses = ','.join(repr(value) for value in HISTORY_STATUSES)
        condition += f" AND COALESCE({prefix}status,'pending') NOT IN ({statuses})"
    return f'NOT ({condition})'


async def retirement_preview():
    """Read-only inventory: this function never updates/deletes production records."""
    from app import db
    async with db.pool().acquire() as conn, conn.transaction():
        await conn.execute('SET TRANSACTION READ ONLY')
        rows = await conn.fetch('''
            SELECT t.id,t.type,t.title,t.date,t.scheduled_time,t.status,t.points,
                   t.assigned_to,u.name AS employee,t.rollover_missed,t.rollover_penalty,
                   t.photo_file_id,t.report_attachment_id,t.rating
            FROM tasks t LEFT JOIN users u ON u.id=t.assigned_to
            WHERE t.type=ANY($1::text[]) AND t.template_id IS NULL
            ORDER BY t.date,t.scheduled_time,t.id
        ''', list(LEGACY_TASK_TYPES))
    records = [dict(row) for row in rows]
    return {
        'would_hide_open': [row for row in records if row['status'] not in (*HISTORY_STATUSES,'cancelled') and not row['rollover_missed']],
        'preserve_history': [row for row in records if row['status'] in HISTORY_STATUSES or row['rollover_missed']],
        'already_cancelled': [row for row in records if row['status'] == 'cancelled'],
        'database_changes': False,
    }


async def retirement_counts():
    """Startup evidence, without modifying rows or logging employee/photo details."""
    from app import db
    async with db.pool().acquire() as conn:
        rows = await conn.fetch('''
            SELECT type, count(*) AS stored_records,
                   count(*) FILTER (WHERE NOT rollover_missed
                       AND COALESCE(status,'pending') <> ALL($2::text[])) AS hidden_open
            FROM tasks WHERE type=ANY($1::text[]) AND template_id IS NULL
            GROUP BY type ORDER BY type
        ''', list(LEGACY_TASK_TYPES), [*HISTORY_STATUSES, 'cancelled'])
    return {row['type']: {'hidden_open': row['hidden_open'], 'stored_records': row['stored_records']}
            for row in rows}


async def _main():
    from app import db
    await db.init_pool()
    try:
        print(json.dumps(await retirement_preview(), ensure_ascii=False, indent=2, default=str))
    finally:
        await db.pool().close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Read-only preview of retired built-in tasks; no deletion/apply mode.')
    parser.parse_args()
    asyncio.run(_main())
