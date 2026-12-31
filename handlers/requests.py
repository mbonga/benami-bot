"""Хендлеры для обработки заявок на вход в чат."""

import logging
from typing import Optional

from aiogram import F, Router, types
from aiogram.exceptions import TelegramRetryError
from aiogram.filters import ChatMemberUpdatedFilter
from aiogram.types import ChatMemberUpdated

router = Router()
logger = logging.getLogger(__name__)


@router.my_chat_member(ChatMemberUpdatedFilter())
async def chat_member_handler(event: ChatMemberUpdated, bot: types.Bot, db, config):
    """Обработка заявок на вход в чат."""
    chat = event.chat
    old_member = event.old_chat_member
    new_member = event.new_chat_member
    user = event.from_user

    if user is None:
        return

    # Проверяем, что это наш чат
    if chat.id not in config.get('chats', []):
        return

    logger.info("Заявка на вход: user=%s action=%s", user.id, new_member.status)

    # Проверяем чёрный список
    blacklist_mode = await db.is_blacklisted(user.id)
    if blacklist_mode == "reject_and_ban":
        # Запрещаем вход и банним
        await _deny_and_ban(chat.id, user, event.from_user, "Пользователь в чёрном списке (reject_and_ban)")
        return
    elif blacklist_mode == "reject":
        # Просто отклоняем заявку
        await _deny_join_request(chat.id, user, event.from_user, "Пользователь в чёрном списке (reject)")
        return

    # Проверяем белый список
    is_whitelisted = await db.is_whitelisted(user.id)
    if is_whitelisted:
        # Автосогласование для белого списка
        await _approve_join_request(chat.id, user, event.from_user, "Пользователь в белом списке")
        await db.log_join(user.id, user.username, "APPROVED", "Автоматически (whitelist)")
        return

    # Проверяем режим обработки заявок
    join_config = config.get('join_requests', {})
    mode = join_config.get('mode', 'hybrid')

    if mode == "auto_whitelist":
        # Только белый список авто, остальные ручные
        # Если не в белом — ручное рассмотрение
        pass  # продолжаем ниже
    elif mode == "auto_reject_blacklist":
        # Чёрный список авто, остальные ручные
        pass  # продолжаем ниже
    elif mode == "manual":
        # Все заявки ручные — уведомляем админов
        await _notify_admins(chat.id, user, event.from_user, "Ручное рассмотрение", mode)
        return
    elif mode == "hybrid":
        # Гибридный: whitelist авто, blacklist авто, остальные ручные
        pass  # продолжаем ниже

    # Если дошли сюда — ручное рассмотрение
    await _notify_admins(chat.id, user, event.from_user, "Требует рассмотрения", mode)
    await db.log_join(user.id, user.username, "PENDING", f"Режим: {mode}")


async def _approve_join_request(chat_id: int, user: types.User, source_user: types.User, reason: str, bot: types.Bot, db):
    """Одобрить заявку на вход."""
    try:
        await bot.approve_chat_join_request(chat_id, user.id)
        await db.log_join(user.id, user.username, "APPROVED", reason, source_user.id if source_user else None)
        logger.info("Заявка одобрена: user=%s", user.id)
    except Exception as e:
        logger.error("Ошибка при одобрении заявки: %s", e)


async def _deny_join_request(chat_id: int, user: types.User, source_user: types.User, reason: str, bot: types.Bot, db):
    """Отклонить заявку на вход."""
    try:
        await bot.deny_chat_join_request(chat_id, user.id)
        await db.log_join(user.id, user.username, "REJECTED", reason, source_user.id if source_user else None)
        logger.info("Заявка отклонена: user=%s reason=%s", user.id, reason)
    except Exception as e:
        logger.error("Ошибка при отклонении заявки: %s", e)


async def _deny_and_ban(chat_id: int, user: types.User, source_user: types.User, reason: str, bot: types.Bot, db):
    """Отклонить заявку и банить пользователя."""
    try:
        await bot.deny_chat_join_request(chat_id, user.id)
        await bot.ban_chat_member(chat_id, user.id)
        await bot.unban_chat_member(chat_id, user.id)  # Разбанить, чтобы не заблокировать навсегда
        await db.log_join(user.id, user.username, "REJECTED_AND_BANNED", reason, source_user.id if source_user else None)
        logger.info("Заявка отклонена и забанен: user=%s reason=%s", user.id, reason)
    except Exception as e:
        logger.error("Ошибка при отклонении и бане: %s", e)


async def _notify_admins(chat_id: int, user: types.User, source_user: types.User, reason: str, mode: str, bot: types.Bot, db, config):
    """Уведомить админов о новой заявке."""
    # Получаем список админов
    admins = await db.get_admins()
    admin_ids = [admin['user_id'] for admin in admins]

    # Добавляем админов из конфига
    for admin_username in config.get('admins', []):
        admin_username = admin_username.lstrip('@')
        try:
            admin = await bot.get_chat(admin_username)
            if admin.id not in admin_ids:
                admin_ids.append(admin.id)
        except Exception as e:
            logger.warning("Не удалось найти админа %s: %s", admin_username, e)

    # Уведомляем каждого админа
    notification = (
        f"📥 Новая заявка на вход в чат!\n\n"
        f"👤 Пользователь: [{user.first_name}](tg://user?id={user.id}) (@{user.username or 'unknown'})\n"
        f"🆔 ID: {user.id}\n"
        f"📝 Причина: {reason}\n\n"
        f"Команды:\n"
        f"• `/approve {user.id}` — одобрить\n"
        f"• `/reject {user.id}` — отклонить\n"
        f"• `/ban {user.id} Причина` — изгнать из дворца"
    )

    for admin_id in admin_ids:
        try:
            await bot.send_message(admin_id, notification, parse_mode="HTML")
        except Exception as e:
            logger.warning("Не удалось уведомить админа %s: %s", admin_id, e)


@router.message(Command("approve"))
async def cmd_approve(message: types.Message, command: CommandObject, bot: types.Bot, db, config):
    """Одобрить заявку: /approve user_id"""
    if not await _is_admin(message.from_user.id, db):
        return await message.answer("⛔ У вас нет прав для этой команды")

    target_id = command.args.strip()
    if not target_id:
        return await message.answer("Использование: `/approve user_id`")

    try:
        user_id = int(target_id)
    except ValueError:
        return await message.answer("⛔ Укажите корректный user_id")

    for chat_id in config.get('chats', []):
        try:
            await bot.approve_chat_join_request(chat_id, user_id)
        except Exception as e:
            return await message.answer(f"⛔ Ошибка: {e}")

    await db.log_join(user_id, None, "APPROVED", "Ручное одобрение админом", message.from_user.id)
    await message.answer(f"✅ Заявка пользователя {user_id} одобрена")


@router.message(Command("reject"))
async def cmd_reject(message: types.Message, command: CommandObject, bot: types.Bot, db, config):
    """Отклонить заявку: /reject user_id [причина]"""
    if not await _is_admin(message.from_user.id, db):
        return await message.answer("⛔ У вас нет прав для этой команды")

    args = command.args.strip().split(max=1)
    if not args:
        return await message.answer("Использование: `/reject user_id [причина]`")

    try:
        user_id = int(args[0])
    except ValueError:
        return await message.answer("⛔ Укажите корректный user_id")

    reason = args[1] if len(args) > 1 else "Ручное отклонение"

    for chat_id in config.get('chats', []):
        try:
            await bot.deny_chat_join_request(chat_id, user_id)
        except Exception as e:
            logger.warning("Не удалось отклонить заявку в чате %s: %s", chat_id, e)

    await db.log_join(user_id, None, "REJECTED", reason, message.from_user.id)
    await message.answer(f"❌ Заявка пользователя {user_id} отклонена: {reason}")
