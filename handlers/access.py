"""Права на команды стражи действуют только у конкретных ворот."""

import logging

from aiogram import Bot
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramAPIError

logger = logging.getLogger(__name__)


async def is_guard(bot: Bot, db, chat_id: int, user_id: int) -> bool:
    if await db.is_local_guard(user_id, chat_id):
        return True
    # Снимок админов пригоден для приветствия, но не для разрешения бана:
    # роль могли отозвать минуту назад, после последней синхронизации.
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except TelegramAPIError:
        logger.warning('Не удалось проверить права стражи: chat=%s user=%s', chat_id, user_id)
        return False
    return member.status in {ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR}
