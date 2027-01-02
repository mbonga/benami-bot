"""Контракт хранилища: все тесты используют память или временный каталог."""

import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from db import ADMIN_REFRESH_MARGIN, ADMIN_SYNC_INTERVAL, DEFAULT_RULES, Database, MSK, _APPLICATION_ID


A, B, USER = -100123, -100456, 77


class ChatStorageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = Database(':memory:')
        await self.db.initialize()
        self.addAsyncCleanup(self.db.close)

    async def test_local_lists_and_l1_to_l2_promotion(self):
        for chat in (A, B):
            await self.db.add_to_whitelist(USER, 'guest', chat_id=chat)
            await self.db.add_to_blacklist(USER, 'guest', chat_id=chat)
        await self.db.add_to_whitelist(USER, 'guard', 2, 123, chat_id=A)
        # Автовход L1 не понижает ручную роль и не затирает её автора.
        await self.db.add_to_whitelist(USER, 'guest', 1, 456, chat_id=A)
        row, = await self.db.get_whitelist(A)
        self.assertEqual((row['level'], row['added_by'], row['username']), (2, 123, 'guard'))
        self.assertEqual(await self.db.is_whitelisted(USER, B), 1)
        await self.db.add_to_blacklist(USER, 'guest', 'повтор', 'reject_and_ban', 123, chat_id=A)
        row, = await self.db.get_blacklist(A)
        self.assertEqual((row['reason'], row['mode'], row['added_by']), ('повтор', 'reject_and_ban', 123))
        self.assertEqual(await self.db.is_blacklisted(USER, B), 'reject')
        await self.db.remove_from_whitelist(USER, A)
        await self.db.remove_from_blacklist(USER, A)
        self.assertIsNone(await self.db.is_whitelisted(USER, A))
        self.assertIsNone(await self.db.is_blacklisted(USER, A))
        self.assertEqual(len(await self.db.get_whitelist(B)), 1)
        self.assertEqual(len(await self.db.get_blacklist(B)), 1)

    async def test_guard_requires_l2_and_survives_telegram_snapshot(self):
        self.assertFalse(await self.db.add_to_admins(USER, chat_id=A))
        await self.db.add_to_whitelist(USER, level=1, chat_id=A)
        self.assertFalse(await self.db.add_to_admins(USER, chat_id=A))
        await self.db.add_to_whitelist(USER, level=2, chat_id=A)
        self.assertFalse(await self.db.is_admin(USER, A))  # До входа.
        self.assertTrue(await self.db.add_to_admins(USER, 'guard', chat_id=A))
        self.assertTrue(await self.db.is_local_guard(USER, A))
        self.assertTrue(await self.db.needs_sync(A))  # Активация L2 не обновляла снимок Telegram.
        await self.db.set_admins([(USER, 'other_chat_admin')], B)
        await self.db.set_admins([], A)
        self.assertTrue(await self.db.is_admin(USER, A))
        self.assertFalse(await self.db.is_local_guard(USER, B))
        await self.db.remove_from_whitelist(USER, A)
        self.assertFalse(await self.db.is_admin(USER, A))
        self.assertTrue(await self.db.is_admin(USER, B))
        # Если у человека обе роли в одном чате, удаление местной не затрагивает Telegram.
        await self.db.add_to_whitelist(USER, level=2, chat_id=B)
        await self.db.add_to_admins(USER, 'other_chat_admin', chat_id=B)
        self.assertEqual(await self.db.get_admins_count(B), 1)
        await self.db.remove_from_whitelist(USER, B)
        self.assertTrue(await self.db.is_admin(USER, B))
        self.assertFalse(await self.db.is_local_guard(USER, B))

    async def test_snapshot_freshness_and_expiration(self):
        now = 100_000
        with patch('db.time.time', return_value=now):
            await self.db.set_admins([(1, 'owner')], A)
            await self.db.add_to_whitelist(2, level=2, chat_id=A)
            await self.db.add_to_admins(2, chat_id=A)
            self.assertFalse(await self.db.needs_sync(A))
            self.assertTrue(await self.db.needs_sync(B))
            self.assertFalse(await self.db.is_admin(1, B))
        with patch('db.time.time', return_value=now + ADMIN_SYNC_INTERVAL - ADMIN_REFRESH_MARGIN):
            self.assertTrue(await self.db.needs_sync(A))
            self.assertTrue(await self.db.is_admin(1, A))
        with patch('db.time.time', return_value=now + ADMIN_SYNC_INTERVAL):
            self.assertFalse(await self.db.is_admin(1, A))
            self.assertTrue(await self.db.is_admin(2, A))
            self.assertEqual([r['user_id'] for r in await self.db.get_all_admins(A)], [2])

    async def test_refresh_failure_is_distinct_from_empty_and_atomic(self):
        user = SimpleNamespace(user=SimpleNamespace(id=USER, username='user'))
        bot = AsyncMock()
        bot.get_chat_administrators.return_value = [user]
        self.assertEqual(await self.db.refresh_admins_from_chat(bot, A), 1)
        self.assertTrue(await self.db.is_admin(USER, A))
        self.assertTrue(await self.db.needs_sync(B))
        bot.get_chat_administrators.side_effect = OSError('нет соединения')
        with self.assertRaises(OSError):
            await self.db.refresh_admins_from_chat(bot, B)
        self.assertTrue(await self.db.needs_sync(B))
        with self.assertRaises(sqlite3.IntegrityError):
            await self.db.set_admins([(1, 'first'), (1, 'duplicate')], A)
        self.assertTrue(await self.db.is_admin(USER, A))
        self.assertFalse(await self.db.is_admin(1, A))
        bot.get_chat_administrators.side_effect = None
        bot.get_chat_administrators.return_value = []
        self.assertEqual(await self.db.refresh_admins_from_chat(bot, A), 0)
        self.assertFalse(await self.db.needs_sync(A))
        self.assertFalse(await self.db.is_admin(USER, A))

    async def test_rules_first_save_edit_and_restart(self):
        with tempfile.TemporaryDirectory() as temp:
            uri = f'sqlite:///{temp}/benami.db'
            db = Database(uri)
            await db.initialize()
            try:
                self.assertEqual(await db.get_rules(A), DEFAULT_RULES)
                await db.set_rules('Первые правила', A)
                await db.set_rules('Для Б', B)
                await db.set_rules('Для А', A)
            finally:
                await db.close()
            db = Database(uri)
            await db.initialize()
            try:
                await db.initialize()
                self.assertEqual(await db.get_rules(A), 'Для А')
                self.assertEqual(await db.get_rules(B), 'Для Б')
            finally:
                await db.close()

    async def test_attempts_are_local_and_first_answer_can_pass(self):
        await self.db.mark_passed(USER, A)
        await self.db.increment_attempts(USER, A)
        await self.db.increment_attempts(USER, B)
        await self.db.increment_attempts(USER, B)
        a = await self.db.get_user_attempts(USER, A)
        b = await self.db.get_user_attempts(USER, B)
        self.assertEqual((a['attempts'], a['passed'], b['attempts'], b['passed']), (0, 1, 2, 0))
        await self.db.reset_attempts(USER, A)
        self.assertIsNone((await self.db.get_user_attempts(USER, A))['last_attempt'])
        self.assertEqual((await self.db.get_user_attempts(USER, B))['attempts'], 2)

    async def test_all_three_histories_msk_scope_order_and_limit(self):
        for write, read, details in (
            (self.db.log_join, self.db.get_join_logs, ('APPROVED',)),
            (self.db.log_moderation, self.db.get_moderation_logs, ('WARN', 'флуд', 9, 111)),
            (self.db.log_mute, self.db.get_mute_log, (None, 'флуд', 9)),
        ):
            await write(1, None, *details, chat_id=A)
            await write(2, None, *details, chat_id=B)
            await write(3, None, *details, chat_id=A)
            first, = await read(A, 1)
            self.assertEqual(first['user_id'], 3)
            self.assertEqual(datetime.fromisoformat(first['created_at']).utcoffset(), timedelta(hours=3))
            self.assertEqual([r['user_id'] for r in await read(A)], [3, 1])
            self.assertEqual([r['user_id'] for r in await read(B)], [2])
        self.assertEqual((await self.db.get_moderation_logs(A))[0]['message_id'], 111)

    async def test_absent_or_null_chat_never_uses_global_data(self):
        for method, args in (
            (self.db.is_admin, (USER,)), (self.db.get_rules, ()), (self.db.get_moderation_logs, ()),
            (self.db.add_to_whitelist, (USER,)), (self.db.log_join, (USER, None, 'PENDING')),
            (self.db.get_user_attempts, (USER,)), (self.db.remove_from_blacklist, (USER,)),
        ):
            with self.subTest(method=method.__name__):
                with self.assertRaises(TypeError):
                    await method(*args)
                with self.assertRaises(ValueError):
                    await method(*args, chat_id=None)
        with self.assertRaises(TypeError):
            await self.db.log_moderation(USER, None, 'WARN', None, None, 123, A)

    async def test_legacy_database_is_refused_and_preserved(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'old.db'
            conn = sqlite3.connect(path)
            with conn:
                conn.execute('CREATE TABLE admins (user_id INTEGER PRIMARY KEY, username TEXT)')
                conn.execute('INSERT INTO admins VALUES (?, ?)', (USER, 'old'))
            conn.close()
            original = path.read_bytes()
            db = Database(str(path))
            with self.assertRaisesRegex(RuntimeError, 'Несовместимая схема'):
                await db.initialize()
            self.assertEqual(original, path.read_bytes())
            with self.assertRaises(RuntimeError):
                await db.is_admin(USER, B)

    async def test_known_users_are_scoped_to_chat_and_match_case_insensitively(self):
        await self.db.remember_user(USER, 'Xo_ID', A)
        self.assertEqual(await self.db.find_user_by_username(A, '@xo_id'), USER)
        self.assertIsNone(await self.db.find_user_by_username(B, '@xo_id'))
        await self.db.remember_user(555, 'Xo_ID', B)
        self.assertEqual(await self.db.find_user_by_username(B, '@XO_ID'), 555)
        self.assertEqual(await self.db.find_user_by_username(A, '@Xo_ID'), USER)
        await self.db.set_admins([(999, 'guard')], A)
        self.assertEqual(await self.db.find_user_by_username(A, 'GUARD'), 999)
        self.assertIsNone(await self.db.find_user_by_username(A, '@ghost'))
        self.assertIsNone(await self.db.find_user_by_username(A, '@'))
        await self.db.remember_user(USER, None, A)
        self.assertEqual(await self.db.find_user_by_username(A, '@Xo_ID'), USER)

    async def test_find_user_by_username_checks_lists_and_join_logs(self):
        await self.db.add_to_whitelist(11, 'white_user', chat_id=A)
        await self.db.add_to_blacklist(22, 'black_user', chat_id=A)
        await self.db.log_join(33, 'joined_user', 'APPROVED', chat_id=A)
        self.assertEqual(await self.db.find_user_by_username(A, '@WHITE_USER'), 11)
        self.assertEqual(await self.db.find_user_by_username(A, '@black_user'), 22)
        self.assertEqual(await self.db.find_user_by_username(A, '@joined_user'), 33)
        self.assertIsNone(await self.db.find_user_by_username(B, '@white_user'))

    async def test_v1_database_migrates_to_known_users_cache(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'v1.db'
            conn = sqlite3.connect(path)
            conn.execute('CREATE TABLE rules (chat_id INTEGER PRIMARY KEY, text TEXT NOT NULL, updated_at TEXT NOT NULL)')
            conn.execute('INSERT INTO rules VALUES (?, ?, ?)', (A, 'старые правила', '2026-01-01T00:00:00+03:00'))
            conn.execute(f'PRAGMA application_id = {_APPLICATION_ID}')
            conn.execute('PRAGMA user_version = 1')
            conn.commit()
            conn.close()
            db = Database(str(path))
            await db.initialize()
            try:
                self.assertEqual(await db.get_rules(A), 'старые правила')
                await db.remember_user(USER, 'Xo_ID', A)
                self.assertEqual(await db.find_user_by_username(A, '@xo_id'), USER)
                await db.record_l2_admin(USER, A)
                self.assertTrue(await db.has_l2_admin_grant(USER, A))
                await db.clear_l2_admin_grant(USER, A)
                self.assertFalse(await db.has_l2_admin_grant(USER, A))
            finally:
                await db.close()

    async def test_v2_database_migrates_without_losing_whitelist(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'v2.db'
            conn = sqlite3.connect(path)
            conn.execute('''CREATE TABLE whitelist (
                chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, username TEXT,
                level INTEGER NOT NULL, added_by INTEGER, added_at TEXT NOT NULL,
                local_guard INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (chat_id, user_id))''')
            conn.execute('''CREATE TABLE known_users (
                chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, username TEXT NOT NULL,
                updated_at TEXT NOT NULL, PRIMARY KEY (chat_id, user_id))''')
            conn.execute('''INSERT INTO whitelist (chat_id, user_id, username, level, added_by, added_at, local_guard)
                            VALUES (?, ?, ?, ?, ?, ?, ?)''', (A, USER, 'Xo_ID', 2, 1, 'now', 1))
            conn.execute(f'PRAGMA application_id = {_APPLICATION_ID}')
            conn.execute('PRAGMA user_version = 2')
            conn.commit()
            conn.close()
            db = Database(str(path))
            await db.initialize()
            try:
                self.assertEqual(await db.is_whitelisted(USER, A), 2)
                self.assertTrue(await db.is_local_guard(USER, A))
                await db.record_l2_admin(USER, A)
                self.assertTrue(await db.has_l2_admin_grant(USER, A))
            finally:
                await db.close()

    async def test_v3_database_migrates_to_lock_and_schedule_tables(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'v3.db'
            conn = sqlite3.connect(path)
            conn.execute(f'PRAGMA application_id = {_APPLICATION_ID}')
            conn.execute('PRAGMA user_version = 3')
            conn.commit()
            conn.close()
            db = Database(str(path))
            await db.initialize()
            try:
                await db.set_chat_lock(A, True, '{}')
                self.assertEqual((await db.get_chat_lock(A))['locked'], 1)
                await db.remember_music(A, 'night', 'song.mp3')
                self.assertEqual(await db.recent_music_filenames(A, 'night', 7), ['song.mp3'])
            finally:
                await db.close()

    async def test_music_history_window_and_schedule_events(self):
        await self.db.remember_music(A, 'night', 'old.mp3')
        await self.db.remember_music(A, 'night', 'new.mp3')
        old = (datetime.now(MSK) - timedelta(days=8)).isoformat(timespec='microseconds')
        with self.db._chat_conn(A) as conn:
            conn.execute("UPDATE music_history SET played_at = ? WHERE chat_id = ? AND kind = 'night' AND filename = 'old.mp3'", (old, A))
        self.assertEqual(await self.db.recent_music_filenames(A, 'night', 7), ['new.mp3'])
        self.assertIn('old.mp3', await self.db.last_music_played(A, 'night'))
        self.assertFalse(await self.db.schedule_event_done(A, 'lock', '2026-12-31'))
        await self.db.mark_schedule_event(A, 'lock', '2026-12-31')
        self.assertTrue(await self.db.schedule_event_done(A, 'lock', '2026-12-31'))
        self.assertFalse(await self.db.schedule_event_done(B, 'lock', '2026-12-31'))
        await self.db.set_chat_lock(A, True, '{"can_send_messages": true}')
        self.assertEqual((await self.db.get_chat_lock(A))['locked'], 1)
        await self.db.set_chat_lock(A, False, None)
        state = await self.db.get_chat_lock(A)
        self.assertEqual(state['locked'], 0)
        self.assertIsNone(state['saved_permissions'])

    async def test_v4_database_migrates_allowed_link_domains_table(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'v4.db'
            conn = sqlite3.connect(path)
            conn.execute(f'PRAGMA application_id = {_APPLICATION_ID}')
            conn.execute('PRAGMA user_version = 4')
            conn.commit()
            conn.close()
            db = Database(str(path))
            await db.initialize()
            try:
                await db.add_allowed_domain(A, 'example.com', added_by=USER)
                self.assertEqual(await db.get_allowed_domains(A), ['example.com'])
            finally:
                await db.close()

    async def test_allowed_domains_are_per_chat_and_deduplicated(self):
        self.assertTrue(await self.db.add_allowed_domain(A, 'example.com', added_by=USER))
        self.assertFalse(await self.db.add_allowed_domain(A, 'example.com', added_by=USER))
        await self.db.add_allowed_domain(B, 'other.org', added_by=USER)
        self.assertEqual(await self.db.get_allowed_domains(A), ['example.com'])
        self.assertEqual(await self.db.get_allowed_domains(B), ['other.org'])
        self.assertTrue(await self.db.remove_allowed_domain(A, 'example.com'))
        self.assertFalse(await self.db.remove_allowed_domain(A, 'example.com'))
        self.assertEqual(await self.db.get_allowed_domains(A), [])
        self.assertEqual(await self.db.get_allowed_domains(B), ['other.org'])

    async def test_v5_database_migrates_repost_tables(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'v5.db'
            conn = sqlite3.connect(path)
            conn.execute(f'PRAGMA application_id = {_APPLICATION_ID}')
            conn.execute('PRAGMA user_version = 5')
            conn.commit()
            conn.close()
            db = Database(str(path))
            await db.initialize()
            try:
                self.assertTrue(await db.get_reposts_allowed(A))
                await db.set_reposts_allowed(A, False)
                self.assertFalse(await db.get_reposts_allowed(A))
                await db.set_repost_source(A, -100123, 'channel', 'Chan', 'chan', 'white', 7)
                self.assertEqual(await db.get_repost_list_type(A, -100123), 'white')
            finally:
                await db.close()

    async def test_repost_settings_are_per_chat_and_sources_move_between_lists(self):
        self.assertTrue(await self.db.get_reposts_allowed(A))
        self.assertTrue(await self.db.get_reposts_allowed(B))
        await self.db.set_reposts_allowed(A, False)
        self.assertFalse(await self.db.get_reposts_allowed(A))
        self.assertTrue(await self.db.get_reposts_allowed(B))
        await self.db.set_repost_source(A, -100999, 'channel', 'Канал', 'MyChan', 'black', USER)
        self.assertEqual(await self.db.get_repost_list_type(A, -100999), 'black')
        self.assertIsNone(await self.db.get_repost_list_type(B, -100999))
        found = await self.db.find_repost_source_by_username(A, '@mychan')
        self.assertEqual(found['source_id'], -100999)
        await self.db.set_repost_source(A, -100999, 'channel', 'Канал', 'MyChan', 'white', USER)
        self.assertEqual(await self.db.get_repost_list_type(A, -100999), 'white')
        self.assertEqual(await self.db.get_repost_sources(A, 'black'), [])
        self.assertEqual([row['source_id'] for row in await self.db.get_repost_sources(A, 'white')], [-100999])
        self.assertTrue(await self.db.remove_repost_source(A, -100999))
        self.assertFalse(await self.db.remove_repost_source(A, -100999))

    async def test_v6_database_migrates_guard_settings_and_warnings(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'v6.db'
            conn = sqlite3.connect(path)
            conn.execute(f'PRAGMA application_id = {_APPLICATION_ID}')
            conn.execute('PRAGMA user_version = 6')
            conn.commit()
            conn.close()
            db = Database(str(path))
            await db.initialize()
            try:
                settings = await db.get_guard_settings(A)
                self.assertEqual((settings['warn_limit'], settings['warn_ttl_months']), (4, 1))
                self.assertFalse(settings['block_add_users'])
                self.assertTrue(settings['profanity_warn'])
                self.assertIsNone(settings['forbidden_pattern'])
                await db.add_warning(USER, 'guest', 'причина', 'admin', chat_id=A)
                self.assertEqual(await db.count_active_warnings(USER, A), 1)
            finally:
                await db.close()

    async def test_v7_database_migrates_known_chats_table(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'v7.db'
            conn = sqlite3.connect(path)
            conn.execute(f'PRAGMA application_id = {_APPLICATION_ID}')
            conn.execute('PRAGMA user_version = 7')
            conn.commit()
            conn.close()
            db = Database(str(path))
            await db.initialize()
            try:
                await db.remember_chat(A, 'Двор', 'supergroup', 'court')
                rows = await db.get_known_chats()
                self.assertEqual(len(rows), 1)
                self.assertEqual((rows[0]['chat_id'], rows[0]['title']), (A, 'Двор'))
            finally:
                await db.close()

    async def test_v8_database_migrates_known_user_profile_columns(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'v8.db'
            conn = sqlite3.connect(path)
            conn.execute(f'PRAGMA application_id = {_APPLICATION_ID}')
            conn.execute('''CREATE TABLE known_users (
                chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, username TEXT NOT NULL,
                updated_at TEXT NOT NULL, PRIMARY KEY (chat_id, user_id))''')
            conn.execute(
                'INSERT INTO known_users (chat_id,user_id,username,updated_at) VALUES (?,?,?,?)',
                (A, USER, 'old_name', '2027-01-01T00:00:00+03:00'),
            )
            conn.execute('PRAGMA user_version = 8')
            conn.commit()
            conn.close()
            db = Database(str(path))
            await db.initialize()
            try:
                await db.remember_user_object(SimpleNamespace(
                    id=USER, username='new_name', first_name='Анна', last_name='Иванова',
                    language_code='ru', is_premium=True, is_bot=False,
                ), A)
                row = await db.get_known_user(USER, A)
                self.assertEqual(
                    (row['username'], row['first_name'], row['last_name'],
                     row['language_code'], row['is_premium'], row['is_bot']),
                    ('new_name', 'Анна', 'Иванова', 'ru', 1, 0),
                )
            finally:
                await db.close()

    async def test_v9_database_migrates_per_chat_schedule_capabilities(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'v9.db'
            conn = sqlite3.connect(path)
            conn.execute(f'PRAGMA application_id = {_APPLICATION_ID}')
            conn.execute('''CREATE TABLE guard_settings (
                chat_id INTEGER PRIMARY KEY, block_add_users INTEGER NOT NULL DEFAULT 0,
                block_add_bots INTEGER NOT NULL DEFAULT 0, warn_limit INTEGER NOT NULL DEFAULT 4,
                warn_ttl_months INTEGER NOT NULL DEFAULT 1, profanity_warn INTEGER NOT NULL DEFAULT 1,
                forbidden_pattern TEXT, updated_at TEXT NOT NULL)''')
            conn.execute(
                '''INSERT INTO guard_settings
                (chat_id,block_add_users,block_add_bots,warn_limit,warn_ttl_months,
                 profanity_warn,forbidden_pattern,updated_at)
                VALUES (?,?,?,?,?,?,?,?)''',
                (A, 1, 0, 5, 2, 0, 'x', '2027-01-02T00:00:00+03:00'),
            )
            conn.execute('PRAGMA user_version = 9')
            conn.commit()
            conn.close()
            db = Database(str(path))
            await db.initialize()
            try:
                settings = await db.get_guard_settings(A)
                self.assertTrue(settings['block_add_users'])
                self.assertEqual((settings['warn_limit'], settings['warn_ttl_months']), (5, 2))
                self.assertEqual(settings['forbidden_pattern'], 'x')
                self.assertFalse(settings['night_lock_enabled'])
                self.assertFalse(settings['schedule_music_enabled'])
                await db.update_guard_settings(
                    A, night_lock_enabled=True, schedule_music_enabled=True,
                )
                settings = await db.get_guard_settings(A)
                self.assertTrue(settings['night_lock_enabled'])
                self.assertTrue(settings['schedule_music_enabled'])
                self.assertEqual(settings['warn_limit'], 5)
            finally:
                await db.close()

    async def test_remember_user_object_keeps_profile_and_allows_no_username(self):
        await self.db.remember_user_object(SimpleNamespace(
            id=USER, username='anna', first_name='Анна', last_name='Иванова',
            language_code='ru', is_premium=True, is_bot=False,
        ), A)
        await self.db.remember_user(USER, None, A)
        row = await self.db.get_known_user(USER, A)
        self.assertEqual((row['username'], row['first_name'], row['last_name']), ('anna', 'Анна', 'Иванова'))
        self.assertEqual(await self.db.find_user_by_username(A, '@anna'), USER)
        await self.db.remember_user_object(SimpleNamespace(
            id=55, username=None, first_name='Борис', last_name=None,
            language_code='en', is_premium=False, is_bot=False,
        ), A)
        row = await self.db.get_known_user(55, A)
        self.assertEqual((row['username'], row['first_name'], row['language_code']), ('', 'Борис', 'en'))

    async def test_remember_chat_updates_metadata(self):
        await self.db.remember_chat(A, 'Старое имя', 'supergroup', None)
        await self.db.remember_chat(A, 'Новое имя', 'supergroup', 'new_name')
        await self.db.remember_chat(B, None, 'group', None)
        rows = await self.db.get_known_chats()
        by_chat = {row['chat_id']: row for row in rows}
        self.assertEqual(by_chat[A]['title'], 'Новое имя')
        self.assertEqual(by_chat[A]['username'], 'new_name')
        self.assertIsNone(by_chat[B]['title'])

    async def test_guard_settings_are_per_chat_and_update_partially(self):
        await self.db.update_guard_settings(
            A, block_add_users=True, warn_limit=3, warn_ttl_months=2,
            profanity_warn=False, forbidden_pattern='запрет',
        )
        settings_a = await self.db.get_guard_settings(A)
        settings_b = await self.db.get_guard_settings(B)
        self.assertEqual(settings_a, {
            'block_add_users': True, 'block_add_bots': False,
            'warn_limit': 3, 'warn_ttl_months': 2,
            'profanity_warn': False, 'forbidden_pattern': 'запрет',
            'night_lock_enabled': False, 'schedule_music_enabled': False,
        })
        self.assertEqual(settings_b['warn_limit'], 4)
        self.assertFalse(settings_b['block_add_users'])
        await self.db.update_guard_settings(A, block_add_users=False)
        settings_a = await self.db.get_guard_settings(A)
        self.assertFalse(settings_a['block_add_users'])
        self.assertEqual(settings_a['warn_limit'], 3)
        self.assertEqual(settings_a['forbidden_pattern'], 'запрет')
        await self.db.update_guard_settings(
            A, night_lock_enabled=True, schedule_music_enabled=True,
        )
        settings_a = await self.db.get_guard_settings(A)
        self.assertTrue(settings_a['night_lock_enabled'])
        self.assertTrue(settings_a['schedule_music_enabled'])
        self.assertFalse((await self.db.get_guard_settings(B))['night_lock_enabled'])

    async def test_warnings_remove_oldest_and_ignore_expired(self):
        await self.db.add_warning(USER, 'guest', 'старое', 'admin', admin_id=9, chat_id=A)
        await self.db.add_warning(USER, 'guest', 'новое', 'admin', admin_id=9, chat_id=A)
        self.assertEqual(await self.db.count_active_warnings(USER, A), 2)
        with self.db._chat_conn(A) as conn:
            rows = conn.execute(
                "SELECT id, reason FROM warnings WHERE chat_id = ? AND user_id = ? ORDER BY id",
                (A, USER),
            ).fetchall()
        oldest_id = rows[0]['id']
        self.assertTrue(await self.db.remove_oldest_active_warning(USER, A))
        with self.db._chat_conn(A) as conn:
            rows = conn.execute(
                "SELECT id, reason FROM warnings WHERE chat_id = ? AND user_id = ?",
                (A, USER),
            ).fetchall()
        self.assertEqual([row['reason'] for row in rows], ['новое'])
        self.assertNotEqual(rows[0]['id'], oldest_id)
        expired = (datetime.now(MSK) - timedelta(days=1)).isoformat(timespec='microseconds')
        with self.db._chat_conn(A) as conn:
            conn.execute('UPDATE warnings SET expires_at = ? WHERE chat_id = ? AND user_id = ?',
                         (expired, A, USER))
        self.assertEqual(await self.db.count_active_warnings(USER, A), 0)
        self.assertFalse(await self.db.remove_oldest_active_warning(USER, A))

    async def test_remove_l1_does_not_remove_l2(self):
        await self.db.add_to_whitelist(USER, level=2, chat_id=A)
        self.assertFalse(await self.db.remove_l1_from_whitelist(USER, A))
        self.assertEqual(await self.db.is_whitelisted(USER, A), 2)
        await self.db.add_to_whitelist(USER, level=1, chat_id=B)
        self.assertTrue(await self.db.remove_l1_from_whitelist(USER, B))
        self.assertIsNone(await self.db.get_whitelist_entry(USER, B))
