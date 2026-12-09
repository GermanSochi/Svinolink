import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import instagram_preview as preview
from test_instagram_delivery import REEL


class PublicReelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.reels = preview.PublicReels()
        self.enterContext(patch.object(preview, 'public_reels', self.reels))
        self.lookup = self.enterContext(patch.object(preview, '_ytdlp_source', new_callable=AsyncMock))
        self.enterContext(patch.object(preview, 'PROXY_ENABLED', False))
        self.media = 'https://scontent.cdninstagram.com/example.mp4'
        self.lookup.return_value = SimpleNamespace(video_url=self.media)
        app = web.Application()
        app.router.add_get(preview.REEL_ROUTE, preview.serve_public_reel)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_range_get_and_head_share_one_public_lookup(self):
        get, head = await asyncio.gather(
            self.client.get('/ig/reel/DgqDew5NQvK', headers={'Range': 'bytes=0-31'}, allow_redirects=False),
            self.client.head('/ig/reel/DgqDew5NQvK', allow_redirects=False))
        for response in (get, head):
            self.assertEqual(response.status, 302)
            self.assertEqual(response.headers['Location'], self.media)
        self.lookup.assert_awaited_once_with(REEL + '/', public=True, via_proxy=False)

    async def test_retry_uses_fresh_source_after_cached_failure(self):
        good = self.lookup.return_value
        self.lookup.side_effect = [None, good]
        self.assertIsNone(await self.reels.get('DgqDew5NQvK'))
        self.assertIsNone(await self.reels.get('DgqDew5NQvK'))
        self.assertEqual(await self.reels.get('DgqDew5NQvK', refresh=True), good)
        self.assertEqual(self.lookup.await_count, 2)

    async def test_both_public_lookups_stay_anonymous(self):
        self.lookup.side_effect = [TimeoutError(), self.lookup.return_value]
        with patch.object(preview, 'PROXY_ENABLED', True):
            self.assertEqual((await self.reels.get('DgqDew5NQvK')).video_url, self.media)
        self.assertEqual(self.lookup.await_args_list, [
            call(REEL + '/', public=True, via_proxy=False), call(REEL + '/', public=True, via_proxy=True)])

    async def test_invalid_key_or_non_cdn_or_expired_media(self):
        self.assertEqual((await self.client.get('/ig/reel/bad.example')).status, 404)
        self.lookup.assert_not_called()
        for key, url in [('a', 'https://cdninstagram.com.example.org/a.mp4'),
                         ('b', self.media + '?oe=123')]:
            self.lookup.return_value = SimpleNamespace(video_url=url)
            for _ in range(2):
                self.assertEqual((await self.client.get('/ig/reel/' + key)).status, 503)
        self.assertEqual(self.lookup.await_count, 2)
