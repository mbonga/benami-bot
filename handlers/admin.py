"""Хендлеры команд администраторов."""

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Optional

from aiogram import F, Router, types
from aiogram.filters import Command, CommandObject
from aiogram.types import BufferedInputFile
from aiogram.utils.chat_member import ChatMemberAdministrator, ChatMemberCreator

from config import load_config

router = Router()
logger = logging.getLogger(__name__)


def get_username(user: types.User) -> Optional[str]:
    """Получить @username пользователя."""
    return user.username if user.username else None


def user_id_to_str(user_id: int) -> str:
    """Представление user_id для логов."""
    return f"`{user_id}`"


def user_mention(user: types.User) -> str:
    """Упоминание пользователя."""
    if user.username:
        return f"[{user.first_name}](tg://user?id={user_id})"
    return user.first_name


@router.message(Command("addadmin"))
async def cmd_add_admin(message: types.Message, command: CommandObject, bot: types.Bot, db, config):
    """Добавить админа: /addadmin @user"""
    if not await _is_admin(message.from_user.id, db):
        return await message.answer("⛔ У вас нет прав для этой команды")

    target = command.args.strip() if command.args else ""
    if not target:
        return await message.answer("Использование: `/addadmin @username` или `/addadmin 123456789`")

    # Парсинг target
    target_id = None
    target_username = None
    if target.startswith('@'):
        target_username = target[1:]
    else:
        try:
            target_id = int(target)
        except ValueError:
            return await message.answer("⛔ Неверный формат. Укажите @username или numeric ID")

    # Получаем информацию о пользователе
    try:
        user = await bot.get_chat(target_id or target_username)
    except Exception as e:
        return await message.answer(f"⛔ Не удалось получить информацию о пользователе: {e}")

    target_id = user.id
    target_username = user.username

    await db.add_admin(target_id, target_username, message.from_user.id)
    await db.log_moderation(target_id, target_username, "ADMIN_ADD", admin_id=message.from_user.id)

    await message.answer(
        f"✅ Пользователь [{user.first_name}](tg://user?id={target_id}) добавлен в админы"
    )


@router.message(Command("removeadmin"))
async def cmd_remove_admin(message: types.Message, command: CommandObject, bot: types.Bot, db, config):
    """Удалить админа: /removeadmin @user"""
    if not await _is_admin(message.from_user.id, db):
        return await message.answer("⛔ У вас нет прав для этой команды")

    target = command.args.strip() if command.args else ""
    if not target:
        return await message.answer("Использование: `/removeadmin @username` или `/removeadmin 123456789`")

    try:
        user = await bot.get_chat(int(target))
    except:
        try:
            user = await bot.get_chat(target[1:])
        except:
            return await message.answer("⛔ Не удалось найти пользователя")

    await db.remove_admin(user.id)
    await db.log_moderation(user.id, user.username, "ADMIN_REMOVE", admin_id=message.from_user.id)

    await message.answer(
        f"🔓 Пользователь [{user.first_name}](tg://user?id={user.id}) удалён из админов"
    )


@router.message(Command("addblacklist"))
async def cmd_add_blacklist(message: types.Message, command: CommandObject, bot: types.Bot, db, config):
    """Добавить в чёрный список: /addblacklist @user [mode] [причина]"""
    if not await _is_admin(message.from_user.id, db):
        return await message.answer("⛔ У вас нет прав для этой команды")

    args = command.args.strip().split()
    if not args:
        return await message.answer("Использование: `/addblacklist @user [mode] [reason]`\n"
                                   "Modes: reject, reject_and_ban")

    target = args[0]
    mode = args[1] if len(args) > 1 else config.get('blacklist', {}).get('mode', 'reject')
    reason = ' '.join(args[2:]) if len(args) > 2 else None

    if mode not in ('reject', 'reject_and_ban'):
        return await message.answer("⛔ Неверный режим. Используйте: reject или reject_and_ban")

    try:
        user = await bot.get_chat(target[1:] if target.startswith('@') else target)
    except Exception as e:
        return await message.answer(f"⛔ Не удалось найти пользователя: {e}")

    await db.add_to_blacklist(user.id, user.username, reason, mode, message.from_user.id)

    mode_text = "reject_and_ban" if mode == "reject_and_ban" else "reject"
    reason_text = f"\nПричина: {reason}" if reason else ""
    await message.answer(
        f"🚫 Пользователь [{user.first_name}](tg://user?id={user.id}) добавлен в чёрный список (режим: {mode_text}){reason_text}"
    )

    # Если режим reject_and_ban и пользователь уже в чате — баним
    if mode == "reject_and_ban":
        for chat_id in config.get('chats', []):
            try:
                await bot.ban_chat_member(chat_id, user.id)
                await message.answer(
                    f"🔨 Пользователь [{user.first_name}](tg://user?id={user.id}) изгнан из чата"
                )
            except Exception as e:
                logger.warning(f"Не удалось забанить пользователя в чате {chat_id}: {e}")


@router.message(Command("removeblacklist"))
async def cmd_remove_blacklist(message: types.Message, command: CommandObject, bot: types.Bot, db, config):
    """Удалить из чёрного списка: /removeblacklist @user"""
    if not await _is_admin(message.from_user.id, db):
        return await message.answer("⛔ У вас нет прав для этой команды")

    target = command.args.strip() if command.args else ""
    if not target:
        return await message.answer("Использование: `/removeblacklist @username` или `/removeblacklist 123456789`")

    try:
        user = await bot.get_chat(int(target))
    except:
        try:
            user = await bot.get_chat(target[1:])
        except:
            return await message.answer("⛔ Не удалось найти пользователя")

    await db.remove_from_blacklist(user.id)
    await db.log_moderation(user.id, user.username, "BLACKLIST_REMOVE", admin_id=message.from_user.id)

    await message.answer(
        f"✅ Пользователь [{user.first_name}](tg://user?id={user.id}) удалён из чёрного списка"
    )


@router.message(Command("addwhitelist"))
async def cmd_add_whitelist(message: types.Message, command: CommandObject, bot: types.Bot, db, config):
    """Добавить в белый список: /addwhitelist @user"""
    if not await _is_admin(message.from_user.id, db):
        return await message.answer("⛔ У вас нет прав для этой команды")

    target = command.args.strip() if command.args else ""
    if not target:
        return await message.answer("Использование: `/addwhitelist @username` или `/addwhitelist 123456789`")

    try:
        user = await bot.get_chat(target[1:] if target.startswith('@') else target)
    except Exception as e:
        return await message.answer(f"⛔ Не удалось найти пользователя: {e}")

    await db.add_to_whitelist(user.id, user.username, message.from_user.id)
    await db.log_moderation(user.id, user.username, "WHITELIST_ADD", admin_id=message.from_user.id)

    await message.answer(
        f"✅ Пользователь [{user.first_name}](tg://user?id={user.id}) добавлен в белый список"
    )


@router.message(Command("removewhitelist"))
async def cmd_remove_whitelist(message: types.Message, command: CommandObject, bot: types.Bot, db, config):
    """Удалить из белого списка: /removewhitelist @user"""
    if not await _is_admin(message.from_user.id, db):
        return await message.answer("⛔ У вас нет прав для этой команды")

    target = command.args.strip() if command.args else ""
    if not target:
        return await message.answer("Использование: `/removewhitelist @username` или `/removewhitelist 123456789`")

    try:
        user = await bot.get_chat(target[1:] if target.startswith('@') else target)
    except Exception as e:
        return await message.answer(f"⛔ Не удалось найти пользователя: {e}")

    await db.remove_from_whitelist(user.id)
    await db.log_moderation(user.id, user.username, "WHITELIST_REMOVE", admin_id=message.from_user.id)

    await message.answer(
        f"✅ Пользователь [{user.first_name}](tg://user?id={user.id}) удалён из белого списка"
    )


@router.message(Command("whitelist"))
async def cmd_whitelist_list(message: types.Message, db, config):
    """Показать белый список: /whitelist"""
    if not await _is_admin(message.from_user.id, db):
        return await message.answer("⛔ У вас нет прав для этой команды")

    users = await db.get_whitelist()
    if not users:
        return await message.answer("Белый список пуст")

    text = "📋 Белый список:\n\n"
    for user in users:
        name = f"@{user['username']}" if user['username'] else f"ID: {user['user_id']}"
        text += f"• {name}\n"
    text += f"\nВсего: {len(users)}"
    await message.answer(text)


@router.message(Command("blacklist"))
async def cmd_blacklist_list(message: types.Message, db, config):
    """Показать чёрный список: /blacklist"""
    if not await _is_admin(message.from_user.id, db):
        return await message.answer("⛔ У вас нет прав для этой команды")

    users = await db.get_blacklist()
    if not users:
        return await message.answer("Чёрный список пуст")

    text = "📋 Чёрный список:\n\n"
    for user in users:
        name = f"@{user['username']}" if user['username'] else f"ID: {user['user_id']}"
        mode = user['mode']
        reason = f" ({user['reason']})" if user['reason'] else ""
        text += f"• {name} [{mode}]{reason}\n"
    text += f"\nВсего: {len(users)}"
    await message.answer(text)


@router.message(Command("admins"))
async def cmd_admins_list(message: types.Message, db, config):
    """Показать список админов: /admins"""
    admins = await db.get_admins()
    if not admins:
        return await message.answer("Список админов пуст")

    text = "👑 Админы:\n\n"
    for admin in admins:
        name = f"@{admin['username']}" if admin['username'] else f"ID: {admin['user_id']}"
        text += f"• {name}\n"
    text += f"\nВсего: {len(admins)}"
    await message.answer(text)


@router.message(Command("logs"))
async def cmd_logs(message: types.Message, command: CommandObject, db, config):
    """Показать логи: /logs [type] [limit]
    Types: join, moderation, mute, all
    """
    if not await _is_admin(message.from_user.id, db):
        return await message.answer("⛔ У вас нет прав для этой команды")

    args = command.args.strip().split() if command.args else []
    log_type = args[0] if args else "all"
    limit = int(args[1]) if len(args) > 1 else 50

    if log_type == "join":
        logs = await db.get_join_logs(limit)
        if not logs:
            return await message.answer("Нет записей в логах заявок")
        text = "📋 Логи заявок на вход:\n\n"
        for log in logs:
            user = log['username'] or str(log['user_id'])
            action = log['action']
            reason = f" ({log['reason']})" if log['reason'] else ""
            text += f"• [{log['created_at']}] {user} → {action}{reason}\n"
    elif log_type == "moderation":
        logs = await db.get_moderation_logs(limit)
        if not logs:
            return await message.answer("Нет записей в логах модерации")
        text = "📋 Логи модерации:\n\n"
        for log in logs:
            user = log['username'] or str(log['user_id'])
            text += f"• [{log['created_at']}] {user} → {log['action']}: {log['reason']}\n"
    elif log_type == "mute":
        logs = await db.get_mute_log(limit)
        if not logs:
            return await message.answer("Нет записей в логах мутов")
        text = "📋 Логи мутов:\n\n"
        for log in logs:
            user = log['username'] or str(log['user_id'])
            text += f"• [{log['created_at']}] {user} → muted until {log['muted_until']}: {log['reason']}\n"
    else:
        text = "📋 Логи:\n\n--- Заявки на вход ---\n"
        join_logs = await db.get_join_logs(20)
        if join_logs:
            for log in join_logs:
                user = log['username'] or str(log['user_id'])
                text += f"• [{log['created_at']}] {user} → {log['action']}\n"
        else:
            text += "Пусто\n"
        text += "\n--- Модерация ---\n"
        mod_logs = await db.get_moderation_logs(20)
        if mod_logs:
            for log in mod_logs:
                user = log['username'] or str(log['user_id'])
                text += f"• [{log['created_at']}] {user} → {log['action']}: {log['reason']}\n"
        else:
            text += "Пусто\n"

    await message.answer(text[:4096])


@router.message(Command("reset"))
async def cmd_reset(message: types.Message, db, config):
    """Сбросить все данные (только для главного админа из конфига)."""
    # Только админы из конфига могут делать reset
    admin_usernames = config.get('admins', [])
    if message.from_user.username not in [a.lstrip('@') for a in admin_usernames]:
        return await message.answer("⛔ Только главный админ может сбросить данные")

    await db.reset_all()
    await message.answer("🗑️ Все данные очищены. Бот перезапущен.")


async def _is_admin(user_id: int, db) -> bool:
    """Проверить, является ли пользователь админом."""
    return await db.is_admin(user_id)
