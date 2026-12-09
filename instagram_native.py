"""Turn an immediate chat reply into a native Telegram video in place."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from contextlib import AsyncExitStack, asynccontextmanager
from weakref import WeakValueDictionary

import aiohttp
from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError, TelegramBadRequest, TelegramEntityTooLarge, TelegramNetworkError,
    TelegramRetryAfter, TelegramServerError,
)
from aiogram.methods import EditMessageCaption, EditMessageMedia, EditMessageText
from aiogram.types import FSInputFile, InputMediaVideo, LinkPreviewOptions, Message
from aiogram.utils.formatting import Code, Text

from bot_stats import bot_stats
from chat_memory import forget_reel_file_id, get_reel_file_id, save_reel_file_id
from deps import store
from instagram_album import AlbumSendError, AlbumUnavailable, album_files, find_album, send_album
from instagram_download import (
    PROXY_ENABLED, TELEGRAM_MAX_BYTES, MediaTooLargeError, _download_semaphore, _download_source,
    _download_ytdlp_video, remove_files,
)
from instagram_preview import primary_media, public_reels

logger = logging.getLogger(__name__)
URL_MAX_BYTES = 20 * 1024 * 1024
_RETRY_DELAYS = (2, 5)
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


async def _animate(bot: Bot, status: Message, primary_url: str, done: asyncio.Event) -> bool:
    chat = (bot.id, status.chat.id)
    step = 0
    delay = _FIRST_FRAME_DELAY
    may_have_edited = False
    while not done.is_set():
        try:
            await asyncio.wait_for(done.wait(), timeout=delay)
            break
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
            may_have_edited = True
        except TelegramRetryAfter as exc:
            if chat in _next_frame_at:
                _next_frame_at[chat] = max(_next_frame_at[chat], time.monotonic() + exc.retry_after + 1)
            break
        except (TelegramNetworkError, TelegramServerError, OSError, TimeoutError):
            may_have_edited = True
            break
        except TelegramAPIError:
            break
        # Count Telegram's round trip towards this frame's display time.
        delay = max(0.0, now + _FRAME_INTERVAL - time.monotonic())
    return may_have_edited


@asynccontextmanager
async def _loading_animation(bot: Bot, status: Message, primary_url: str):
    done = asyncio.Event()
    task = asyncio.create_task(_animate(bot, status, primary_url, done))

    async def stop():
        done.set()
        return await task

    try:
        yield stop
    finally:
        await stop()


def _elapsed(start: float) -> int:
    return round((time.monotonic() - start) * 1000)


async def _call(bot, method):
    edit = isinstance(method, (EditMessageMedia, EditMessageText, EditMessageCaption))
    uncertain = False
    for attempt in range(len(_RETRY_DELAYS) + 1):
        try:
            return await bot(method)
        except TelegramRetryAfter as exc:
            if attempt == len(_RETRY_DELAYS):
                raise
            await asyncio.sleep(exc.retry_after + 1)
        except TelegramEntityTooLarge:
            raise
        except (TelegramNetworkError, TelegramServerError, TimeoutError):
            if not edit or attempt == len(_RETRY_DELAYS):
                raise
            uncertain = True
            await asyncio.sleep(_RETRY_DELAYS[attempt])
        except TelegramBadRequest as exc:
            if (uncertain or isinstance(method, EditMessageCaption)) and 'message is not modified' in exc.message.lower():
                # The requested content is already in place.
                return True
            raise


async def _finish_caption(bot, status, sent, caption, animated):
    # A frame can land after editMessageMedia's response, even if that response has the right caption.
    if not animated and sent is not True and sent.caption == caption['caption']:
        if all(entity in (sent.caption_entities or ()) for entity in caption['caption_entities']):
            return
    try:
        async with asyncio.timeout(150):
            await _call(bot, status.edit_caption(**caption))
    except (TelegramAPIError, OSError, TimeoutError) as exc:
        # The video is already in the chat. Retrying the upload would duplicate it.
        logger.warning('Native Reel caption update failed: %s', type(exc).__name__)
        bot_stats.record_error(f'Reel caption: {type(exc).__name__}')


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


async def _edit_video(bot, status, media, caption, route):
    edit = status.edit_media(media=InputMediaVideo(media=media, supports_streaming=True, **caption))
    start = time.monotonic()
    sent = await _call(bot, edit)
    return sent, route, _elapsed(start)


async def _attach(bot, status, source, caption, original_url):
    if source.size and source.size > TELEGRAM_MAX_BYTES:
        raise MediaTooLargeError()
    if not source.audio_url and (source.size is None or source.size <= URL_MAX_BYTES):
        try:
            return await _edit_video(bot, status, source.video_url, caption, 'url')
        except TelegramEntityTooLarge:
            pass
        except TelegramBadRequest as exc:
            if not any(term in exc.message.lower() for term in ('url', 'webpage', 'web page', 'file', 'content', 'media_empty')):
                raise
    async with _download_semaphore:
        paths, _ = await _download_source(source, original_url)
        try:
            return await _edit_video(bot, status, FSInputFile(paths[0]), caption, 'upload')
        finally:
            remove_files(paths)


class _SourceUnavailable(RuntimeError):
    """Only contains safe reason labels, never signed URLs or extractor stderr."""


async def _try_sources(bot, status, original_url, primary_url, caption, attempt):
    code = primary_url.rsplit('/', 1)[1]
    primary = await primary_media(primary_url)
    post = '/p/' in primary_url
    if post and primary and primary.photo_urls and not primary.video_url:
        return None
    reason = 'primary_cover' if primary and primary.photo_urls else 'primary_unavailable'
    failed_url = None
    for provider in ('primary', 'reserve'):
        source = primary if provider == 'primary' else await public_reels.get(code, refresh=attempt > 0)
        if not source or not source.video_url or source.video_url == failed_url:
            continue
        try:
            return await _attach(bot, status, source, caption, original_url)
        except MediaTooLargeError:
            raise
        except (OSError, aiohttp.ClientError, ValueError) as exc:
            failed_url = source.video_url
            reason = f'{provider}_download_{type(exc).__name__}'
    if attempt < len(_RETRY_DELAYS):
        raise _SourceUnavailable(reason)
    if post and failed_url is None:
        return None
    # Some public Reels expose separate audio/video streams rather than a usable MP4 URL.
    async with _download_semaphore:
        path = await _download_ytdlp_video(original_url, public=True, via_proxy=PROXY_ENABLED)
        try:
            return await _edit_video(bot, status, FSInputFile(path), caption, 'upload')
        finally:
            remove_files([path])


async def _deliver_new(bot, status, original_url, primary_url, caption):
    for attempt in range(len(_RETRY_DELAYS) + 1):
        try:
            return await _try_sources(bot, status, original_url, primary_url, caption, attempt)
        except (OSError, aiohttp.ClientError, _SourceUnavailable) as exc:
            if attempt == len(_RETRY_DELAYS):
                raise
            reason = str(exc) if isinstance(exc, _SourceUnavailable) else type(exc).__name__
            bot_stats.record_error(f'Reel retry {attempt + 1}: {reason}')
            logger.info('Retrying Reel %s in %ds (%s)', original_url, _RETRY_DELAYS[attempt], reason)
            await asyncio.sleep(_RETRY_DELAYS[attempt])


async def _deliver_album(original, status, original_url, code, footer, stop_animation, start):
    async with AsyncExitStack() as files:
        for attempt in range(len(_RETRY_DELAYS) + 1):
            try:
                album = await find_album(original_url, code)
                if album is None:
                    return False
                paths = await files.enter_async_context(album_files(album, original_url))
                break
            except MediaTooLargeError:
                raise
            except (OSError, aiohttp.ClientError, ValueError, RuntimeError) as exc:
                if attempt == len(_RETRY_DELAYS):
                    raise AlbumUnavailable('incomplete album') from exc
                bot_stats.record_error(f'Album retry {attempt + 1}: {type(exc).__name__}')
                await asyncio.sleep(_RETRY_DELAYS[attempt])
        await send_album(original, album, paths, footer, _call)
    await stop_animation()
    bot_stats.record_album_delivery(len(album.slides), _elapsed(start))
    try:
        await _call(original.bot, status.delete())
    except TelegramAPIError:
        # If Telegram keeps the placeholder, stop displaying the loading text.
        try:
            await _call(original.bot, status.edit_text('Альбом отправлен.'))
        except TelegramAPIError:
            pass
    return True


async def deliver_video(message: Message, bot: Bot, original_url: str, primary_url: str, footer: Text) -> None:
    start = time.monotonic()
    code = primary_url.rsplit('/', 1)[1]
    caption = footer.as_caption_kwargs()
    if '/p/' not in primary_url and await _cached(bot, message, code, caption):
        elapsed = _elapsed(start)
        bot_stats.record_video_ack(elapsed)
        bot_stats.record_video_delivery('file_id', elapsed, elapsed)
        return

    status = await _call(bot, message.reply(**_loading_text(primary_url, 0).as_kwargs()))
    bot_stats.record_video_ack(_elapsed(start))
    await finish_video(status, bot, original_url, primary_url, footer, start, original=message)


async def finish_video(status: Message, bot: Bot, original_url: str, primary_url: str, footer: Text, start: float,
                       *, original: Message | None = None) -> Message | bool | None:
    code = primary_url.rsplit('/', 1)[1]
    caption = footer.as_caption_kwargs()
    # Concurrent requests for one clip each get an immediate reply. Only the first uploads it.
    lock = _reel_locks.setdefault((bot.id, code), asyncio.Lock())
    try:
        async with _loading_animation(bot, status, primary_url) as stop_animation, asyncio.timeout(150) as delivery, lock:
            if original and '/p/' in primary_url:
                if await _deliver_album(original, status, original_url, code, footer, stop_animation, start):
                    return
            before = time.monotonic()
            cached = await _cached(bot, status, code, caption, edit=True)
            if cached:
                sent, route, telegram_ms = cached, 'file_id', _elapsed(before)
            else:
                result = await _deliver_new(bot, status, original_url, primary_url, caption)
                if result is None:
                    await stop_animation()
                    options = LinkPreviewOptions(url=primary_url, prefer_large_media=True, show_above_text=True, is_disabled=False)
                    await _call(bot, status.edit_text(**footer.as_kwargs(), link_preview_options=options))
                    bot_stats.record_instagram_preview(_elapsed(start))
                    return
                sent, route, telegram_ms = result
            if sent is not True and not sent.video:
                raise ValueError('Telegram returned no video')
            # From here on a delivery timeout must never replace a confirmed video with an error.
            delivery.reschedule(None)
            elapsed = _elapsed(start)
            bot_stats.record_video_delivery(route, elapsed, telegram_ms)
            animated = await stop_animation()
            if not cached and sent is not True:
                await asyncio.to_thread(store.cache_video, bot.id, code, sent.video.file_id, '')
                await save_reel_file_id(bot.id, code, sent.video.file_id)
            logger.info('Native Reel delivered via %s in %d ms', route, elapsed)
    except AlbumSendError as exc:
        error = str(exc)
    except AlbumUnavailable:
        error = 'Не удалось получить все слайды публикации после нескольких попыток.'
    except MediaTooLargeError:
        error = 'Видео больше 50 МБ. Откройте его по исходной ссылке.'
    except (TimeoutError, OSError, ValueError, RuntimeError, aiohttp.ClientError, TelegramAPIError) as exc:
        error = 'Не удалось загрузить видео. Попробуйте ещё раз позже.'
        logger.info('Native Reel failed for %s: %s', code, type(exc).__name__)
        bot_stats.record_error(f'Reel failure: {type(exc).__name__}')
    else:
        await _finish_caption(bot, status, sent, caption, animated)
        return sent
    bot_stats.record_error(error)
    await _call(bot, status.edit_text(error))
