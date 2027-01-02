"""Расписание, закрытие групп и выбор музыки без повторов."""

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from aiogram import types

from db import Database
from handlers.group_schedule import (
    _latest_boundary, _send_random_music, load_schedule_settings, lock_group,
    run_schedule_once, unlock_group,
)

A = -1001234567890
MSK = ZoneInfo('Europe/Moscow')


class FakeBot:
    def __init__(self):
        self.permissions = types.ChatPermissions(
            can_send_messages=True, can_send_photos=True, can_invite_users=True,
            can_pin_messages=True,
        )
        self.permission_calls = []
        self.audio_calls = []
        self.audio_titles = []
        self.text_messages = []

    async def get_chat(self, chat_id):
        return SimpleNamespace(id=chat_id, type='supergroup', permissions=self.permissions)

    async def set_chat_permissions(self, chat_id, permissions):
        self.permission_calls.append((chat_id, permissions))
        self.permissions = permissions
        return True

    async def send_audio(self, chat_id, **kwargs):
        self.audio_calls.append((chat_id, kwargs))
        self.audio_titles.append(kwargs.get('title'))
        return None

    async def send_message(self, chat_id, text, **kwargs):
        self.text_messages.append((chat_id, text))
        return None


class GroupScheduleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.night = root / 'night'
        self.morning = root / 'morning'
        self.special = root / 'special'
        self.night.mkdir()
        self.morning.mkdir()
        self.special.mkdir()
        for name in ('a.mp3', 'b.mp3', 'c.mp3'):
            (self.night / name).write_bytes(b'x')
        (self.morning / 'm.mp3').write_bytes(b'x')
        (self.special / '1 - С первого по тринадцатое.mp3').write_bytes(b'x')
        (self.special / '2 - Богородице Дево_ радуйся.mp3').write_bytes(b'x')
        (self.special / '23 - Христос воскресе.mp3').write_bytes(b'x')
        (self.special / 'special-other.mp3').write_bytes(b'x')
        self.db = Database(str(root / 'test.sqlite'))
        await self.db.initialize()
        await self.db.update_guard_settings(
            A, night_lock_enabled=True, schedule_music_enabled=True,
        )
        self.addAsyncCleanup(self.db.close)
        self.bot = FakeBot()

    async def test_lock_saves_and_restores_permissions_and_plays_music(self):
        song = await lock_group(self.bot, self.db, A, night_dir=self.night, repeat_days=7)
        self.assertIn(song, {'a.mp3', 'b.mp3', 'c.mp3'})
        locked = self.bot.permission_calls[0][1]
        self.assertFalse(locked.can_send_messages)
        self.assertFalse(locked.can_send_photos)
        self.assertTrue(locked.can_invite_users)
        state = await self.db.get_chat_lock(A)
        self.assertEqual(state['locked'], 1)
        self.assertTrue(state['saved_permissions'])
        self.assertEqual(len(self.bot.audio_calls), 1)
        self.assertIn('Спите спокойно, жители Багдада', self.bot.text_messages[-1][1])
        self.assertIsNone(await lock_group(self.bot, self.db, A, night_dir=self.night))
        morning_song = await unlock_group(self.bot, self.db, A, morning_dir=self.morning, repeat_days=7)
        self.assertEqual(morning_song, 'm.mp3')
        restored = self.bot.permission_calls[-1][1]
        self.assertTrue(restored.can_send_messages)
        self.assertTrue(restored.can_send_photos)
        self.assertTrue(restored.can_invite_users)
        state = await self.db.get_chat_lock(A)
        self.assertEqual(state['locked'], 0)
        self.assertIsNone(state['saved_permissions'])
        self.assertIn('Доброго утра!', self.bot.text_messages[-1][1])
        self.assertIsNone(await unlock_group(self.bot, self.db, A, morning_dir=self.morning))

    async def test_music_selection_avoids_repeats_within_window(self):
        picks = []
        for _ in range(3):
            picks.append(await _send_random_music(self.bot, self.db, A, 'night', self.night, 7))
        self.assertEqual(set(picks), {'a.mp3', 'b.mp3', 'c.mp3'})
        recent = await self.db.recent_music_filenames(A, 'night', 7)
        self.assertEqual(set(recent), {'a.mp3', 'b.mp3', 'c.mp3'})
        # Треков меньше, чем дней: выбирается один из давно не игравших, без падения.
        self.assertIn(await _send_random_music(self.bot, self.db, A, 'night', self.night, 7), set(picks))
        # Утро хранится отдельно.
        self.assertEqual(await _send_random_music(self.bot, self.db, A, 'morning', self.morning, 7), 'm.mp3')

    def test_latest_boundary_handles_plain_and_overnight_schedule(self):
        plain = load_schedule_settings({'schedule': {'lock_time': '00:00',
                                                     'unlock_time': '07:00'}})
        self.assertNotIn('enabled', plain)
        self.assertEqual(_latest_boundary(datetime(2026, 12, 31, 0, 30, tzinfo=MSK), plain)[1], 'lock')
        self.assertEqual(_latest_boundary(datetime(2026, 12, 31, 7, 30, tzinfo=MSK), plain)[1], 'unlock')
        overnight = load_schedule_settings({'schedule': {'lock_time': '23:00',
                                                        'unlock_time': '07:00'}})
        moment, action = _latest_boundary(datetime(2026, 12, 31, 0, 30, tzinfo=MSK), overnight)
        self.assertEqual((moment.date().isoformat(), action), ('2026-12-30', 'lock'))

    async def test_daily_schedule_locks_and_unlocks_once(self):
        config = {
            'chats': [A],
            'schedule': {'timezone': 'Europe/Moscow', 'lock_time': '00:00',
                         'unlock_time': '07:00', 'night_music_dir': str(self.night),
                         'morning_music_dir': str(self.morning),
                         'special_music_dir': str(self.special), 'repeat_days': 7},
        }
        settings = load_schedule_settings(config)
        now = datetime(2026, 12, 31, 0, 0, 5, tzinfo=MSK)
        await run_schedule_once(self.bot, self.db, config, settings, now=now)
        self.assertEqual((await self.db.get_chat_lock(A))['locked'], 1)
        self.assertEqual(len(self.bot.audio_calls), 1)
        await run_schedule_once(self.bot, self.db, config, settings, now=now)
        self.assertEqual(len(self.bot.audio_calls), 1)
        await run_schedule_once(self.bot, self.db, config, settings,
                                now=datetime(2026, 12, 31, 7, 0, 5, tzinfo=MSK))
        self.assertEqual((await self.db.get_chat_lock(A))['locked'], 0)
        self.assertEqual(len(self.bot.audio_calls), 2)
        self.assertIn('31 декабря 2026 года', self.bot.text_messages[-1][1])
        self.assertIn('выходной', self.bot.text_messages[-1][1])
        await run_schedule_once(self.bot, self.db, config, settings,
                                now=datetime(2026, 12, 31, 7, 1, tzinfo=MSK))
        self.assertEqual(len(self.bot.audio_calls), 2)

    async def test_schedule_is_off_by_default_for_new_chat(self):
        c = -100999111
        config = {
            'chats': [c],
            'schedule': {'timezone': 'Europe/Moscow', 'lock_time': '00:00',
                         'unlock_time': '07:00', 'night_music_dir': str(self.night),
                         'morning_music_dir': str(self.morning),
                         'special_music_dir': str(self.special), 'repeat_days': 7},
        }
        settings = load_schedule_settings(config)
        await run_schedule_once(self.bot, self.db, config, settings,
                                now=datetime(2026, 12, 31, 0, 0, 5, tzinfo=MSK))
        await run_schedule_once(self.bot, self.db, config, settings,
                                now=datetime(2026, 12, 31, 7, 0, 5, tzinfo=MSK))
        self.assertEqual(self.bot.permission_calls, [])
        self.assertEqual(self.bot.audio_calls, [])
        self.assertEqual(self.bot.text_messages, [])
        self.assertIsNone(await self.db.get_chat_lock(c))

    async def test_per_chat_lock_and_music_toggle_independently(self):
        music_only = -100999222
        await self.db.update_guard_settings(
            music_only, night_lock_enabled=False, schedule_music_enabled=True,
        )
        config = {
            'chats': [music_only],
            'schedule': {'timezone': 'Europe/Moscow', 'lock_time': '00:00',
                         'unlock_time': '07:00', 'night_music_dir': str(self.night),
                         'morning_music_dir': str(self.morning),
                         'special_music_dir': str(self.special), 'repeat_days': 7},
        }
        settings = load_schedule_settings(config)
        await run_schedule_once(self.bot, self.db, config, settings,
                                now=datetime(2026, 12, 31, 0, 0, 5, tzinfo=MSK))
        self.assertEqual(self.bot.permission_calls, [])
        self.assertEqual(self.bot.text_messages, [])
        self.assertEqual(len(self.bot.audio_titles), 1)
        await run_schedule_once(self.bot, self.db, config, settings,
                                now=datetime(2026, 12, 31, 7, 0, 5, tzinfo=MSK))
        self.assertEqual(self.bot.permission_calls, [])
        self.assertIn('Доброго утра!', self.bot.text_messages[-1][1])
        self.assertEqual(self.bot.audio_titles[-1], 'm')
        self.assertIsNone(await self.db.get_chat_lock(music_only))

        lock_only = -100999333
        await self.db.update_guard_settings(
            lock_only, night_lock_enabled=True, schedule_music_enabled=False,
        )
        config['chats'] = [lock_only]
        audio_before = len(self.bot.audio_titles)
        await run_schedule_once(self.bot, self.db, config, settings,
                                now=datetime(2026, 12, 31, 0, 0, 5, tzinfo=MSK))
        self.assertEqual((await self.db.get_chat_lock(lock_only))['locked'], 1)
        self.assertEqual(len(self.bot.permission_calls), 1)
        self.assertIn('Спите спокойно', self.bot.text_messages[-1][1])
        self.assertEqual(len(self.bot.audio_titles), audio_before)
        await run_schedule_once(self.bot, self.db, config, settings,
                                now=datetime(2026, 12, 31, 7, 0, 5, tzinfo=MSK))
        self.assertEqual((await self.db.get_chat_lock(lock_only))['locked'], 0)
        self.assertEqual(len(self.bot.permission_calls), 2)
        self.assertIn('Доброго утра!', self.bot.text_messages[-1][1])
        self.assertEqual(len(self.bot.audio_titles), audio_before)

    async def test_new_year_night_not_locked_and_uses_specific_song(self):
        config = {
            'chats': [A],
            'schedule': {'timezone': 'Europe/Moscow', 'lock_time': '00:00',
                         'unlock_time': '07:00', 'night_music_dir': str(self.night),
                         'morning_music_dir': str(self.morning),
                         'special_music_dir': str(self.special), 'repeat_days': 7},
        }
        settings = load_schedule_settings(config)
        await run_schedule_once(self.bot, self.db, config, settings,
                                now=datetime(2027, 1, 1, 0, 0, 5, tzinfo=MSK))
        self.assertEqual(self.bot.permission_calls, [])
        self.assertIsNone(await self.db.get_chat_lock(A))
        self.assertIn('С Новым годом', self.bot.text_messages[-1][1])
        self.assertEqual(self.bot.audio_titles[-1], '1 - С первого по тринадцатое')
        await run_schedule_once(self.bot, self.db, config, settings,
                                now=datetime(2027, 1, 1, 7, 0, 5, tzinfo=MSK))
        self.assertEqual(self.bot.permission_calls, [])
        self.assertEqual(self.bot.audio_titles[-1], 'm')
        self.assertIn('Доброго утра!', self.bot.text_messages[-1][1])
        self.assertIn('С Новым годом!', self.bot.text_messages[-1][1])
        self.assertEqual(len(self.bot.audio_titles), 2)
        await run_schedule_once(self.bot, self.db, config, settings,
                                now=datetime(2027, 1, 13, 0, 0, 5, tzinfo=MSK))
        self.assertIn('С Новым годом', self.bot.text_messages[-1][1])
        self.assertEqual(self.bot.audio_titles[-1], '1 - С первого по тринадцатое')

    async def test_christmas_and_easter_nights_are_special_without_lock(self):
        config = {
            'chats': [A],
            'schedule': {'timezone': 'Europe/Moscow', 'lock_time': '00:00',
                         'unlock_time': '07:00', 'night_music_dir': str(self.night),
                         'morning_music_dir': str(self.morning),
                         'special_music_dir': str(self.special), 'repeat_days': 7},
        }
        settings = load_schedule_settings(config)
        await run_schedule_once(self.bot, self.db, config, settings,
                                now=datetime(2027, 1, 7, 0, 0, 5, tzinfo=MSK))
        self.assertEqual(self.bot.permission_calls, [])
        self.assertIn('С Рождеством Христовым', self.bot.text_messages[-1][1])
        self.assertEqual(self.bot.audio_titles[-1], '2 - Богородице Дево_ радуйся')
        await run_schedule_once(self.bot, self.db, config, settings,
                                now=datetime(2027, 1, 7, 7, 0, 5, tzinfo=MSK))
        self.assertEqual(self.bot.audio_titles[-1], 'm')
        self.assertIn('С Рождеством Христовым!', self.bot.text_messages[-1][1])
        await self.db.mark_schedule_event(A, 'unlock', '2027-01-07')
        await run_schedule_once(self.bot, self.db, config, settings,
                                now=datetime(2027, 1, 8, 0, 0, 5, tzinfo=MSK))
        self.assertNotIn(self.bot.audio_titles[-1],
                         {'1 - С первого по тринадцатое', '2 - Богородице Дево_ радуйся',
                          '23 - Христос воскресе'})
        self.assertEqual(self.bot.permission_calls, [])
        await run_schedule_once(self.bot, self.db, config, settings,
                                now=datetime(2027, 5, 2, 0, 0, 5, tzinfo=MSK))
        self.assertEqual(self.bot.permission_calls, [])
        self.assertIsNone(await self.db.get_chat_lock(A))
        self.assertIn('Со светлой Пасхой', self.bot.text_messages[-1][1])
        self.assertEqual(self.bot.audio_titles[-1], '23 - Христос воскресе')

    async def test_new_year_holiday_night_does_not_play_special_tracks(self):
        config = {
            'chats': [A],
            'schedule': {'timezone': 'Europe/Moscow', 'lock_time': '00:00',
                         'unlock_time': '07:00', 'night_music_dir': str(self.night),
                         'morning_music_dir': str(self.morning),
                         'special_music_dir': str(self.special), 'repeat_days': 7},
        }
        settings = load_schedule_settings(config)
        await run_schedule_once(self.bot, self.db, config, settings,
                                now=datetime(2027, 1, 2, 0, 0, 5, tzinfo=MSK))
        self.assertEqual(self.bot.permission_calls, [])
        self.assertIn('С Новым годом', self.bot.text_messages[-1][1])
        self.assertEqual(self.bot.audio_titles[-1], 'special-other')
        await run_schedule_once(self.bot, self.db, config, settings,
                                now=datetime(2027, 1, 2, 7, 0, 5, tzinfo=MSK))
        self.assertEqual(self.bot.audio_titles[-1], 'm')
        self.assertIn('Доброго утра!', self.bot.text_messages[-1][1])
        self.assertIn('С Новым годом!', self.bot.text_messages[-1][1])
        self.assertEqual(self.bot.permission_calls, [])


if __name__ == '__main__':
    unittest.main()
