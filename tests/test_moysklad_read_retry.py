from unittest.mock import AsyncMock
import httpx
import pytest
from app import moysklad_http


@pytest.mark.asyncio
async def test_rate_limit_retries_same_read_without_replaying_writes(monkeypatch):
    url=moysklad_http.API_ROOT+'entity/demand'
    request=httpx.Request('GET',url)
    client=AsyncMock()
    client.get.side_effect=[httpx.Response(429,headers={'Retry-After':'3'},request=request),
                            httpx.Response(200,json={'rows':[]},request=request)]
    sleep=AsyncMock();monkeypatch.setattr(moysklad_http.asyncio,'sleep',sleep)
    wrapped=moysklad_http.ReadRetryClient(client)
    response=await wrapped.get(url,params={'filter':'externalCode=flowwow:42'})
    assert response.status_code==200
    assert client.get.await_count==2
    sleep.assert_awaited_once_with(3)
    assert client.get.await_args_list[0]==client.get.await_args_list[1]
    await wrapped.post(url,json={'externalCode':'flowwow:42'})
    client.post.assert_awaited_once()


@pytest.mark.asyncio
async def test_read_retry_is_bounded_and_leaves_access_errors_unchanged(monkeypatch):
    url=moysklad_http.API_ROOT+'entity/product'
    client=AsyncMock();client.get.return_value=httpx.Response(429)
    monkeypatch.setattr(moysklad_http.asyncio,'sleep',AsyncMock())
    wrapped=moysklad_http.ReadRetryClient(client)
    assert (await wrapped.get(url)).status_code==429
    assert client.get.await_count==3
    client.get.reset_mock();client.get.return_value=httpx.Response(403)
    assert (await wrapped.get(url)).status_code==403
    client.get.assert_awaited_once()


@pytest.mark.asyncio
async def test_transient_read_timeout_recovers_and_flowwow_requests_are_not_rewritten(monkeypatch):
    url=moysklad_http.API_ROOT+'entity/product'
    client=AsyncMock();client.get.side_effect=[httpx.ReadTimeout('temporary'),httpx.Response(200)]
    monkeypatch.setattr(moysklad_http.asyncio,'sleep',AsyncMock())
    wrapped=moysklad_http.ReadRetryClient(client)
    assert (await wrapped.get(url)).status_code==200
    client.get.side_effect=[httpx.Response(429)]
    assert (await wrapped.get('https://apis.flowwow.com/anything')).status_code==429
    assert client.get.await_count==3


@pytest.mark.asyncio
async def test_native_moysklad_retry_header_is_milliseconds(monkeypatch):
    client=AsyncMock();client.get.side_effect=[
        httpx.Response(429,headers={'X-Lognex-Retry-After':'12000'}),httpx.Response(200)]
    sleep=AsyncMock();monkeypatch.setattr(moysklad_http.asyncio,'sleep',sleep)
    assert (await moysklad_http.ReadRetryClient(client).get(moysklad_http.API_ROOT+'entity/product')).status_code==200
    sleep.assert_awaited_once_with(12)
