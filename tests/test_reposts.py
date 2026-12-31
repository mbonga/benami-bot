"""Правила репостов: источники, списки и проверка."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import GetChat

from db import Database
from handlers.reposts import (
    extract_forward_source, format_source, repost_block_reason, resolve_repost_source,
)

A, B = -100123, -100456


def channel_origin(channel_id=-100555, title='Канал', username='chan'):
    return SimpleNamespace(type='channel', chat=SimpleNamespace(
        id=channel_id, title=title, username=username))


def user_origin(user_id=777, username='ann'):
    return SimpleNamespace(type='user', sender_user=SimpleNamespace(
        id=user_id, first_name='Ann', last_name='Lee', username=username))


def hidden_origin(name='Скрытый'):
    return SimpleNamespace(type='hidden_user', sender_user_name=name)


def forwarded(origin):
    return SimpleNamespace(forward_origin=origin, is_automatic_forward=False)


class FakeBot:
    def __init__(self, chats=None):
        self.chats = chats or {}

    async def get_chat(self, chat_id):
        if chat_id in self.chats:
            return self.chats[chat_id]
        raise TelegramBadRequest(method=GetChat(chat_id=chat_id), message='Bad Request: chat not found')


class RepostSourceTests(unittest.TestCase):
    def test_extract_origins_and_legacy(self):
        self.assertEqual(extract_forward_source(forwarded(channel_origin()))['source_id'], -100555)
        self.assertEqual(extract_forward_source(forwarded(channel_origin()))['source_type'], 'channel')
        user = extract_forward_source(forwarded(user_origin()))
        self.assertEqual((user['source_id'], user['source_type'], user['username']), (777, 'user', 'ann'))
        self.assertEqual(user['title'], 'Ann Lee')
        hidden = extract_forward_source(forwarded(hidden_origin()))
        self.assertIsNone(hidden['source_id'])
        self.assertEqual(hidden['source_type'], 'hidden')
        legacy_chat = SimpleNamespace(forward_origin=None, forward_from_chat=SimpleNamespace(
            id=-100888, title='Legacy', username=None), forward_from=None, forward_sender_name=None)
        self.assertEqual(extract_forward_source(legacy_chat)['source_id'], -100888)
        legacy_user = SimpleNamespace(forward_origin=None, forward_from_chat=None,
                                      forward_from=SimpleNamespace(id=888, first_name='Old', last_name=None,
                                                                   username='old'), forward_sender_name=None)
        self.assertEqual(extract_forward_source(legacy_user)['source_id'], 888)
        self.assertIsNone(extract_forward_source(SimpleNamespace(forward_origin=None, forward_from_chat=None,
                                                                 forward_from=None, forward_sender_name=None)))

    def test_format_source(self):
        label = format_source({'source_id': -100555, 'source_type': 'channel', 'title': 'Канал',
                               'username': 'chan'})
        self.assertIn('@chan', label)
        self.assertIn('-100555', label)
        user_label = format_source({'source_id': 777, 'source_type': 'user', 'title': 'Ann',
                                    'username': None})
        self.assertIn('Ann', user_label)
        self.assertIn('777', user_label)


class RepostRulesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Database(str(Path(self.temp.name) / 'test.sqlite'))
        await self.db.initialize()
        self.addAsyncCleanup(self.db.close)

    async def test_default_allowed_and_blacklist_blocks(self):
        channel_msg = forwarded(channel_origin())
        self.assertIsNone(await repost_block_reason(self.db, A, channel_msg))
        await self.db.set_repost_source(A, -100555, 'channel', 'Канал', 'chan', 'black', 1)
        self.assertIsNotNone(await repost_block_reason(self.db, A, channel_msg))
        self.assertIsNone(await repost_block_reason(self.db, B, channel_msg))

    async def test_reposts_off_with_whitelist_exception(self):
        await self.db.set_reposts_allowed(A, False)
        channel_msg = forwarded(channel_origin())
        user_msg = forwarded(user_origin())
        self.assertIsNotNone(await repost_block_reason(self.db, A, channel_msg))
        await self.db.set_repost_source(A, -100555, 'channel', 'Канал', 'chan', 'white', 1)
        await self.db.set_repost_source(A, 777, 'user', 'Ann Lee', 'ann', 'white', 1)
        self.assertIsNone(await repost_block_reason(self.db, A, channel_msg))
        self.assertIsNone(await repost_block_reason(self.db, A, user_msg))
        hidden_msg = forwarded(hidden_origin())
        self.assertIsNotNone(await repost_block_reason(self.db, A, hidden_msg))

    async def test_reposts_on_allows_hidden_and_not_forwarded(self):
        await self.db.set_reposts_allowed(A, True)
        self.assertIsNone(await repost_block_reason(self.db, A, forwarded(hidden_origin())))
        plain = SimpleNamespace(forward_origin=None, forward_from_chat=None, forward_from=None,
                                forward_sender_name=None, is_automatic_forward=False)
        self.assertIsNone(await repost_block_reason(self.db, A, plain))

    async def test_resolve_source_by_username_channel_user_and_numeric(self):
        channel_chat = SimpleNamespace(id=-100777, type='channel', title='Публичный', username='public_chan')
        user_chat = SimpleNamespace(id=123456, type='private', first_name='Иван', last_name=None,
                                    username='some_user')
        bot = FakeBot({'@public_chan': channel_chat, '@some_user': user_chat})
        source, error = await resolve_repost_source(bot, self.db, A, '@public_chan', None)
        self.assertIsNone(error)
        self.assertEqual((source['source_id'], source['source_type']), (-100777, 'channel'))
        source, error = await resolve_repost_source(bot, self.db, A, 'https://t.me/public_chan/123', None)
        self.assertEqual(source['source_id'], -100777)
        source, error = await resolve_repost_source(bot, self.db, A, '@some_user', None)
        self.assertEqual((source['source_id'], source['source_type']), (123456, 'user'))
        source, error = await resolve_repost_source(bot, self.db, A, '-100999', None)
        self.assertEqual((source['source_id'], source['source_type']), (-100999, 'channel'))
        source, error = await resolve_repost_source(bot, self.db, A, None, forwarded(channel_origin()))
        self.assertEqual(source['source_id'], -100555)
        source, error = await resolve_repost_source(bot, self.db, A, None, forwarded(hidden_origin()))
        self.assertIsNone(source)
        self.assertIn('скрыт', error.lower())
        source, error = await resolve_repost_source(bot, self.db, A, '@unknown_user_xyz', None)
        self.assertIsNone(source)
        self.assertTrue(error)


if __name__ == '__main__':
    unittest.main()
