"""Хендлеры модерации чата."""

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

from aiogram import F, Router, types
from aiogram.filters import Command, CommandObject

router = Router()
logger = logging.getLogger(__name__)

# Хранилище для отслеживания частоты сообщений (в памяти)
message_counts: dict[int, list[datetime]] = {}


def get_username(user: types.User) -> Optional[str]:
    return user.username if user.username else None


@router.message(Command("warn"))
async def cmd_warn(message: types.Message, command: CommandObject, bot: types.Bot, db, config):
    """Предупреждение: /warn @user причина"""
    if not await _is_admin(message.from_user.id, db):
        return await message.answer("⛔ У вас нет прав для этой команды")

    args = command.args.strip().split(max=1)
    if len(args) < 2:
        return await message.answer("Использование: `/warn @user причина`")

    target_username = args[0].lstrip('@')
    reason = args[1]

    try:
        target = await bot.get_chat(target_username)
    except Exception as e:
        return await message.answer(f"⛔ Не удалось найти пользователя: {e}")

    await db.log_moderation(target.id, target.username, "WARN", reason, message.from_user.id)
    await bot.send_message(
        target.id,
        f"⚠️ Вы получили предупреждение от @{message.from_user.username}\nПричина: {reason}",
    )
    await message.answer(f"⚠️ Предупреждение отправлено @{target_username}")


@router.message(Command("mute"))
async def cmd_mute(message: types.Message, command: CommandObject, bot: types.Bot, db, config):
    """Запретить писать: /mute @user [время] причина
    Время: 1h, 30m, 1d
    """
    if not await _is_admin(message.from_user.id, db):
        return await message.answer("⛔ У вас нет прав для этой команды")

    args = command.args.strip().split()
    if len(args) < 2:
        return await message.answer(
            "Использование: `/mute @user [время] причина`\n"
            "Время: 1h, 30m, 1d"
        )

    target_username = args[0].lstrip('@')
    duration_str = args[1] if len(args) > 2 else "1h"
    reason = ' '.join(args[2:]) if len(args) > 2 else "Модерация"

    # Парсим длительность
    duration = _parse_duration(duration_str)
    if duration is None:
        return await message.answer("⛔ Неверный формат времени. Используйте: 1h, 30m, 1d")

    try:
        target = await bot.get_chat(target_username)
    except Exception as e:
        return await message.answer(f"⛔ Не удалось найти пользователя: {e}")

    # Баним пользователя (chat_restrict до muted_until)
    muted_until = datetime.now(timezone.utc) + duration
    try:
        await bot.restrict_chat_member(
            message.chat.id,
            target.id,
            types.ChatPermissions(
                can_send_messages=False,
                can_send_audios=False,
                can_send_documents=False,
                can_send_photos=False,
                can_send_videos=False,
                can_send_video_notes=False,
                can_send_voice_notes=False,
                can_send_polls=False,
                can_send_other_messages=False,
                can_add_web_page_previews=False,
                can_change_info=False,
                can_invite_users=False,
                can_pin_messages=False,
            ),
            until_date=int(muted_until.timestamp()),
        )
        await db.log_mute(target.id, target.username, muted_until.isoformat(), reason, message.from_user.id)

        await message.answer(
            f"🔇 Пользователь @{target_username} забанен на {duration_str}\n"
            f"Причина: {reason}"
        )

        # Планируем размут
        asyncio.create_task(_unmute_task(bot, message.chat.id, target.id, duration, db, reason, message.from_user.id))
    except Exception as e:
        return await message.answer(f"⛔ Ошибка при мути: {e}")


@router.message(Command("kick"))
async def cmd_kick(message: types.Message, command: CommandObject, bot: types.Bot, db, config):
    """Выдворить из чата: /kick @user причина"""
    if not await _is_admin(message.from_user.id, db):
        return await message.answer("⛔ У вас нет прав для этой команды")

    args = command.args.strip().split(max=1)
    if len(args) < 2:
        return await message.answer("Использование: `/kick @user причина`")

    target_username = args[0].lstrip('@')
    reason = args[1]

    try:
        target = await bot.get_chat(target_username)
    except Exception as e:
        return await message.answer(f"⛔ Не удалось найти пользователя: {e}")

    try:
        await bot.kick_chat_member(message.chat.id, target.id)
        await db.log_moderation(target.id, target.username, "KICK", reason, message.from_user.id)
        await message.answer(f"👢 Пользователь @{target_username} выдворен из чата")
    except Exception as e:
        return await message.answer(f"⛔ Ошибка при кике: {e}")


@router.message(Command("ban"))
async def cmd_ban(message: types.Message, command: CommandObject, bot: types.Bot, db, config):
    """Изгнать из дворца: /ban @user причина"""
    if not await _is_admin(message.from_user.id, db):
        return await message.answer("⛔ У вас нет прав для этой команды")

    args = command.args.strip().split(max=1)
    if len(args) < 2:
        return await message.answer("Использование: `/ban @user причина`")

    target_username = args[0].lstrip('@')
    reason = args[1]

    try:
        target = await bot.get_chat(target_username)
    except Exception as e:
        return await message.answer(f"⛔ Не удалось найти пользователя: {e}")

    try:
        await bot.ban_chat_member(message.chat.id, target.id)
        await db.log_moderation(target.id, target.username, "BAN", reason, message.from_user.id)
        await message.answer(f"🚪 Пользователь @{target_username} изгнан из дворца")
    except Exception as e:
        return await message.answer(f"⛔ Ошибка при бане: {e}")


@router.message(Command("rules"))
async def cmd_rules(message: types.Message, db):
    """Показать правила дворца"""
    rules = await db.get_rules()
    await message.answer(rules, parse_mode="HTML")


@router.message(F.text)
async def message_moderation(message: types.Message, bot: types.Bot, db, config):
    """Автоматическая модерация сообщений."""
    chat_id = message.chat.id
    if chat_id not in config.get('chats', []):
        return

    user_id = message.from_user.id
    text = message.text or ""

    # Проверка спама/частых сообщений
    spam_config = config.get('moderation', {}).get('spam', {})
    if spam_config.get('max_messages'):
        max_msgs = spam_config['max_messages']
        window = spam_config['time_window']
        if await _check_spam(user_id, window, max_msgs, db, message, bot):
            return

    # Проверка ссылок
    links_config = config.get('moderation', {}).get('links', {})
    if links_config.get('allow') is False:
        if re.search(r'https?://', text):
            await _handle_links(message, bot, db, links_config)
            return

    # Проверка матов (по regex pattern из config)
    profanity_config = config.get('moderation', {}).get('profanity', {})
    if profanity_config.get('enabled'):
        pattern = profanity_config.get('pattern')
        if pattern:
            try:
                if re.search(pattern, text, re.IGNORECASE):
                    await _handle_profanity(message, bot, db, profanity_config)
                    return
            except re.error as e:
                logger.error("Неверный regex pattern для профанити: %s", e)
        else:
            words = profanity_config.get('words', [])
            if words and any(word.lower() in text.lower() for word in words):
                await _handle_profanity(message, bot, db, profanity_config)
                return

    # Проверка частоты сообщений
    freq_config = config.get('moderation', {}).get('frequency', {})
    if freq_config.get('max_per_minute'):
        max_per_min = freq_config['max_per_minute']
        await _check_frequency(user_id, max_per_min, db, message, bot)


async def _check_spam(user_id: int, window: int, max_msgs: int, db, message: types.Message, bot: types.Bot) -> bool:
    """Проверка на спам (частые сообщения)."""
    now = datetime.now(timezone.utc)
    if user_id not in message_counts:
        message_counts[user_id] = []

    # Фильтруем старые сообщения
    cutoff = now - timedelta(seconds=window)
    message_counts[user_id] = [t for t in message_counts[user_id] if t > cutoff]

    if len(message_counts[user_id]) >= max_msgs:
        await _handle_spam(user_id, message, bot, db, window, max_msgs)
        return True

    message_counts[user_id].append(now)
    return False


async def _check_frequency(user_id: int, max_per_minute: int, db, message: types.Message, bot: types.Bot):
    """Проверка частоты сообщений."""
    now = datetime.now(timezone.utc)
    if user_id not in message_counts:
        message_counts[user_id] = []

    cutoff = now - timedelta(minutes=1)
    message_counts[user_id] = [t for t in message_counts[user_id] if t > cutoff]

    if len(message_counts[user_id]) >= max_per_minute:
        await _handle_frequency(user_id, message, bot, db, max_per_minute)


async def _handle_links(message: types.Message, bot: types.Bot, db, config):
    """Обработка ссылок."""
    user_id = message.from_user.id
    await db.log_moderation(user_id, get_username(message.from_user), "LINK_BLOCK", "Запрещённые ссылки", message.from_user.id, message.message_id)
    await message.delete()
    await bot.send_message(
        message.chat.id,
        f"🔗 Ссылки запрещены. Удалено ваше сообщение.",
        reply_to_message_id=message.message_id,
    )


async def _handle_profanity(message: types.Message, bot: types.Bot, db, config):
    """Обработка мата."""
    user_id = message.from_user.id
    await db.log_moderation(user_id, get_username(message.from_user), "PROFANITY", "Неприемлемый контент", message.from_user.id, message.message_id)
    await message.delete()
    await bot.send_message(
        message.chat.id,
        "⚠️ Сообщение удалено за неприемлемый контент.",
        reply_to_message_id=message.message_id,
    )


async def _handle_spam(user_id: int, message: types.Message, bot: types.Bot, db, window: int, max_msgs: int):
    """Обработка спама."""
    username = get_username(message.from_user)
    await db.log_moderation(user_id, username, "SPAM", f"Спам: {max_msgs} сообщений за {window} сек", message.from_user.id, message.message_id)
    await message.delete()
    await bot.send_message(
        message.chat.id,
        f"⛔ Спам обнаружен. Сообщение удалено.",
        reply_to_message_id=message.message_id,
    )


async def _handle_frequency(user_id: int, message: types.Message, bot: types.Bot, db, max_per_min: int):
    """Обработка частых сообщений."""
    username = get_username(message.from_user)
    await db.log_moderation(user_id, username, "FREQUENCY", f"Частые сообщения: {max_per_min}/мин", message.from_user.id, message.message_id)
    await message.delete()
    await bot.send_message(
        message.chat.id,
        "⛔ Слишком частые сообщения. Удалено.",
        reply_to_message_id=message.message_id,
    )


async def _unmute_task(bot: types.Bot, chat_id: int, user_id: int, duration: timedelta, db, reason: str, admin_id: int):
    """Размут пользователя после истечения срока."""
    await asyncio.sleep(duration.total_seconds())
    try:
        await bot.unban_chat_member(chat_id, user_id)
        await db.log_moderation(user_id, None, "UNMUTE", f"Размут после: {reason}", admin_id)
        logger.info("Пользователь %s размучен", user_id)
    except Exception as e:
        logger.warning("Ошибка при размуте: %s", e)


def _parse_duration(duration_str: str) -> Optional[timedelta]:
    """Парсинг длительности (1h, 30m, 1d)."""
    if duration_str.endswith('h'):
        try:
            return timedelta(hours=int(duration_str[:-1]))
        except ValueError:
            return None
    elif duration_str.endswith('m'):
        try:
            return timedelta(minutes=int(duration_str[:-1]))
        except ValueError:
            return None
    elif duration_str.endswith('d'):
        try:
            return timedelta(days=int(duration_str[:-1]))
        except ValueError:
            return None
    return None


async def _is_admin(user_id: int, db) -> bool:
    """Проверить, является ли пользователь админом."""
    return await db.is_admin(user_id)
