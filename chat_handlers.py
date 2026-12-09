from __future__ import annotations

import asyncio
import datetime
import logging
import re
import io
import time
from urllib.parse import urlsplit

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import BaseFilter, StateFilter
from aiogram.types import CallbackQuery, LinkPreviewOptions, Message
from aiogram.utils.formatting import BlockQuote, Bold, Italic, Text, TextLink, as_list

import ai_quota
from config import settings
from deps import gpt, store
from chat_examples import chat_examples_markdown

_DONATION_URL = "https://clck.ru/3UaRGo"
# ── Реклама в подписи: ровно 1 месяц (с 12.11.2026 по 12.12.2026 включительно) ──
_AD_TEXT = "Дима Очень Красивый"
_AD_UNTIL = datetime.date(2026, 12, 12)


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
from bot_messages import yandex_error_message
from personality_commands import try_personality_or_roster
from web_search_handlers import try_web_search_reply
from message_urls import url_from_message
from instagram_urls import instagram_preview_url
from instagram_preview import backup_url, primary_available, public_reels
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


_ig_handled: dict[tuple[int, int], float] = {}


async def handle_instagram_link(message: Message, bot: Bot) -> None:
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
        from instagram_download import INSTAGRAM_PAUSED_MSG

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
    primary = instagram_preview_url(clean_url) or clean_url
    backup = backup_url(clean_url)
    candidates = [primary]
    if backup:
        candidates = [primary, backup] if await primary_available(primary) else [backup]
    try:
        for url in candidates:
            if url == backup and not await public_reels.get(url.rsplit("/", 1)[1]):
                continue
            options = LinkPreviewOptions(url=url, prefer_large_media=True, show_above_text=True, is_disabled=False)
            try:
                await _reply_with_preview(message, options)
            except TelegramBadRequest as exc:
                if not any(term in exc.message.lower() for term in ("url", "preview", "webpage", "web page")):
                    raise
                continue
            elapsed = round((time.monotonic() - now) * 1000)
            bot_stats.record_instagram_preview(elapsed)
            logger.info("Instagram preview sent via %s in %d ms", "render" if url == backup else urlsplit(url).hostname, elapsed)
            break
        else:
            await _reply_with_preview(message, LinkPreviewOptions(is_disabled=True))
            bot_stats.record_error("Instagram preview unavailable")
    except TelegramAPIError as exc:
        bot_stats.record_error(f"Instagram link reply failed: {type(exc).__name__}")
        raise
    await _maybe_send_joke_stickers(message, bot)


async def _reply_with_preview(message: Message, options: LinkPreviewOptions) -> None:
    lines: list[Text] = [TextLink("Донат свину", url=_DONATION_URL)]
    if options.is_disabled:
        lines.insert(0, Text("Превью недоступно."))
    if datetime.date.today() <= _AD_UNTIL:
        lines.extend([Text("──────────"), BlockQuote(Bold(Italic(_AD_TEXT)))])
    content = as_list(*lines, sep="\n\n").as_kwargs()
    for attempt in range(3):
        try:
            await message.reply(**content, link_preview_options=options)
            return
        except TelegramRetryAfter as exc:
            if attempt == 2:
                raise
            await asyncio.sleep(exc.retry_after + 1)


async def handle_ig_text_callback(callback: CallbackQuery) -> None:
    # Buttons in messages from older deployments can still be clicked.
    await callback.answer("Описание доступно в исходной публикации Instagram.")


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
