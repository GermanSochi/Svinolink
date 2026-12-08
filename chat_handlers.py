from __future__ import annotations

import asyncio
import datetime
import logging
import os
import re
import io
import time

from aiogram import Bot, F, Router
from aiogram.filters import BaseFilter, StateFilter
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Message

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
from message_urls import message_has_instagram_link, url_from_message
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

TELEGRAM_MAX_BYTES = 52_428_800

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
    """Любое сообщение с instagram.com в тексте, подписи или entity."""

    async def __call__(self, message: Message) -> bool:
        blob = (message.text or "") + " " + (message.caption or "")
        if "instagram.com" in blob.lower():
            return True
        return message_has_instagram_link(message)


IG_LINK_FILTER = InstagramAnyFilter()


_ig_caption_cache: dict[str, str] = {}
_ig_handled: dict[tuple, float] = {}   # (chat_id, message_id) -> когда взяли в работу
_ig_inflight: dict[tuple, float] = {}  # (chat_id, url) -> идёт обработка прямо сейчас


async def handle_instagram_link(message: Message, bot: Bot) -> None:
    from config import settings
    from instagram_download import instagram_user_message
    from bot_stats import bot_stats
    bot_stats.record_message()

    if not settings.instagram_is_active():
        await message.answer(instagram_user_message())
        return

    clean_url: str | None = None
    text = message.text or message.caption or ""
    logger.info(
        "instagram_handler chat=%s type=%s text=%r",
        message.chat.id,
        message.chat.type,
        text[:200],
    )

    store.register_chat(
        message.chat.id,
        title=message.chat.title,
        chat_type=message.chat.type,
    )

    from instagram_download import DOWNLOAD_TOTAL_TIMEOUT_SEC, download_instagram_video, remove_files, is_photo_file
    from instagram_urls import is_instagram_media_url

    clean_url = url_from_message(message)
    if not clean_url:
        await message.answer("🐷 Не вытащил ссылку из сообщения.")
        return
    if not is_instagram_media_url(clean_url):
        # Молча пропускаем ссылки на аккаунты и прочий не-медиа контент
        logger.info("IG non-media URL, ignoring: %s", clean_url)
        return

    logger.info("IG clean_url=%s", clean_url)

    # ── Защита от дублей ──
    # Одно сообщение и одна ссылка в чате обрабатываются строго один раз:
    # повторная доставка апдейта / спам одной ссылкой / ретрай не плодят копии.
    now = time.monotonic()
    for _d in (_ig_handled, _ig_inflight):
        for _k in [k for k, t in _d.items() if now - t > 900]:
            _d.pop(_k, None)
    guard_key = (message.chat.id, message.message_id)
    url_key = (message.chat.id, clean_url)
    if guard_key in _ig_handled or url_key in _ig_inflight:
        logger.info("IG duplicate ignored chat=%s msg=%s url=%s", message.chat.id, message.message_id, clean_url)
        return
    _ig_handled[guard_key] = now
    _ig_inflight[url_key] = now
    try:
        await _ig_process(message, bot, clean_url)
    finally:
        _ig_inflight.pop(url_key, None)


async def _ig_process(message: Message, bot: Bot, clean_url: str) -> None:
    from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
    from bot_stats import bot_stats
    from instagram_download import (
        DOWNLOAD_TOTAL_TIMEOUT_SEC,
        _download_semaphore,
        download_instagram_video,
        is_photo_file,
        remove_files,
    )

    MAX_DOWNLOAD_RETRIES = 3
    RETRY_DELAY_SEC = 5
    last_error: Exception | None = None
    file_paths: list | None = None
    caption = ""

    # ── Фаза 1: скачивание. Ретраи только здесь: в Telegram ещё ничего не ушло ──
    for download_attempt in range(MAX_DOWNLOAD_RETRIES):
        try:
            async with _download_semaphore:
                file_paths, caption = await asyncio.wait_for(
                    download_instagram_video(clean_url),
                    timeout=DOWNLOAD_TOTAL_TIMEOUT_SEC,
                )
            last_error = None
            break
        except asyncio.TimeoutError:
            logger.error("instagram download total timeout (%ss)", DOWNLOAD_TOTAL_TIMEOUT_SEC)
            last_error = RuntimeError("timeout")
        except Exception as e:
            last_error = e
            logger.warning(
                "instagram download attempt %s/%s failed: %s",
                download_attempt + 1,
                MAX_DOWNLOAD_RETRIES,
                e,
            )
        if download_attempt < MAX_DOWNLOAD_RETRIES - 1:
            logger.info("retry %s/%s after %ss", download_attempt + 2, MAX_DOWNLOAD_RETRIES, RETRY_DELAY_SEC)
            await asyncio.sleep(RETRY_DELAY_SEC)

    # ── Фаза 2: отправка в Telegram. Повторно файл НЕ шлём, если неясно, дошёл ли он ──
    if file_paths is not None:
        try:
            total_size = sum(os.path.getsize(p) for p in file_paths)
            if total_size > TELEGRAM_MAX_BYTES:
                await message.answer(video_too_heavy_message(clean_url))
                return

            async def _send() -> None:
                _donate_caption = _build_caption()
                if len(file_paths) > 1 and all(is_photo_file(p) for p in file_paths):
                    media = []
                    for i, p in enumerate(file_paths[:10]):  # Telegram max 10
                        kw: dict = {"media": FSInputFile(p)}
                        if i == 0:
                            kw["caption"] = _donate_caption
                        media.append(InputMediaPhoto(**kw))
                    await message.answer_media_group(media=media, reply_to_message_id=message.message_id)
                elif is_photo_file(file_paths[0]):
                    await message.answer_photo(
                        photo=FSInputFile(file_paths[0]),
                        caption=_donate_caption,
                        reply_to_message_id=message.message_id,
                    )
                else:
                    await message.answer_video(
                        video=FSInputFile(file_paths[0]),
                        caption=_donate_caption,
                        reply_to_message_id=message.message_id,
                        supports_streaming=True,
                    )

            sent_ok = False
            for flood_attempt in range(3):
                try:
                    await _send()
                    sent_ok = True
                    break
                except TelegramRetryAfter as e:
                    # Flood control: Telegram точно НЕ принял файл — можно повторить после паузы
                    logger.warning("tg flood wait %ss (attempt %s/3)", e.retry_after, flood_attempt + 1)
                    await asyncio.sleep(e.retry_after + 1)
                except TelegramNetworkError as e:
                    # Таймаут/обрыв: файл мог уже дойти. Повтор = дубль, поэтому НЕ повторяем.
                    logger.error("tg send outcome unknown (no resend) %s: %s", clean_url, e)
                    bot_stats.record_error(f"IG send unknown (no resend): {str(e)[:80]}")
                    return
                except Exception as e:
                    # Ошибка API (Telegram отверг запрос) — не доставлено; один понятный ответ вместо спама
                    logger.warning("tg send rejected %s: %s", clean_url, e)
                    bot_stats.record_error(f"IG send rejected: {str(e)[:100]}")
                    if "/p/" not in clean_url:
                        await message.answer(map_instagram_error(e, clean_url))
                    return
            if not sent_ok:
                return

            # ── Шуточные стикеры (только таргет; всегда нефатально) ──
            if sent_ok:
                await _maybe_send_joke_stickers(message, bot)

            # ── Кнопка «Описание» — отдельным сообщением (всегда нефатально) ──
            if caption.strip():
                try:
                    cache_key = f"{message.chat.id}:{message.message_id}:{clean_url}"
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
            return
        finally:
            try:
                remove_files(file_paths)
            except Exception:
                pass

    # ── Все попытки скачивания исчерпаны ──
    if last_error is not None:
        error_text = str(last_error).lower()
        # Уведомляем админа при протухании cookies
        if "cookie" in error_text or "сессия" in error_text or "login" in error_text:
            from instagram_download import _notify_admin_cookies_expired
            await _notify_admin_cookies_expired(bot)
            # Молча выходим — не спамим пользователя
            return
        # Молча пропускаем ошибки для /p/ фото и аккаунтов (не спамим пользователя)
        if "/p/" in clean_url:
            bot_stats.record_error(f"IG photo fail (silent): {str(last_error)[:100]}")
            logger.warning("IG photo download failed for %s (silent): %s", clean_url, last_error)
            return

        if isinstance(last_error, RuntimeError) and str(last_error) == "timeout":
            bot_stats.record_error(f"IG timeout {DOWNLOAD_TOTAL_TIMEOUT_SEC}s: {clean_url}")
            await message.answer(instagram_timeout_message())
        else:
            bot_stats.record_error(f"IG error: {str(last_error)[:100]}")
            await message.answer(map_instagram_error(last_error, clean_url))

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
