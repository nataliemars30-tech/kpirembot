"""Persistent showcase uploads and Day decisions share shipment tracking."""
import base64
from contextlib import asynccontextmanager
from datetime import datetime
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID
from zipfile import ZipFile

import httpx
from PIL import Image
import pytest
from fastapi import HTTPException
from app import showcase
from app.web import api
from app.web.auth import WebAppUser
from app.utils import MSK

ID = UUID(int=3)


@asynccontextmanager
async def transaction():
    yield


def pool_for(conn):
    @asynccontextmanager
    async def acquire():
        yield conn
    return SimpleNamespace(acquire=acquire)


def png():
    content = BytesIO()
    Image.new('RGB', (12, 12), 'green').save(content, 'PNG')
    return content.getvalue()


@pytest.mark.asyncio
async def test_batch_is_appended_under_row_lock_and_preserves_telegram_photos(monkeypatch):
    conn = SimpleNamespace(transaction=transaction, fetchrow=AsyncMock(return_value={'photos':['telegram-id'],'action':None}), execute=AsyncMock())
    monkeypatch.setattr(showcase.db, 'pool', lambda: pool_for(conn))
    count = await showcase.save_photos(ID, [('image/png', png())], expected_count=1)
    assert count == 2
    assert 'FOR UPDATE' in conn.fetchrow.await_args.args[0]
    saved = conn.execute.await_args.args[2]
    assert saved[0] == 'telegram-id' and saved[1].startswith('web:')
    assert conn.execute.await_args_list[0].args[1:3] == (UUID(saved[1][4:]), ID)


@pytest.mark.asyncio
@pytest.mark.parametrize('previous,action,count,batch,replace,expected', [
    (['x']*6,None,6,1,False,409),
    (['x'],None,0,1,False,409),
    ([], 'sold',0,1,False,409),
    ([],None,0,1,True,422),
])
async def test_conflicts_never_write_files(monkeypatch,previous,action,count,batch,replace,expected):
    conn = SimpleNamespace(transaction=transaction, fetchrow=AsyncMock(return_value={'photos':previous,'action':action}), execute=AsyncMock())
    monkeypatch.setattr(showcase.db, 'pool', lambda: pool_for(conn))
    with pytest.raises(HTTPException) as error:
        await showcase.save_photos(ID, [('image/png',png())]*batch,replace=replace,expected_count=count)
    assert error.value.status_code == expected
    conn.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_six_photo_replacement_is_atomic(monkeypatch):
    conn = SimpleNamespace(transaction=transaction, fetchrow=AsyncMock(return_value={'photos':['old']*6,'action':None}), execute=AsyncMock())
    monkeypatch.setattr(showcase.db, 'pool', lambda: pool_for(conn))
    assert await showcase.save_photos(ID, [('image/png',png())]*6,replace=True,expected_count=6) == 6
    assert sum('INSERT INTO showcase_photo_files' in c.args[0] for c in conn.execute.await_args_list) == 6
    assert 'DELETE FROM showcase_photo_files' in conn.execute.await_args.args[0]


@pytest.mark.asyncio
async def test_current_day_has_check_and_final_dismantle_but_not_extended_or_old_history(monkeypatch):
    now = MSK.localize(datetime(2026,12,25,11))
    class Clock:
        @staticmethod
        def now(tz): return now
    monkeypatch.setattr(showcase,'datetime',Clock)
    def item(n,days,extended=False,extended_days=0):
        from datetime import timedelta
        return dict(shipment_id=UUID(int=n),number=str(n),category='composition',created_at=now-timedelta(days=days),
                    extended=extended,extended_at=now-timedelta(days=extended_days) if extended else None,
                    photos=['photo'],price_kopecks=100000,cost_kopecks=50000)
    rows=[item(1,4),item(2,7,True,3),item(3,5,True,1),item(4,6)]
    conn=SimpleNamespace(fetch=AsyncMock(return_value=rows))
    monkeypatch.setattr(showcase.db,'pool',lambda:pool_for(conn))
    assert [(r['number'],r['phase']) for r in await showcase.day_items('2026-12-25')] == [('1','check'),('2','dismantle'),('4','overdue')]
    assert 'action IS NULL' in conn.fetch.await_args.args[0] and 'last_seen_at' in conn.fetch.await_args.args[0]
    conn.fetch.reset_mock()
    assert await showcase.day_items('2026-12-24') == []
    conn.fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_api_validates_whole_batch_before_saving_and_requires_active_registration(monkeypatch):
    employee = {'id':3,'name':'Аня','role':'florist','active':True}
    monkeypatch.setattr(api.db,'get_user',AsyncMock(side_effect=lambda *_:employee))
    save=AsyncMock(return_value=1)
    monkeypatch.setattr(showcase,'save_photos',save)
    app=api.create_app()
    app.dependency_overrides[api.current_user]=lambda:WebAppUser(id=103)
    encoded=base64.b64encode(png()).decode()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        for role,name in [('director','Директор'),('florist','Арсен'),('florist','Аня'),('florist','Кристина')]:
            employee.update(role=role,name=name)
            response=await client.post(f'/api/showcase/{ID}/photos',json={'photos':[encoded],'expected_count':0})
            assert response.status_code == 200 and response.json()['photo_count'] == 1
        save.reset_mock()
        for payload in [{'photos':[encoded,'bad']},{'photos':[encoded]*7},{'photos':[]},{'photos':[base64.b64encode(b'<script>').decode()]}]:
            assert (await client.post(f'/api/showcase/{ID}/photos',json=payload)).status_code in (415,422)
        save.assert_not_awaited()
        employee['active']=False
        assert (await client.post(f'/api/showcase/{ID}/photos',json={'photos':[encoded]})).status_code == 403
        assert (await client.get('/api/showcase/due?date=2026-12-25')).status_code == 403
        save.assert_not_awaited()


@pytest.mark.asyncio
async def test_stored_images_and_zip_work_without_telegram_for_web_photos(monkeypatch):
    web='web:'+str(UUID(int=4))
    conn=SimpleNamespace(fetchval=AsyncMock(side_effect=lambda sql,*_: [web]*6 if 'SELECT photos' in sql else png()),fetchrow=AsyncMock(return_value={'media_type':'image/png','content':png()}))
    monkeypatch.setattr(api.db,'pool',lambda:pool_for(conn))
    monkeypatch.setattr(api.db,'get_user',AsyncMock(return_value={'id':3,'active':True}))
    app=api.create_app()
    app.dependency_overrides[api.current_user]=lambda:WebAppUser(id=103)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        response=await client.get(f'/api/showcase/{ID}/photos/0')
        assert response.status_code == 200 and response.content == png()
        assert response.headers['content-type'] == 'image/png'
        response=await client.get(f'/api/showcase/{ID}/photos/all')
        with ZipFile(BytesIO(response.content)) as archive:
            assert archive.namelist() == [f'{i}.png' for i in range(1,7)]
            assert archive.read('1.png') == png()
        assert (await client.get(f'/api/showcase/{ID}/photos/6')).status_code == 404
    assert await showcase.photo_media(web) == png()
    assert await showcase.photo_media('telegram-file') == 'telegram-file'


def test_day_renderer_uses_showcase_projection_without_task_completion_or_points():
    import json,subprocess
    src=Path('app/web/static/app.js').read_text()
    esc=next(line for line in src.splitlines() if line.startswith('function esc('))
    card=src[src.index('const showcaseStatus ='):src.index('async function showcasePhoto(')]
    rows=src[src.index('function dayTaskRows('):src.index('async function refreshDayOrders(')]
    script=esc+card+rows+'''
const state={dayFilter:null};function taskCardHtml(t){return '<TASK>'+t.title;}
console.log(JSON.stringify(dayTaskRows([{title:'Рабочая',scheduled_time:'11:00',done:false}],[],false,[],[
{id:'uuid-1',number:'03526',category:'composition',phase:'check',age:5},
{id:'uuid-2',number:'03527',category:'bouquet',phase:'dismantle',age:7}])));
'''
    html=json.loads(subprocess.check_output(['node','-e',script],text=True))
    assert html.count('data-showcase-day=') == 2
    assert 'Проверить · композицию №03526' in html and 'Разобрать · букет №03527' in html
    assert html.index('Разобрать') < html.index('Рабочая') < html.index('Проверить')
    assert 'data-toggle' not in html and 'б.' not in html
