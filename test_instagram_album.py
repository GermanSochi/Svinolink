import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendMediaGroup
from aiogram.types import Chat, Message
from aiogram.utils.formatting import TextLink

import instagram_album as albums
import instagram_download as dl
from instagram_native import _call

CODE = 'DgexX3jjh5I'
URL = 'https://www.instagram.com/p/' + CODE
CDN = 'https://scontent.cdninstagram.com/'


class AlbumTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = Bot('123456:LOCAL_TEST')
        self.addAsyncCleanup(self.bot.session.close)
        self.message = Message(message_id=52, date=datetime.now(timezone.utc),
                               chat=Chat(id=-10, type='supergroup')).as_(self.bot)
        self.send = self.enterContext(patch.object(type(self.bot), '__call__', new_callable=AsyncMock))
        self.footer = TextLink('Донат свину', url='https://clck.ru/3UaRGo')

    def album(self, count):
        return albums.Album(tuple(albums.Slide(i % 2 == 1, CDN + str(i)) for i in range(count)), 'Исходная подпись', False)

    def test_exact_shortcode_and_order_in_embed(self):
        items = [{'is_video': False, 'display_url': CDN + str(i)} for i in range(7)]
        items[2] = {'is_video': True, 'video_url': CDN + 'movie', 'display_url': CDN + 'cover'}
        node = {'shortcode': CODE, '__typename': 'GraphSidecar', 'edge_media_to_caption': {'edges': [{'node': {'text': '<caption>'}}]},
                'edge_sidecar_to_children': {'count': 7, 'edges': [{'node': x} for x in items]}}
        html = json.dumps({'contextJSON': json.dumps({'gql_data': {'shortcode_media': node}})})
        parsed = albums._embed_album(albums._embedded_post(html, CODE), False)
        self.assertEqual(len(parsed.slides), 7)
        self.assertEqual(parsed.slides[2], albums.Slide(True, CDN + 'movie'))
        self.assertEqual(parsed.caption, '<caption>')
        with self.assertRaises(albums.AlbumUnavailable):
            albums._embedded_post(html, 'Other')
        del items[2]['video_url']
        self.assertEqual(albums._embed_album(node, False).slides[2], albums.Slide(True, None))
        del items[0]['display_url']
        with self.assertRaises(albums.AlbumUnavailable):
            albums._embed_album(node, False)

    async def test_complete_ordered_albums_and_reply_with_caption(self):
        for count, lengths in [(7, [7]), (11, [9, 2]), (20, [10, 10])]:
            self.send.reset_mock()
            paths = [Path(f'{i}.jpg') for i in range(count)]
            await albums.send_album(self.message, self.album(count), paths, self.footer, _call)
            groups = [call.args[0] for call in self.send.await_args_list]
            self.assertTrue(all(isinstance(g, SendMediaGroup) and g.reply_parameters.message_id == 52 for g in groups))
            self.assertEqual([len(g.media) for g in groups], lengths)
            items = [m for g in groups for m in g.media]
            self.assertEqual([m.media.path for m in items], paths)
            self.assertEqual([m.type for m in items], ['video' if i % 2 else 'photo' for i in range(count)])
            self.assertEqual(items[0].caption, 'Исходная подпись\n\nДонат свину')
            self.assertTrue(all(m.caption is None for m in items[1:]))
            self.assertEqual(items[0].caption_entities[0].url, 'https://clck.ru/3UaRGo')

    async def test_uncertain_second_chunk_does_not_repeat_first(self):
        self.send.side_effect = [[], TelegramNetworkError(SendMediaGroup.model_construct(), 'timeout')]
        with self.assertRaisesRegex(albums.AlbumSendError, '9 из 11'):
            await albums.send_album(self.message, self.album(11), [Path(str(i)) for i in range(11)], self.footer, _call)
        self.assertEqual(self.send.await_count, 2)

    def test_caption_limit_preserves_links_and_unicode(self):
        kwargs = albums._album_caption('🐷' * 1000, self.footer)
        self.assertLessEqual(len(kwargs['caption'].encode('utf-16-le')), 2048)
        self.assertTrue(kwargs['caption'].endswith('…\n\nДонат свину'))
        self.assertEqual(kwargs['caption_entities'][0].extract_from(kwargs['caption']), 'Донат свину')

    async def test_partial_download_cleanup(self):
        album = self.album(2)
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / 'ok.jpg'
            ready = asyncio.Event()
            async def download(source, url):
                if source.video_url:
                    await ready.wait()
                    raise OSError('network')
                path.touch()
                return [path], ''
            def prepared(_):
                self.assertTrue(path.exists())
            async def prepare(fn, *args):
                fn(*args)
                ready.set()
            with (patch.object(albums, '_download_source', side_effect=download),
                  patch.object(albums, '_prepare_photo', prepared), patch.object(albums.asyncio, 'to_thread', prepare)):
                with self.assertRaises(OSError):
                    async with albums.album_files(album, URL):
                        self.fail('Partial album should never be submitted')
            self.assertFalse(path.exists())


class ReelFormatTests(unittest.TestCase):
    def test_prefers_complete_video_then_separate_audio_then_silent_original(self):
        v = {'protocol': 'https', 'url': CDN+'v', 'ext': 'mp4', 'acodec': 'none'}
        a = {'protocol': 'https', 'url': CDN+'a', 'ext': 'm4a', 'acodec': 'aac', 'vcodec': 'none'}
        av = {**v, 'url': CDN+'av', 'acodec': 'aac'}
        for formats, expected in [([v, a, av], (av['url'], '')), ([a, v], (v['url'], a['url'])), ([v], (v['url'], ''))]:
            source = dl._source_from_formats({**v, 'formats': formats}, direct_connection=True)
            self.assertEqual((source.video_url, source.audio_url), expected)
