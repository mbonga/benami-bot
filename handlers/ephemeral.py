"""Эфемерные сообщения Telegram: видны только получателю и боту."""

import logging

from aiogram import Bot, types
from aiogram.exceptions import TelegramAPIError

logger = logging.getLogger(__name__)


async def send_ephemeral(bot: Bot, chat_id: int, receiver_user_id: int, text: str,
                         *, fallback: bool = True, **kwargs) -> types.Message:
    """Отправить сообщение только одному участнику группы.

    Если Telegram по какой-то причине отклонил эфемерную отправку, по умолчанию
    отправляем обычное сообщение, чтобы не сорвать проверку или модерацию.
    """
    try:
        return await bot.send_message(
            chat_id=chat_id,
            text=text,
            ephemeral_message_parameters=types.EphemeralMessageParameters(
                receiver_user_id=receiver_user_id,
            ),
            **kwargs,
        )
    except TelegramAPIError:
        if not fallback:
            raise
        logger.warning(
            "Не удалось отправить эфемерное сообщение в чат %s пользователю %s; отправляю обычное",
            chat_id, receiver_user_id, exc_info=True,
        )
        return await bot.send_message(chat_id=chat_id, text=text, **kwargs)
