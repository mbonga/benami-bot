"""Приём музыкальных файлов от владельца бота в личке."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from handlers.music_upload import handle_private_music


class FakeBot:
    def __init__(self):
        self.downloads = []

    async def download(self, file_id, destination):
        destination = Path(destination)
        destination.write_bytes(b'audio:' + file_id.encode())
        self.downloads.append((file_id, destination))


class FakeMessage:
    def __init__(self, uid=1, username='music_user', caption=None, audio=None, document=None):
        self.from_user = SimpleNamespace(id=uid, username=username, is_bot=False)
        self.caption = caption
        self.audio = audio
        self.document = document
        self.answers = []

    async def answer(self, text):
        self.answers.append(text)


class MusicUploadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.morning = Path(self.temp.name) / 'morning'
        self.night = Path(self.temp.name) / 'night'
        self.config = {
            'owner_id': 1,
            'schedule': {
                'night_music_dir': str(self.night),
                'morning_music_dir': str(self.morning),
            }
        }
        self.bot = FakeBot()

    async def test_owner_audio_saved_by_caption_case_insensitive(self):
        msg = FakeMessage(caption='Утро', audio=SimpleNamespace(
            file_id='a1', file_name='song.mp3', mime_type='audio/mpeg', file_unique_id='u1'))
        await handle_private_music(msg, self.bot, self.config)
        path = self.morning / 'song.mp3'
        self.assertTrue(path.exists())
        self.assertEqual(path.read_bytes(), b'audio:a1')
        self.assertIn('принят', msg.answers[-1])
        self.assertIn('утро', msg.answers[-1])
        self.assertIn('утро — 1', msg.answers[-1])
        self.assertIn('вечер — 0', msg.answers[-1])

    async def test_response_reports_new_counts_in_both_directories(self):
        self.morning.mkdir(parents=True)
        self.night.mkdir(parents=True)
        (self.morning / 'one.mp3').write_bytes(b'1')
        (self.morning / 'two.ogg').write_bytes(b'2')
        (self.night / 'existing.m4a').write_bytes(b'3')
        (self.morning / 'ignored.txt').write_text('not audio')
        msg = FakeMessage(caption='утро', audio=SimpleNamespace(
            file_id='a5', file_name='new.mp3', mime_type='audio/mpeg', file_unique_id='u7'))
        await handle_private_music(msg, self.bot, self.config)
        self.assertIn('утро — 3', msg.answers[-1])
        self.assertIn('вечер — 1', msg.answers[-1])

    async def test_owner_evening_document_saved_to_night(self):
        msg = FakeMessage(caption='вечер', document=SimpleNamespace(
            file_id='d1', file_name='song.m4a', mime_type='audio/mp4', file_unique_id='u2'))
        await handle_private_music(msg, self.bot, self.config)
        self.assertEqual((self.night / 'song.m4a').read_bytes(), b'audio:d1')
        self.assertIn('вечер', msg.answers[-1])
        self.assertIn('утро — 0', msg.answers[-1])
        self.assertIn('вечер — 1', msg.answers[-1])

    async def test_non_owner_is_ignored(self):
        msg = FakeMessage(uid=2, username='looks_like_owner', caption='утро', audio=SimpleNamespace(
            file_id='a2', file_name='song.mp3', mime_type='audio/mpeg', file_unique_id='u3'))
        await handle_private_music(msg, self.bot, self.config)
        self.assertFalse((self.morning / 'song.mp3').exists())
        self.assertEqual(msg.answers, [])

    async def test_owner_file_without_mark_is_not_saved(self):
        msg = FakeMessage(caption='просто песня', audio=SimpleNamespace(
            file_id='a3', file_name='song.mp3', mime_type='audio/mpeg', file_unique_id='u4'))
        await handle_private_music(msg, self.bot, self.config)
        self.assertFalse((self.morning / 'song.mp3').exists())
        self.assertTrue(msg.answers and 'утро' in msg.answers[-1])

    async def test_path_traversal_is_sanitized(self):
        msg = FakeMessage(caption='утро', audio=SimpleNamespace(
            file_id='a4', file_name='../../evil.mp3', mime_type='audio/mpeg', file_unique_id='u5'))
        await handle_private_music(msg, self.bot, self.config)
        self.assertTrue((self.morning / 'evil.mp3').exists())
        self.assertFalse((Path(self.temp.name).parent / 'evil.mp3').exists())

    async def test_unsupported_document_rejected(self):
        msg = FakeMessage(caption='утро', document=SimpleNamespace(
            file_id='t1', file_name='notes.txt', mime_type='text/plain', file_unique_id='u6'))
        await handle_private_music(msg, self.bot, self.config)
        self.assertFalse(any(self.morning.glob('*')))
        self.assertTrue(msg.answers and 'Поддерживаются' in msg.answers[-1])


if __name__ == '__main__':
    unittest.main()
