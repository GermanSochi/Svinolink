"""One-off, fixed-destination Telegram comparison for the December 9 rollout."""
import asyncio
import datetime as dt
import os
import time

import aiohttp
from aiogram.types import LinkPreviewOptions

import chat_memory
from config import settings
from instagram_preview import serve_public_reel
from store import PRIMARY_CHAT_ID

results = {}
HOST = 'https://svinolink.onrender.com'
RUN = '2026-12-09-reel-preview-v1'
CODE = 'DgqDew5NQvK'


async def observe_reel(request):
    start = time.monotonic()
    response = await serve_public_reel(request)
    if (request.match_info['code'] == CODE and request.query.get('compare') == '20261209'
            and 'telegram' in request.headers.get('User-Agent', '').lower()):
        results['telegram_crawler'] = {'render_ms': round((time.monotonic() - start)*1000), 'status': response.status}
    return response


async def compare(bot):
    if (os.getenv('RENDER_EXTERNAL_URL') != HOST
            or dt.datetime.now(dt.timezone.utc).date() != dt.date(2026, 12, 9)):
        results['state'] = 'outside_release'
        return
    # Wait until public requests (including Telegram's crawler) reach this release.
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
        for _ in range(60):
            try:
                async with session.get(HOST + '/health') as response:
                    if (await response.json()).get('version') == settings.app_version:
                        break
            except (aiohttp.ClientError, TimeoutError, ValueError):
                pass
            await asyncio.sleep(5)
        else:
            return
    if chat_memory._pool is None:
        results['state'] = 'database_unavailable'
        return
    async with chat_memory._pool.acquire() as db:
        await db.execute('CREATE TABLE IF NOT EXISTS reel_preview_comparisons (run_id text PRIMARY KEY, created_at timestamptz NOT NULL DEFAULT now())')
        claimed = await db.fetchval('INSERT INTO reel_preview_comparisons(run_id) VALUES ($1) ON CONFLICT DO NOTHING RETURNING run_id', RUN)
    if not claimed:
        results['state'] = 'already_claimed'
        return
    for label, base in [('kkinstagram', 'https://kkinstagram.com/reel/'), ('Render', HOST + '/ig/reel/')]:
        options = LinkPreviewOptions(url=base + CODE + '?compare=20261209', prefer_large_media=True, show_above_text=True, is_disabled=False)
        before = time.monotonic()
        try:
            await bot.send_message(PRIMARY_CHAT_ID, f'Проверка превью · {label}', link_preview_options=options, disable_notification=True)
            results[label] = {'telegram_ms': round((time.monotonic() - before)*1000)}
        except Exception as exc:
            results[label] = {'error': type(exc).__name__}
        await asyncio.sleep(2)
    results['state'] = 'done'
