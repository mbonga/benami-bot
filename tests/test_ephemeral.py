"""Отправка эфемерных сообщений и запасной путь при отказе API."""

import unittest

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage

from handlers.ephemeral import send_ephemeral


class FakeBot:
    def __init__(self, fail_ephemeral=False):
        self.fail_ephemeral = fail_ephemeral
        self.calls = []

    async def send_message(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail_ephemeral and 'ephemeral_message_parameters' in kwargs:
            raise TelegramBadRequest(
                method=SendMessage(chat_id=kwargs['chat_id'], text=kwargs['text']),
                message='Bad Request: ephemeral message is not supported',
            )
        return 'sent'


class EphemeralSendTests(unittest.IsolatedAsyncioTestCase):
    async def test_message_is_addressed_to_receiver(self):
        bot = FakeBot()
        result = await send_ephemeral(bot, -100, 42, 'привет', parse_mode='HTML')
        self.assertEqual(result, 'sent')
        call, = bot.calls
        self.assertEqual(call['chat_id'], -100)
        self.assertEqual(call['text'], 'привет')
        self.assertEqual(call['parse_mode'], 'HTML')
        self.assertEqual(call['ephemeral_message_parameters'].receiver_user_id, 42)

    async def test_falls_back_to_regular_message_only_when_ephemeral_is_rejected(self):
        bot = FakeBot(fail_ephemeral=True)
        with self.assertLogs('handlers.ephemeral', level='WARNING'):
            result = await send_ephemeral(bot, -100, 42, 'привет')
        self.assertEqual(result, 'sent')
        self.assertEqual(len(bot.calls), 2)
        self.assertIn('ephemeral_message_parameters', bot.calls[0])
        self.assertNotIn('ephemeral_message_parameters', bot.calls[1])
        self.assertEqual(bot.calls[1]['chat_id'], -100)
        self.assertEqual(bot.calls[1]['text'], 'привет')


if __name__ == '__main__':
    unittest.main()
