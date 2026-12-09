"""Select a Telegram preview and serve anonymous public Reel media on Render."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from urllib.parse import parse_qs, urlsplit

import aiohttp
from aiohttp import web

from config import settings
from instagram_download import _ytdlp_source
from instagram_urls import instagram_preview_url

logger = logging.getLogger(__name__)
CRAWLER = 'TelegramBot (like TwitterBot)'
REEL_ROUTE = '/ig/reel/{code:[A-Za-z0-9_-]{1,32}}'


def _cdn_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
        host = parts.hostname or ''
        return (parts.scheme == 'https' and parts.netloc == host
                and host.endswith(('.cdninstagram.com', '.fbcdn.net')))
    except ValueError:
        return False


def backup_url(original: str) -> str | None:
    kk = instagram_preview_url(original)
    if not kk or not settings.app_base_url:
        return None
    path = urlsplit(kk).path
    if not path.startswith('/reel/') or len(path.split('/')[-1]) > 32:
        return None
    return f'{settings.app_base_url}/ig{path}'


async def primary_available(url: str) -> bool:
    # KK redirects Telegram to the media. A generic HTML/login page is not a Reel.
    headers = {'User-Agent': CRAWLER, 'Range': 'bytes=0-31'}
    try:
        async with asyncio.timeout(2.5), aiohttp.ClientSession(headers=headers) as client:
            for _ in range(3):
                async with client.get(url, allow_redirects=False) as response:
                    if response.status in (301, 302, 303, 307, 308):
                        url = response.headers.get('Location', '')
                        if not _cdn_url(url):
                            return False
                        continue
                    if response.status in (200, 206) and response.content_type in ('video/mp4', 'application/octet-stream'):
                        prefix = await response.content.readexactly(12)
                        return prefix[4:8] == b'ftyp'
                    return False
    except (TimeoutError, aiohttp.ClientError, OSError, asyncio.IncompleteReadError):
        pass
    return False


class PublicReels:
    def __init__(self):
        self.cache: OrderedDict[str, tuple[float, str | None]] = OrderedDict()
        self.pending: dict[str, asyncio.Task] = {}

    async def get(self, code: str) -> str | None:
        cached = self.cache.get(code)
        if cached and cached[0] > time.monotonic():
            self.cache.move_to_end(code)
            return cached[1]
        if code not in self.pending:
            if len(self.pending) >= 3:
                return None
            self.pending[code] = asyncio.create_task(self._load(code))
        return await asyncio.shield(self.pending[code])

    async def _load(self, code: str) -> str | None:
        try:
            try:
                source = await _ytdlp_source(f'https://www.instagram.com/reel/{code}/', public=True)
                url = source.video_url if source and _cdn_url(source.video_url) else None
            except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
                logger.info('Public Reel lookup failed: %s', type(exc).__name__)
                url = None
            ttl = 300 if url else 5
            if url:
                expires = parse_qs(urlsplit(url).query).get('oe', [''])[0]
                try:
                    ttl = min(ttl, int(expires, 16) - time.time() - 30)
                except ValueError:
                    pass
                if ttl <= 0:
                    url, ttl = None, 5
            self.cache[code] = (time.monotonic() + ttl, url)
            self.cache.move_to_end(code)
            if len(self.cache) > 256:
                self.cache.popitem(last=False)
            return url
        finally:
            self.pending.pop(code, None)


public_reels = PublicReels()


async def serve_public_reel(request: web.Request) -> web.Response:
    media = await public_reels.get(request.match_info['code'])
    if not media:
        return web.Response(status=503, text='Видео временно недоступно.',
                            headers={'Cache-Control': 'no-store', 'Retry-After': '5'})
    # Telegram and browsers fetch the MP4 directly, including range requests.
    return web.Response(status=302, headers={'Location': media, 'Cache-Control': 'no-store',
                                             'Referrer-Policy': 'no-referrer'})
