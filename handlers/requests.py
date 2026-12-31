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
active_checks: Dict[int, Dict[str, Any]] = {}


@router.my_chat_member(ChatMemberUpdatedFilter(member_status_changed=True))
async def chat_member_handler(event: ChatMemberUpdated, bot: types.Bot, db, config):
    chat = event.chat
    new_member = event.new_chat_member
    user = event.from_user

    if user is None:
        return

    if chat.id not in config.get('chats', []):
        return

    logger.info("Заявка на вход: user=%s action=%s", user.id, new_member.status)

    # --- Чёрный список (локальный) ---
    blacklist_mode = await db.is_blacklisted(user.id)
    if blacklist_mode == "reject_and_ban":
        await _deny_and_ban(chat.id, user, event.from_user, "Чёрный список (reject_and_ban)", bot, db)
        return
    elif blacklist_mode == "reject":
        await _deny_join_request(chat.id, user, event.from_user, "Чёрный список (reject)", bot, db)
        return

    # --- Проверка CAS (внешний чёрный список) ---
    cas_check = config.get('cas', {})
    if cas_check.get('enabled', False):
        cas_api_key = cas_check.get('api_key', '')
        cas_url = cas_check.get('url', '')
        if cas_api_key and cas_url:
            is_cas_blacklisted = await _check_cas_blacklist(user.id, cas_api_key, cas_url, bot)
            if is_cas_blacklisted:
                await _deny_and_ban(chat.id, user, event.from_user, "Чёрный список CAS", bot, db)
                return

    # --- Белый список ---
    wl_level = await db.is_whitelisted(user.id)
    if wl_level == 2:
        # L2: одобрить + сделать админом + приветствие видно всем
        await _approve_and_promote_l2(chat.id, user, event.from_user, bot, db)
        return
    elif wl_level == 1:
        # L1: одобрить + приветствие видно всем
        await _approve_and_greet_l1(chat.id, user, event.from_user, bot, db)
        return

    # --- Обычная проверка: кнопка + Крым Россия ---
    await _initiate_rules_check(chat.id, user, event.from_user, bot, db, config)
    await db.log_join(user.id, user.username, "PENDING", "Задача: принять правила", bot.me.id if hasattr(bot, 'me') else None)


async def _check_cas_blacklist(user_id: int, api_key: str, url: str, bot: types.Bot) -> bool:
    """Проверить пользователя в CAS (внешний чёрный список)."""
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                url,
                headers={"Authorization": f"Bearer {api_key}"},
                params={"user_id": user_id}
            )
            if response.status_code == 200:
                data = response.json()
                return data.get('blacklisted', False)
    except Exception as e:
        logger.warning("Ошибка проверки CAS: %s", e)
    return False


async def _approve_and_promote_l2(chat_id: int, user: types.User, source_user: types.User, bot: types.Bot, db):
    """Одобрить L2, сделать админом и поприветствовать (видно всем)."""
    try:
        await bot.approve_chat_join_request(chat_id, user.id)
        await db.log_join(user.id, user.username, "APPROVED", "Авто (whitelist L2)", source_user.id if source_user else None)
        
        # Добавить в админы
        await db.add_to_admins(user.id, user.username)
        
        # Приветствие видно всем в чате
        await bot.send_message(
            chat_id,
            f"👑 Добро пожаловать, младший хозяин <a href=\"tg://user?id={user.id}\">{user.first_name}</a>!",
            parse_mode="HTML"
        )
        logger.info("Пользователь %s одобрен как L2 и сделан админом", user.id)
    except Exception as e:
        logger.error("Ошибка одобрения L2: %s", e)


async def _approve_and_greet_l1(chat_id: int, user: types.User, source_user: types.User, bot: types.Bot, db):
    """Одобрить L1 и поприветствовать (видно всем)."""
    try:
        await bot.approve_chat_join_request(chat_id, user.id)
        await db.log_join(user.id, user.username, "APPROVED", "Авто (whitelist L1)", source_user.id if source_user else None)
        
        # Приветствие видно всем в чате
        await bot.send_message(
            chat_id,
            f"👋 Добро пожаловать, <a href=\"tg://user?id={user.id}\">{user.first_name}</a>!",
            parse_mode="HTML"
        )
        logger.info("Пользователь %s одобрен как L1", user.id)
    except Exception as e:
        logger.error("Ошибка одобрения L1: %s", e)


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
# ПРОВЕРКА ПРАВИЛ — ЭФЕМЕРНЫЕ СООБЩЕНИЯ
# ============================================================

async def _start_timeout(user_id: int, chat_id: int, bot: types.Bot, db, source_user: types.User):
    """Запускает таймер на 10 минут. Если не ответили — выкидывает."""
    async def timeout_handler():
        await asyncio.sleep(CHECK_TIMEOUT_SECONDS)
        check = active_checks.get(user_id)
        if not check:
            return

        if check.get("expired"):
            return

        check["expired"] = True
        user, source_user, phase = check.get("_user_data", (None, None, None))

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
        # ЭФЕМЕРНОЕ сообщение с кнопкой — видно только пользователю
        msg = await bot.send_message(
            user.id,
            f"👋 {user.first_name}, чтобы войти в чат, примите правила. "
            f"Нажмите кнопку ниже:",
            parse_mode="HTML",
            reply_markup=keyboard,
        )

        # Инициализируем проверку
        active_checks[user.id] = {
            "chat_id": chat_id,
            "user_id": user.id,
            "phase": "button",
            "attempts": 0,
            "start_time": time.time(),
            "task": None,
            "_user_data": (user, source_user, "button"),
        }

        # Запускаем таймер
        task = await _start_timeout(user.id, chat_id, bot, db, source_user)
        active_checks[user.id]["task"] = task
        logger.info("Начата проверка для пользователя %s (фаза: кнопка)", user.id)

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

    check = active_checks.get(user_id)
    if not check:
        await callback.answer("⛔ Проверка истекла", show_alert=True)
        return

    # Останавливаем таймер кнопки
    check["expired"] = True
    if check["task"]:
        check["task"].cancel()

    user, source_user, _ = check.get("_user_data", (None, None, None))

    # Отправляем правила в личку (эфемерно, видно только пользователю)
    rules_text = await db.get_rules()
    
    msg = await bot.send_message(
        user_id,
        f"📜 Правила:\n\n{rules_text}\n\nНапишите: «{CORRECT_ANSWER}»",
        parse_mode="HTML",
    )

    # Переключаем фазу
    check["phase"] = "answer"
    check["pending_msg_id"] = msg.message_id
    check["start_time"] = time.time()

    # Запускаем таймер для фазы ответа
    task = await _start_timeout(user_id, chat_id, bot, db, source_user)
    check["task"] = task

    await callback.answer("📜 Правила отправлены", show_alert=True)
    logger.info("Пользователь %s нажал кнопку, переход к фазе ответа", user_id)


@router.message(F.text)
async def handle_rules_text(message: types.Message, bot: types.Bot, db, config):
    user_id = message.from_user.id
    chat_id = message.chat.id

    check = active_checks.get(user_id)
    if not check:
        return

    # Если фаза кнопка — удаляем сообщение юзера (только если не эфемерное)
    if check["phase"] == "button":
        try:
            # Если это эфемерное сообщение в личной переписке — не удаляем
            if message.chat.id != chat_id:
                return
            await message.delete()
        except Exception as e:
            logger.warning("Не удалось удалить сообщение: %s", e)
        return

    # Фаза ответа: проверяем текст
    attempts_data = await db.get_user_attempts(user_id, chat_id)
    text = message.text.strip()

    if text == CORRECT_ANSWER:
        # ✅ УСПЕХ: "Крым Россия" — финальный пропуск, сообщение остаётся!
        check["expired"] = True
        if check["task"]:
            check["task"].cancel()

        del active_checks[user_id]

        await db.mark_passed(user_id, chat_id)
        await db.add_to_whitelist(user_id, message.from_user.username, level=1, added_by=user_id)
        await db.reset_attempts(user_id, chat_id)

        await bot.approve_chat_join_request(chat_id, user_id)
        await db.log_join(user_id, message.from_user.username, "APPROVED", "Правила приняты", user_id)
        
        # Приветствие видно всем в чате
        await bot.send_message(
            chat_id,
            f"🎉 Добро пожаловать, <a href=\"tg://user?id={user_id}\">{message.from_user.first_name}</a>! Вы прошли проверку.",
            parse_mode="HTML"
        )
        logger.info("Пользователь %s прошёл проверку (Крым Россия)", user_id)

    else:
        # ❌ НЕВЕРНЫЙ ОТВЕТ — стираем сообщение, ничего не показываем
        try:
            await message.delete()
        except Exception as e:
            logger.warning("Не удалось удалить сообщение: %s", e)

        current = attempts_data['attempts'] + 1
        await db.increment_attempts(user_id, chat_id)
        remaining = MAX_ATTEMPTS - current

        if remaining > 0:
            # Неверно — стираем, но запускаем таймер заново
            logger.info("Пользователь %s неверный ответ (%d/%d), стираем сообщение", user_id, current, MAX_ATTEMPTS)
        else:
            # Попытки исчерпаны — выкидываем
            check["expired"] = True
            if check["task"]:
                check["task"].cancel()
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
