"""Bounded retries for MoySklad reads; never replay document writes."""
import asyncio
import logging
import httpx
from app.web.moysklad import API_ROOT

log = logging.getLogger(__name__)


class ReadRetryClient:
    def __init__(self, client):
        self._client = client

    def __getattr__(self, name):
        return getattr(self._client, name)

    async def get(self, url, **kwargs):
        if not str(url).startswith(API_ROOT):
            return await self._client.get(url, **kwargs)
        for attempt in range(3):
            try:
                response = await self._client.get(url, **kwargs)
            except httpx.ReadTimeout:
                if attempt == 2:
                    raise
                delay = 2 ** (attempt + 1)
                log.info('MoySklad read retry after timeout attempt=%s', attempt + 1)
            else:
                if response.status_code != 429 or attempt == 2:
                    return response
                try:
                    native = response.headers.get('X-Lognex-Retry-After')
                    delay = float(native) / 1000 if native is not None else float(response.headers.get('Retry-After', ''))
                    delay = max(2, min(30, delay))
                except ValueError:
                    delay = 2 ** (attempt + 1)
                log.info('MoySklad read retry after rate limit attempt=%s wait=%s', attempt + 1, delay)
            await asyncio.sleep(delay)
