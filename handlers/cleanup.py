"""Автоудаление сообщений бота с правилами в группах."""

import asyncio
import logging

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

logger = logging.getLogger(__name__)
RULES_DELETE_DELAY = 5 * 60
_pending: set[asyncio.Task] = set()


async def _delete_later(bot: Bot, chat_id: int, message_id: int, delay: float):
    try:
        await asyncio.sleep(delay)
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except asyncio.CancelledError:
        raise
    except TelegramAPIError:
        logger.warning("Не удалось удалить сообщение с правилами %s в чате %s",
                       message_id, chat_id, exc_info=True)


async def _delete_ephemeral_later(bot: Bot, chat_id: int, receiver_user_id: int,
                                  ephemeral_message_id: int, delay: float):
    try:
        await asyncio.sleep(delay)
        await bot.delete_ephemeral_message(
            chat_id=chat_id, receiver_user_id=receiver_user_id,
            ephemeral_message_id=ephemeral_message_id,
        )
    except asyncio.CancelledError:
        raise
    except TelegramAPIError:
        logger.debug("Не удалось удалить эфемерное сообщение %s в чате %s для пользователя %s",
                     ephemeral_message_id, chat_id, receiver_user_id, exc_info=True)


def delete_later(bot: Bot, chat_id: int, message_id: int, delay: float | None = None) -> asyncio.Task:
    """Запланировать удаление сообщения; по умолчанию через 5 минут."""
    wait = RULES_DELETE_DELAY if delay is None else delay
    task = asyncio.create_task(_delete_later(bot, chat_id, message_id, wait))
    _pending.add(task)
    task.add_done_callback(_pending.discard)
    return task


def delete_ephemeral_later(bot: Bot, chat_id: int, receiver_user_id: int,
                           ephemeral_message_id: int, delay: float | None = None) -> asyncio.Task:
    """Запланировать удаление эфемерного сообщения; по умолчанию через 5 минут."""
    wait = RULES_DELETE_DELAY if delay is None else delay
    task = asyncio.create_task(_delete_ephemeral_later(
        bot, chat_id, receiver_user_id, ephemeral_message_id, wait,
    ))
    _pending.add(task)
    task.add_done_callback(_pending.discard)
    return task


async def cancel_rule_cleanups():
    """Остановить отложенные удаления при завершении работы бота."""
    tasks = list(_pending)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _pending.clear()
