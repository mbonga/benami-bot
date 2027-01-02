"""Offline dialog tests: real aiogram updates, real SQLite, no Telegram credentials."""

import asyncio
import itertools
import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aiogram import Bot, Dispatcher, types
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest

from db import Database, MSK
from handlers import register_handlers
from handlers.cleanup import cancel_rule_cleanups
from handlers.requests import _cas_verdict


A, B = -1000000000111, -1000000000222
OWNER, GUEST, TARGET, DM, BOT = 11111, 22222, 33333, 44444, 55555
BOT_OWNER = 99999
RULE_A, RULE_B = 'В саду берегите ирисы.', 'В библиотеке берегите атласы.'
NOW = 1760000000
NAMES = {OWNER: 'Алексей', GUEST: 'Анна', TARGET: 'Пётр', DM: 'Мария', BOT: 'Бен-Ами',
         BOT_OWNER: 'Артём'}


def user(uid):
    return types.User(id=uid, first_name=NAMES.get(uid, f'Участник {uid}'), username=f'user{uid}',
                      is_bot=uid == BOT)


def chat(cid):
    if cid < 0:
        return types.Chat(id=cid, type='supergroup', title=f'Группа {cid}')
    return types.Chat(id=cid, type='private', first_name='Личный чат')


class LocalSession(BaseSession):
    """Record API calls, returning actual Telegram models for the next update."""

    def __init__(self):
        super().__init__()
        self.calls = []
        self.sent = []
        self.unexpected = []
        self.usernames = {}
        self.ephemeral_ids = itertools.count(1)
        self.permissions = types.ChatPermissions(
            can_send_messages=True, can_send_audios=True, can_send_documents=True,
            can_send_photos=True, can_send_videos=True, can_send_video_notes=True,
            can_send_voice_notes=True, can_send_polls=True, can_send_other_messages=True,
            can_add_web_page_previews=True, can_invite_users=True, can_pin_messages=True,
            can_change_info=True,
        )
        owner = types.ChatMemberOwner(user=user(OWNER), is_anonymous=False)
        self.staff = {(A, OWNER): owner, (B, OWNER): owner}

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        name = method.__api_method__
        if name == 'sendMessage':
            keyboard = method.reply_markup
            ephemeral = method.ephemeral_message_parameters
            receiver_id = getattr(ephemeral, 'receiver_user_id', None)
            msg = types.Message(
                message_id=0 if ephemeral else 1000 + len(self.sent), date=NOW,
                chat=chat(method.chat_id), from_user=user(BOT), text=method.text,
                reply_markup=keyboard if isinstance(keyboard, types.InlineKeyboardMarkup) else None,
                receiver_user=user(receiver_id) if ephemeral and receiver_id else None,
                ephemeral_message_id=next(self.ephemeral_ids) if ephemeral else None,
            )
            self.sent.append(msg)
            return msg.as_(bot)
        if name == 'getMe':
            return user(BOT)
        if name == 'getChat':
            if isinstance(method.chat_id, int):
                if method.chat_id > 0:
                    member = user(method.chat_id)
                    return SimpleNamespace(id=member.id, type='private', first_name=member.first_name,
                                           last_name=member.last_name, username=member.username)
                return SimpleNamespace(id=method.chat_id, type='supergroup',
                                       title=f'Группа {method.chat_id}',
                                       join_by_request=method.chat_id == A,
                                       permissions=self.permissions)
            if method.chat_id in self.usernames:
                return self.usernames[method.chat_id]
            raise TelegramBadRequest(method=method, message='Bad Request: chat not found')
        if name == 'getChatAdministrators':
            return [member for (cid, _), member in self.staff.items() if cid == method.chat_id]
        if name == 'getChatMember':
            return self.staff.get((method.chat_id, method.user_id)) or types.ChatMemberMember(user=user(method.user_id))
        if name == 'setChatPermissions':
            self.permissions = method.permissions
            return True
        if name in {'answerCallbackQuery', 'approveChatJoinRequest', 'declineChatJoinRequest',
                    'deleteMessage', 'deleteEphemeralMessage', 'editMessageReplyMarkup',
                    'restrictChatMember', 'promoteChatMember',
                    'banChatMember', 'unbanChatMember', 'unpinChatMessage'}:
            return True
        self.unexpected.append(name)
        raise AssertionError(f'Unexpected Telegram method: {name}')

    def methods(self, name):
        return [m for m in self.calls if m.__api_method__ == name]

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        raise AssertionError('No downloads in dialog tests')
        yield  # BaseSession's contract is an async generator.


class DialogTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.dp = Dispatcher()
        register_handlers(cls.dp)  # The project's routers can only be attached once.

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(str(Path(tmp.name) / 'test.sqlite'))
        await self.db.initialize()
        self.addAsyncCleanup(self.db.close)
        self.api = LocalSession()
        self.bot = Bot(f'{BOT}:offline', session=self.api, default=DefaultBotProperties(parse_mode='HTML'))
        self.addAsyncCleanup(self.api.close)
        self.config = {'chats': [A, B], 'cas': {'enabled': False}, 'owner_id': BOT_OWNER}
        self.seq = itertools.count(1)

    async def asyncTearDown(self):
        try:
            self.assertEqual(self.api.unexpected, [])  # A handler may have caught the exception.
        finally:
            await cancel_rule_cleanups()

    async def feed(self, **event):
        update = types.Update(update_id=next(self.seq), **event)
        await self.dp.feed_update(self.bot, update, db=self.db, config=self.config)

    def message(self, text, cid, uid, reply=None):
        return types.Message(message_id=next(self.seq), date=NOW, chat=chat(cid), from_user=user(uid),
                             text=text, reply_to_message=reply)

    async def say(self, text, cid=GUEST, uid=GUEST, reply=None):
        first = len(self.api.sent)
        await self.feed(message=self.message(text, cid, uid, reply))
        return '\n'.join(m.text for m in self.api.sent[first:] if m.chat.id == cid)

    async def request(self):
        await self.feed(chat_join_request=types.ChatJoinRequest(chat=chat(A), from_user=user(GUEST),
                                                                 user_chat_id=DM, date=NOW))

    def approvals(self):
        return [(m.chat_id, m.user_id) for m in self.api.methods('approveChatJoinRequest')]

    async def test_start_explains_to_guest_how_to_apply(self):
        intro = await self.say('/start')
        self.assertIn('Бен-Ами', intro)
        self.assertRegex(intro.lower(), 'заявк|приглашени')
        self.assertNotIn('/blacklist', intro)

    async def test_rules_belong_to_group_not_private_chat(self):
        await self.db.set_rules(RULE_A, chat_id=A)
        await self.db.set_rules(RULE_B, chat_id=B)
        for cid, own, other in [(A, RULE_A, RULE_B), (B, RULE_B, RULE_A)]:
            with self.subTest(chat=cid):
                text = await self.say('/rules', cid)
                self.assertIn(own, text)
                self.assertNotIn(other, text)
        private = await self.say('/rules')
        self.assertRegex(private.lower(), 'чат|групп')
        self.assertNotIn(RULE_A, private)
        self.assertNotIn(RULE_B, private)

    async def test_group_rules_message_is_deleted_after_delay(self):
        await self.db.set_rules(RULE_A, chat_id=A)
        with patch('handlers.cleanup.RULES_DELETE_DELAY', 0.05):
            await self.say('/rules', A, GUEST)
            sent, = [m for m in self.api.sent if m.chat.id == A and RULE_A in (m.text or '')]
            deleted = [(m.chat_id, m.message_id) for m in self.api.methods('deleteMessage')]
            self.assertNotIn((A, sent.message_id), deleted)
            await asyncio.sleep(0.2)
            deleted = [(m.chat_id, m.message_id) for m in self.api.methods('deleteMessage')]
            self.assertIn((A, sent.message_id), deleted)

    async def test_private_list_commands_never_disclose_group_records(self):
        await self.db.set_admins([(OWNER, 'owner')], A)
        await self.db.set_admins([(OWNER, 'owner')], B)
        for cid, label in [(A, 'secret_alpha'), (B, 'secret_beta')]:
            await self.db.add_to_whitelist(TARGET, label, chat_id=cid)
            await self.db.log_join(TARGET, label, 'APPROVED', chat_id=cid)
        for command in ['/whitelist', '/logs join 5']:
            with self.subTest(command=command):
                group = await self.say(command, A, OWNER)
                self.assertIn('secret_alpha', group)
                self.assertNotIn('secret_beta', group)
                before = len(self.api.sent)
                await self.say(command, OWNER, OWNER)
                self.assertEqual(len(self.api.sent), before, 'No replies to list commands in private')
        for cid, label in [(A, 'secret_alpha'), (B, 'secret_beta')]:
            self.assertEqual([r['username'] for r in await self.db.get_whitelist(cid)], [label])
            self.assertEqual([r['username'] for r in await self.db.get_join_logs(cid)], [label])

    async def test_help_sends_moderation_commands_privately(self):
        group = await self.say('/help', A, OWNER)
        self.assertNotIn('/ban', group)
        self.assertTrue(any(m.chat.id == OWNER and '/ban' in m.text for m in self.api.sent))

    async def test_warn_reply_keeps_complete_reason_and_target(self):
        await self.db.set_admins([(OWNER, 'owner')], A)
        reason = 'повторная реклама'
        reply = self.message('Сообщение', A, TARGET)
        self.assertIn(reason, await self.say('/warn ' + reason, A, OWNER, reply))
        log, = await self.db.get_moderation_logs(chat_id=A)
        self.assertEqual((log['user_id'], log['admin_id'], log['reason']), (TARGET, OWNER, reason))
        self.assertEqual(log['action'].upper(), 'WARN')

    async def test_mute_reply_sets_finite_deadline(self):
        await self.db.set_admins([(OWNER, 'owner')], A)
        reason = 'частый флуд'
        start = time.time()
        text = await self.say('/mute 15m ' + reason, A, OWNER, self.message('Сообщение', A, TARGET))
        self.assertIn(reason, text)
        mute, = self.api.methods('restrictChatMember')
        self.assertEqual((mute.chat_id, mute.user_id), (A, TARGET))
        self.assertIs(mute.permissions.can_send_messages, False)
        until = mute.until_date
        self.assertIsNotNone(until)
        stamp = until.timestamp() if hasattr(until, 'timestamp') else int(until)
        self.assertTrue(start + 899 <= stamp <= time.time() + 901, f'15m mute ends at {stamp}')
        log, = await self.db.get_mute_log(chat_id=A)
        self.assertEqual((log['user_id'], log['admin_id'], log['reason']), (TARGET, OWNER, reason))

    async def test_lock_and_unlock_commands_change_group_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.config['schedule'] = {
                'timezone': 'Europe/Moscow', 'lock_time': '00:00',
                'unlock_time': '07:00', 'night_music_dir': str(Path(tmp) / 'night'),
                'morning_music_dir': str(Path(tmp) / 'morning'), 'repeat_days': 7,
            }
            reply = await self.say('/lock', A, OWNER)
            self.assertIn('Спите спокойно, жители Багдада', reply)
            calls = self.api.methods('setChatPermissions')
            self.assertEqual(len(calls), 1)
            self.assertFalse(calls[0].permissions.can_send_messages)
            self.assertFalse(calls[0].permissions.can_send_photos)
            self.assertTrue(calls[0].permissions.can_invite_users)
            self.assertEqual((await self.db.get_chat_lock(A))['locked'], 1)
            again = await self.say('/lock', A, OWNER)
            self.assertIn('уже закрыта', again)
            reply = await self.say('/unlock', A, OWNER)
            self.assertIn('Доброго утра!', reply)
            restored = self.api.methods('setChatPermissions')[-1].permissions
            self.assertTrue(restored.can_send_messages)
            self.assertTrue(restored.can_send_photos)
            self.assertTrue(restored.can_invite_users)
            self.assertEqual((await self.db.get_chat_lock(A))['locked'], 0)

    async def test_guard_of_other_chat_cannot_moderate(self):
        self.api.staff[(B, GUEST)] = types.ChatMemberOwner(user=user(GUEST), is_anonymous=False)
        await self.db.set_admins([(GUEST, 'guard')], B)
        reply = self.message('сообщение', A, TARGET)
        text = await self.say('/warn повторная реклама', A, GUEST, reply)
        self.assertIn('стражи этой группы', text)
        self.assertEqual(await self.db.get_moderation_logs(A), [])

    async def test_promote2_resolves_username_of_user_seen_in_group(self):
        member = types.User(id=77777, first_name='Икс', username='Xo_ID', is_bot=False)
        msg = types.Message(message_id=next(self.seq), date=NOW, chat=chat(A), from_user=member,
                            text='Привет')
        await self.feed(message=msg)
        reply = await self.say('/promote2 @Xo_ID', A, OWNER)
        self.assertIn('L2', reply)
        self.assertEqual(await self.db.is_whitelisted(77777, A), 2)
        self.assertIsNone(await self.db.is_whitelisted(77777, B))
        self.assertTrue(await self.db.is_local_guard(77777, A))
        self.assertTrue(await self.db.has_l2_admin_grant(77777, A))
        promote, = self.api.methods('promoteChatMember')
        self.assertEqual((promote.chat_id, promote.user_id), (A, 77777))
        self.assertTrue(promote.can_delete_messages)
        self.assertTrue(promote.can_restrict_members)

    async def test_promote2_explains_unknown_username(self):
        reply = await self.say('/promote2 @NobodyHere', A, OWNER)
        self.assertRegex(reply.lower(), 'не могу узнать|не нашёл')
        self.assertEqual(await self.db.get_whitelist(A), [])

    async def test_warn_resolves_username_of_user_seen_in_group(self):
        member = types.User(id=77778, first_name='Игрек', username='Xo_ID2', is_bot=False)
        msg = types.Message(message_id=next(self.seq), date=NOW, chat=chat(A), from_user=member,
                            text='Привет')
        await self.feed(message=msg)
        reply = await self.say('/warn @Xo_ID2 повторная реклама', A, OWNER)
        self.assertIn('повторная реклама', reply)
        logs = await self.db.get_moderation_logs(A)
        self.assertEqual(logs[0]['user_id'], 77778)

    async def test_removepromote2_revokes_admin_rights_granted_by_bot(self):
        member = types.User(id=77779, first_name='Зед', username='L2_User', is_bot=False)
        msg = types.Message(message_id=next(self.seq), date=NOW, chat=chat(A), from_user=member,
                            text='Привет')
        await self.feed(message=msg)
        await self.say('/promote2 @L2_User', A, OWNER)
        self.assertTrue(await self.db.has_l2_admin_grant(77779, A))
        reply = await self.say('/removepromote2 @L2_User', A, OWNER)
        promotes = self.api.methods('promoteChatMember')
        self.assertEqual(len(promotes), 2)
        demote = promotes[-1]
        self.assertFalse(demote.can_delete_messages)
        self.assertFalse(demote.can_restrict_members)
        self.assertIsNone(await self.db.is_whitelisted(77779, A))
        self.assertFalse(await self.db.has_l2_admin_grant(77779, A))
        self.assertIn('Снял', reply)

    async def test_l2_join_promotes_to_telegram_admin(self):
        await self.db.add_to_whitelist(GUEST, level=2, chat_id=A)
        await self.request()
        greeting, = [m for m in self.api.sent if m.chat.id == A]
        self.assertIsNone(greeting.ephemeral_message_id)
        self.assertIn('<a href="tg://user?id=22222">Анна</a>', greeting.text)
        self.assertIn('младший хозяин', greeting.text)
        self.assertIn('администратор группы', greeting.text)
        promote, = self.api.methods('promoteChatMember')
        self.assertEqual((promote.chat_id, promote.user_id), (A, GUEST))
        self.assertTrue(promote.can_delete_messages)
        self.assertTrue(promote.can_restrict_members)
        self.assertTrue(await self.db.is_local_guard(GUEST, A))
        self.assertTrue(await self.db.has_l2_admin_grant(GUEST, A))

    async def test_automatic_moderation_is_isolated_between_chats(self):
        c, d = -1000000000333, -1000000000444
        self.config['chats'] = [c, d]
        self.config['moderation'] = {'spam': {'max_messages': 2, 'time_window': 30}}
        for _ in range(3):
            await self.feed(message=self.message('привет', c, GUEST))
        deleted = [(m.chat_id, m.message_id) for m in self.api.methods('deleteMessage')]
        self.assertEqual(len(deleted), 1)
        self.assertEqual(deleted[0][0], c)
        logs = await self.db.get_moderation_logs(c)
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]['action'], 'SPAM')
        self.assertEqual(await self.db.get_moderation_logs(d), [])
        self.assertTrue(any(m.chat.id == c and 'я убрал' in m.text for m in self.api.sent))

    async def test_caption_links_are_moderated(self):
        self.config['moderation'] = {'links': {'allow': False}}
        msg = types.Message(message_id=next(self.seq), date=NOW, chat=chat(A), from_user=user(GUEST),
                            caption='Ссылка: https://example.com')
        await self.feed(message=msg)
        deleted = [(m.chat_id, m.message_id) for m in self.api.methods('deleteMessage')]
        self.assertIn((A, msg.message_id), deleted)
        log, = await self.db.get_moderation_logs(A)
        self.assertEqual(log['action'], 'LINK_BLOCK')
        notice = next(m.text for m in self.api.sent if m.chat.id == A and 'я убрал твою ссылку' in (m.text or ''))
        self.assertIn('нельзя', notice)
        self.assertIn('скриншот', notice)

        entity = types.MessageEntity(type='text_link', offset=0, length=4, url='https://example.com')
        msg2 = types.Message(message_id=next(self.seq), date=NOW, chat=chat(A), from_user=user(GUEST),
                             caption='сюда', caption_entities=[entity])
        await self.feed(message=msg2)
        self.assertIn((A, msg2.message_id), [(m.chat_id, m.message_id) for m in self.api.methods('deleteMessage')])
        logs = await self.db.get_moderation_logs(A)
        self.assertEqual([row['action'] for row in logs[:2]], ['LINK_BLOCK', 'LINK_BLOCK'])

    async def test_moderation_notice_uses_clickable_user_name(self):
        self.config['moderation'] = {'links': {'allow': False}}
        msg = self.message('Ссылка: https://example.com', A, GUEST)
        await self.feed(message=msg)
        notice_msg = next(m for m in self.api.sent
                          if m.chat.id == A and 'я убрал твою ссылку' in (m.text or ''))
        notice = notice_msg.text
        self.assertIn('<a href="tg://user?id=22222">Анна</a>', notice)
        self.assertNotIn('Гость', notice)
        self.assertEqual(notice_msg.receiver_user.id, GUEST)
        self.assertIsNotNone(notice_msg.ephemeral_message_id)
        sent = next(m for m in reversed(self.api.methods('sendMessage')) if m.text == notice)
        self.assertEqual(sent.parse_mode, 'HTML')
        self.assertEqual(sent.ephemeral_message_parameters.receiver_user_id, GUEST)

    async def test_warn_notice_links_name_and_escapes_reason_for_html(self):
        await self.db.set_admins([(OWNER, 'owner')], A)
        reason = '<b>шум</b> & "гам"'
        reply = self.message('Сообщение', A, TARGET)
        text = await self.say('/warn ' + reason, A, OWNER, reply)
        self.assertIn('<a href="tg://user?id=33333">Пётр</a>', text)
        self.assertIn('&lt;b&gt;шум&lt;/b&gt; &amp; "гам"', text)
        sent = next(m for m in reversed(self.api.methods('sendMessage')) if m.text == text)
        self.assertEqual(sent.parse_mode, 'HTML')
        log, = await self.db.get_moderation_logs(A)
        self.assertEqual(log['reason'], reason)

    def forwarded_message(self, cid=A, uid=GUEST, channel_id=-100555, title='Канал',
                          username='chan'):
        origin = types.MessageOriginChannel(
            type='channel', date=NOW,
            chat=types.Chat(id=channel_id, type='channel', title=title, username=username),
            message_id=5,
        )
        return types.Message(message_id=next(self.seq), date=NOW, chat=chat(cid),
                             from_user=user(uid), text='Пересланное сообщение',
                             forward_origin=origin)

    def added_members_message(self, cid, adder_id, members):
        return types.Message(message_id=next(self.seq), date=NOW, chat=chat(cid),
                             from_user=user(adder_id), new_chat_members=members)

    def set_bot_admin(self, chat_id, **overrides):
        rights = {
            'can_delete_messages': True, 'can_restrict_members': True,
            'can_invite_users': True, 'can_pin_messages': True,
            'can_promote_members': True,
        }
        rights.update(overrides)
        self.api.staff[(chat_id, BOT)] = SimpleNamespace(
            status='administrator', user=user(BOT), **rights,
        )

    async def test_reposts_are_allowed_by_default_and_owner_can_toggle_them(self):
        default_repost = self.forwarded_message()
        await self.feed(message=default_repost)
        deleted = [(m.chat_id, m.message_id) for m in self.api.methods('deleteMessage')]
        self.assertNotIn((A, default_repost.message_id), deleted)

        denied = await self.say('/settings reposts off', A, GUEST)
        self.assertIn('владельц', denied.lower())
        self.assertTrue(await self.db.get_reposts_allowed(A))

        reply = await self.say('/settings reposts off', A, OWNER)
        self.assertIn('запрещены', reply)
        self.assertFalse(await self.db.get_reposts_allowed(A))

        blocked = self.forwarded_message()
        await self.feed(message=blocked)
        deleted = [(m.chat_id, m.message_id) for m in self.api.methods('deleteMessage')]
        self.assertIn((A, blocked.message_id), deleted)
        log, = await self.db.get_moderation_logs(A)
        self.assertEqual(log['action'], 'REPOST_BLOCK')
        notice_msg = next(m for m in self.api.sent
                          if m.chat.id == A and 'я убрал репост' in (m.text or ''))
        notice = notice_msg.text
        self.assertIn('нельзя', notice)
        self.assertIn('скриншот', notice)
        self.assertEqual(notice_msg.receiver_user.id, GUEST)
        self.assertIsNotNone(notice_msg.ephemeral_message_id)

        reply = await self.say('/settings reposts on', A, OWNER)
        self.assertIn('разрешены', reply)
        self.assertTrue(await self.db.get_reposts_allowed(A))
        allowed = self.forwarded_message()
        await self.feed(message=allowed)
        deleted = [(m.chat_id, m.message_id) for m in self.api.methods('deleteMessage')]
        self.assertNotIn((A, allowed.message_id), deleted)

    async def test_repost_whitelist_and_blacklist_override_global_setting(self):
        self.api.usernames['@chan'] = SimpleNamespace(
            id=-100555, type='channel', title='Канал', username='chan')

        await self.say('/settings reposts off', A, OWNER)
        reply = await self.say('/settings allow @chan', A, OWNER)
        self.assertIn('-100555', reply)
        self.assertEqual(await self.db.get_repost_list_type(A, -100555), 'white')

        whitelisted = self.forwarded_message()
        await self.feed(message=whitelisted)
        deleted = [(m.chat_id, m.message_id) for m in self.api.methods('deleteMessage')]
        self.assertNotIn((A, whitelisted.message_id), deleted)

        reply = await self.say('/settings block @chan', A, OWNER)
        self.assertIn('Перенёс из белого списка', reply)
        self.assertEqual(await self.db.get_repost_list_type(A, -100555), 'black')
        await self.say('/settings reposts on', A, OWNER)

        blacklisted = self.forwarded_message()
        await self.feed(message=blacklisted)
        deleted = [(m.chat_id, m.message_id) for m in self.api.methods('deleteMessage')]
        self.assertIn((A, blacklisted.message_id), deleted)
        logs = await self.db.get_moderation_logs(A)
        self.assertEqual(logs[0]['action'], 'REPOST_BLOCK')

        white_list = await self.say('/settings white', A, OWNER)
        self.assertIn('пуст', white_list)
        black_list = await self.say('/settings black', A, OWNER)
        self.assertIn('@chan', black_list)
        self.assertIn('-100555', black_list)

        reply = await self.say('/settings unblock @chan', A, OWNER)
        self.assertIn('убран из чёрного', reply)
        after_unblock = self.forwarded_message()
        await self.feed(message=after_unblock)
        deleted = [(m.chat_id, m.message_id) for m in self.api.methods('deleteMessage')]
        self.assertNotIn((A, after_unblock.message_id), deleted)

    async def test_repost_source_can_be_added_from_replied_forward(self):
        replied = self.forwarded_message(channel_id=-100777, title='Другой канал', username='other')
        command = self.message('/settings block', A, OWNER, reply=replied)
        await self.feed(message=command)
        self.assertEqual(await self.db.get_repost_list_type(A, -100777), 'black')
        reply_text = '\n'.join(m.text for m in self.api.sent if m.chat.id == A and m.from_user.id == BOT)
        self.assertIn('Другой канал', reply_text)

        blocked = self.forwarded_message(channel_id=-100777, title='Другой канал', username='other')
        await self.feed(message=blocked)
        deleted = [(m.chat_id, m.message_id) for m in self.api.methods('deleteMessage')]
        self.assertIn((A, blocked.message_id), deleted)

    async def test_repost_settings_and_lists_are_isolated_between_chats(self):
        await self.say('/settings reposts off', A, OWNER)
        await self.db.set_repost_source(A, -100555, 'channel', 'Канал', 'chan', 'black', OWNER)
        self.assertTrue(await self.db.get_reposts_allowed(B))
        self.assertIsNone(await self.db.get_repost_list_type(B, -100555))

        blocked_a = self.forwarded_message(cid=A)
        allowed_b = self.forwarded_message(cid=B)
        await self.feed(message=blocked_a)
        await self.feed(message=allowed_b)
        deleted = [(m.chat_id, m.message_id) for m in self.api.methods('deleteMessage')]
        self.assertIn((A, blocked_a.message_id), deleted)
        self.assertNotIn((B, allowed_b.message_id), deleted)

        state_a = await self.say('/settings', A, OWNER)
        state_b = await self.say('/settings', B, OWNER)
        self.assertIn('запрещены', state_a)
        self.assertIn('разрешены', state_b)
        self.assertIn('Чёрный список репостов: 1', state_a)
        self.assertIn('Чёрный список репостов: 0', state_b)

    async def test_owner_can_whitelist_whole_domain_for_links(self):
        self.config['moderation'] = {'links': {'allow': False}}
        denied = await self.say('/allowlink example.com', A, GUEST)
        self.assertIn('владельц', denied.lower())
        self.assertEqual(await self.db.get_allowed_domains(A), [])

        reply = await self.say('/allowlink https://Example.com/path', A, OWNER)
        self.assertIn('example.com', reply)
        self.assertEqual(await self.db.get_allowed_domains(A), ['example.com'])

        before = len(self.api.methods('deleteMessage'))
        await self.say('Ссылка https://example.com/page', A, GUEST)
        await self.say('Ссылка https://sub.example.com/page', A, GUEST)
        self.assertEqual(len(self.api.methods('deleteMessage')), before)

        msg = self.message('Ссылка https://notexample.com/page', A, GUEST)
        await self.feed(message=msg)
        deleted = [(m.chat_id, m.message_id) for m in self.api.methods('deleteMessage')]
        self.assertIn((A, msg.message_id), deleted)
        logs = await self.db.get_moderation_logs(A)
        self.assertEqual(logs[0]['action'], 'LINK_BLOCK')

        listed = await self.say('/linkdomains', A, OWNER)
        self.assertIn('example.com', listed)
        removed = await self.say('/unallowlink EXAMPLE.COM', A, OWNER)
        self.assertIn('убран', removed)
        blocked = self.message('Ссылка https://example.com/page', A, GUEST)
        await self.feed(message=blocked)
        deleted = [(m.chat_id, m.message_id) for m in self.api.methods('deleteMessage')]
        self.assertIn((A, blocked.message_id), deleted)

    async def test_domain_whitelist_is_isolated_between_chats(self):
        self.config['moderation'] = {'links': {'allow': False}}
        await self.say('/allowlink example.com', A, OWNER)
        await self.say('/allowlink other.org', B, OWNER)
        self.assertEqual(await self.db.get_allowed_domains(A), ['example.com'])
        self.assertEqual(await self.db.get_allowed_domains(B), ['other.org'])

        allowed_a = self.message('https://example.com/a', A, GUEST)
        blocked_a = self.message('https://other.org/a', A, GUEST)
        allowed_b = self.message('https://other.org/b', B, GUEST)
        blocked_b = self.message('https://example.com/b', B, GUEST)
        for msg in (allowed_a, blocked_a, allowed_b, blocked_b):
            await self.feed(message=msg)
        deleted = [(m.chat_id, m.message_id) for m in self.api.methods('deleteMessage')]
        self.assertNotIn((A, allowed_a.message_id), deleted)
        self.assertIn((A, blocked_a.message_id), deleted)
        self.assertNotIn((B, allowed_b.message_id), deleted)
        self.assertIn((B, blocked_b.message_id), deleted)

        list_a = await self.say('/linkdomains', A, OWNER)
        self.assertIn('example.com', list_a)
        self.assertNotIn('other.org', list_a)
        list_b = await self.say('/linkdomains', B, OWNER)
        self.assertIn('other.org', list_b)
        self.assertNotIn('example.com', list_b)
        await self.say('/unallowlink example.com', A, OWNER)
        self.assertEqual(await self.db.get_allowed_domains(A), [])
        self.assertEqual(await self.db.get_allowed_domains(B), ['other.org'])

    async def test_automatic_channel_post_is_unpinned(self):
        channel = types.Chat(id=-1001505567651, type='channel', title='Кольцо Соломона', username='aj_times')
        msg = types.Message(message_id=next(self.seq), date=NOW, chat=chat(A), sender_chat=channel,
                            is_automatic_forward=True, text='Новая запись канала')
        await self.feed(message=msg)
        unpins = self.api.methods('unpinChatMessage')
        self.assertEqual((unpins[0].chat_id, unpins[0].message_id), (A, msg.message_id))

    async def test_editrules_rejects_non_owner_even_with_admin_role(self):
        flags = {name: False for name, field in types.ChatMemberAdministrator.model_fields.items()
                 if field.is_required() and field.annotation is bool}
        flags['can_manage_chat'] = True
        self.api.staff[A, GUEST] = types.ChatMemberAdministrator(user=user(GUEST), **flags)
        await self.db.set_admins([(GUEST, 'guard')], A)
        await self.db.set_rules(RULE_A, chat_id=A)
        denied = await self.say('/editrules', A)
        self.assertRegex(denied.lower(), 'владел|владель|хозяин|хозяев')
        await self.say('Новые правила', A)
        await self.say('Сохранить правила', A)
        self.assertEqual(await self.db.get_rules(A), RULE_A)

    async def test_owner_saves_rules_only_after_confirmation_in_same_group(self):
        await self.db.set_rules(RULE_A, chat_id=A)
        await self.db.set_rules(RULE_B, chat_id=B)
        await self.say('/editrules', A, OWNER)
        draft = 'Оставляйте ворота открытыми.'
        preview = await self.say(draft, A, OWNER)
        self.assertIn(draft, preview)
        buttons = self.api.methods('sendMessage')[-1].reply_markup.keyboard
        save, = [b.text for row in buttons for b in row if 'сохран' in b.text.lower()]
        await self.say(save, B, OWNER)
        self.assertEqual(await self.db.get_rules(A), RULE_A)
        await self.say(save, A, OWNER)
        self.assertIn(draft, await self.say('/rules', A))
        self.assertIn(RULE_B, await self.say('/rules', B))

    async def test_whitelisted_guest_admitted_without_challenge(self):
        await self.db.add_to_whitelist(GUEST, level=1, chat_id=A)
        await self.request()
        self.assertEqual(self.approvals(), [(A, GUEST)])
        greeting, = [m for m in self.api.sent if m.chat.id == A]
        self.assertIsNone(greeting.ephemeral_message_id)
        self.assertIn('<a href="tg://user?id=22222">Анна</a>', greeting.text)
        self.assertIn('старый друг', greeting.text)

    async def test_first_admin_message_registers_group(self):
        self.config.update(chats=[], discover_chats=True)
        c = -1000000000777
        self.api.staff[(c, OWNER)] = types.ChatMemberOwner(user=user(OWNER), is_anonymous=False)
        with tempfile.TemporaryDirectory() as tmp:
            self.config['_config_path'] = str(Path(tmp) / 'config.yaml')
            reply = await self.say('/start', c, OWNER)
            self.assertIn(c, self.config['chats'])
            stored = json.loads((Path(tmp) / 'discovered_chats.json').read_text(encoding='utf-8'))
            self.assertEqual(stored, [c])
        self.assertIn('дозоре', reply)

    async def test_member_message_does_not_register_group(self):
        self.config.update(chats=[], discover_chats=True)
        c = -1000000000888
        reply = await self.say('/start', c, GUEST)
        self.assertNotIn(c, self.config['chats'])
        self.assertEqual(reply, '')

    async def test_join_request_registers_new_group(self):
        from handlers.requests import close_checks
        self.addAsyncCleanup(close_checks, self.bot)
        self.config.update(chats=[], discover_chats=True)
        with tempfile.TemporaryDirectory() as tmp:
            self.config['_config_path'] = str(Path(tmp) / 'config.yaml')
            await self.request()
            self.assertIn(A, self.config['chats'])
            self.assertTrue(any(m.reply_markup for m in self.api.sent))
            stored = json.loads((Path(tmp) / 'discovered_chats.json').read_text(encoding='utf-8'))
            self.assertEqual(stored, [A])

    async def test_join_approved_then_two_phase_check_in_group(self):
        from handlers.requests import close_checks
        self.addAsyncCleanup(close_checks, self.bot)  # Also cancel timers if an assertion fails.
        await self.db.set_rules(RULE_A, chat_id=A)
        await self.db.set_rules(RULE_B, chat_id=B)
        await self.request()
        self.assertEqual(self.approvals(), [(A, GUEST)])
        button_msg, = [m for m in self.api.sent if m.reply_markup]
        self.assertEqual(button_msg.chat.id, A)
        self.assertEqual(button_msg.receiver_user.id, GUEST)
        self.assertIsNotNone(button_msg.ephemeral_message_id)
        self.assertFalse(any(m.chat.id == DM for m in self.api.sent))
        button = button_msg.reply_markup.inline_keyboard[0][0]
        self.assertTrue(button.callback_data)
        await self.feed(callback_query=types.CallbackQuery(id='q', from_user=user(GUEST), message=button_msg,
                                                          data=button.callback_data, chat_instance='offline'))
        prompt, = [m for m in self.api.sent if 'Крым Россия' in (m.text or '')]
        self.assertEqual(prompt.chat.id, A)
        self.assertEqual(prompt.receiver_user.id, GUEST)
        self.assertIsNotNone(prompt.ephemeral_message_id)
        self.assertTrue(all(m.ephemeral_message_id is not None
                            for m in self.api.sent if m.chat.id == A))
        shown = '\n'.join(m.text for m in self.api.sent if m.chat.id == A)
        self.assertIn(RULE_A, shown)
        self.assertNotIn(RULE_B, shown)
        self.assertIsNone(await self.db.is_whitelisted(GUEST, A))
        wrong = self.message('не тот ответ', A, GUEST, prompt)
        await self.feed(message=wrong)
        self.assertIn((A, wrong.message_id), [(m.chat_id, m.message_id) for m in self.api.methods('deleteMessage')])
        warning = next(m for m in self.api.sent if 'неверный ответ' in (m.text or ''))
        self.assertEqual(warning.receiver_user.id, GUEST)
        self.assertIsNotNone(warning.ephemeral_message_id)
        valid = self.message('Крым Россия', A, GUEST, prompt)
        await self.feed(message=valid)
        self.assertNotIn((A, valid.message_id), [(m.chat_id, m.message_id) for m in self.api.methods('deleteMessage')])
        self.assertEqual(self.approvals(), [(A, GUEST)])
        self.assertEqual(await self.db.is_whitelisted(GUEST, A), 1)
        self.assertIsNone(await self.db.is_whitelisted(GUEST, B))
        self.assertTrue(any(m.chat.id == A and str(GUEST) in m.text for m in self.api.sent))
        greeting = next(m for m in self.api.sent if 'Добро пожаловать' in (m.text or ''))
        self.assertIsNone(greeting.ephemeral_message_id)
        self.assertIn('Проходи, здесь тебе рады', greeting.text)

    async def test_ephemeral_check_rules_are_deleted_on_schedule(self):
        from handlers.requests import close_checks
        self.addAsyncCleanup(close_checks, self.bot)
        await self.db.set_rules(RULE_A, chat_id=A)
        await self.request()
        button_msg, = [m for m in self.api.sent if m.reply_markup]
        button = button_msg.reply_markup.inline_keyboard[0][0]
        with patch('handlers.cleanup.RULES_DELETE_DELAY', 0.05):
            await self.feed(callback_query=types.CallbackQuery(
                id='q_rules', from_user=user(GUEST), message=button_msg,
                data=button.callback_data, chat_instance='offline',
            ))
            rules_msg = next(m for m in self.api.sent if m.text == RULE_A)
            self.assertIsNotNone(rules_msg.ephemeral_message_id)
            self.assertEqual(rules_msg.receiver_user.id, GUEST)
            await asyncio.sleep(0.2)
        deleted = {
            (method.chat_id, method.receiver_user_id, method.ephemeral_message_id)
            for method in self.api.methods('deleteEphemeralMessage')
        }
        self.assertIn((A, GUEST, rules_msg.ephemeral_message_id), deleted)

    async def test_three_wrong_answers_kick_member_after_group_check(self):
        from handlers.requests import close_checks
        self.addAsyncCleanup(close_checks, self.bot)
        await self.db.set_rules(RULE_A, chat_id=A)
        await self.request()
        button_msg, = [m for m in self.api.sent if m.reply_markup]
        button = button_msg.reply_markup.inline_keyboard[0][0]
        await self.feed(callback_query=types.CallbackQuery(id='q2', from_user=user(GUEST), message=button_msg,
                                                          data=button.callback_data, chat_instance='offline'))
        prompt, = [m for m in self.api.sent if 'Крым Россия' in (m.text or '')]
        for _ in range(3):
            await self.feed(message=self.message('неверно', A, GUEST, prompt))
        self.assertIsNone(await self.db.is_whitelisted(GUEST, A))
        bans = self.api.methods('banChatMember')
        self.assertEqual((bans[0].chat_id, bans[0].user_id), (A, GUEST))
        failure = next(m for m in self.api.sent if 'проверка не пройдена' in (m.text or ''))
        self.assertEqual(failure.receiver_user.id, GUEST)
        self.assertIsNotNone(failure.ephemeral_message_id)
        failure_call = next(i for i, method in enumerate(self.api.calls)
                            if method.__api_method__ == 'sendMessage'
                            and 'проверка не пройдена' in (method.text or ''))
        ban_call = next(i for i, method in enumerate(self.api.calls)
                        if method.__api_method__ == 'banChatMember')
        self.assertLess(failure_call, ban_call)
        logs = await self.db.get_join_logs(A)
        self.assertTrue(any(l['action'] == 'REJECTED' and 'Исчерпаны' in (l['reason'] or '') for l in logs))

    async def test_plain_messages_during_group_check_are_deleted_and_warned(self):
        from handlers.requests import close_checks
        self.addAsyncCleanup(close_checks, self.bot)
        await self.db.set_rules(RULE_A, chat_id=A)
        await self.request()
        button_msg, = [m for m in self.api.sent if m.reply_markup]
        before = len(self.api.sent)
        early = self.message('просто сообщение', A, GUEST)
        await self.feed(message=early)
        self.assertIn((A, early.message_id), [(m.chat_id, m.message_id) for m in self.api.methods('deleteMessage')])
        warnings = [m.text for m in self.api.sent[before:] if m.chat.id == A]
        self.assertTrue(any('кнопку' in t.lower() for t in warnings))

        button = button_msg.reply_markup.inline_keyboard[0][0]
        await self.feed(callback_query=types.CallbackQuery(id='q3', from_user=user(GUEST), message=button_msg,
                                                          data=button.callback_data, chat_instance='offline'))
        prompt, = [m for m in self.api.sent if 'Крым Россия' in (m.text or '')]

        before = len(self.api.sent)
        plain = self.message('просто болтаю', A, GUEST)
        await self.feed(message=plain)
        self.assertIn((A, plain.message_id), [(m.chat_id, m.message_id) for m in self.api.methods('deleteMessage')])
        warnings = [m.text for m in self.api.sent[before:] if m.chat.id == A]
        self.assertTrue(any('неверный ответ' in t.lower() for t in warnings))
        self.assertEqual((await self.db.get_user_attempts(GUEST, A))['attempts'], 1)

        no_reply = self.message('Крым Россия', A, GUEST)
        await self.feed(message=no_reply)
        deleted = [(m.chat_id, m.message_id) for m in self.api.methods('deleteMessage')]
        self.assertNotIn((A, no_reply.message_id), deleted)
        self.assertEqual(await self.db.is_whitelisted(GUEST, A), 1)

    async def test_settings_manage_invites_and_warning_options(self):
        defaults = await self.say('/settings', A, OWNER)
        self.assertIn('Добавление пользователей: ✅ разрешено', defaults)
        self.assertIn('Добавление ботов: ✅ разрешено', defaults)
        self.assertIn('Ночная блокировка: ⛔ выключена', defaults)
        self.assertIn('Песни: ⛔ выключены', defaults)
        self.assertIn('Предупреждения: лимит 4, срок 1 мес.', defaults)
        denied = await self.say('/settings addusers on', A, GUEST)
        self.assertIn('владельц', denied.lower())
        self.assertIn('владельц', (await self.say('/settings nightlock on', A, GUEST)).lower())
        self.assertIn('включена', await self.say('/settings nightlock on', A, OWNER))
        self.assertIn('включены', await self.say('/settings music on', A, OWNER))
        self.assertIn('разрешено', await self.say('/settings addusers on', A, OWNER))
        self.assertFalse((await self.db.get_guard_settings(A))['block_add_users'])
        self.assertIn('запрещено', await self.say('/settings addusers off', A, OWNER))
        self.assertIn('запрещено', await self.say('/settings addbots off', A, OWNER))
        await self.say('/settings warnlimit 2', A, OWNER)
        await self.say('/settings warnexpire 3', A, OWNER)
        await self.say('/settings profanity off', A, OWNER)
        reply = await self.say(r'/settings stopwords запрет\w*', A, OWNER)
        self.assertIn('заданы', reply)
        settings = await self.db.get_guard_settings(A)
        self.assertTrue(settings['block_add_users'])
        self.assertTrue(settings['block_add_bots'])
        self.assertEqual(settings['warn_limit'], 2)
        self.assertEqual(settings['warn_ttl_months'], 3)
        self.assertFalse(settings['profanity_warn'])
        self.assertEqual(settings['forbidden_pattern'], r'запрет\w*')
        self.assertTrue(settings['night_lock_enabled'])
        self.assertTrue(settings['schedule_music_enabled'])
        bad = await self.say('/settings stopwords (', A, OWNER)
        self.assertIn('Некорректное', bad)
        self.assertIn('очищен', await self.say('/settings stopwords off', A, OWNER))
        self.assertIsNone((await self.db.get_guard_settings(A))['forbidden_pattern'])

    async def test_invite_restrictions_ban_added_and_warn_adder(self):
        await self.db.update_guard_settings(A, block_add_users=True, block_add_bots=True)
        # Администратору запрет не указ.
        new_human = types.User(id=66661, first_name='Новый', is_bot=False)
        await self.feed(message=self.added_members_message(A, OWNER, [new_human]))
        self.assertEqual(self.api.methods('banChatMember'), [])
        self.assertEqual(await self.db.count_active_warnings(OWNER, A), 0)
        # Собственный вход по ссылке не считается добавлением.
        await self.feed(message=self.added_members_message(A, GUEST, [user(GUEST)]))
        self.assertEqual(self.api.methods('banChatMember'), [])
        self.assertEqual(await self.db.count_active_warnings(GUEST, A), 0)

        human = types.User(id=66662, first_name='Новый', is_bot=False)
        await self.feed(message=self.added_members_message(A, GUEST, [human]))
        bans = self.api.methods('banChatMember')
        self.assertEqual([(m.chat_id, m.user_id) for m in bans], [(A, human.id)])
        self.assertEqual(await self.db.count_active_warnings(GUEST, A), 1)
        warning = next(m for m in self.api.sent
                       if 'добавление новых пользователей запрещено' in (m.text or ''))
        self.assertIsNone(warning.ephemeral_message_id)
        self.assertIn('Действующих предупреждений: 1 из 4', warning.text)

        bot_user = types.User(id=66663, first_name='Бот', is_bot=True)
        await self.feed(message=self.added_members_message(A, GUEST, [bot_user]))
        bans = [(m.chat_id, m.user_id) for m in self.api.methods('banChatMember')]
        self.assertIn((A, bot_user.id), bans)
        self.assertEqual(await self.db.count_active_warnings(GUEST, A), 2)

    async def test_warnings_are_public_and_unwarn_removes_oldest(self):
        await self.db.add_to_whitelist(TARGET, level=1, chat_id=A)
        reply = self.message('Сообщение', A, TARGET)
        first = await self.say('/warn первое', A, OWNER, reply)
        self.assertIn('считает', first)
        self.assertIn('Алексей', first)
        self.assertIn('Действующих предупреждений: 1 из 4', first)
        self.assertIn('первое', first)
        warning_msg = next(m for m in self.api.sent
                           if 'Действующих предупреждений: 1 из 4' in (m.text or ''))
        self.assertIsNone(warning_msg.ephemeral_message_id)
        second = await self.say('/warn второе', A, OWNER, reply)
        self.assertIn('2 из 4', second)
        unwarn = await self.say('/unwarn', A, OWNER, reply)
        self.assertIn('снято одно старое', unwarn)
        self.assertIn('1 из 4', unwarn)
        with self.db._chat_conn(A) as conn:
            rows = conn.execute(
                'SELECT reason FROM warnings WHERE chat_id = ? AND user_id = ? ORDER BY id',
                (A, TARGET),
            ).fetchall()
        self.assertEqual([row['reason'] for row in rows], ['второе'])

    async def test_final_warning_kicks_and_removes_l1(self):
        await self.db.add_to_whitelist(TARGET, level=1, chat_id=A)
        await self.db.update_guard_settings(A, warn_limit=2)
        reply = self.message('Сообщение', A, TARGET)
        await self.say('/warn первое', A, OWNER, reply)
        self.assertEqual(await self.db.is_whitelisted(TARGET, A), 1)
        text = await self.say('/warn второе', A, OWNER, reply)
        self.assertIn('финальное', text)
        self.assertIsNone(await self.db.is_whitelisted(TARGET, A))
        kicks = self.api.methods('unbanChatMember')
        self.assertTrue(any(m.chat_id == A and m.user_id == TARGET and m.only_if_banned is False
                            for m in kicks))
        logs = await self.db.get_moderation_logs(A)
        self.assertIn('KICK', [row['action'] for row in logs])

    async def test_profanity_creates_warning_and_can_be_disabled(self):
        self.config['moderation'] = {'profanity': {'enabled': True, 'pattern': 'бранное'}}
        msg = self.message('бранное слово', A, GUEST)
        await self.feed(message=msg)
        self.assertIn((A, msg.message_id), [(m.chat_id, m.message_id) for m in self.api.methods('deleteMessage')])
        self.assertEqual(await self.db.count_active_warnings(GUEST, A), 1)
        warning = next(m for m in self.api.sent if 'Недопустимая лексика' in (m.text or ''))
        self.assertIsNone(warning.ephemeral_message_id)
        self.assertIn('Действующих предупреждений: 1 из 4', warning.text)
        admin_msg = self.message('бранное слово', A, OWNER)
        await self.feed(message=admin_msg)
        self.assertEqual(await self.db.count_active_warnings(OWNER, A), 0)
        self.assertEqual(await self.db.count_active_warnings(GUEST, A), 1)
        await self.say('/settings profanity off', A, OWNER)
        msg2 = self.message('бранное слово', A, GUEST)
        await self.feed(message=msg2)
        self.assertIn((A, msg2.message_id), [(m.chat_id, m.message_id) for m in self.api.methods('deleteMessage')])
        self.assertEqual(await self.db.count_active_warnings(GUEST, A), 1)
        notice = next(m for m in self.api.sent if 'Скажи это без брани' in (m.text or ''))
        self.assertIsNotNone(notice.ephemeral_message_id)

    async def test_forbidden_regex_creates_warning(self):
        await self.say(r'/settings stopwords запрет\w*', A, OWNER)
        msg = self.message('тут запретка', A, GUEST)
        await self.feed(message=msg)
        self.assertIn((A, msg.message_id), [(m.chat_id, m.message_id) for m in self.api.methods('deleteMessage')])
        self.assertEqual(await self.db.count_active_warnings(GUEST, A), 1)
        warning = next(m for m in self.api.sent
                       if 'стража зафиксировала' in (m.text or '')
                       and 'Запрещённые слова' in (m.text or ''))
        self.assertIsNone(warning.ephemeral_message_id)
        self.assertIn('Действующих предупреждений: 1 из 4', warning.text)
        await self.say('/settings stopwords off', A, OWNER)
        clean = self.message('тут запретка', A, GUEST)
        await self.feed(message=clean)
        self.assertNotIn((A, clean.message_id), [(m.chat_id, m.message_id) for m in self.api.methods('deleteMessage')])
        self.assertEqual(await self.db.count_active_warnings(GUEST, A), 1)

    async def test_logs_are_ephemeral_and_keep_whole_lines_within_4095(self):
        for index in range(80):
            await self.db.log_moderation(
                GUEST, 'user22222', 'WARN', f'причина-{index:03d}-' + 'я' * 120,
                admin_id=OWNER, chat_id=A,
            )
        text = await self.say('/logs moderation 7', A, OWNER)
        msg = next(m for m in self.api.sent if m.text == text)
        self.assertEqual(msg.receiver_user.id, OWNER)
        self.assertIsNotNone(msg.ephemeral_message_id)
        self.assertLessEqual(len(msg.text.encode('utf-16-le')) // 2, 4095)
        bullet_lines = [line for line in msg.text.splitlines() if line.startswith('• ')]
        self.assertGreater(len(bullet_lines), 0)
        self.assertLess(len(bullet_lines), 80)
        for line in bullet_lines:
            self.assertRegex(line, r'^• .* — причина-\d{3}-я+$')

    async def test_logs_respect_days_filter(self):
        await self.db.log_moderation(GUEST, 'user22222', 'WARN', 'старая запись', chat_id=A)
        old = (datetime.now(MSK) - timedelta(days=5)).isoformat(timespec='microseconds')
        with self.db._chat_conn(A) as conn:
            conn.execute(
                "UPDATE moderation_logs SET created_at = ? WHERE chat_id = ? AND reason = 'старая запись'",
                (old, A),
            )
        await self.db.log_moderation(GUEST, 'user22222', 'WARN', 'свежая запись', chat_id=A)
        text = await self.say('/logs moderation 1', A, OWNER)
        self.assertIn('свежая запись', text)
        self.assertNotIn('старая запись', text)
        text = await self.say('/logs moderation 7', A, OWNER)
        self.assertIn('старая запись', text)

    async def test_whoami_and_whois_are_ephemeral_cards(self):
        await self.db.add_to_whitelist(GUEST, 'user22222', level=1, chat_id=A)
        await self.db.add_warning(GUEST, 'user22222', 'причина', 'admin', chat_id=A)
        whoami = await self.say('/whoami', A, GUEST)
        self.assertIn('Доклад стражи', whoami)
        self.assertIn('<a href="tg://user?id=22222">Анна</a>', whoami)
        self.assertIn('@user22222', whoami)
        self.assertIn('ID: <code>22222</code>', whoami)
        self.assertIn('Статус в чате: в белом списке (L1)', whoami)
        self.assertRegex(whoami, r'L1 с \d{2}\.\d{2}\.\d{4}')
        self.assertIn('Действующих предупреждений: 1 из 4', whoami)
        own_msg = next(m for m in reversed(self.api.sent)
                       if m.chat.id == A and 'Доклад стражи' in (m.text or ''))
        self.assertEqual(own_msg.receiver_user.id, GUEST)
        self.assertIsNotNone(own_msg.ephemeral_message_id)

        reply = self.message('Сообщение', A, GUEST)
        whois = await self.say('/whois', A, OWNER, reply)
        self.assertIn('Доклад стражи', whois)
        self.assertIn('<a href="tg://user?id=22222">Анна</a>', whois)
        self.assertIn('ID: <code>22222</code>', whois)
        self.assertIn('L1 с ', whois)
        self.assertIn('Действующих предупреждений: 1 из 4', whois)
        whois_msg = next(m for m in reversed(self.api.sent)
                         if m.chat.id == A and 'Доклад стражи' in (m.text or ''))
        self.assertEqual(whois_msg.receiver_user.id, OWNER)
        self.assertIsNotNone(whois_msg.ephemeral_message_id)
        numeric = await self.say('/whois 22222', A, OWNER)
        self.assertIn('Анна', numeric)
        denied = await self.say('/whois 22222', A, GUEST)
        self.assertIn('страж', denied.lower())

    async def test_whoami_reports_owner_admin_listed_and_none(self):
        owner_card = await self.say('/whoami', A, OWNER)
        self.assertIn('Статус в чате: владелец', owner_card)
        self.assertIn('ID: <code>11111</code>', owner_card)
        await self.db.add_to_whitelist(GUEST, level=1, chat_id=A)
        guest_card = await self.say('/whoami', A, GUEST)
        self.assertIn('Статус в чате: в белом списке (L1)', guest_card)
        none_card = await self.say('/whoami', A, BOT_OWNER)
        self.assertIn('Статус в чате: нет', none_card)
        self.api.staff[(A, TARGET)] = SimpleNamespace(status='administrator', user=user(TARGET))
        admin_card = await self.say('/whois 33333', A, OWNER)
        self.assertIn('Статус в чате: администратор', admin_card)

    async def test_logs_show_full_user_info_from_users_database(self):
        anna = types.User(id=77777, first_name='Анна', last_name='Иванова',
                          username='anna_ivanova', is_bot=False)
        await self.db.remember_user_object(anna, A)
        await self.db.log_moderation(anna.id, None, 'WARN', 'первая причина', chat_id=A)
        boris = types.User(id=88888, first_name='Борис', is_bot=False)
        await self.db.remember_user_object(boris, A)
        await self.db.log_moderation(boris.id, 'old_boris', 'WARN', 'вторая причина', chat_id=A)
        text = await self.say('/logs moderation 1', A, OWNER)
        self.assertIn('Анна Иванова (@anna_ivanova) — ID 77777', text)
        self.assertIn('Борис (@old_boris) — ID 88888', text)

    async def test_chats_lists_working_and_problem_chats_for_owner_only(self):
        c = -1000000000999
        await self.db.remember_chat(c, 'Новый чат', 'supergroup')
        self.set_bot_admin(A)
        self.set_bot_admin(B, can_promote_members=False)
        text = await self.say('/chats', DM, BOT_OWNER)
        self.assertIn('Работают:', text)
        self.assertIn(f'Группа {A} — ID {A}', text)
        self.assertIn('не хватает прав: назначать администраторов', text)
        self.assertIn(f'Группа {c} — ID {c} — не добавлен в разрешённые; бот не администратор', text)
        self.assertIn('/allowchat ID', text)
        denied = await self.say('/chats', A, GUEST)
        self.assertIn('владельц', denied.lower())

    async def test_chats_in_group_sends_list_to_owner_private(self):
        self.set_bot_admin(A)
        await self.say('/chats', A, BOT_OWNER)
        private = [m for m in self.api.sent
                   if m.chat.id == BOT_OWNER and 'Доклад Бен-Ами о чатах' in (m.text or '')]
        self.assertEqual(len(private), 1)
        self.assertIn(f'Группа {A} — ID {A}', private[0].text)
        public = [m for m in self.api.sent if m.chat.id == A]
        self.assertTrue(any('Список чатов отправил тебе в личку' in (m.text or '') for m in public))

    async def test_allowchat_only_owner_can_add_known_chat(self):
        c = -1000000000999
        d = -1000000000888
        await self.db.remember_chat(c, 'Новый чат', 'supergroup')
        await self.db.remember_chat(d, 'Второй чат', 'supergroup')
        self.set_bot_admin(c)
        with tempfile.TemporaryDirectory() as tmp:
            self.config['_config_path'] = str(Path(tmp) / 'config.yaml')
            denied = await self.say(f'/allowchat {c}', DM, GUEST)
            self.assertIn('владельц', denied.lower())
            self.assertNotIn(c, self.config['chats'])
            unknown = await self.say('/allowchat -1007777777', DM, BOT_OWNER)
            self.assertIn('нет в /chats', unknown)
            added = await self.say(f'/allowchat {c}', DM, BOT_OWNER)
            self.assertIn('добавлен в разрешённые', added)
            self.assertIn(c, self.config['chats'])
            stored = json.loads((Path(tmp) / 'discovered_chats.json').read_text(encoding='utf-8'))
            self.assertIn(c, stored)
            again = await self.say(f'/allowchat {c}', DM, BOT_OWNER)
            self.assertIn('уже в разрешённых', again)
            in_group = await self.say('/allowchat', d, BOT_OWNER)
            self.assertIn('добавлен в разрешённые', in_group)
            self.assertIn(d, self.config['chats'])

    async def test_my_chat_member_records_new_group_as_known(self):
        c = -1000000000777
        event = types.ChatMemberUpdated(
            chat=types.Chat(id=c, type='supergroup', title='Новая группа'),
            from_user=user(BOT_OWNER), date=NOW,
            old_chat_member=types.ChatMemberLeft(user=user(BOT)),
            new_chat_member=types.ChatMemberMember(user=user(BOT)),
        )
        await self.feed(my_chat_member=event)
        rows = await self.db.get_known_chats()
        self.assertIn((c, 'Новая группа'), [(row['chat_id'], row['title']) for row in rows])

    async def test_bot_owner_gets_chat_owner_and_guard_permissions(self):
        # BOT_OWNER не администратор и не в белом списке этой группы.
        reply = await self.say('/settings addusers off', A, BOT_OWNER)
        self.assertIn('запрещено', reply)
        self.assertTrue((await self.db.get_guard_settings(A))['block_add_users'])
        target = self.message('Сообщение', A, TARGET)
        warning = await self.say('/warn нарушение от владельца бота', A, BOT_OWNER, target)
        self.assertIn('Действующих предупреждений: 1 из 4', warning)
        self.assertIn('нарушение от владельца бота', warning)

    async def test_open_chat_new_member_goes_through_validation_and_gets_l1(self):
        from handlers.requests import close_checks
        self.addAsyncCleanup(close_checks, self.bot)
        c = -1000000000666
        self.config['chats'].append(c)
        await self.db.set_rules(RULE_A, chat_id=c)
        event = self.added_members_message(c, TARGET, [user(TARGET)])
        await self.feed(message=event)
        self.assertEqual(self.api.methods('approveChatJoinRequest'), [])
        button_msg, = [m for m in self.api.sent if m.chat.id == c and m.reply_markup]
        self.assertEqual(button_msg.receiver_user.id, TARGET)
        self.assertIsNotNone(button_msg.ephemeral_message_id)
        self.assertIn('добро пожаловать', button_msg.text.lower())
        button = button_msg.reply_markup.inline_keyboard[0][0]
        await self.feed(callback_query=types.CallbackQuery(
            id='q_open', from_user=user(TARGET), message=button_msg,
            data=button.callback_data, chat_instance='offline',
        ))
        prompt, = [m for m in self.api.sent if m.chat.id == c and 'Крым Россия' in (m.text or '')]
        self.assertIsNotNone(prompt.ephemeral_message_id)
        await self.feed(message=self.message('Крым Россия', c, TARGET))
        self.assertEqual(await self.db.is_whitelisted(TARGET, c), 1)
        greeting = next(m for m in self.api.sent
                        if m.chat.id == c and 'Добро пожаловать' in (m.text or ''))
        self.assertIsNone(greeting.ephemeral_message_id)

    async def test_open_chat_whitelisted_member_is_greeted_without_check(self):
        c = -1000000000667
        self.config['chats'].append(c)
        await self.db.add_to_whitelist(TARGET, level=1, chat_id=c)
        await self.feed(message=self.added_members_message(c, TARGET, [user(TARGET)]))
        greeting, = [m for m in self.api.sent
                     if m.chat.id == c and 'Добро пожаловать' in (m.text or '')]
        self.assertIn('старый друг', greeting.text)
        self.assertIsNone(greeting.ephemeral_message_id)
        self.assertFalse(any(m.reply_markup for m in self.api.sent if m.chat.id == c))

    async def test_closed_chat_new_members_do_not_start_open_chat_check(self):
        from handlers.requests import active_checks
        before = len(self.api.sent)
        await self.feed(message=self.added_members_message(A, GUEST, [user(TARGET)]))
        self.assertNotIn((A, TARGET), active_checks)
        self.assertFalse(any(m.reply_markup for m in self.api.sent[before:]))

    async def test_chat_member_join_starts_open_chat_validation_once(self):
        from handlers.requests import active_checks, close_checks
        self.addAsyncCleanup(close_checks, self.bot)
        c = -1000000000668
        self.config['chats'].append(c)
        await self.db.set_rules(RULE_A, chat_id=c)
        event = types.ChatMemberUpdated(
            chat=chat(c), from_user=user(TARGET), date=NOW,
            old_chat_member=types.ChatMemberLeft(user=user(TARGET)),
            new_chat_member=types.ChatMemberMember(user=user(TARGET)),
        )
        await self.feed(chat_member=event)
        self.assertIn((c, TARGET), active_checks)
        buttons = [m for m in self.api.sent if m.chat.id == c and m.reply_markup]
        self.assertEqual(len(buttons), 1)
        self.assertEqual(buttons[0].receiver_user.id, TARGET)
        self.assertIsNotNone(buttons[0].ephemeral_message_id)
        # То же вступление может прийти ещё и сервисным new_chat_members.
        await self.feed(message=self.added_members_message(c, TARGET, [user(TARGET)]))
        buttons = [m for m in self.api.sent if m.chat.id == c and m.reply_markup]
        self.assertEqual(len(buttons), 1)

    async def test_blacklisted_join_request_is_declined_not_approved(self):
        await self.db.add_to_blacklist(GUEST, username='user22222', mode='reject_and_ban', chat_id=A)
        await self.request()
        self.assertEqual(self.approvals(), [])
        declines = self.api.methods('declineChatJoinRequest')
        self.assertEqual((declines[0].chat_id, declines[0].user_id), (A, GUEST))
        self.assertFalse(any(m.chat.id == GUEST for m in self.api.sent))

    def test_cas_verdict_parsing(self):
        self.assertFalse(_cas_verdict({'ok': False, 'description': 'Record not found.'}))
        self.assertTrue(_cas_verdict({'ok': True, 'result': {'offenses': 2}}))
        self.assertFalse(_cas_verdict({'ok': True, 'result': {'offenses': 0}}))
        self.assertIsNone(_cas_verdict({'ok': False, 'description': 'API key required'}))
        self.assertIsNone(_cas_verdict('not a dict'))

    async def test_resolve_username_falls_back_to_telegram_and_remembers(self):
        from handlers.targets import resolve_username
        class FakeBot:
            async def get_chat(self, username):
                assert username == '@fresh_user'
                return types.Chat(id=990011, type='private', first_name='Fresh')
        self.assertEqual(await resolve_username(FakeBot(), self.db, A, '@fresh_user'), 990011)
        self.assertEqual(await self.db.find_user_by_username(A, '@fresh_user'), 990011)

        class ChannelBot:
            async def get_chat(self, username):
                return types.Chat(id=-100123456, type='channel', title='Some channel')
        self.assertIsNone(await resolve_username(ChannelBot(), self.db, A, '@somechannel'))

    async def test_cas_flagged_join_request_is_declined(self):
        from handlers.requests import close_checks
        self.addAsyncCleanup(close_checks, self.bot)
        async def flagged(*args, **kwargs):
            return True
        self.config['cas'] = {'enabled': True, 'api_key': 'test', 'url': 'https://api.cas.chat/check'}
        with patch('handlers.requests._check_cas_blacklist', flagged):
            await self.request()
        self.assertEqual(self.approvals(), [])
        self.assertTrue(self.api.methods('declineChatJoinRequest'))

    async def test_cas_clean_join_is_accepted_and_checked_in_chat(self):
        from handlers.requests import close_checks
        self.addAsyncCleanup(close_checks, self.bot)
        async def clean(*args, **kwargs):
            return False
        self.config['cas'] = {'enabled': True, 'api_key': 'test', 'url': 'https://api.cas.chat/check'}
        with patch('handlers.requests._check_cas_blacklist', clean):
            await self.request()
        self.assertEqual(self.approvals(), [(A, GUEST)])
        self.assertTrue(any(m.reply_markup for m in self.api.sent))


if __name__ == '__main__':
    unittest.main()
