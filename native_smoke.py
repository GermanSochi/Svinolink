"""One fixed, silent production check. Removed after the December 9 rollout."""
import datetime as dt
import os
import time

import chat_memory
from bot_stats import bot_stats
from chat_handlers import _instagram_footer
from instagram_native import finish_video
from instagram_urls import instagram_preview_url
from store import PRIMARY_CHAT_ID

results = {}


async def run(bot):
    if (os.getenv('RENDER_EXTERNAL_URL') != 'https://svinolink.onrender.com'
            or dt.datetime.now(dt.timezone.utc).date() != dt.date(2026, 12, 9)
            or chat_memory._pool is None):
        results['state'] = 'skipped'
        return
    claim = await chat_memory._pool.fetchval('INSERT INTO reel_preview_comparisons(run_id) VALUES ($1) ON CONFLICT DO NOTHING RETURNING run_id', '2026-12-09-native-video-v1')
    if not claim:
        results['state'] = 'already_claimed'
        return
    link = 'https://www.instagram.com/reel/DgqDew5NQvK'
    try:
        start = time.monotonic()
        status = await bot.send_message(PRIMARY_CHAT_ID, 'Загружаю видео…', disable_notification=True)
        results['ack_ms'] = round((time.monotonic()-start)*1000)
        bot_stats.record_video_ack(results['ack_ms'])
        sent = await finish_video(status, bot, link, instagram_preview_url(link), _instagram_footer(), start)
        if sent and sent.video and sent.message_id == status.message_id:
            results.update(same_message=True, seconds=sent.video.duration, bytes=sent.video.file_size,
                           delivery=bot_stats.snapshot()['video_deliveries'], state='done')
        else:
            results['state'] = 'no_native_video'
    except Exception as exc:
        results.update(state='error', error=type(exc).__name__)
