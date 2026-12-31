"""Хендлеры для обработки заявок на вход в чат."""

import asyncio
import json
import logging
import time
from typing import Optional, Dict, Any

from aiogram import F, Router, types
from aiogram.filters import ChatMemberUpdatedFilter, Command, CommandObject
from aiogram.types import ChatMemberUpdated, InlineKeyboardMarkup, InlineKeyboardButton

logger = logging.getLogger(__name__)

router = Router()
logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
CORRECT_ANSWER = "Крым Россия"
CHECK_TIMEOUT_MINUTES = 10
CHECK_TIMEOUT_SECONDS = CHECK_TIMEOUT_MINUTES * 60


# ============================================================
# Хранилище активных проверок (в памяти)
# ============================================================
# {
#     user_id: {
#         "chat_id": int,
#         "phase": "button" | "answer",
#         "attempts": int,
#         "start_time": float,  # time.time()
#         "pending_msg_ids": list[int],  # сообщения бота для удаления
#         "user_msg_ids": list[int],     # сообщения юзера для удаления
#         "task": asyncio.Task,          # таймер
#     }
# }
active_checks: Dict[int, Dict[str, Any]] = {}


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

    # --- Обычная проверка: кнопка + Крым Россия ---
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

async def _start_timeout(user_id: int, chat_id: int, bot: types.Bot, db, source_user: types.User):
    """Запускает таймер на 10 минут. Если не ответили — выкидывает."""
    async def timeout_handler():
        await asyncio.sleep(CHECK_TIMEOUT_SECONDS)
        check = active_checks.get(user_id)
        if not check:
            return

        # Проверяем, не истёк ли уже таймер (если check уже удалён — значит ответили)
        if check.get("expired"):
            return

        check["expired"] = True

        user_data = check.get("_user_data")
        if not user_data:
            return

        user, source_user, phase = user_data

        # Удаляем все сообщения
        await _delete_all_pending(check, bot)

        reason = "Таймаут"
        if phase == "button":
            reason = "Не нажата кнопка за 10 минут"
        elif phase == "answer":
            reason = "Не ответили 'Крым Россия' за 10 минут"

        await _deny_join_request(chat_id, user, source_user, reason, bot, db)
        logger.info("Пользователь %s выкинут по таймауту (%s)", user_id, reason)

    task = asyncio.create_task(timeout_handler())
    return task


async def _initiate_rules_check(chat_id: int, user: types.User, source_user: types.User,
                                 bot: types.Bot, db, config):
    await db.reset_attempts(user.id, chat_id)

    # Кодирование callback data
    cb_data = json.dumps({"action": "show", "user_id": user.id, "chat_id": chat_id})

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="ПРИНИМАЮ ПРАВИЛА", callback_data=cb_data)]
    ])

    try:
        msg = await bot.send_message(
            chat_id,
            f"👋 [{user.first_name}](tg://user?id={user.id}), чтобы войти в чат, примите правила. "
            f"Нажмите кнопку ниже:",
            parse_mode="HTML",
            reply_markup=keyboard,
        )

        # Инициализируем проверку
        active_checks[user.id] = {
            "chat_id": chat_id,
            "phase": "button",
            "attempts": 0,
            "start_time": time.time(),
            "pending_msg_ids": [msg.message_id],
            "user_msg_ids": [],
            "task": None,
            "_user_data": (user, source_user, "button"),
        }

        # Запускаем таймер
        task = await _start_timeout(user.id, chat_id, bot, db, source_user)
        active_checks[user.id]["task"] = task
        logger.info("Начата проверка для пользователя %s (фаза: кнопка)", user.id)

    except Exception as e:
        logger.error("Ошибка отправки проверки: %s", e)


async def _delete_all_pending(check: Dict[str, Any], bot: types.Bot):
    """Удаляет все сообщения в процессе верификации."""
    try:
        for msg_id in check.get("pending_msg_ids", []):
            await bot.delete_message(check["chat_id"], msg_id)
        for msg_id in check.get("user_msg_ids", []):
            await bot.delete_message(check["chat_id"], msg_id)
        check["pending_msg_ids"] = []
        check["user_msg_ids"] = []
    except Exception as e:
        logger.warning("Ошибка удаления сообщений: %s", e)


@router.callback_query(F.data.contains('"action": "show"'))
async def cb_show_rules(callback: types.CallbackQuery, bot: types.Bot, db, config):
    data = json.loads(callback.data)
    user_id = data['user_id']
    chat_id = data['chat_id']

    if callback.from_user.id != user_id:
        await callback.answer("⛔ Это не ваша заявка", show_alert=True)
        return

    check = active_checks.get(user_id)
    if not check:
        await callback.answer("⛔ Проверка истекла", show_alert=True)
        return

    # Убираем сообщение с кнопкой
    check["expired"] = True
    if check["task"]:
        check["task"].cancel()
    del active_checks[user_id]

    rules_text = await db.get_rules()
    msg = await bot.send_message(
        callback.from_user.id,
        f"📜 Правила:\n\n{rules_text}\n\nНапишите: «{CORRECT_ANSWER}»",
        parse_mode="HTML",
    )

    # Переключаем фазу
    user, source_user, _ = check.get("_user_data", (None, None, None))
    check["phase"] = "answer"
    check["pending_msg_ids"] = [msg.message_id]
    check["user_msg_ids"] = []
    check["start_time"] = time.time()

    # Запускаем таймер для фазы ответа
    task = await _start_timeout(user_id, chat_id, bot, db, source_user)
    check["task"] = task

    await callback.answer("📜 Правила отправлены в личку", show_alert=True)
    logger.info("Пользователь %s нажал кнопку, переход к фазе ответа", user_id)


@router.message(F.text)
async def handle_rules_text(message: types.Message, bot: types.Bot, db, config):
    user_id = message.from_user.id
    chat_id = message.chat.id

    check = active_checks.get(user_id)
    if not check:
        return

    # Если фаза кнопка — игнорируем текстовые сообщения
    if check["phase"] == "button":
        # Удаляем сообщение юзера
        try:
            await message.delete()
        except Exception as e:
            logger.warning("Не удалось удалить сообщение: %s", e)
        return

    # Фаза ответа: проверяем текст
    attempts_data = await db.get_user_attempts(user_id, chat_id)

    # Удаляем сообщение юзера (никаких сообщений не публикуем)
    try:
        await message.delete()
    except Exception as e:
        logger.warning("Не удалось удалить сообщение юзера: %s", e)

    text = message.text.strip()

    if text == CORRECT_ANSWER:
        # Успех!
        check["expired"] = True
        if check["task"]:
            check["task"].cancel()

        # Удаляем все сообщения бота
        await _delete_all_pending(check, bot)
        del active_checks[user_id]

        await db.mark_passed(user_id, chat_id)
        await db.add_to_whitelist(user_id, message.from_user.username, level=1, added_by=user_id)
        await db.reset_attempts(user_id, chat_id)

        await bot.approve_chat_join_request(chat_id, user_id)
        await db.log_join(user_id, message.from_user.username, "APPROVED", "Правила приняты", user_id)
        logger.info("Пользователь %s прошёл проверку", user_id)

    else:
        current = attempts_data['attempts'] + 1
        await db.increment_attempts(user_id, chat_id)
        remaining = MAX_ATTEMPTS - current

        if remaining > 0:
            # Отправляем новое сообщение с просьбой ввести правильный ответ
            new_msg = await bot.send_message(
                user_id,
                f"❌ Неверно. Попытка {current}/{MAX_ATTEMPTS}. Напишите: «{CORRECT_ANSWER}»",
                parse_mode="HTML",
            )
            check["pending_msg_ids"].append(new_msg.message_id)
        else:
            # Попытки исчерпаны
            check["expired"] = True
            if check["task"]:
                check["task"].cancel()
            await _delete_all_pending(check, bot)
            del active_checks[user_id]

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
