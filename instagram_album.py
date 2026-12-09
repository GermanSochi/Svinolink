"""Read an entire public Instagram carousel and upload its slides as Telegram albums."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import tempfile
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import aiohttp
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError, TelegramServerError
from aiogram.types import FSInputFile, InputMediaPhoto, InputMediaVideo, Message
from aiogram.utils.formatting import Text
from PIL import Image, ImageOps

from instagram_download import (
    PROXY_ENABLED, InstagramSource, _aiohttp_session, _download_semaphore, _download_source,
    _download_ytdlp_video, _run_ytdlp, _source_from_formats, remove_files,
)
from instagram_preview import _cdn_url

logger = logging.getLogger(__name__)
_CONTEXT = re.compile(r'"contextJSON"\s*:\s*')


@dataclass(frozen=True)
class Slide:
    video: bool
    url: str | None


@dataclass(frozen=True)
class Album:
    slides: tuple[Slide, ...]
    caption: str
    via_proxy: bool


class AlbumUnavailable(RuntimeError):
    pass


class AlbumSendError(RuntimeError):
    """Safe status text for a submission that must not be sent twice."""


def _embedded_post(html: str, code: str) -> dict:
    for match in _CONTEXT.finditer(html):
        try:
            encoded, _ = json.JSONDecoder().raw_decode(html, match.end())
            node = json.loads(encoded)['gql_data']['shortcode_media']
        except (ValueError, KeyError, TypeError):
            continue
        if isinstance(node, dict) and node.get('shortcode') == code:
            return node
    raise AlbumUnavailable('no public embed metadata')


async def _embed(code: str, via_proxy: bool) -> dict:
    async with asyncio.timeout(7), _aiohttp_session(direct=not via_proxy) as session:
        async with session.get(f'https://www.instagram.com/p/{code}/embed/captioned/', allow_redirects=False) as response:
            if response.status != 200:
                raise AlbumUnavailable(f'embed HTTP {response.status}')
            body = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                body.extend(chunk)
                if len(body) > 3 * 1024 * 1024:
                    raise AlbumUnavailable('oversized embed metadata')
    return _embedded_post(body.decode('utf-8'), code)


def _embed_album(node: dict, via_proxy: bool) -> Album | None:
    children = node.get('edge_sidecar_to_children')
    if children is None and node.get('__typename') not in ('GraphSidecar', 'XDTGraphSidecar'):
        return None
    edges = (children or {}).get('edges') or []
    if len(edges) < 2 or (children.get('count') and children['count'] != len(edges)):
        raise AlbumUnavailable('incomplete carousel')
    slides = []
    for edge in edges:
        item = edge.get('node') or {}
        video = item.get('is_video') is True or item.get('__typename') in ('GraphVideo', 'XDTGraphVideo')
        url = item.get('video_url' if video else 'display_url')
        if video and not url:
            slides.append(Slide(True, None))
            continue
        if not url or not _cdn_url(url):
            raise AlbumUnavailable('missing slide URL')
        slides.append(Slide(video, url))
    captions = (node.get('edge_media_to_caption') or {}).get('edges') or []
    caption = captions[0].get('node', {}).get('text', '') if captions else ''
    return Album(tuple(slides), caption, via_proxy)


async def _playlist_album(url: str, via_proxy: bool) -> Album | None:
    with tempfile.TemporaryDirectory() as work:
        raw = await _run_ytdlp(url, work, ['--dump-single-json', '--ignore-no-formats-error', '-f',
                                          'b[ext=mp4][protocol=https]'], timeout=15, public=True,
                               via_proxy=via_proxy, playlist_items='1:')
    info = json.loads(raw)
    if info.get('_type') != 'playlist':
        return None
    entries = info.get('entries') or []
    if len(entries) < 2 or (info.get('playlist_count') and info['playlist_count'] != len(entries)):
        raise AlbumUnavailable('incomplete playlist')
    slides = []
    for entry in entries:
        if not entry:
            raise AlbumUnavailable('unavailable slide')
        video = bool(entry.get('formats') or entry.get('url') or entry.get('duration'))
        source = _source_from_formats(entry, direct_connection=not via_proxy) if video else None
        if video:
            media = source.video_url if source and not source.audio_url else None
        else:
            media = entry.get('thumbnail')
        if media and _cdn_url(media):
            slides.append(Slide(video, media))
        elif video:
            slides.append(Slide(True, None))  # Download and merge the original slide by its playlist index.
        else:
            raise AlbumUnavailable('unavailable image')
    return Album(tuple(slides), info.get('description') or '', via_proxy)


async def find_album(original_url: str, code: str) -> Album | None:
    for via_proxy in ((False, True) if PROXY_ENABLED else (False,)):
        try:
            return _embed_album(await _embed(code, via_proxy), via_proxy)
        except (AlbumUnavailable, aiohttp.ClientError, OSError, ValueError):
            pass
        try:
            return await _playlist_album(original_url, via_proxy)
        except (RuntimeError, aiohttp.ClientError, OSError, ValueError) as exc:
            logger.info('Public album lookup failed for %s: %s', code, type(exc).__name__)
    raise AlbumUnavailable('public post metadata unavailable')


def _prepare_photo(path: Path) -> None:
    with Image.open(path) as image:
        if image.format in ('JPEG', 'PNG') and path.stat().st_size <= 10_000_000 and sum(image.size) <= 10000:
            return
        image = ImageOps.exif_transpose(image).convert('RGB')
        image.thumbnail((2560, 2560))
        image.save(path, format='JPEG', quality=88)


@asynccontextmanager
async def album_files(album: Album, original_url: str):
    paths = {}

    async def download(index, slide):
        async with _download_semaphore:
            if slide.url:
                source = InstagramSource(video_url=slide.url if slide.video else '',
                                         photo_urls=() if slide.video else (slide.url,),
                                         direct_connection=not album.via_proxy)
                files, _ = await _download_source(source, original_url)
                paths[index], = files
            else:
                paths[index] = await _download_ytdlp_video(original_url, public=True, via_proxy=album.via_proxy,
                                                          playlist_items=f'{index + 1}:{index + 1}')
            if not slide.video:
                await asyncio.to_thread(_prepare_photo, paths[index])

    tasks = [asyncio.create_task(download(i, slide)) for i, slide in enumerate(album.slides)]
    try:
        await asyncio.gather(*tasks)
        yield [paths[i] for i in range(len(tasks))]
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        remove_files(list(paths.values()))


def _album_caption(caption: str, footer: Text) -> dict:
    if not caption.strip():
        return footer.as_caption_kwargs()
    suffix = '\n\n' + footer.render()[0]
    available = 2048 - len(suffix.encode('utf-16-le'))
    raw = caption.strip().encode('utf-16-le')
    if len(raw) > available:
        caption = raw[:available - 2].decode('utf-16-le', errors='ignore').rstrip() + '…'
    return Text(caption.strip(), '\n\n', footer).as_caption_kwargs()


async def send_album(original: Message, album: Album, paths: list[Path], footer: Text, call):
    caption = _album_caption(album.caption, footer)
    offset = 0
    while offset < len(paths):
        # Eleven remaining slides must be split 9+2, since a Telegram album needs at least two.
        size = 9 if len(paths) - offset == 11 else min(10, len(paths) - offset)
        media = []
        for i in range(offset, offset + size):
            kwargs = caption if i == 0 else {}
            file = FSInputFile(paths[i])
            item = (InputMediaVideo(media=file, supports_streaming=True, **kwargs) if album.slides[i].video
                    else InputMediaPhoto(media=file, **kwargs))
            media.append(item)
        # A network timeout can mean the album has already arrived. Only explicit flood waits can be replayed.
        try:
            await call(original.bot, original.reply_media_group(media=media))
        except (TelegramAPIError, TimeoutError) as exc:
            if offset:
                text = f'Отправлено {offset} из {len(paths)} слайдов. Telegram не подтвердил следующую часть.'
            elif isinstance(exc, (TelegramNetworkError, TelegramServerError, TimeoutError)):
                text = 'Telegram не подтвердил отправку альбома. Проверьте, появился ли он в чате.'
            else:
                text = 'Telegram отклонил отправку альбома.'
            raise AlbumSendError(text) from exc
        offset += size
