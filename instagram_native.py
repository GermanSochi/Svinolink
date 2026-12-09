"""Turn an immediate chat reply into a native Telegram video in place."""
from __future__ import annotations

import asyncio
import logging
import time
from weakref import WeakValueDictionary

import aiohttp
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramEntityTooLarge, TelegramRetryAfter
from aiogram.types import FSInputFile, InputMediaVideo, LinkPreviewOptions, Message
from aiogram.utils.formatting import Text

from bot_stats import bot_stats
from chat_memory import forget_reel_file_id, get_reel_file_id, save_reel_file_id
from deps import store
from instagram_download import (
    TELEGRAM_MAX_BYTES, InstagramSource, MediaTooLargeError, _download_semaphore, _download_source, remove_files,
)
from instagram_preview import primary_media, public_reels

logger = logging.getLogger(__name__)
URL_MAX_BYTES = 20 * 1024 * 1024
_reel_locks: WeakValueDictionary = WeakValueDictionary()


def _elapsed(start: float) -> int:
    return round((time.monotonic() - start) * 1000)


async def _call(bot, method):
    for attempt in range(3):
        try:
            return await bot(method)
        except TelegramRetryAfter as exc:
            if attempt == 2:
                raise
            await asyncio.sleep(exc.retry_after + 1)


async def _cached(bot, message, code, caption, *, edit=False):
    cached = await asyncio.to_thread(store.get_cached_video, bot.id, code)
    file_id = cached[0] if cached else None
    if not file_id and edit:
        file_id = await get_reel_file_id(bot.id, code)
    if not file_id:
        return None
    if edit:
        method = message.edit_media(media=InputMediaVideo(media=file_id, supports_streaming=True, **caption))
    else:
        method = message.reply_video(video=file_id, supports_streaming=True, **caption)
    try:
        sent = await _call(bot, method)
    except TelegramBadRequest as exc:
        if not any(term in exc.message.lower() for term in ('file identifier', 'file_id', 'file reference', 'file_reference', 'media_empty')):
            raise
        await asyncio.to_thread(store.discard_cached_video, bot.id, code, file_id)
        await forget_reel_file_id(bot.id, code, file_id)
        return None
    if not cached:
        await asyncio.to_thread(store.cache_video, bot.id, code, file_id, '')
    return sent


async def _attach(bot, status, source, caption, original_url):
    def edit(media):
        return status.edit_media(media=InputMediaVideo(media=media, supports_streaming=True, **caption))

    if source.size and source.size > TELEGRAM_MAX_BYTES:
        raise MediaTooLargeError()
    if source.size is None or source.size <= URL_MAX_BYTES:
        try:
            start = time.monotonic()
            sent = await _call(bot, edit(source.video_url))
            return sent, 'url', _elapsed(start)
        except TelegramEntityTooLarge:
            pass
        except TelegramBadRequest as exc:
            if not any(term in exc.message.lower() for term in ('url', 'webpage', 'web page', 'file', 'content', 'media_empty')):
                raise
    async with _download_semaphore:
        paths, _ = await _download_source(source, original_url)
        try:
            start = time.monotonic()
            sent = await _call(bot, edit(FSInputFile(paths[0])))
            return sent, 'upload', _elapsed(start)
        finally:
            remove_files(paths)


async def deliver_video(message: Message, bot: Bot, original_url: str, primary_url: str, footer: Text) -> None:
    start = time.monotonic()
    code = primary_url.rsplit('/', 1)[1]
    caption = footer.as_caption_kwargs()
    if await _cached(bot, message, code, caption):
        elapsed = _elapsed(start)
        bot_stats.record_video_ack(elapsed)
        bot_stats.record_video_delivery('file_id', elapsed, elapsed)
        return

    post = '/p/' in primary_url
    status = await _call(bot, message.reply('Загружаю публикацию…' if post else 'Загружаю видео…'))
    bot_stats.record_video_ack(_elapsed(start))
    await finish_video(status, bot, original_url, primary_url, footer, start)


async def finish_video(status: Message, bot: Bot, original_url: str, primary_url: str, footer: Text, start: float) -> Message | None:
    code = primary_url.rsplit('/', 1)[1]
    caption = footer.as_caption_kwargs()
    post = '/p/' in primary_url
    # Concurrent requests for one clip each get an immediate reply. Only the first uploads it.
    lock = _reel_locks.setdefault((bot.id, code), asyncio.Lock())
    try:
        async with asyncio.timeout(150), lock:
            before = time.monotonic()
            cached = await _cached(bot, status, code, caption, edit=True)
            if cached:
                bot_stats.record_video_delivery('file_id', _elapsed(start), _elapsed(before))
                return cached
            source = await primary_media(primary_url)
            if source is None or (not source.video_url and not post):
                direct = await public_reels.get(code)
                source = InstagramSource(video_url=direct, direct_connection=True) if direct else None
            if not source or not source.video_url:
                if post:
                    options = LinkPreviewOptions(url=primary_url, prefer_large_media=True, show_above_text=True, is_disabled=False)
                    await _call(bot, status.edit_text(**footer.as_kwargs(), link_preview_options=options))
                    bot_stats.record_instagram_preview(_elapsed(start))
                    return
                raise ValueError('Public Reel unavailable')
            try:
                sent, route, telegram_ms = await _attach(bot, status, source, caption, original_url)
            except (aiohttp.ClientError, OSError):
                direct = await public_reels.get(code)
                if not direct or direct == source.video_url:
                    raise
                source = InstagramSource(video_url=direct, direct_connection=True)
                sent, route, telegram_ms = await _attach(bot, status, source, caption, original_url)
            if not sent.video:
                raise ValueError('Telegram returned no video')
            elapsed = _elapsed(start)
            bot_stats.record_video_delivery(route, elapsed, telegram_ms)
            await asyncio.to_thread(store.cache_video, bot.id, code, sent.video.file_id, '')
            await save_reel_file_id(bot.id, code, sent.video.file_id)
            logger.info('Native Reel delivered via %s in %d ms', route, elapsed)
            return sent
    except MediaTooLargeError:
        error = 'Видео больше 50 МБ. Откройте его по исходной ссылке.'
    except (TimeoutError, OSError, ValueError, RuntimeError, aiohttp.ClientError, TelegramAPIError) as exc:
        error = 'Не удалось загрузить видео. Попробуйте ещё раз позже.'
        logger.info('Native Reel failed: %s', type(exc).__name__)
    bot_stats.record_error(error)
    await _call(bot, status.edit_text(error))
