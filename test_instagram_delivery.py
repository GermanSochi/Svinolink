import asyncio
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import SendVideo

import instagram_download as downloader
from bot_stats import BotStats
from config import settings
from instagram_urls import extract_instagram_url, instagram_media_key, instagram_preview_url
from store import TriggerStore

POST = "https://www.instagram.com/p/Test_Code"
REEL = "https://www.instagram.com/reel/Test_Code"


class InstagramDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(settings, "data_dir", self.directory))
        self.enterContext(patch.object(settings, "instagram_paused", False))
        import chat_handlers
        self.store = TriggerStore()
        self.enterContext(patch.object(chat_handlers, "store", self.store))
        self.stats = self.enterContext(patch("bot_stats.bot_stats", new=BotStats()))
        self.resolve = self.enterContext(patch.object(downloader, "resolve_instagram_source", return_value=None))
        self.process = chat_handlers._ig_process
        self.bot = SimpleNamespace(id=42)
        self.sent = SimpleNamespace(video=SimpleNamespace(file_id="telegram-id", file_size=4096))
        self.msg = SimpleNamespace(
            chat=SimpleNamespace(id=-1), message_id=5, from_user=None,
            answer_video=AsyncMock(return_value=self.sent), answer_photo=AsyncMock(),
            answer=AsyncMock(), reply=AsyncMock(),
        )

    def video(self):
        path = self.directory / "fixture.mp4"
        path.write_bytes(b"fixture")
        return path

    async def test_public_video_without_credentials(self):
        path = self.video()
        with (
            patch.object(type(settings), "instagram_has_credentials", return_value=False),
            patch.object(downloader, "_download_via_private_api", new_callable=AsyncMock) as private,
            patch.object(downloader, "_download_ytdlp_video", new_callable=AsyncMock, return_value=path),
        ):
            await self.process(self.msg, self.bot, POST)
        private.assert_not_awaited()
        self.msg.answer_video.assert_awaited_once()
        self.assertTrue(self.msg.answer_video.await_args.kwargs["supports_streaming"])
        self.msg.answer_photo.assert_not_awaited()
        self.msg.reply.assert_not_awaited()
        self.assertFalse(path.exists())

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

    async def test_download_failure_requests_preview(self):
        with patch.object(downloader, "download_instagram_video", side_effect=RuntimeError("unavailable")):
            await self.process(self.msg, self.bot, POST)
        self.msg.reply.assert_awaited_once()
        options = self.msg.reply.await_args.kwargs["link_preview_options"]
        self.assertEqual(options.url, "https://kkinstagram.com/p/Test_Code")
        self.assertTrue(options.prefer_large_media)
        self.assertIn(POST, self.msg.reply.await_args.args[0])

    async def test_rejected_video_falls_back_but_ambiguous_delivery_is_not_repeated(self):
        method = SendVideo(chat_id=-1, video="fixture")
        for error, expected_replies in ((TelegramBadRequest, 1), (TelegramNetworkError, 0)):
            with self.subTest(error=error.__name__):
                self.msg.reply.reset_mock()
                self.msg.answer_video.reset_mock()
                self.msg.answer_video.side_effect = error(method=method, message="test")
                path = self.video()
                with patch.object(downloader, "download_instagram_video", return_value=([path], "")):
                    await self.process(self.msg, self.bot, REEL)
                self.msg.answer_video.assert_awaited_once()
                self.assertEqual(self.msg.reply.await_count, expected_replies)
                self.assertFalse(path.exists())

    async def test_url_then_file_id_for_concurrent_permalink_aliases(self):
        self.resolve.return_value = downloader.InstagramSource(video_url="https://cdn.example/clip.mp4", caption="Clip")
        with patch.object(downloader, "download_instagram_video") as download:
            await asyncio.gather(self.process(self.msg, self.bot, REEL), self.process(self.msg, self.bot, POST))
        videos = [call.kwargs["video"] for call in self.msg.answer_video.await_args_list]
        self.assertEqual(videos, ["https://cdn.example/clip.mp4", "telegram-id"])
        counts = self.stats.snapshot()["video_deliveries"]
        self.assertEqual({key: value["count"] for key, value in counts.items()}, {"telegram-url": 1, "file_id": 1})
        self.resolve.assert_awaited_once()
        download.assert_not_awaited()
        self.assertEqual(TriggerStore().get_cached_video(42, instagram_media_key(REEL)), ("telegram-id", "Clip"))
        self.assertIsNone(self.store.get_cached_video(43, instagram_media_key(REEL)))

    async def test_stale_id_then_rejected_url_then_successful_upload(self):
        self.store.cache_video(42, instagram_media_key(POST), "old", "")
        self.resolve.return_value = downloader.InstagramSource(video_url="https://cdn.example/clip.mp4")
        method = SendVideo(chat_id=-1, video="fixture")
        self.msg.answer_video.side_effect = [
            TelegramBadRequest(method, "wrong file identifier"),
            TelegramBadRequest(method, "failed to get HTTP URL content"),
            self.sent,
        ]
        path = self.video()
        with patch.object(downloader, "download_instagram_video", return_value=([path], "caption")) as upload:
            await self.process(self.msg, self.bot, POST)
        upload.assert_awaited_once_with(POST, source=self.resolve.return_value, source_lookup_done=True)
        videos = [c.kwargs["video"] for c in self.msg.answer_video.await_args_list]
        self.assertEqual(videos[:2], ["old", "https://cdn.example/clip.mp4"])
        self.assertEqual(videos[2].path, path)
        self.assertFalse(path.exists())
        self.assertEqual(self.store.get_cached_video(42, instagram_media_key(POST)), ("telegram-id", "caption"))
        self.assertEqual(self.stats.snapshot()["video_deliveries"]["upload"]["count"], 1)

    async def test_unknown_direct_send_does_not_upload_or_cache(self):
        self.resolve.return_value = downloader.InstagramSource(video_url="https://cdn.example/clip.mp4")
        self.msg.answer_video.side_effect = TelegramNetworkError(SendVideo(chat_id=-1, video="fixture"), "timeout")
        with patch.object(downloader, "download_instagram_video") as upload:
            await self.process(self.msg, self.bot, POST)
        upload.assert_not_awaited()
        self.assertIsNone(self.store.get_cached_video(42, instagram_media_key(POST)))
        self.msg.reply.assert_not_awaited()
        self.assertFalse(self.stats.snapshot()["video_deliveries"])

    async def test_known_oversize_direct_video_goes_to_upload(self):
        self.resolve.return_value = downloader.InstagramSource(video_url="https://cdn.example/clip.mp4", size=25 * 1024 * 1024)
        path = self.video()
        with patch.object(downloader, "download_instagram_video", return_value=([path], "")):
            await self.process(self.msg, self.bot, POST)
        self.assertEqual(self.msg.answer_video.await_args.kwargs["video"].path, path)
        self.msg.answer_video.assert_awaited_once()

    async def test_unavailable_progressive_mp4_and_photos_use_existing_upload(self):
        self.resolve.return_value = downloader.InstagramSource(photo_urls=("https://cdn.example/image.jpg",))
        photo = self.directory / "fixture.jpg"
        photo.write_bytes(b"fixture")
        with patch.object(downloader, "download_instagram_video", return_value=([photo], "")) as download:
            await self.process(self.msg, self.bot, POST)
        download.assert_awaited_once_with(POST, source=self.resolve.return_value, source_lookup_done=True)
        self.msg.answer_video.assert_not_awaited()
        self.msg.answer_photo.assert_awaited_once()
        self.assertIsNone(self.store.get_cached_video(42, instagram_media_key(POST)))

    async def test_rejected_cached_id_does_not_remove_newer_entry(self):
        key = instagram_media_key(POST)
        self.store.cache_video(42, key, "new", "caption")
        self.store.discard_cached_video(42, key, "old")
        self.assertEqual(self.store.get_cached_video(42, key), ("new", "caption"))

    def test_preview_uses_only_public_post_permalink(self):
        url = extract_instagram_url("🎥 instagram.com/demo/reels/Test_Code/?igsh=tracking")
        self.assertEqual(instagram_preview_url(url), "https://kkinstagram.com/reel/Test_Code")
        self.assertIsNone(instagram_preview_url("https://www.instagram.com/stories/demo/1234/"))
        self.assertIsNone(instagram_preview_url("https://www.instagram.com/share/reel/ShareToken/"))
        self.assertIsNone(extract_instagram_url("https://kkinstagram.com/reel/Test_Code"))

    async def test_slow_download_upgrades_the_preview_and_caches_native_video(self):
        import chat_handlers

        shown = asyncio.Event()
        preview = SimpleNamespace(edit_media=AsyncMock(return_value=self.sent))

        async def show(*args, **kwargs):
            shown.set()
            return preview

        async def download(*args, **kwargs):
            await asyncio.wait_for(shown.wait(), 1)
            return [self.video()], ""

        self.msg.reply.side_effect = show
        with patch.object(chat_handlers, "IG_PREVIEW_DELAY", 0.01), patch.object(
            downloader, "download_instagram_video", side_effect=download,
        ):
            await self.process(self.msg, self.bot, REEL)
        self.msg.reply.assert_awaited_once()
        self.msg.answer_video.assert_not_awaited()
        preview.edit_media.assert_awaited_once()
        self.assertEqual(self.store.get_cached_video(42, instagram_media_key(REEL)), ("telegram-id", ""))
        await self.process(self.msg, self.bot, REEL)
        self.assertEqual(self.msg.answer_video.await_args.kwargs["video"], "telegram-id")

    async def test_timeout_keeps_the_early_preview_without_a_second_reply(self):
        import chat_handlers

        shown = asyncio.Event()

        async def show(*args, **kwargs):
            shown.set()
            return SimpleNamespace()

        async def slow_lookup(*args):
            await asyncio.wait_for(shown.wait(), 1)

        self.msg.reply.side_effect = show
        self.resolve.side_effect = slow_lookup
        with patch.object(chat_handlers, "IG_PREVIEW_DELAY", 0.01), patch.object(
            downloader, "download_instagram_video", side_effect=asyncio.TimeoutError,
        ):
            await self.process(self.msg, self.bot, REEL)
        self.msg.reply.assert_awaited_once()
        self.msg.answer_video.assert_not_awaited()
        self.assertIsNone(self.store.get_cached_video(42, instagram_media_key(REEL)))

    async def test_direct_send_stays_in_flight_while_preview_is_shown(self):
        import chat_handlers

        self.resolve.return_value = downloader.InstagramSource(video_url="https://cdn.example/clip.mp4")
        preview = SimpleNamespace(delete=AsyncMock(), edit_media=AsyncMock())
        send_started, preview_shown = asyncio.Event(), asyncio.Event()

        async def send(**kwargs):
            send_started.set()
            await asyncio.wait_for(preview_shown.wait(), 1)
            return self.sent

        async def show(*args, **kwargs):
            self.assertTrue(send_started.is_set())
            preview_shown.set()
            return preview

        self.msg.answer_video.side_effect = send
        self.msg.reply.side_effect = show
        with patch.object(chat_handlers, "IG_PREVIEW_DELAY", 0.02):
            await self.process(self.msg, self.bot, REEL)
        self.msg.answer_video.assert_awaited_once()
        self.msg.reply.assert_awaited_once()
        preview.delete.assert_awaited_once()
        preview.edit_media.assert_not_awaited()
        self.assertEqual(self.store.get_cached_video(42, instagram_media_key(REEL)), ("telegram-id", ""))
        timing = self.stats.snapshot()["video_deliveries"]["telegram-url"]
        self.assertGreater(timing["telegram_ms"], 0)
        self.assertLessEqual(timing["telegram_ms"], timing["last_ms"])

    async def test_slow_rejection_upgrades_the_existing_preview_with_upload(self):
        import chat_handlers

        self.resolve.return_value = downloader.InstagramSource(video_url="https://cdn.example/clip.mp4")
        preview = SimpleNamespace(delete=AsyncMock(), edit_media=AsyncMock(return_value=self.sent))
        shown = asyncio.Event()

        async def show(*args, **kwargs):
            shown.set()
            return preview

        async def reject(**kwargs):
            await asyncio.wait_for(shown.wait(), 1)
            raise TelegramBadRequest(SendVideo(chat_id=-1, video="fixture"), "failed to get HTTP URL content")

        path = self.video()
        self.msg.reply.side_effect = show
        self.msg.answer_video.side_effect = reject
        with patch.object(chat_handlers, "IG_PREVIEW_DELAY", 0.01), patch.object(
            downloader, "download_instagram_video", return_value=([path], ""),
        ):
            await self.process(self.msg, self.bot, REEL)
        self.msg.reply.assert_awaited_once()
        self.msg.answer_video.assert_awaited_once()
        self.assertEqual(preview.edit_media.await_args.kwargs["media"].media.path, path)
        preview.delete.assert_not_awaited()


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
