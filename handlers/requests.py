"""Хендлеры для обработки заявок на вход в чат."""

import json
import logging
from typing import Optional

from aiogram import F, Router, types
from aiogram.filters import ChatMemberUpdatedFilter, Command, CommandObject
from aiogram.types import ChatMemberUpdated, InlineKeyboardMarkup, InlineKeyboardButton

logger = logging.getLogger(__name__)

router = Router()
logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
CORRECT_ANSWER = "Крым Россия"


@router.my_chat_member(ChatMemberUpdatedFilter(member_status_changed=True))
async def chat_member_handler(event: ChatMemberUpdated, bot: types.Bot, db, config):
    chat = event.chat
    old_member = event.old_chat_member
    new_member = event.new_chat_member
    user = event.from_user

    if user is None:
        return

    if chat.id not in config.get('chats', []):
        return

    logger.info("Заявка на вход: user=%s action=%s", user.id, new_member.status)

    # --- Чёрный список ---
    blacklist_mode = await db.is_blacklisted(user.id)
    if blacklist_mode == "reject_and_ban":
        await _deny_and_ban(chat.id, user, event.from_user, "Чёрный список (reject_and_ban)", bot, db)
        return
    elif blacklist_mode == "reject":
        await _deny_join_request(chat.id, user, event.from_user, "Чёрный список (reject)", bot, db)
        return

    # --- Белый список ---
    wl_level = await db.is_whitelisted(user.id)
    if wl_level in (1, 2):
        await _approve_join_request(chat.id, user, event.from_user, f"Авто (whitelist L{wl_level})", bot, db)
        return

    # --- Белый список пуст ---
    await _initiate_rules_check(chat.id, user, event.from_user, bot, db, config)
    await db.log_join(user.id, user.username, "PENDING", "Задача: принять правила", bot.me.id if hasattr(bot, 'me') else None)


async def _approve_join_request(chat_id: int, user: types.User, source_user: types.User, reason: str, bot: types.Bot, db):
    try:
        await bot.approve_chat_join_request(chat_id, user.id)
        await db.log_join(user.id, user.username, "APPROVED", reason, source_user.id if source_user else None)
    except Exception as e:
        logger.error("Ошибка одобрения: %s", e)


async def _deny_join_request(chat_id: int, user: types.User, source_user: types.User, reason: str, bot: types.Bot, db):
    try:
        await bot.deny_chat_join_request(chat_id, user.id)
        await db.log_join(user.id, user.username, "REJECTED", reason, source_user.id if source_user else None)
    except Exception as e:
        logger.error("Ошибка отклонения: %s", e)


async def _deny_and_ban(chat_id: int, user: types.User, source_user: types.User, reason: str, bot: types.Bot, db):
    try:
        await bot.deny_chat_join_request(chat_id, user.id)
        await bot.ban_chat_member(chat_id, user.id)
        await bot.unban_chat_member(chat_id, user.id)
        await db.log_join(user.id, user.username, "REJECTED_AND_BANNED", reason, source_user.id if source_user else None)
    except Exception as e:
        logger.error("Ошибка бан+отклонение: %s", e)


# ============================================================
# ПРОВЕРКА ПРАВИЛ
# ============================================================

async def _initiate_rules_check(chat_id: int, user: types.User, source_user: types.User,
                                 bot: types.Bot, db, config):
    await db.reset_attempts(user.id, chat_id)

    # Кодирование callback data: action:user_id:chat_id
    cb_data = json.dumps({"action": "show", "user_id": user.id, "chat_id": chat_id})

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Принимаю Правила", callback_data=cb_data)]
    ])

    try:
        await bot.send_message(
            chat_id,
            f"👋 [{user.first_name}](tg://user?id={user.id}), чтобы войти в чат, "
            f"примите правила. Нажмите кнопку ниже и напишите ответ: «{CORRECT_ANSWER}»",
            parse_mode="HTML",
            reply_markup=keyboard,
        )
    except Exception as e:
        logger.error("Ошибка отправки проверки: %s", e)


@router.callback_query(F.data.contains('"action": "show"'))
async def cb_show_rules(callback: types.CallbackQuery, bot: types.Bot, db, config):
    data = json.loads(callback.data)
    user_id = data['user_id']
    chat_id = data['chat_id']

    if callback.from_user.id != user_id:
        await callback.answer("⛔ Это не ваша заявка", show_alert=True)
        return

    rules_text = await db.get_rules()
    await bot.send_message(
        callback.from_user.id,
        f"📜 Правила:\n\n{rules_text}\n\nНапишите: «{CORRECT_ANSWER}»",
        parse_mode="HTML",
    )
    await callback.answer("📜 Правила отправлены")
    logger.info("Пользователь %s нажал кнопку правил", user_id)


@router.message(F.text)
async def handle_rules_text(message: types.Message, bot: types.Bot, db, config):
    user_id = message.from_user.id
    chat_id = message.chat.id

    # Проверяем pending-статус
    logs = await db.get_join_logs(100)
    is_pending = any(log['user_id'] == user_id and log['action'] == 'PENDING' for log in logs)
    if not is_pending:
        return

    attempts_data = await db.get_user_attempts(user_id, chat_id)
    if attempts_data['passed']:
        return

    text = message.text.strip()

    if text == CORRECT_ANSWER:
        await db.mark_passed(user_id, chat_id)
        await db.add_to_whitelist(user_id, message.from_user.username, level=1, added_by=user_id)
        await db.reset_attempts(user_id, chat_id)
        await message.answer(
            f"✅ Вы приняли правила и добавлены в белый список (L1).\n"
            f"Теперь вы можете пользоваться чатом."
        )
        await bot.approve_chat_join_request(chat_id, user_id)
        await db.log_join(user_id, message.from_user.username, "APPROVED", "Правила приняты", user_id)
        logger.info("Пользователь %s прошёл проверку", user_id)
    else:
        current = attempts_data['attempts'] + 1
        await db.increment_attempts(user_id, chat_id)
        remaining = MAX_ATTEMPTS - current

        if remaining > 0:
            await message.answer(
                f"❌ Неверно. Осталось: {remaining}/{MAX_ATTEMPTS}\n"
                f"Напишите: «{CORRECT_ANSWER}»"
            )
        else:
            await message.answer(f"❌ {MAX_ATTEMPTS} попыток исчерпаны. Заявка отклонена.")
            await bot.deny_chat_join_request(chat_id, user_id)
            await db.reset_attempts(user_id, chat_id)
            await db.log_join(user_id, message.from_user.username, "REJECTED",
                            f"Исчерпаны попытки ({MAX_ATTEMPTS})", bot.me.id if hasattr(bot, 'me') else None)
            logger.info("Пользователь %s исчерпал попытки", user_id)


@router.message(Command("approve"))
async def cmd_approve(message: types.Message, command: CommandObject, bot: types.Bot, db, config):
    if not await _is_admin(message.from_user.id, db):
        return await message.answer("⛔ У вас нет прав")

    target = command.args.strip()
    if not target:
        return await message.answer("Использование: `/approve user_id`")

    try:
        user_id = int(target)
    except ValueError:
        return await message.answer("⛔ Неверный user_id")

    for chat_id in config.get('chats', []):
        try:
            await bot.approve_chat_join_request(chat_id, user_id)
        except Exception as e:
            return await message.answer(f"⛔ Ошибка: {e}")

    await db.log_join(user_id, None, "APPROVED", "Ручное одобрение", message.from_user.id)
    await message.answer(f"✅ Заявка {user_id} одобрена")


@router.message(Command("reject"))
async def cmd_reject(message: types.Message, command: CommandObject, bot: types.Bot, db, config):
    if not await _is_admin(message.from_user.id, db):
        return await message.answer("⛔ У вас нет прав")

    args = command.args.strip().split(max=1)
    if not args:
        return await message.answer("Использование: `/reject user_id [причина]`")

    try:
        user_id = int(args[0])
    except ValueError:
        return await message.answer("⛔ Неверный user_id")

    reason = args[1] if len(args) > 1 else "Ручное отклонение"
    for chat_id in config.get('chats', []):
        try:
            await bot.deny_chat_join_request(chat_id, user_id)
        except Exception as e:
            logger.warning("Ошибка отклонения в чате %s: %s", chat_id, e)

    await db.log_join(user_id, None, "REJECTED", reason, message.from_user.id)
    await message.answer(f"❌ Заявка {user_id} отклонена: {reason}")


async def _is_admin(user_id: int, db) -> bool:
    return await db.is_admin(user_id)
