"""Автоматическое добавление групп по первому сообщению или заявке на вход."""

import logging
from pathlib import Path

from aiogram import BaseMiddleware
from aiogram.exceptions import TelegramAPIError
from aiogram.types import ChatJoinRequest

from config import add_discovered_chat

logger = logging.getLogger(__name__)
GROUP_TYPES = {'group', 'supergroup'}


def _anonymous_admin(event) -> bool:
    sender_chat = getattr(event, 'sender_chat', None)
    chat = getattr(event, 'chat', None)
    return bool(sender_chat and chat and sender_chat.id == chat.id)


class ChatDiscoveryMiddleware(BaseMiddleware):
    """Запоминает группу, если её администратор написал боту или пришла заявка.

    Срабатывает только при discover_chats: true и только для чатов вне списка.
    После добавления сразу подтягивает список администраторов, чтобы бот
    заработал без перезапуска.
    """

    async def __call__(self, handler, event, data):
        config = data.get('config') or {}
        chat = getattr(event, 'chat', None)
        chats = config.get('chats')
        if not isinstance(chats, list):
            chats = config['chats'] = []
        user = getattr(event, 'from_user', None)
        bot = data.get('bot')
        db = data.get('db')
        known_group = chat is not None and chat.type in GROUP_TYPES

        if known_group and chat.id not in chats and db is not None:
            try:
                await db.remember_chat(
                    chat.id, getattr(chat, "title", None), chat.type,
                    getattr(chat, "username", None),
                )
            except Exception:
                logger.warning("Не удалось запомнить чат %s", chat.id, exc_info=True)

        if known_group and config.get('discover_chats') and chat.id not in chats:
            allowed = isinstance(event, ChatJoinRequest) or _anonymous_admin(event)
            if not allowed and bot is not None and user is not None and not user.is_bot:
                try:
                    member = await bot.get_chat_member(chat.id, user.id)
                except TelegramAPIError:
                    logger.warning('Не удалось проверить администратора новой группы %s', chat.id,
                                   exc_info=True)
                else:
                    allowed = member.status in {'creator', 'administrator'}
            if allowed:
                chats.append(chat.id)
                try:
                    config_path = config.get('_config_path')
                    add_discovered_chat(chat.id, Path(config_path) if config_path else None)
                except OSError:
                    logger.exception('Не удалось сохранить ID новой группы %s', chat.id)
                logger.info('Группа %s (%s) добавлена в список управляемых', chat.id, chat.title)
                if bot is not None and db is not None:
                    try:
                        await db.refresh_admins_from_chat(bot, chat.id)
                    except Exception:
                        logger.warning('Не удалось сразу обновить админов группы %s', chat.id,
                                       exc_info=True)

        # Запоминаем username участников, чтобы /promote2 @username мог найти их по ID.
        if (known_group and chat.id in chats and db is not None
                and user is not None and not user.is_bot and user.username):
            try:
                await db.remember_user(user.id, user.username, chat.id)
            except Exception:
                logger.warning('Не удалось запомнить участника %s в чате %s', user.id, chat.id,
                               exc_info=True)
        return await handler(event, data)
