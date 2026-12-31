"""Хендлеры модерации чата."""

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from aiogram import F, Router, types
from aiogram.filters import Command, CommandObject

router = Router()
logger = logging.getLogger(__name__)

MSK = ZoneInfo("Europe/Moscow")

# Хранилище для отслеживания частоты сообщений (в памяти)
message_counts: dict[int, list[datetime]] = {}


def get_username(user: types.User) -> Optional[str]:
    return user.username if user.username else None


# ============================================================
# УТИЛИТЫ
# ============================================================

async def _resolve_target(message: types.Message, bot: types.Bot, db, args_str: str = "") -> dict:
    """Определить target user: по реплаю или по аргументу."""
    result = {"user": None, "username": None, "error": None}

    # Приоритет: реплай
    if message.reply_to_message and message.reply_to_message.from_user:
        result["user"] = message.reply_to_message.from_user
        result["username"] = message.reply_to_message.from_user.username or str(message.reply_to_message.from_user.id)
        return result

    # Аргумент: @username
    if args_str:
        target_name = args_str.lstrip('@')
        try:
            result["user"] = await bot.get_chat(target_name)
            result["username"] = target_name
            return result
        except Exception as e:
            result["error"] = f"⛔ Не удалось найти пользователя: {e}"
            return result
    else:
        result["error"] = "Не указан пользователь. Используйте @username или отправьте команду реплаем."
        return result


async def _user_mention(user: types.User) -> str:
    """Форматирование упоминания: @username или first_name."""
    if user.username:
        return f"@{user.username}"
    return user.first_name or str(user.id)


async def _is_target_admin(target_id: int, db) -> bool:
    """Проверить, является ли пользователь админом."""
    return await db.is_admin(target_id)


# ============================================================
# /warn
# ============================================================

@router.message(Command("warn"))
async def cmd_warn(message: types.Message, command: CommandObject, bot: types.Bot, db, config):
    """Предупреждение: /warn @user причина"""
    if not await _is_admin(message.from_user.id, db):
        return await message.answer("🛡️ Не тебе раздавать замечания. Это дело стражи.")

    # Аргументы
    raw = command.args.strip() if command.args else ""

    # Разбираем: @username причина (или только причина при реплае)
    if raw:
        parts = raw.split(max=1)
        target_name = parts[0].lstrip('@')
        reason = parts[1] if len(parts) > 1 else ""
    else:
        target_name = ""
        reason = ""

    resolved = await _resolve_target(message, bot, db, target_name)
    target_user = resolved["user"]
    target_username = resolved["username"]
    error = resolved["error"]

    if error:
        return await message.answer(error)

    # Причина
    if not reason:
        return await message.answer("⚠️ Стража не выносит предупреждений без причины. Укажи её: /warn @user причина")

    chat_id = message.chat.id
    # Лог
    await db.log_moderation(target_user.id, target_username, "WARN", reason, message.from_user.id, chat_id)

    # Сообщение нарушителю
    await bot.send_message(
        target_user.id,
        f"⚠️ {await _user_mention(target_user)}, стража делает тебе предупреждение. Причина: {reason}. Это первое и последнее устное замечание. Следующее нарушение — молчание или изгнание.",
    )

    # Сообщение в чат
    await message.answer(f"⚠️ {await _user_mention(target_user)}, стража делает тебе предупреждение. Причина: {reason}. Это первое и последнее устное замечание. Следующее нарушение — молчание или изгнание.")


# ============================================================
# /mute
# ============================================================

@router.message(Command("mute"))
async def cmd_mute(message: types.Message, command: CommandObject, bot: types.Bot, db, config):
    """Запретить писать: /mute @user [время] причина"""
    if not await _is_admin(message.from_user.id, db):
        return await message.answer("🛡️ Молчать здесь можешь только ты сам. Команда не для тебя.")

    raw = command.args.strip() if command.args else ""
    args = raw.split()

    # Разбираем аргументы
    target_name = ""
    duration_str = None
    reason = ""

    if args:
        target_name = args[0].lstrip('@')

        # Проверяем, является ли второй аргумент временем
        if len(args) > 1:
            test = args[1]
            if test.endswith('m') and test[:-1].isdigit():
                duration_str = test
                reason = ' '.join(args[2:]) if len(args) > 2 else "Модерация"
            elif test.endswith('h') and test[:-1].isdigit():
                duration_str = test
                reason = ' '.join(args[2:]) if len(args) > 2 else "Модерация"
            elif test.endswith('d') and test[:-1].isdigit():
                duration_str = test
                reason = ' '.join(args[2:]) if len(args) > 2 else "Модерация"
            else:
                reason = ' '.join(args[1:])
        else:
            reason = ""

    # Разрешаем target (реплай или аргумент)
    remaining_args = ' '.join(args[1:]) if args else ""
    resolved = await _resolve_target(message, bot, db, target_name)
    target_user = resolved["user"]
    target_username = resolved["username"]
    error = resolved["error"]

    if error:
        return await message.answer(error)

    # Парсим длительность
    is_eternal = False
    if duration_str:
        duration = _parse_duration(duration_str)
        if duration is None:
            return await message.answer("⛔ Неверный формат времени. Используйте: 15m, 1h, 1d")
    else:
        # Бессрочно
        duration = timedelta()
        is_eternal = True

    chat_id = message.chat.id
    try:
        # Баним (chat_restrict)
        if is_eternal:
            await bot.restrict_chat_member(
                chat_id,
                target_user.id,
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
            )
            await db.log_mute(target_user.id, target_username, None, reason, message.from_user.id, chat_id)
            await message.answer(f"🔇 {await _user_mention(target_user)}, голос у тебя отнят до особого распоряжения стражи. Причина: {reason}.")

            # Нет конечной даты — размут только по /unmute
        else:
            muted_until = datetime.now(MSK) + duration
            await bot.restrict_chat_member(
                chat_id,
                target_user.id,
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
            await db.log_mute(target_user.id, target_username, muted_until.isoformat(), reason, message.from_user.id, chat_id)
            await message.answer(f"🔇 {await _user_mention(target_user)}, рот на замок. Ты лишён голоса на {duration_str}. Причина: {reason}. Стража не спит.")

            # Планируем размут
            asyncio.create_task(_unmute_task(bot, chat_id, target_user.id, duration, db, reason, message.from_user.id))
    except Exception as e:
        return await message.answer(f"⛔ Ошибка при мути: {e}")


# ============================================================
# /ban
# ============================================================

@router.message(Command("ban"))
async def cmd_ban(message: types.Message, command: CommandObject, bot: types.Bot, db, config):
    """Изгнать из дворца: /ban @user причина"""
    if not await _is_admin(message.from_user.id, db):
        return await message.answer("🛡️ Изгнание — дело стражи, а не гостей.")

    raw = command.args.strip() if command.args else ""
    parts = raw.split(max=1)
    target_name = parts[0].lstrip('@') if parts else ""
    reason = parts[1] if len(parts) > 1 else ""

    resolved = await _resolve_target(message, bot, db, target_name)
    target_user = resolved["user"]
    target_username = resolved["username"]
    error = resolved["error"]

    if error:
        return await message.answer(error)

    if not reason:
        reason = "Не указана"

    # Проверка: цель — админ?
    if await _is_target_admin(target_user.id, db):
        return await message.answer("🛡️ Стража не поднимает руку на стражу. Изгнание отменено.")

    try:
        chat_id = message.chat.id
        await bot.ban_chat_member(chat_id, target_user.id)
        await db.log_moderation(target_user.id, target_username, "BAN", reason, message.from_user.id, chat_id)
        await message.answer(f"🚪 {await _user_mention(target_user)} изгнан из дворца. Причина: {reason}. Ворота за тобой закрыты.")
    except Exception as e:
        return await message.answer(f"⛔ Ошибка при бане: {e}")


# ============================================================
# /kick
# ============================================================

@router.message(Command("kick"))
async def cmd_kick(message: types.Message, command: CommandObject, bot: types.Bot, db, config):
    """Выдворить из чата: /kick @user причина"""
    if not await _is_admin(message.from_user.id, db):
        return await message.answer("🛡️ Выдворять гостей может только стража.")

    raw = command.args.strip() if command.args else ""
    parts = raw.split(max=1)
    target_name = parts[0].lstrip('@') if parts else ""
    reason = parts[1] if len(parts) > 1 else ""

    resolved = await _resolve_target(message, bot, db, target_name)
    target_user = resolved["user"]
    target_username = resolved["username"]
    error = resolved["error"]

    if error:
        return await message.answer(error)

    if not reason:
        reason = "Не указана"

    try:
        chat_id = message.chat.id
        await bot.kick_chat_member(chat_id, target_user.id)
        await db.log_moderation(target_user.id, target_username, "KICK", reason, message.from_user.id, chat_id)
        await message.answer(f"🚶 {await _user_mention(target_user)} выдворен за ворота. Причина: {reason}. Вернуться сможешь, но проверку пройдёшь заново.")
    except Exception as e:
        return await message.answer(f"⛔ Ошибка при кике: {e}")


# ============================================================
# /rules
# ============================================================

@router.message(Command("rules"))
async def cmd_rules(message: types.Message, db):
    """Показать правила дворца."""
    is_admin = await db.is_admin(message.from_user.id)

    # Базовые правила (для всех)
    basic_rules = (
        "📜 Правила дворца:\n\n"
        "Без спама и флуда.\n"
        "Ссылки — только с разрешения стражи.\n"
        "Уважай гостей и стражу.\n"
        "Нарушишь — предупреждение, затем молчание или изгнание.\n"
        "Соблюдай — и ворота для тебя открыты."
    )

    # Расширенные правила (для админов)
    full_rules = (
        "📜 Правила дворца (полный свиток):\n\n"
        "Без спама, флуда и повторов.\n"
        "Ссылки и реклама — только с разрешения стражи.\n"
        "Уважение к гостям и страже.\n"
        "Наказания: /warn → /mute → /kick → /ban.\n"
        "Апелляции — только через стражу в личке."
    )

    if is_admin:
        await message.answer(full_rules, parse_mode="HTML")
    else:
        await message.answer(basic_rules, parse_mode="HTML")


# ============================================================
# АВТОМАТИЧЕСКАЯ МОДЕРАЦИЯ
# ============================================================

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
            await _handle_links(message, bot, db)
            return

    # Проверка матов (по regex pattern из config)
    profanity_config = config.get('moderation', {}).get('profanity', {})
    if profanity_config.get('enabled'):
        pattern = profanity_config.get('pattern')
        if pattern:
            try:
                if re.search(pattern, text, re.IGNORECASE):
                    await _handle_profanity(message, bot, db)
                    return
            except re.error as e:
                logger.error("Неверный regex pattern для профанити: %s", e)
        else:
            words = profanity_config.get('words', [])
            if words and any(word.lower() in text.lower() for word in words):
                await _handle_profanity(message, bot, db)
                return

    # Проверка частоты сообщений
    freq_config = config.get('moderation', {}).get('frequency', {})
    if freq_config.get('max_per_minute'):
        max_per_min = freq_config['max_per_minute']
        await _check_frequency(user_id, max_per_min, db, message, bot)


# ============================================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ============================================================

async def _check_spam(user_id: int, window: int, max_msgs: int, db, message: types.Message, bot: types.Bot) -> bool:
    """Проверка на спам (частые сообщения)."""
    now = datetime.now(MSK)
    if user_id not in message_counts:
        message_counts[user_id] = []

    cutoff = now - timedelta(seconds=window)
    message_counts[user_id] = [t for t in message_counts[user_id] if t > cutoff]

    if len(message_counts[user_id]) >= max_msgs:
        await _handle_spam(user_id, message, bot, db)
        return True

    message_counts[user_id].append(now)
    return False


async def _check_frequency(user_id: int, max_per_minute: int, db, message: types.Message, bot: types.Bot):
    """Проверка частоты сообщений."""
    now = datetime.now(MSK)
    if user_id not in message_counts:
        message_counts[user_id] = []

    cutoff = now - timedelta(minutes=1)
    message_counts[user_id] = [t for t in message_counts[user_id] if t > cutoff]

    if len(message_counts[user_id]) >= max_per_minute:
        await _handle_frequency(user_id, message, bot, db, max_per_minute)


async def _handle_links(message: types.Message, bot: types.Bot, db):
    """Обработка ссылок."""
    user_id = message.from_user.id
    chat_id = message.chat.id
    await db.log_moderation(user_id, get_username(message.from_user), "LINK_BLOCK", "Запрещённые ссылки", message.from_user.id, chat_id, message.message_id)
    await message.delete()
    await bot.send_message(
        chat_id,
        "🔗 Ссылки запрещены. Удалено ваше сообщение.",
        reply_to_message_id=message.message_id,
    )


async def _handle_profanity(message: types.Message, bot: types.Bot, db):
    """Обработка мата."""
    user_id = message.from_user.id
    chat_id = message.chat.id
    await db.log_moderation(user_id, get_username(message.from_user), "PROFANITY", "Неприемлемый контент", message.from_user.id, chat_id, message.message_id)
    await message.delete()
    await bot.send_message(
        chat_id,
        "⚠️ Сообщение удалено за неприемлемый контент.",
        reply_to_message_id=message.message_id,
    )


async def _handle_spam(user_id: int, message: types.Message, bot: types.Bot, db):
    """Обработка спама."""
    username = get_username(message.from_user)
    chat_id = message.chat.id
    await db.log_moderation(user_id, username, "SPAM", "Спам: превышение частоты", message.from_user.id, chat_id, message.message_id)
    await message.delete()
    await bot.send_message(
        chat_id,
        "⛔ Спам обнаружен. Сообщение удалено.",
        reply_to_message_id=message.message_id,
    )


async def _handle_frequency(user_id: int, message: types.Message, bot: types.Bot, db, max_per_min: int):
    """Обработка частых сообщений."""
    username = get_username(message.from_user)
    chat_id = message.chat.id
    await db.log_moderation(user_id, username, "FREQUENCY", f"Частые сообщения: {max_per_min}/мин", message.from_user.id, chat_id, message.message_id)
    await message.delete()
    await bot.send_message(
        chat_id,
        "⛔ Слишком частые сообщения. Удалено.",
        reply_to_message_id=message.message_id,
    )


async def _unmute_task(bot: types.Bot, chat_id: int, user_id: int, duration: timedelta, db, reason: str, admin_id: int):
    """Размут пользователя после истечения срока."""
    await asyncio.sleep(duration.total_seconds())
    try:
        await bot.restrict_chat_member(
            chat_id,
            user_id,
            types.ChatPermissions(
                can_send_messages=True,
                can_send_audios=True,
                can_send_documents=True,
                can_send_photos=True,
                can_send_videos=True,
                can_send_video_notes=True,
                can_send_voice_notes=True,
                can_send_polls=True,
                can_send_other_messages=True,
                can_add_web_page_previews=True,
                can_change_info=True,
                can_invite_users=True,
                can_pin_messages=True,
            ),
        )
        await db.log_moderation(user_id, None, "UNMUTE", f"Размут после: {reason}", admin_id, chat_id)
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
