import asyncio
import unittest
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendMessage
from aiogram.types import Chat, Message, MessageEntity, Update, User

import chat_handlers
import instagram_download as downloader
from bot_stats import BotStats
from config import settings
from instagram_urls import extract_instagram_url, instagram_preview_url

POST = "https://www.instagram.com/p/Test_Code"
REEL = "https://www.instagram.com/reel/DgqDew5NQvK"


class InstagramDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = Bot("123456:LOCAL_TEST")
        self.addAsyncCleanup(self.bot.session.close)
        self.send = self.enterContext(patch.object(type(self.bot), "__call__", new_callable=AsyncMock))
        self.enterContext(patch.object(settings, "instagram_paused", False))
        self.enterContext(patch.object(settings, "public_base_url", "https://bot.example"))
        self.primary = self.enterContext(patch.object(chat_handlers, "primary_available", new_callable=AsyncMock))
        self.primary.return_value = True
        self.reserve = self.enterContext(patch.object(chat_handlers.public_reels, "get", new_callable=AsyncMock))
        self.reserve.return_value = "https://scontent.cdninstagram.com/video.mp4"
        self.enterContext(patch.object(chat_handlers, "store"))
        self.enterContext(patch.object(chat_handlers, "_ig_handled", {}))
        self.stats = self.enterContext(patch("bot_stats.bot_stats", new=BotStats()))
        self.resolve = self.enterContext(patch.object(downloader, "resolve_instagram_source"))
        self.download = self.enterContext(patch.object(downloader, "download_instagram_video"))
        self.dp = Dispatcher()
        self.dp.message.register(chat_handlers.handle_instagram_link, chat_handlers.IG_LINK_FILTER)

    async def post(self, text=None, *, mid=21, **kwargs):
        message = Message(
            message_id=mid, date=datetime.now(timezone.utc), chat=Chat(id=-10, type="supergroup"),
            from_user=User(id=20, is_bot=False, first_name="Test"), text=text, **kwargs,
        )
        await self.dp.feed_update(self.bot, Update(update_id=mid, message=message))

    async def test_screenshot_reel_sends_one_link_without_attachment_or_description(self):
        with patch.object(chat_handlers, "_AD_UNTIL", date.max):
            await self.post(REEL + "/?dmpr=cGd1Mnl0cDhyZnR6")
        self.send.assert_awaited_once()
        method = self.send.await_args.args[0]
        self.assertIsInstance(method, SendMessage)
        preview = "https://kkinstagram.com/reel/DgqDew5NQvK"
        self.assertEqual(method.text, "Донат свину\n\n──────────\n\nДима Очень Красивый")
        self.assertEqual(
            {(e.type, e.extract_from(method.text), e.url) for e in method.entities},
            {("text_link", "Донат свину", "https://clck.ru/3UaRGo"),
             ("blockquote", "Дима Очень Красивый", None), ("bold", "Дима Очень Красивый", None),
             ("italic", "Дима Очень Красивый", None)},
        )
        self.assertEqual(method.reply_parameters.message_id, 21)
        self.assertIsNone(method.reply_markup)
        self.assertEqual(method.link_preview_options.url, preview)
        self.assertTrue(method.link_preview_options.prefer_large_media)
        self.assertTrue(method.link_preview_options.show_above_text)
        self.assertNotIn("Описание", method.text)
        self.assertNotIn("dmpr", method.text)
        self.assertIsNotNone(self.stats.last_ig_preview_ms)
        self.resolve.assert_not_called()
        self.download.assert_not_called()

    async def test_donation_link_after_ad_expiry(self):
        with patch.object(chat_handlers, "_AD_UNTIL", date.min):
            await self.post(POST)
        method = self.send.await_args.args[0]
        self.assertEqual(method.text, "Донат свину")
        self.assertEqual([e.url for e in method.entities], ["https://clck.ru/3UaRGo"])
        self.assertEqual(method.link_preview_options.url, "https://kkinstagram.com/p/Test_Code")

    async def test_redelivered_update_is_ignored_but_a_new_message_gets_a_reply(self):
        await asyncio.gather(self.post(REEL), self.post(REEL))
        await self.post(REEL, mid=22)
        self.assertEqual(self.send.await_count, 2)
        self.assertTrue(all(isinstance(c.args[0], SendMessage) for c in self.send.await_args_list))
        self.resolve.assert_not_called()

    async def test_caption_entity_and_post_alias(self):
        await self.post(caption="клип", caption_entities=[
            MessageEntity(type="text_link", offset=0, length=4, url="https://instagram.com/demo/reels/Test_Code/?igsh=id"),
        ])
        self.assertEqual(self.send.await_args.args[0].link_preview_options.url, "https://kkinstagram.com/reel/Test_Code")

    async def test_share_and_story_use_original_link(self):
        for mid, suffix in enumerate(("share/reel/TestToken", "stories/test/1234"), start=1):
            url = f"https://www.instagram.com/{suffix}"
            await self.post(url, mid=mid)
            self.assertEqual(self.send.await_args.args[0].link_preview_options.url, url)
        self.download.assert_not_called()

    async def test_no_loop_for_existing_preview_url(self):
        await self.post("https://kkinstagram.com/reel/Test_Code")
        self.send.assert_not_awaited()

    async def test_pause_stops_preview(self):
        with patch.object(settings, "instagram_paused", True):
            await self.post(REEL)
        self.send.assert_awaited_once()
        self.assertIn("паузе", self.send.await_args.args[0].text)
        self.assertIsNone(self.stats.last_ig_preview_ms)

    async def test_rejected_preview_reports_failure_without_repeating_the_link(self):
        self.send.side_effect = [TelegramBadRequest(SendMessage(chat_id=-10, text="test"), "WEBPAGE_CURL_FAILED"), True]
        await self.post(POST)
        method = self.send.await_args.args[0]
        self.assertIn("Превью недоступно.", method.text)
        self.assertEqual([e.url for e in method.entities if e.url], ["https://clck.ru/3UaRGo"])
        self.assertTrue(method.link_preview_options.is_disabled)
        self.assertEqual(self.send.await_count, 2)
        self.assertIsNone(self.stats.last_ig_preview_ms)

    async def test_network_timeout_does_not_send_twice(self):
        self.send.side_effect = TelegramNetworkError(SendMessage(chat_id=-10, text="test"), "timeout")
        with self.assertRaises(TelegramNetworkError):
            await self.post(POST)
        await self.post(POST)
        self.send.assert_awaited_once()

    async def test_rate_limit_retries_same_link(self):
        self.send.side_effect = [TelegramRetryAfter(SendMessage(chat_id=-10, text="test"), "retry", 1), True]
        with patch.object(chat_handlers.asyncio, "sleep", new_callable=AsyncMock) as sleep:
            await self.post(REEL)
        sleep.assert_awaited_once_with(2)
        self.assertEqual(self.send.await_args_list[0].args[0].text, self.send.await_args.args[0].text)

    async def test_old_description_button_only_acknowledges_tap(self):
        callback = SimpleNamespace(answer=AsyncMock(), message=SimpleNamespace(answer=AsyncMock()))
        await chat_handlers.handle_ig_text_callback(callback)
        callback.answer.assert_awaited_once()
        callback.message.answer.assert_not_awaited()

    async def test_primary_outage_and_recovery(self):
        self.primary.side_effect = [False, True]
        await self.post(REEL)
        await self.post(REEL, mid=22)
        urls = [call.args[0].link_preview_options.url for call in self.send.await_args_list]
        self.assertEqual(urls, ["https://bot.example/ig/reel/DgqDew5NQvK", instagram_preview_url(REEL)])
        self.reserve.assert_awaited_once_with("DgqDew5NQvK")

    async def test_telegram_rejects_primary_then_accepts_backup(self):
        self.send.side_effect = [TelegramBadRequest(SendMessage(chat_id=-10, text="test"), "WEBPAGE_CURL_FAILED"), True]
        await self.post(REEL)
        self.assertEqual(self.send.await_count, 2)
        self.assertEqual(self.send.await_args.args[0].link_preview_options.url, "https://bot.example/ig/reel/DgqDew5NQvK")

    async def test_both_sources_unavailable(self):
        self.primary.return_value = False
        self.reserve.return_value = None
        await self.post(REEL)
        self.send.assert_awaited_once()
        self.assertTrue(self.send.await_args.args[0].link_preview_options.is_disabled)

    def test_preview_uses_only_public_post_permalink(self):
        self.assertEqual(instagram_preview_url(POST), "https://kkinstagram.com/p/Test_Code")
        self.assertIsNone(instagram_preview_url("https://www.instagram.com/s/abc?story_media_id=1"))
        self.assertIsNone(extract_instagram_url("https://kkinstagram.com/reel/Test_Code"))


class InstagramSourceTests(unittest.IsolatedAsyncioTestCase):
    async def test_public_lookup_finishes_while_private_lookup_is_stalled(self):
        private_started = asyncio.Event()
        private_stopped = asyncio.Event()
        source = downloader.InstagramSource(video_url="https://cdn.example/clip.mp4", direct_connection=True)

        async def private(url):
            private_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                private_stopped.set()

        async def public(url, *, public):
            self.assertTrue(public)
            await private_started.wait()
            return source

        with (
            patch.object(type(settings), "instagram_has_credentials", return_value=True),
            patch.object(downloader, "_private_source", side_effect=private),
            patch.object(downloader, "_ytdlp_source", side_effect=public),
        ):
            result = await asyncio.wait_for(downloader.resolve_instagram_source(REEL), 1)
        self.assertEqual(result, source)
        self.assertTrue(private_stopped.is_set())

    async def test_video_cover_is_not_returned_as_a_photo(self):
        media = {"media_type": 2, "image_versions2": {"candidates": [{"url": "cover"}]}}
        response = SimpleNamespace(status=200, json=AsyncMock(return_value={"items": [media]}))

        @asynccontextmanager
        async def get_info(*args, **kwargs):
            yield response

        session = SimpleNamespace(get=Mock(side_effect=get_info))

        @asynccontextmanager
        async def fake_session():
            yield session

        with (
            patch.object(downloader, "_load_cookies_dict", return_value={"sessionid": "test"}),
            patch.object(downloader, "_aiohttp_session", fake_session),
        ):
            self.assertIsNone(await downloader._download_via_private_api(POST))
        session.get.assert_called_once()
