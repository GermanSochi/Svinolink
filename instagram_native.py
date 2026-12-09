"""Turn an immediate chat reply into a native Telegram video in place."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from weakref import WeakValueDictionary

import aiohttp
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramEntityTooLarge, TelegramRetryAfter
from aiogram.types import FSInputFile, InputMediaVideo, LinkPreviewOptions, Message
from aiogram.utils.formatting import Code, Text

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
_FIRST_FRAME_DELAY = 0.5
_FRAME_INTERVAL = 1.0
_PIG_FRAMES = (
    '[ ( •(oo)•)     🍄 ]',
    '[   ·  ( •(oo)•)🍄 ]',
    '[     ( -(oo)-) ·· ]',
    '[     ( ˆ(00)ˆ) ♡  ]',
    '[   ( ˆ(00)ˆ) ♡    ]',
)
# Concurrent clips share a frame budget. Keep retry deadlines across successive requests too.
_next_frame_at: OrderedDict[tuple[int, int], float] = OrderedDict()


def _loading_text(primary_url: str, step: int) -> Text:
    label = 'Загружаю публикацию…' if '/p/' in primary_url else 'Загружаю видео…'
    return Text(label, '\n', Code(_PIG_FRAMES[step]))


async def _animate(bot: Bot, status: Message, primary_url: str, done: asyncio.Event) -> None:
    chat = (bot.id, status.chat.id)
    step = 0
    delay = _FIRST_FRAME_DELAY
    while not done.is_set():
        try:
            await asyncio.wait_for(done.wait(), timeout=delay)
            return
        except TimeoutError:
            pass
        now = time.monotonic()
        allowed_at = _next_frame_at.get(chat, 0.0)
        if allowed_at > now:
            delay = allowed_at - now
            continue
        _next_frame_at[chat] = now + _FRAME_INTERVAL
        _next_frame_at.move_to_end(chat)
        if len(_next_frame_at) > 256:
            _next_frame_at.popitem(last=False)
        step = (step + 1) % len(_PIG_FRAMES)
        try:
            await bot(status.edit_text(**_loading_text(primary_url, step).as_kwargs()), request_timeout=2)
        except TelegramRetryAfter as exc:
            if chat in _next_frame_at:
                _next_frame_at[chat] = max(_next_frame_at[chat], time.monotonic() + exc.retry_after + 1)
            return
        except (TelegramAPIError, OSError, TimeoutError):
            return
        # Count Telegram's round trip towards this frame's display time.
        delay = max(0.0, now + _FRAME_INTERVAL - time.monotonic())


@asynccontextmanager
async def _loading_animation(bot: Bot, status: Message, primary_url: str):
    done = asyncio.Event()
    task = asyncio.create_task(_animate(bot, status, primary_url, done))

    async def stop():
        # Drain an in-flight text edit before replacing the loader with a photo preview or error.
        done.set()
        await task

    try:
        yield stop
    finally:
        await stop()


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

    status = await _call(bot, message.reply(**_loading_text(primary_url, 0).as_kwargs()))
    bot_stats.record_video_ack(_elapsed(start))
    await finish_video(status, bot, original_url, primary_url, footer, start)


async def finish_video(status: Message, bot: Bot, original_url: str, primary_url: str, footer: Text, start: float) -> Message | None:
    code = primary_url.rsplit('/', 1)[1]
    caption = footer.as_caption_kwargs()
    post = '/p/' in primary_url
    # Concurrent requests for one clip each get an immediate reply. Only the first uploads it.
    lock = _reel_locks.setdefault((bot.id, code), asyncio.Lock())
    try:
        async with _loading_animation(bot, status, primary_url) as stop_animation, asyncio.timeout(150), lock:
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
                    await stop_animation()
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
            await stop_animation()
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
