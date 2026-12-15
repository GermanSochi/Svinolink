import asyncio
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import DeleteMessage, EditMessageCaption, EditMessageMedia, EditMessageText, SendMediaGroup, SendMessage, SendVideo
from aiogram.types import Chat, FSInputFile, Message, MessageEntity, Update, User, Video

import chat_handlers
from instagram_album import Album, Slide
import instagram_download as downloader
import instagram_native as native
from bot_stats import BotStats
from config import settings
from instagram_urls import extract_instagram_url, instagram_preview_url

POST = 'https://www.instagram.com/p/Test_Code'
REEL = 'https://www.instagram.com/reel/DgqDew5NQvK'
MP4 = 'https://scontent.cdninstagram.com/demo.mp4'


class InstagramDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = Bot('123456:LOCAL_TEST')
        self.addAsyncCleanup(self.bot.session.close)
        self.send = self.enterContext(patch.object(type(self.bot), '__call__', new_callable=AsyncMock))
        self.send.side_effect = self.telegram
        self.enterContext(patch.object(settings, 'instagram_paused', False))
        self.enterContext(patch.object(chat_handlers, '_ad_text', return_value='Донаты приветствуются'))  # текст случайный — в тестах фиксируем
        self.enterContext(patch.object(chat_handlers, 'store'))
        self.enterContext(patch.object(chat_handlers, '_ig_handled', {}))
        self.enterContext(patch.dict(native._next_frame_at, clear=True))
        self.store = self.enterContext(patch.object(native, 'store'))
        self.store.get_cached_video.return_value = None
        self.stats = self.enterContext(patch('bot_stats.bot_stats', new=BotStats()))
        self.enterContext(patch.object(native, 'bot_stats', self.stats))
        self.primary = self.enterContext(patch.object(native, 'primary_media', new_callable=AsyncMock))
        self.primary.return_value = downloader.InstagramSource(video_url=MP4, size=1024, direct_connection=True)
        self.reserve = self.enterContext(patch.object(native.public_reels, 'get', new_callable=AsyncMock))
        self.reserve.return_value = self.primary.return_value
        self.download = self.enterContext(patch.object(native, '_download_source', new_callable=AsyncMock))
        self.page_download = self.enterContext(patch.object(native, '_download_ytdlp_video', new_callable=AsyncMock))
        self.page_download.side_effect = RuntimeError('No public video')
        self.album = self.enterContext(patch.object(native, 'find_album', new_callable=AsyncMock))
        self.album.return_value = None
        self.chat = Chat(id=-10, type='supergroup')
        self.dp = Dispatcher()
        self.dp.message.register(chat_handlers.handle_instagram_link, chat_handlers.IG_LINK_FILTER)

    def telegram(self, method):
        fields = {}
        if isinstance(method, (EditMessageMedia, SendVideo)):
            fields['video'] = Video(file_id='cached', file_unique_id='u', width=480, height=800, duration=12)
            content = method.media if isinstance(method, EditMessageMedia) else method
            fields.update(caption=content.caption, caption_entities=content.caption_entities)
        return Message(chat=self.chat, date=datetime.now(timezone.utc), message_id=71, **fields).as_(self.bot)

    async def post(self, text=REEL, *, mid=21, **kwargs):
        message = Message(message_id=mid, date=datetime.now(timezone.utc), chat=self.chat,
                          from_user=User(id=20, is_bot=False, first_name='Test'), text=text, **kwargs)
        await self.dp.feed_update(self.bot, Update(update_id=mid, message=message))

    @property
    def methods(self):
        return [call.args[0] for call in self.send.await_args_list]

    async def test_placeholder_is_acknowledged_before_lookup_then_edited_in_place(self):
        async def lookup(url):
            self.assertEqual(len(self.methods), 1)
            self.assertEqual(self.methods[0].text, 'Загружаю видео…\n[ ( •(oo)•)     🍄 ]')
            entity, = self.methods[0].entities
            self.assertEqual((entity.type, entity.extract_from(self.methods[0].text)), ('code', native._PIG_FRAMES[0]))
            self.assertIsNotNone(self.stats.last_ig_ack_ms)
            return downloader.InstagramSource(video_url=MP4, direct_connection=True)
        self.primary.side_effect = lookup
        with patch.object(chat_handlers, '_AD_UNTIL', date.max), patch.object(chat_handlers, '_ad_text', return_value='Донаты приветствуются'):
            await self.post(REEL + '/?dmpr=tracking')
        status, edit = self.methods
        self.assertIsInstance(status, SendMessage)
        self.assertEqual(status.reply_parameters.message_id, 21)
        self.assertIsInstance(edit, EditMessageMedia)
        self.assertEqual((edit.chat_id, edit.message_id), (-10, 71))
        self.assertEqual((edit.media.type, edit.media.media, edit.media.supports_streaming), ('video', MP4, True))
        self.assertEqual(edit.media.caption, 'Донат свину\n\n──────────\n\nДонаты приветствуются')
        self.assertEqual({(e.type, e.extract_from(edit.media.caption), e.url) for e in edit.media.caption_entities},
                         {('text_link', 'Донат свину', 'https://clck.ru/3UaRGo'), ('blockquote', 'Донаты приветствуются', None),
                          ('bold', 'Донаты приветствуются', None), ('italic', 'Донаты приветствуются', None)})
        self.store.cache_video.assert_called_once_with(self.bot.id, 'DgqDew5NQvK', 'cached', '')
        self.reserve.assert_not_awaited()
        self.download.assert_not_awaited()

    async def test_pig_animates_in_place_during_a_slow_media_edit(self):
        transferring = asyncio.Event()
        loop_complete = asyncio.Event()
        frames = []

        async def telegram(method, **kwargs):
            if isinstance(method, EditMessageMedia):
                transferring.set()
                await asyncio.wait_for(loop_complete.wait(), 2)
            elif isinstance(method, EditMessageText) and transferring.is_set():
                self.assertEqual((method.chat_id, method.message_id), (-10, 71))
                frames.append(method.text.splitlines()[1])
                if len(frames) == len(native._PIG_FRAMES) + 1:
                    loop_complete.set()
            return self.telegram(method)

        self.send.side_effect = telegram
        with patch.object(native, '_FIRST_FRAME_DELAY', 0.001), patch.object(native, '_FRAME_INTERVAL', 0.002):
            await self.post()
        self.assertEqual(set(frames), set(native._PIG_FRAMES))
        self.assertEqual(frames[0], frames[len(native._PIG_FRAMES)])
        self.assertEqual(sum(isinstance(m, SendMessage) for m in self.methods), 1)
        self.assertEqual(self.stats.video_deliveries['url']['count'], 1)

    async def test_last_frame_landing_after_video_is_replaced_with_formatted_caption(self):
        frame_started = asyncio.Event()
        video_applied = asyncio.Event()
        applied = []

        async def telegram(method, **kwargs):
            if isinstance(method, EditMessageText):
                frame_started.set()
                await video_applied.wait()
                applied.append(method.text)
            elif isinstance(method, EditMessageMedia):
                await frame_started.wait()
                applied.append(method.media.caption)
                video_applied.set()
            elif isinstance(method, EditMessageCaption):
                applied.append(method.caption)
            return self.telegram(method)

        self.send.side_effect = telegram
        with patch.object(native, '_FIRST_FRAME_DELAY', 0.001), patch.object(chat_handlers, '_AD_UNTIL', date.max), patch.object(chat_handlers, '_ad_text', return_value='Донаты приветствуются'):
            await asyncio.wait_for(self.post(), 2)
        media = next(m for m in self.methods if isinstance(m, EditMessageMedia))
        final = self.methods[-1]
        self.assertIsInstance(final, EditMessageCaption)
        self.assertEqual((final.chat_id, final.message_id), (media.chat_id, media.message_id))
        self.assertEqual(applied, [media.media.caption, 'Загружаю видео…\n' + native._PIG_FRAMES[1], media.media.caption])
        self.assertEqual(final.caption_entities, media.media.caption_entities)
        self.assertEqual(sum(isinstance(m, EditMessageMedia) for m in self.methods), 1)

    async def test_retained_loader_on_cached_media_is_fixed_without_uploading_again(self):
        def telegram(method):
            response = self.telegram(method)
            if isinstance(method, EditMessageMedia):
                return response.model_copy(update={'caption': 'Загружаю видео…'})
            if isinstance(method, EditMessageCaption):
                raise TelegramBadRequest(method, 'Bad Request: message is not modified')
            return response

        self.send.side_effect = telegram
        with patch.object(native, 'get_reel_file_id', AsyncMock(return_value='from-postgres')):
            await self.post()
        self.assertEqual([type(m) for m in self.methods], [SendMessage, EditMessageMedia, EditMessageCaption])
        self.assertEqual(self.methods[-1].caption, self.methods[1].media.caption)
        self.assertEqual(self.stats.video_deliveries['file_id']['count'], 1)
        self.primary.assert_not_awaited()

    async def test_missing_caption_formatting_retries_only_the_caption_after_upload(self):
        self.primary.return_value = downloader.InstagramSource(video_url=MP4, size=native.URL_MAX_BYTES + 1)
        caption_calls = 0

        def telegram(method):
            nonlocal caption_calls
            response = self.telegram(method)
            if isinstance(method, EditMessageMedia):
                return response.model_copy(update={'caption_entities': None})
            if isinstance(method, EditMessageCaption):
                caption_calls += 1
                if caption_calls == 1:
                    raise TelegramNetworkError(method, 'timeout')
            return response

        self.send.side_effect = telegram
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / 'clip.mp4'
            path.touch()
            self.download.return_value = ([path], '')
            with patch.object(asyncio, 'sleep', new_callable=AsyncMock):
                await self.post()
        self.assertEqual([type(m) for m in self.methods],
                         [SendMessage, EditMessageMedia, EditMessageCaption, EditMessageCaption])
        self.assertEqual(self.methods[-1], self.methods[-2])
        self.assertEqual(self.methods[-1].caption_entities, self.methods[1].media.caption_entities)
        self.store.cache_video.assert_called_once()

    async def test_frame_cadence_includes_telegram_round_trip(self):
        now = 0.0
        starts = []
        done = asyncio.Event()

        async def tick(waiter, *, timeout):
            nonlocal now
            waiter.close()
            now += timeout
            raise TimeoutError

        async def telegram(method, **kwargs):
            nonlocal now
            starts.append(now)
            now += 0.25
            if len(starts) == 4:
                done.set()
            return self.telegram(method)

        self.send.side_effect = telegram
        with (patch.object(native, 'time', SimpleNamespace(monotonic=lambda: now)),
              patch.object(native.asyncio, 'wait_for', tick)):
            await native._animate(self.bot, self.telegram(None), REEL, done)
        self.assertEqual(starts, [0.5, 1.5, 2.5, 3.5])

    async def test_animation_flood_wait_does_not_hold_up_video(self):
        limited = asyncio.Event()

        async def lookup(url):
            await asyncio.wait_for(limited.wait(), 2)
            return downloader.InstagramSource(video_url=MP4, direct_connection=True)

        async def telegram(method, **kwargs):
            if isinstance(method, EditMessageText):
                limited.set()
                raise TelegramRetryAfter(method, 'retry later', 60)
            return self.telegram(method)

        self.primary.side_effect = lookup
        self.send.side_effect = telegram
        with patch.object(native, '_FIRST_FRAME_DELAY', 0.001):
            await asyncio.wait_for(self.post(), 2)
        self.assertEqual([type(m) for m in self.methods], [SendMessage, EditMessageText, EditMessageMedia])

    async def test_photo_preview_waits_for_in_flight_frame(self):
        frame_started = asyncio.Event()
        photo_found = asyncio.Event()
        finish_frame = asyncio.Event()
        applied = []

        async def lookup(url):
            await frame_started.wait()
            photo_found.set()
            return downloader.InstagramSource(photo_urls=('photo',))

        async def telegram(method, **kwargs):
            if isinstance(method, EditMessageText):
                if method.text.startswith('Загружаю'):
                    frame_started.set()
                    await finish_frame.wait()
                    applied.append('frame')
                else:
                    applied.append('photo')
            return self.telegram(method)

        self.primary.side_effect = lookup
        self.send.side_effect = telegram
        with patch.object(native, '_FIRST_FRAME_DELAY', 0.001):
            post = asyncio.create_task(self.post(POST))
            try:
                await asyncio.wait_for(photo_found.wait(), 2)
                self.assertEqual(applied, [])
            finally:
                finish_frame.set()
                await asyncio.wait_for(post, 2)
        self.assertEqual(applied, ['frame', 'photo'])

    async def test_concurrent_reels_share_a_chat_frame_interval(self):
        release = asyncio.Event()
        frame_started = asyncio.Event()

        async def lookup(url):
            await release.wait()
            return downloader.InstagramSource(video_url=MP4, direct_connection=True)

        async def telegram(method, **kwargs):
            if isinstance(method, EditMessageText):
                frame_started.set()
            return self.telegram(method)

        self.primary.side_effect = lookup
        self.send.side_effect = telegram
        with patch.object(native, '_FIRST_FRAME_DELAY', 0.001), patch.object(native, '_FRAME_INTERVAL', 60):
            posts = asyncio.gather(self.post(), self.post(REEL + '2', mid=22))
            try:
                await asyncio.wait_for(frame_started.wait(), 2)
            finally:
                release.set()
                await asyncio.wait_for(posts, 2)
        self.assertEqual(sum(isinstance(m, EditMessageText) for m in self.methods), 1)
        self.assertEqual(sum(isinstance(m, EditMessageMedia) for m in self.methods), 2)

    async def test_repeat_uses_one_native_send_and_current_caption(self):
        self.store.get_cached_video.return_value = ('cached', 'old Instagram description')
        with patch.object(chat_handlers, '_AD_UNTIL', date.min):
            await self.post()
        self.assertEqual(len(self.methods), 1)
        self.assertIsInstance(self.methods[0], SendVideo)
        self.assertEqual((self.methods[0].video, self.methods[0].caption), ('cached', 'Донат свину'))
        self.primary.assert_not_awaited()

    async def test_primary_outage_and_recovery(self):
        self.primary.side_effect = [None, self.primary.return_value]
        self.reserve.return_value = downloader.InstagramSource(video_url=MP4 + '?backup', direct_connection=True)
        await self.post()
        await self.post(mid=22)
        self.assertEqual([m.media.media for m in self.methods if isinstance(m, EditMessageMedia)], [MP4 + '?backup', MP4])
        self.reserve.assert_awaited_once_with('DgqDew5NQvK', refresh=False)

    async def test_stale_file_id_is_evicted(self):
        self.store.get_cached_video.side_effect = [('expired', ''), None]
        def telegram(method):
            if isinstance(method, SendVideo):
                raise TelegramBadRequest(method, 'wrong file identifier')
            return self.telegram(method)
        self.send.side_effect = telegram
        await self.post()
        self.store.discard_cached_video.assert_called_once_with(self.bot.id, 'DgqDew5NQvK', 'expired')
        self.assertEqual([type(m) for m in self.methods], [SendVideo, SendMessage, EditMessageMedia])

    async def test_rejected_url_uploads_into_same_message_and_removes_file(self):
        with tempfile.TemporaryDirectory() as work:
            clip = Path(work) / 'clip.mp4'
            clip.touch()
            self.download.return_value = ([clip], '')
            def telegram(method):
                if isinstance(method, EditMessageMedia) and isinstance(method.media.media, str):
                    raise TelegramBadRequest(method, 'failed to get HTTP URL content')
                return self.telegram(method)
            self.send.side_effect = telegram
            await self.post()
            self.assertFalse(clip.exists())
        self.assertIsInstance(self.methods[-1].media.media, FSInputFile)
        self.assertEqual([m.message_id for m in self.methods[1:]], [71, 71])

    async def test_missing_reel_replaces_loading_text(self):
        self.primary.return_value = self.reserve.return_value = None
        with patch.object(asyncio, 'sleep', new_callable=AsyncMock) as sleep:
            await self.post()
        self.assertEqual(sleep.await_args_list, [call(2), call(5)])
        self.assertEqual(self.primary.await_count, 3)
        self.page_download.assert_awaited_once()
        self.assertIsInstance(self.methods[-1], EditMessageText)
        self.assertEqual(self.methods[-1].message_id, 71)
        self.assertIn('Не удалось', self.methods[-1].text)

    async def test_cover_then_transient_reserve_failure_recovers_large_reel(self):
        self.primary.return_value = downloader.InstagramSource(photo_urls=('cover',))
        self.reserve.side_effect = [None, downloader.InstagramSource(video_url=MP4, size=25_901_110)]
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / 'clip.mp4'
            path.touch()
            self.download.return_value = ([path], '')
            with patch.object(asyncio, 'sleep', new_callable=AsyncMock) as sleep:
                await self.post('https://www.instagram.com/reel/DgWDgjqOgp6/')
            self.assertFalse(path.exists())
        sleep.assert_awaited_once_with(2)
        self.assertEqual(self.reserve.await_args_list, [
            call('DgWDgjqOgp6', refresh=False), call('DgWDgjqOgp6', refresh=True)])
        self.assertEqual([type(m) for m in self.methods], [SendMessage, EditMessageMedia])
        self.assertIsInstance(self.methods[-1].media.media, FSInputFile)
        self.assertEqual(self.stats.video_deliveries['upload']['count'], 1)

    async def test_page_download_after_repeated_source_failures(self):
        self.primary.return_value = self.reserve.return_value = None
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / 'merged.mp4'
            path.touch()
            self.page_download.side_effect = None
            self.page_download.return_value = path
            with patch.object(asyncio, 'sleep', new_callable=AsyncMock):
                await self.post()
            self.assertFalse(path.exists())
        self.page_download.assert_awaited_once_with(REEL, public=True, via_proxy=native.PROXY_ENABLED)
        self.assertEqual([type(m) for m in self.methods], [SendMessage, EditMessageMedia])

    async def test_network_timeout_retries_the_same_edit(self):
        uploaded = self.telegram(SendVideo(chat_id=-10, video='cached', **chat_handlers._instagram_footer().as_caption_kwargs()))
        self.send.side_effect = [self.telegram(None), TelegramNetworkError(EditMessageMedia.model_construct(), 'timeout'), uploaded]
        with patch.object(asyncio, 'sleep', new_callable=AsyncMock):
            await self.post()
        self.assertEqual(self.methods[1], self.methods[2])
        self.store.cache_video.assert_called_once()

    async def test_applied_edit_after_lost_response_keeps_video(self):
        edit = EditMessageMedia.model_construct()
        self.send.side_effect = [self.telegram(None), TelegramNetworkError(edit, 'timeout'),
                                 TelegramBadRequest(edit, 'message is not modified'), self.telegram(None)]
        with patch.object(asyncio, 'sleep', new_callable=AsyncMock):
            await self.post()
        self.assertEqual([type(m) for m in self.methods], [SendMessage, EditMessageMedia, EditMessageMedia, EditMessageCaption])
        self.assertEqual(self.stats.video_deliveries['url']['count'], 1)

    async def test_oversize_skips_retries_and_download(self):
        self.primary.return_value = downloader.InstagramSource(video_url=MP4, size=native.TELEGRAM_MAX_BYTES + 1)
        with patch.object(asyncio, 'sleep', new_callable=AsyncMock) as sleep:
            await self.post()
        sleep.assert_not_awaited()
        self.reserve.assert_not_awaited()
        self.page_download.assert_not_awaited()
        self.assertIn('50 МБ', self.methods[-1].text)

    async def test_durable_cache_avoids_fetch_after_redeploy(self):
        with patch.object(native, 'get_reel_file_id', AsyncMock(return_value='from-postgres')):
            await self.post()
        self.assertEqual(self.methods[-1].media.media, 'from-postgres')
        self.store.cache_video.assert_called_once_with(self.bot.id, 'DgqDew5NQvK', 'from-postgres', '')
        self.primary.assert_not_awaited()

    async def test_simultaneous_requests_get_two_replies_and_one_fetch(self):
        cache = {}
        self.store.get_cached_video.side_effect = lambda bot, code: cache.get(code)
        self.store.cache_video.side_effect = lambda bot, code, fid, caption: cache.update({code: (fid, caption)})
        both_started = asyncio.Event()
        async def telegram(method):
            if isinstance(method, SendMessage) and len(self.methods) == 2:
                both_started.set()
            return self.telegram(method)
        async def resolve(url):
            await asyncio.wait_for(both_started.wait(), 2)
            return downloader.InstagramSource(video_url=MP4, direct_connection=True)
        self.send.side_effect = telegram
        self.primary.side_effect = resolve
        await asyncio.gather(self.post(), self.post(mid=22))
        self.primary.assert_awaited_once()
        self.assertEqual([m.media.media for m in self.methods if isinstance(m, EditMessageMedia)], [MP4, 'cached'])

    async def test_photo_post_keeps_its_preview(self):
        self.primary.return_value = downloader.InstagramSource(photo_urls=('photo',))
        await self.post(POST)
        self.assertEqual(self.methods[-1].link_preview_options.url, instagram_preview_url(POST))
        self.assertIsInstance(self.methods[-1], EditMessageText)
        self.download.assert_not_awaited()

    async def test_post_with_img_index_replies_with_album_even_if_old_video_is_cached(self):
        album = Album(tuple(Slide(False, f'{MP4}/{i}') for i in range(7)), 'Подпись', False)
        self.album.return_value = album
        self.store.get_cached_video.return_value = ('old-single-slide', '')
        @asynccontextmanager
        async def files(album, url):
            yield [Path(str(i)) for i in range(len(album.slides))]
        with patch.object(native, 'album_files', files):
            await self.post('https://www.instagram.com/p/DgexX3jjh5I/?img_index=1')
        self.assertEqual([type(m) for m in self.methods], [SendMessage, SendMediaGroup, DeleteMessage])
        self.assertEqual(self.methods[1].reply_parameters.message_id, 21)
        self.assertEqual(self.methods[2].message_id, 71)
        self.assertEqual(self.stats.last_album['slides'], 7)
        self.primary.assert_not_awaited()

    async def test_redelivered_update_is_ignored(self):
        await asyncio.gather(self.post(), self.post())
        self.assertEqual(len(self.methods), 2)

    async def test_ambiguous_placeholder_timeout_does_not_send_twice(self):
        self.send.side_effect = TelegramNetworkError(SendMessage(chat_id=-10, text='test'), 'timeout')
        with self.assertRaises(TelegramNetworkError):
            await self.post()
        await self.post()
        self.send.assert_awaited_once()

    async def test_rate_limit_retries_same_call(self):
        uploaded = self.telegram(SendVideo(chat_id=-10, video='cached', **chat_handlers._instagram_footer().as_caption_kwargs()))
        self.send.side_effect = [TelegramRetryAfter(SendMessage(chat_id=-10, text='test'), 'retry', 1),
                                 self.telegram(None), uploaded]
        with patch.object(asyncio, 'sleep', new_callable=AsyncMock) as sleep:
            await self.post()
        sleep.assert_awaited_once_with(2)
        self.assertEqual(self.methods[0], self.methods[1])

    async def test_caption_and_alias(self):
        await self.post(None, caption='клип', caption_entities=[MessageEntity(type='text_link', offset=0, length=4,
                       url='https://instagram.com/demo/reels/Test_Code/?igsh=id')])
        self.primary.assert_awaited_once_with('https://kkinstagram.com/reel/Test_Code')

    async def test_share_and_story_use_original_link(self):
        for mid, suffix in enumerate(('share/reel/TestToken', 'stories/test/1234'), start=1):
            url = f'https://www.instagram.com/{suffix}'
            await self.post(url, mid=mid)
            self.assertEqual(self.methods[-1].link_preview_options.url, url)
        self.primary.assert_not_awaited()

    async def test_pause_and_existing_preview_url(self):
        await self.post('https://kkinstagram.com/reel/Test_Code')
        self.send.assert_not_awaited()
        with patch.object(settings, 'instagram_paused', True):
            await self.post()
        self.assertIn('паузе', self.methods[-1].text)
        self.primary.assert_not_awaited()

    async def test_old_description_button_only_acknowledges_tap(self):
        callback = SimpleNamespace(answer=AsyncMock(), message=SimpleNamespace(answer=AsyncMock()))
        await chat_handlers.handle_ig_text_callback(callback)
        callback.answer.assert_awaited_once()
        callback.message.answer.assert_not_awaited()

    def test_preview_uses_only_public_post_permalink(self):
        self.assertIsNone(instagram_preview_url('https://www.instagram.com/s/abc?story_media_id=1'))
        self.assertIsNone(extract_instagram_url('https://kkinstagram.com/reel/Test_Code'))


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
