from __future__ import annotations

import asyncio
import datetime
import logging
import os
import re
import io
import time
from pathlib import Path
from weakref import WeakValueDictionary

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramEntityTooLarge, TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.filters import BaseFilter, StateFilter
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, InputMediaVideo, LinkPreviewOptions, Message

import ai_quota
from config import settings
from deps import gpt, store
from chat_examples import chat_examples_markdown

# ── Рандомные подписи к видео/фото ──
# Два слова по отдельности, чаще без слова — это юмор бота
_IG_PHRASES = (None, None, None, None, "Донаты", "Приветствуются")

# ── Реклама в подписи: ровно 1 месяц (с 12.11.2026 по 12.12.2026 включительно) ──
_AD_TEXT = "Дима Очень Красивый"
_AD_UNTIL = datetime.date(2026, 12, 12)


def _build_caption() -> str:
    """Подпись: [фраза] + ссылка на донаты + (до даты окончания) реклама в конце."""
    import random as _rnd

    phrase = _rnd.choice(_IG_PHRASES)
    caption = f"{phrase}\nhttps://clck.ru/3UaRGo" if phrase else "https://clck.ru/3UaRGo"
    if datetime.date.today() <= _AD_UNTIL:
        caption += f"\n\n{_AD_TEXT}"
    return caption

# ── Шуточные стикеры после IG-поста (только «активные недонатеры») ──
# Пак: https://t.me/addstickers/BigMisterPipister
# Порядок: 2-й последний ряд → 1-й последний ряд → последний предпоследнего ряда
_JOKE_STICKER_SET = "BigMisterPipister"
_JOKE_STICKER_INDICES = (56, 55, 54)
_JOKE_TARGET_USERNAMES = frozenset({"dadstudio", "mokoblajek"})
_JOKE_TARGET_FIRST_NAMES = frozenset({"брабус"})  # штрихкод-username ненадёжен
_JOKE_EXCLUDE_USERNAMES = frozenset({"notintricate", "svinolink_bot", "gersochi"})
_joke_sticker_file_ids: list[str] | None = None

from chat_user_log import user_messages_markdown
from telegram_format import reply_formatted, reply_photo_then_text
from chat_queries import is_chat_examples_request
from capabilities import capabilities_markdown, is_capabilities_question
# Мемы/видосы отключены — оставляем импорты закомментированными на будущее.
from trigger_manage_requests import TriggerAdd, TriggerDelete, TriggerUpdate, parse_trigger_manage
from doc_extract import extract_docx_text, extract_pdf_text, extract_xlsx_preview, extract_plain_text
from chat_queries import is_who_in_chat_question
from memory_handlers import RECAP_PATTERN, svin_prompt_with_memory, who_in_chat_reply
from bot_messages import (
    instagram_timeout_message,
    map_instagram_error,
    video_too_heavy_message,
    yandex_error_message,
)
from personality_commands import try_personality_or_roster
from web_search_handlers import try_web_search_reply
from message_urls import url_from_message
from instagram_urls import instagram_media_key, instagram_preview_url
from instagram_download import is_photo_file
from trigger_queries import is_trigger_list_question
from yandex_router import route_intent
from games import execute_game_action
from games.responses import render_game_response
from admin_auth import is_admin_user

logger = logging.getLogger(__name__)
router = Router(name="chat_handlers")


def _is_joke_sticker_target(message: Message) -> bool:
    """Кого трогаем стикерами: Брабус / Дима / Макс. Гия, админ, бот — никогда."""
    user = message.from_user
    if user is None or user.is_bot:
        return False
    username = (user.username or "").strip().lstrip("@").lower()
    if username in _JOKE_EXCLUDE_USERNAMES:
        return False
    if is_admin_user(user.id, user.username):
        return False
    if username in _JOKE_TARGET_USERNAMES:
        return True
    first = (user.first_name or "").strip().lower()
    return first in _JOKE_TARGET_FIRST_NAMES


async def _resolve_joke_sticker_ids(bot: Bot) -> list[str]:
    """file_id из пака по индексам; кэш на процесс (после рестарта — снова getStickerSet)."""
    global _joke_sticker_file_ids
    if _joke_sticker_file_ids is not None:
        return _joke_sticker_file_ids
    sticker_set = await bot.get_sticker_set(_JOKE_STICKER_SET)
    stickers = sticker_set.stickers
    ids: list[str] = []
    for idx in _JOKE_STICKER_INDICES:
        if idx >= len(stickers):
            raise RuntimeError(
                f"sticker index {idx} out of range (pack has {len(stickers)})"
            )
        ids.append(stickers[idx].file_id)
    _joke_sticker_file_ids = ids
    return ids


async def _maybe_send_joke_stickers(message: Message, bot: Bot) -> None:
    """После успешного IG-поста — 3 стикера. Любая ошибка нефатальна."""
    global _joke_sticker_file_ids
    if not _is_joke_sticker_target(message):
        return
    try:
        file_ids = await _resolve_joke_sticker_ids(bot)
        for file_id in file_ids:
            await message.answer_sticker(
                sticker=file_id,
                reply_to_message_id=message.message_id,
            )
            await asyncio.sleep(0.25)
    except Exception as e:
        _joke_sticker_file_ids = None  # сброс кэша на случай протухших file_id
        logger.warning("joke stickers failed (non-fatal): %s", e)

_SECRET_REDACTIONS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"), "sk-***"),
    (re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"), "ghp_***"),
    (re.compile(r"\bhf_[A-Za-z0-9]{10,}\b"), "hf_***"),
    (re.compile(r"\bvcp_[A-Za-z0-9]{10,}\b"), "vcp_***"),
    (re.compile(r"\b(xox[baprs]-[A-Za-z0-9-]{10,})\b"), "xox***"),
]


def _redact_secrets(text: str) -> str:
    out = text
    for pat, repl in _SECRET_REDACTIONS:
        out = pat.sub(repl, out)
    return out

TELEGRAM_URL_MAX_BYTES = 20 * 1024 * 1024
TELEGRAM_MAX_BYTES = 52_428_800
IG_PREVIEW_DELAY = 1.0

_bot_id: int | None = None


class SvinInvokeFilter(BaseFilter):
    """Срабатывает на «свин» в тексте или reply на сообщение бота (только при AI)."""

    async def __call__(self, message: Message, bot: Bot) -> bool:
        global _bot_id
        text = message.text or message.caption
        if not text:
            return False
        if re.search(r"(?i)(свин|свинья)", text):
            return True
        # Reply на бота ловим ТОЛЬКО когда AI включён
        if not settings.ai_enabled:
            return False
        replied = message.reply_to_message
        if not replied or not replied.from_user or not replied.from_user.is_bot:
            return False
        if _bot_id is None:
            me = await bot.get_me()
            _bot_id = me.id
        return replied.from_user.id == _bot_id


SVIN_AI_FILTER = (
    StateFilter(None),
    F.text,
    ~F.text.startswith("/"),
    F.chat.type.in_({"group", "supergroup"}),
    ~F.text.regexp(r"(?i)instagram\.com"),
    ~F.text.regexp(RECAP_PATTERN),
    SvinInvokeFilter(),
)

SVIN_CAPTION_FILTER = (
    StateFilter(None),
    F.caption,
    F.chat.type.in_({"group", "supergroup"}),
    ~F.caption.regexp(r"(?i)instagram\.com"),
    SvinInvokeFilter(),
)


class InstagramAnyFilter(BaseFilter):
    async def __call__(self, message: Message) -> bool:
        return url_from_message(message) is not None


IG_LINK_FILTER = InstagramAnyFilter()


_ig_caption_cache: dict[str, str] = {}
_ig_handled: dict[tuple, float] = {}   # (chat_id, message_id) -> когда взяли в работу
_ig_media_locks: WeakValueDictionary[tuple[int, str], asyncio.Lock] = WeakValueDictionary()


async def handle_instagram_link(message: Message, bot: Bot) -> None:
    from instagram_download import INSTAGRAM_PAUSED_MSG
    from bot_stats import bot_stats
    bot_stats.record_message()

    text = message.text or message.caption or ""
    logger.info(
        "instagram_handler chat=%s type=%s text=%r",
        message.chat.id,
        message.chat.type,
        text[:200],
    )

    clean_url = url_from_message(message)
    if not clean_url:
        return
    if settings.instagram_paused:
        await message.answer(INSTAGRAM_PAUSED_MSG)
        return

    store.register_chat(
        message.chat.id,
        title=message.chat.title,
        chat_type=message.chat.type,
    )

    logger.info("IG clean_url=%s", clean_url)

    now = time.monotonic()
    for key in [key for key, started in _ig_handled.items() if now - started > 900]:
        _ig_handled.pop(key, None)
    guard_key = (message.chat.id, message.message_id)
    if guard_key in _ig_handled:
        return
    _ig_handled[guard_key] = now
    await _ig_process(message, bot, clean_url)


class InstagramReply:
    def __init__(self, message: Message, url: str):
        self.message = message
        self.url = url
        self.preview_url = instagram_preview_url(url)
        if self.preview_url is None and "/share/" in url:
            self.preview_url = url
        self.preview: Message | None = None
        self.started = time.monotonic()
        self.preview_attempted = False
        self.preview_task: asyncio.Task | None = None
        self.stop_timer = asyncio.Event()
        self.sent_separately = False

    async def send_preview(self) -> None:
        from bot_stats import bot_stats

        self.preview = await self.message.reply(
            f"{self.url}\n\n{_build_caption()}",
            link_preview_options=LinkPreviewOptions(url=self.preview_url, prefer_large_media=True, is_disabled=False),
        )
        bot_stats.record_instagram_preview(round((time.monotonic() - self.started) * 1000))

    async def on_failure(self, reason: str) -> None:
        await self.stop_preview_timer()
        if self.preview is None:
            if self.preview_url and not self.preview_attempted:
                try:
                    await self.send_preview()
                    return
                except TelegramBadRequest:
                    pass
            await self.message.reply(reason)

    def schedule_preview(self) -> None:
        if self.preview_url:
            self.preview_task = asyncio.create_task(self._preview_if_slow())

    async def _preview_if_slow(self) -> None:
        remaining = self.started + IG_PREVIEW_DELAY - time.monotonic()
        try:
            await asyncio.wait_for(self.stop_timer.wait(), max(0, remaining))
        except asyncio.TimeoutError:
            if not self.stop_timer.is_set():
                self.preview_attempted = True
                try:
                    await asyncio.wait_for(self.send_preview(), timeout=12)
                except (TelegramAPIError, asyncio.TimeoutError) as exc:
                    logger.info("Early Instagram preview unavailable: %s", type(exc).__name__)

    async def stop_preview_timer(self) -> None:
        self.stop_timer.set()
        if self.preview_task is not None:
            await self.preview_task

    async def finish(self) -> None:
        await self.stop_preview_timer()
        # A standalone send may already have been in flight when the preview arrived.
        if self.sent_separately and self.preview is not None:
            try:
                await self.preview.delete()
            except TelegramAPIError as exc:
                logger.info("Could not remove temporary Instagram preview: %s", type(exc).__name__)


async def _send_with_flood_retry(send, **kwargs):
    for attempt in range(3):
        try:
            return await send(**kwargs)
        except TelegramRetryAfter as exc:
            if attempt == 2:
                raise
            await asyncio.sleep(exc.retry_after + 1)


async def _send_ig_video(reply: InstagramReply, video: str | FSInputFile) -> Message:
    if reply.preview is not None:
        media = InputMediaVideo(media=video, caption=_build_caption(), supports_streaming=True)
        return await _send_with_flood_retry(reply.preview.edit_media, media=media)
    message = reply.message
    sent = await _send_with_flood_retry(
        message.answer_video, video=video, caption=_build_caption(),
        reply_to_message_id=message.message_id, supports_streaming=True,
    )
    reply.sent_separately = True
    reply.stop_timer.set()
    return sent


async def _upload_ig_media(reply: InstagramReply, file_paths: list[Path]) -> Message | None:
    message = reply.message
    if len(file_paths) > 1 and all(is_photo_file(p) for p in file_paths):
        media = [
            InputMediaPhoto(media=FSInputFile(path), caption=_build_caption() if i == 0 else None)
            for i, path in enumerate(file_paths[:10])
        ]
        await _send_with_flood_retry(message.answer_media_group, media=media, reply_to_message_id=message.message_id)
        reply.sent_separately = True
        reply.stop_timer.set()
    elif is_photo_file(file_paths[0]):
        photo = FSInputFile(file_paths[0])
        if reply.preview is not None:
            await _send_with_flood_retry(reply.preview.edit_media, media=InputMediaPhoto(media=photo, caption=_build_caption()))
        else:
            await _send_with_flood_retry(message.answer_photo, photo=photo,
                                        caption=_build_caption(), reply_to_message_id=message.message_id)
            reply.sent_separately = True
            reply.stop_timer.set()
    else:
        return await _send_ig_video(reply, FSInputFile(file_paths[0]))
    return None


async def _deliver_ig_media(reply: InstagramReply, bot: Bot, clean_url: str, key: str) -> str | None:
    from bot_stats import DownloadStat, bot_stats
    from instagram_download import (
        DOWNLOAD_TOTAL_TIMEOUT_SEC, _download_semaphore, download_instagram_video,
        remove_files, resolve_instagram_source,
    )

    start = time.monotonic()
    cached = await asyncio.to_thread(store.get_cached_video, bot.id, key)
    if cached:
        file_id, caption = cached
        try:
            send_started = time.monotonic()
            await _send_ig_video(reply, file_id)
            confirmed = time.monotonic()
            elapsed = confirmed - start
            bot_stats.record_video_delivery("file_id", round(elapsed * 1000), round((confirmed - send_started) * 1000))
            logger.info("IG delivered via file_id in %.3fs", elapsed)
            return caption
        except TelegramBadRequest as exc:
            # A bad chat/reply must not evict a valid file for all other chats.
            if not any(term in exc.message.lower() for term in ("file", "identifier", "media_empty")):
                raise
            await asyncio.to_thread(store.discard_cached_video, bot.id, key, file_id)

    reply.schedule_preview()
    source = None
    try:
        async with _download_semaphore:
            source = await resolve_instagram_source(clean_url)
    except Exception as exc:
        logger.info("No direct Instagram media: %s", type(exc).__name__)

    sent = None
    method = "telegram-url"
    if source and source.video_url and (source.size is None or source.size <= TELEGRAM_URL_MAX_BYTES):
        try:
            send_started = time.monotonic()
            sent = await _send_ig_video(reply, source.video_url)
        except (TelegramBadRequest, TelegramEntityTooLarge):
            logger.info("Telegram rejected the direct URL; uploading locally")
        else:
            caption = source.caption
            elapsed = int((time.monotonic() - start) * 1000)
            size = (sent.video.file_size or 0) if sent.video else 0
            bot_stats.record_download(DownloadStat(clean_url, True, method, size, elapsed, time.time()))

    if sent is None:
        method = "upload"
        try:
            async with _download_semaphore:
                file_paths, caption = await asyncio.wait_for(
                    download_instagram_video(clean_url, source=source, source_lookup_done=True),
                    timeout=DOWNLOAD_TOTAL_TIMEOUT_SEC,
                )
        except asyncio.TimeoutError:
            bot_stats.record_error("IG download timeout")
            await reply.on_failure(instagram_timeout_message())
            return None
        except Exception as exc:
            bot_stats.record_error(f"IG download failed: {type(exc).__name__}")
            logger.warning("IG download failed for %s: %s", clean_url, type(exc).__name__)
            if any(word in str(exc).lower() for word in ("cookie", "сессия", "login")):
                from instagram_download import _notify_admin_cookies_expired
                await _notify_admin_cookies_expired(bot)
            await reply.on_failure(map_instagram_error(exc, clean_url))
            return None
        try:
            if sum(os.path.getsize(p) for p in file_paths) > TELEGRAM_MAX_BYTES:
                await reply.on_failure(video_too_heavy_message(clean_url))
                return None
            send_started = time.monotonic()
            sent = await _upload_ig_media(reply, file_paths)
        finally:
            remove_files(file_paths)

    if sent is not None and sent.video:
        confirmed = time.monotonic()
        elapsed = confirmed - start
        bot_stats.record_video_delivery(method, round(elapsed * 1000), round((confirmed - send_started) * 1000))
        logger.info("IG delivered via %s in %.3fs", method, elapsed)
        await asyncio.to_thread(store.cache_video, bot.id, key, sent.video.file_id, caption)
    return caption


async def _ig_process(message: Message, bot: Bot, clean_url: str) -> None:
    from bot_stats import bot_stats

    key = instagram_media_key(clean_url)
    reply = InstagramReply(message, clean_url)
    lock = _ig_media_locks.setdefault((bot.id, key), asyncio.Lock())
    try:
        async with lock:
            caption = await _deliver_ig_media(reply, bot, clean_url, key)
    except TelegramEntityTooLarge:
        await reply.on_failure(video_too_heavy_message(clean_url))
        return
    except (TelegramNetworkError, TelegramServerError, asyncio.TimeoutError):
        bot_stats.record_error("IG send outcome unknown; not resending")
        return
    except TelegramRetryAfter:
        bot_stats.record_error("IG send flood retries exhausted")
        return
    except TelegramBadRequest as exc:
        bot_stats.record_error("IG media rejected by Telegram")
        await reply.on_failure(map_instagram_error(exc, clean_url))
        return
    finally:
        await reply.finish()
    if caption is None:
        return
    await _maybe_send_joke_stickers(message, bot)

    # ── Кнопка «Описание» — отдельным сообщением (всегда нефатально) ──
    if caption.strip():
        try:
            cache_key = f"{message.chat.id}:{message.message_id}"
            _ig_caption_cache[cache_key] = caption
            if len(_ig_caption_cache) > 100:
                old_keys = list(_ig_caption_cache.keys())[:50]
                for k in old_keys:
                    _ig_caption_cache.pop(k, None)
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="📝 Описание", callback_data=f"igtxt:{cache_key}")]
            ])
            await message.answer(
                "📝 Описание поста:",
                reply_markup=kb,
                reply_to_message_id=message.message_id,
            )
        except Exception as btn_err:
            logger.warning("caption button failed (non-fatal): %s", btn_err)


async def handle_ig_text_callback(callback: CallbackQuery) -> None:
    data = callback.data or ""
    if not data.startswith("igtxt:"):
        return
    cache_key = data[6:]
    caption = _ig_caption_cache.pop(cache_key, "")
    if not caption:
        await callback.answer("Текст не найден (кэш истёк)", show_alert=True)
        return
    await callback.answer()
    # Отправляем текст отдельным сообщением
    await callback.message.answer(caption)


async def handle_svin_ai(message: Message, bot: Bot) -> None:
    try:
        text = message.text or message.caption
        if not message.from_user or not text:
            return

        uid = message.from_user.id
        logger.info(
            "svin_ai chat=%s user=%s text=%r",
            message.chat.id,
            uid,
            text[:200],
        )

        # AI выключен — молча игнорируем все сообщения с тегом
        if not settings.ai_enabled:
            return

        # Управление триггерами из чата (добавить/удалить/править) — раньше списка,
        # чтобы фраза "добавь триггер" не перехватывалась "какие триггеры".
        action = parse_trigger_manage(text)
        if action:
            if isinstance(action, TriggerAdd):
                rule_id = store.add_custom_rule(
                    message.chat.id,
                    action.word,
                    action.response,
                    once_per_day=action.once_per_day,
                    added_by_user_id=uid,
                    added_by_username=message.from_user.username,
                    match=action.match,
                )
                await reply_formatted(
                    message,
                    "✅ **Триггер добавлен**\n\n"
                    f"🎯 **Слово**: `{action.word}`\n\n"
                    f"💬 **Ответ**: **{action.response}**\n\n"
                    f"🧷 **ID**: `{rule_id}`",
                )
                return
            if isinstance(action, TriggerDelete):
                removed = store.delete_custom_by_indices(
                    message.chat.id, [i - 1 for i in action.indices_1based]
                )
                if removed:
                    await reply_formatted(
                        message,
                        "🗑️ **Триггеры удалены**\n\n"
                        f"🔢 Кол-во: **{removed}**",
                    )
                else:
                    await reply_formatted(
                        message,
                        "🗑️ Не нашёл такие номера.\n\n"
                        "🧷 Спроси **«какие триггеры»** и удали по номеру.",
                    )
                return
            if isinstance(action, TriggerUpdate):
                ok = store.update_custom_rule(
                    message.chat.id,
                    action.index_1based - 1,
                    word=action.word,
                    response=action.response,
                    match=action.match,
                )
                if ok:
                    await reply_formatted(
                        message,
                        "✏️ **Триггер обновлён**\n\n"
                        f"🔢 Номер: **{action.index_1based}**",
                    )
                else:
                    await reply_formatted(
                        message,
                        "✏️ Не нашёл такой номер.\n\n"
                        "🧷 Спроси **«какие триггеры»** и выбери номер.",
                    )
                return

        # Достать текст из документа — текстом (reply на файл ИЛИ файл с подписью)
        doc_msg = None
        if message.reply_to_message and message.reply_to_message.document:
            doc_msg = message.reply_to_message
        elif message.document:
            doc_msg = message

        if doc_msg and doc_msg.document:
            low = text.lower()
            wants_text = any(
                x in low
                for x in (
                    "достань текст",
                    "вытащи текст",
                    "достать текст",
                    "извлеки текст",
                    "вытяни текст",
                    "прочитай документ",
                    "прочитай файл",
                    "текст из документа",
                    "текст из файла",
                    "расшифруй текст",
                    "расшифровать текст",
                    "распознай текст",
                    "распознать текст",
                    "покажи текст",
                    "покажи содержимое",
                )
            )
            if wants_text:
                doc = doc_msg.document
                buf = io.BytesIO()
                await bot.download(doc.file_id, destination=buf)
                data = buf.getvalue()

                name = (doc.file_name or "").lower()
                extracted = ""
                kind = ""
                if name.endswith(".pdf") or (doc.mime_type or "").lower().endswith("pdf"):
                    kind = "PDF"
                    extracted = extract_pdf_text(data)
                elif name.endswith(".docx"):
                    kind = "DOCX"
                    extracted = extract_docx_text(data)
                elif name.endswith(".xlsx"):
                    kind = "XLSX"
                    extracted = extract_xlsx_preview(data)
                elif name.endswith(".txt") or (doc.mime_type or "").lower().startswith("text/"):
                    kind = "TXT"
                    extracted = extract_plain_text(data)

                if not kind:
                    await reply_formatted(
                        message,
                        "📎 Понимаю **PDF/DOCX/XLSX/TXT**.\n\n"
                        "🧷 Пришли файл с подписью **«Свин, достань текст из файла»** "
                        "или ответь реплаем на файл.",
                    )
                    return

                if not extracted:
                    await reply_formatted(
                        message,
                        f"📎 **{kind}** пустой или текст не извлёкся.\n\n"
                        "Если это сканы — нужна OCR.",
                    )
                    return

                cleaned = _redact_secrets(extracted).strip()
                # XLSX уже форматируется построчно — сохраняем переносы строк.
                snippet = cleaned if kind == "XLSX" else cleaned.replace("\n", " ")
                if len(snippet) > 2000:
                    snippet = snippet[:2000] + "…"
                await reply_formatted(
                    message,
                    f"📎 **{kind} → текст**\n\n🧾 {snippet}",
                )
                return

        if is_trigger_list_question(text):
            reply = store.triggers_list_markdown(message.chat.id)
            logger.info(
                "trigger_list chat=%s reply_chars=%s",
                message.chat.id,
                len(reply),
            )
            await reply_formatted(message, reply)
            return

        if is_capabilities_question(text):
            await reply_formatted(message, capabilities_markdown())
            return

        if settings.web_search_enabled:
            web_reply = await try_web_search_reply(message)
            if web_reply:
                await reply_photo_then_text(
                    message, web_reply.text, web_reply.photo_bytes
                )
                return

        if settings.ai_enabled:
            if is_chat_examples_request(text):
                reply = await chat_examples_markdown(message.chat.id)
                logger.info("chat_examples chat=%s", message.chat.id)
                await reply_formatted(message, reply)
                return

            tone_reply = await try_personality_or_roster(message)
            if tone_reply:
                await reply_formatted(message, tone_reply)
                return

            if is_who_in_chat_question(text):
                reply = await who_in_chat_reply(message.chat.id)
                if reply:
                    await reply_formatted(message, reply)
                    return

            user_log = await user_messages_markdown(message.chat.id, text)
            if user_log:
                await reply_formatted(message, user_log)
                return

            if settings.games_enabled:
                routed = await route_intent(text)
                if routed["is_game_action"] and routed["game_id"] != "none":
                    data = await execute_game_action(
                        chat_id=message.chat.id,
                        telegram_user_id=uid,
                        username=message.from_user.username,
                        game_id=routed["game_id"],
                        action_type=routed["action_type"],
                        payload=routed["payload"],
                    )
                    resp = render_game_response(routed["game_id"], routed["action_type"], data)
                    await reply_formatted(message, resp)
                    return

            if not ai_quota.can_ask(uid):
                await message.reply(ai_quota.limit_exceeded_message())
                return

            prompt, system = await svin_prompt_with_memory(message.chat.id, text)
            answer = await gpt.reply(prompt, system=system)
            ai_quota.record(uid)
            await reply_formatted(message, answer)
        else:
            # AI выключен — отвечаем заглушкой
            await reply_formatted(
                message,
                "🐷 ИИ-режим выключен. Могу скачать видео по ссылке Instagram.",
            )
    except Exception as e:
        logger.error("svin_ai error: %s", e, exc_info=True)
        await reply_formatted(message, yandex_error_message())
