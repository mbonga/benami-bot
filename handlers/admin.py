"""Хендлеры команд администраторов и владельца."""

import logging
from typing import Optional

from aiogram import F, Router, types
from aiogram.filters import Command, CommandObject
from aiogram.types import KeyboardButton, ReplyKeyboardMarkup

router = Router()
logger = logging.getLogger(__name__)

# Хранилище для отслеживания редактирования правил
editing_users: dict[int, dict] = {}


# ============================================================
# /refresh — перечитать админов из чата
# ============================================================

@router.message(Command("refresh"))
async def cmd_refresh(message: types.Message, bot: types.Bot, db, config):
    """Обновить список админов из чата: /refresh"""
    chat_id = message.chat.id

    if not await _is_admin(message.from_user.id, db):
        return await message.answer("⛔ У вас нет прав для этой команды")

    if chat_id not in config.get('chats', []):
        return await message.answer("⛔ Эта команда доступна только в управляемых чатах")

    count = await db.refresh_admins_from_chat(bot, chat_id)
    await message.answer(f"✅ Обновлён список админов: {count} администраторов")


# ============================================================
# /blacklist — в чёрный список (конкретный чат)
# ============================================================

@router.message(Command("blacklist"))
async def cmd_blacklist(message: types.Message, command: CommandObject, bot: types.Bot, db, config):
    """Добавить в чёрный список: /blacklist @user [mode] [reason]"""
    chat_id = message.chat.id

    if not await _is_admin(message.from_user.id, db):
        return await message.answer("⛔ У вас нет прав для этой команды")

    if chat_id not in config.get('chats', []):
        return await message.answer("⛔ Эта команда доступна только в управляемых чатах")

    args = command.args.strip().split()
    if not args:
        return await message.answer(
            f"Использование: `/blacklist @user [mode] [reason]`\n"
            f"Режимы: reject, reject_and_ban\n"
            f"Чат: {chat_id}"
        )

    target = args[0]
    mode = args[1] if len(args) > 1 else config.get('blacklist', {}).get('mode', 'reject')
    reason = ' '.join(args[2:]) if len(args) > 2 else None

    if mode not in ('reject', 'reject_and_ban'):
        return await message.answer("⛔ Неверный режим. Используйте: reject или reject_and_ban")

    try:
        user = await bot.get_chat(target[1:] if target.startswith('@') else target)
    except Exception as e:
        return await message.answer(f"⛔ Не удалось найти пользователя: {e}")

    await db.add_to_blacklist(user.id, user.username, reason, mode, message.from_user.id, chat_id)

    mode_text = "reject_and_ban" if mode == "reject_and_ban" else "reject"
    reason_text = f"\nПричина: {reason}" if reason else ""
    await message.answer(
        f"🚫 [{user.first_name}](tg://user?id={user.id}) в чёрном списке чата {chat_id}\n"
        f"Режим: {mode_text}{reason_text}"
    )

    # Если reject_and_ban — забанить в этом чате
    if mode == "reject_and_ban":
        try:
            await bot.ban_chat_member(chat_id, user.id)
            await bot.unban_chat_member(chat_id, user.id)
        except Exception as e:
            logger.warning("Не удалось забанить %s в чате %s: %s", user.id, chat_id, e)


# ============================================================
# /removeblacklist — убрать из чёрного списка (конкретный чат)
# ============================================================

@router.message(Command("removeblacklist"))
async def cmd_remove_blacklist(message: types.Message, command: CommandObject, bot: types.Bot, db, config):
    """Удалить из чёрного списка: /removeblacklist @user"""
    chat_id = message.chat.id

    if not await _is_admin(message.from_user.id, db):
        return await message.answer("⛔ У вас нет прав для этой команды")

    if chat_id not in config.get('chats', []):
        return await message.answer("⛔ Эта команда доступна только в управляемых чатах")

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

    await db.remove_from_blacklist(user.id, chat_id)
    await message.answer(f"✅ [{user.first_name}](tg://user?id={user.id}) удалён из чёрного списка чата {chat_id}")


# ============================================================
# /whitelist — белый список (конкретный чат)
# ============================================================

@router.message(Command("whitelist"))
async def cmd_whitelist_list(message: types.Message, db, config):
    """Показать белый список: /whitelist"""
    chat_id = message.chat.id

    if not await _is_admin(message.from_user.id, db):
        return await message.answer("⛔ У вас нет прав для этой команды")

    if chat_id not in config.get('chats', []):
        return await message.answer("⛔ Эта команда доступна только в управляемых чатах")

    users = await db.get_whitelist(chat_id)
    if not users:
        return await message.answer(f"Белый список пуст (чат {chat_id})")

    text = f"📋 Белый список чата {chat_id}:\n\n"
    for user in users:
        name = f"@{user['username']}" if user['username'] else f"ID: {user['user_id']}"
        lvl = "L2" if user['level'] == 2 else "L1"
        text += f"• {name} [{lvl}]\n"
    text += f"\nВсего: {len(users)} (L1: автопроход, L2: автопроход + админ)"
    await message.answer(text)


# ============================================================
# /promote2 — поднять в белый список L2 (только владелец чата)
# ============================================================

@router.message(Command("promote2"))
async def cmd_promote2(message: types.Message, command: CommandObject, bot: types.Bot, db, config):
    """Промоутирует в L2: /promote2 @user"""
    chat_id = message.chat.id

    if not await _is_admin(message.from_user.id, db):
        return await message.answer("⛔ У вас нет прав для этой команды")

    if chat_id not in config.get('chats', []):
        return await message.answer("⛔ Эта команда доступна только в управляемых чатах")

    target = command.args.strip() if command.args else ""
    if not target:
        return await message.answer("Использование: `/promote2 @username` или `/promote2 123456789`")

    try:
        user = await bot.get_chat(target[1:] if target.startswith('@') else target)
    except Exception as e:
        return await message.answer(f"⛔ Не удалось найти пользователя: {e}")

    if not await _is_creator(message.from_user.id, chat_id, bot):
        return await message.answer("⛔ Эта команда доступна только владельцу чата")

    await db.add_to_whitelist(user.id, user.username, level=2, added_by=message.from_user.id, chat_id=chat_id)
    await db.log_moderation(user.id, user.username, "WHITELIST_PROMOTE2",
                           f"Промоутирован владельцем в чате {chat_id}", message.from_user.id)
    await message.answer(
        f"✅ [{user.first_name}](tg://user?id={user.id}) — L2 в чате {chat_id}\n"
        f"Автопроход проверок + автоматическое добавление в админы"
    )


@router.message(Command("removepromote2"))
async def cmd_remove_promote2(message: types.Message, command: CommandObject, bot: types.Bot, db, config):
    """Убрать из L2: /removepromote2 @user"""
    chat_id = message.chat.id

    if not await _is_admin(message.from_user.id, db):
        return await message.answer("⛔ У вас нет прав для этой команды")

    if chat_id not in config.get('chats', []):
        return await message.answer("⛔ Эта команда доступна только в управляемых чатах")

    target = command.args.strip() if command.args else ""
    if not target:
        return await message.answer("Использование: `/removepromote2 @username`")

    try:
        user = await bot.get_chat(target[1:] if target.startswith('@') else target)
    except Exception as e:
        return await message.answer(f"⛔ Не удалось найти пользователя: {e}")

    if not await _is_creator(message.from_user.id, chat_id, bot):
        return await message.answer("⛔ Эта команда доступна только владельцу чата")

    await db.remove_from_whitelist(user.id, chat_id)
    await db.log_moderation(user.id, user.username, "WHITELIST_REMOVE",
                           "Убран из L2 в чате", message.from_user.id)
    await message.answer(f"✅ [{user.first_name}](tg://user?id={user.id}) удалён из L2 чата {chat_id}")


# ============================================================
# /logs — логи (конкретный чат)
# ============================================================

@router.message(Command("logs"))
async def cmd_logs(message: types.Message, command: CommandObject, db, config):
    """Показать логи: /logs [type] [limit]"""
    chat_id = message.chat.id

    if not await _is_admin(message.from_user.id, db):
        return await message.answer("⛔ У вас нет прав для этой команды")

    if chat_id not in config.get('chats', []):
        return await message.answer("⛔ Эта команда доступна только в управляемых чатах")

    args = command.args.strip().split() if command.args else []
    log_type = args[0] if args else "all"
    limit = int(args[1]) if len(args) > 1 else 50

    if log_type == "join":
        logs = await db.get_join_logs(chat_id, limit)
        if not logs:
            return await message.answer("Нет записей в логах заявок (чат " + str(chat_id) + ")")
        text = "📋 Логи заявок (чат " + str(chat_id) + "):\n\n"
        for log in logs:
            user = log['username'] or str(log['user_id'])
            action = log['action']
            reason = f" ({log['reason']})" if log['reason'] else ""
            text += f"• [{log['created_at']}] {user} → {action}{reason}\n"
    elif log_type == "moderation":
        logs = await db.get_moderation_logs(chat_id, limit)
        if not logs:
            return await message.answer("Нет записей в логах модерации")
        text = "📋 Логи модерации:\n\n"
        for log in logs:
            user = log['username'] or str(log['user_id'])
            text += f"• [{log['created_at']}] {user} → {log['action']}: {log['reason']}\n"
    elif log_type == "mute":
        logs = await db.get_mute_log(chat_id, limit)
        if not logs:
            return await message.answer("Нет записей в логах мутов")
        text = "📋 Логи мутов:\n\n"
        for log in logs:
            user = log['username'] or str(log['user_id'])
            text += f"• [{log['created_at']}] {user} → muted: {log['reason']}\n"
    else:
        text = "📋 Логи (чат " + str(chat_id) + "):\n\n"
        join_logs = await db.get_join_logs(chat_id, 20)
        if join_logs:
            for log in join_logs:
                user = log['username'] or str(log['user_id'])
                text += f"• [{log['created_at']}] {user} → {log['action']}\n"
        else:
            text += "Заявок нет\n"
        text += "\n--- Модерация ---\n"
        mod_logs = await db.get_moderation_logs(chat_id, 20)
        if mod_logs:
            for log in mod_logs:
                user = log['username'] or str(log['user_id'])
                text += f"• [{log['created_at']}] {user} → {log['action']}: {log['reason']}\n"
        else:
            text += "Пусто\n"

    await message.answer(text[:4096])


# ============================================================
# /help — ЭФЕМЕРНЫЙ СПИСОК КОМАНД ДЛЯ АДМИНОВ
# ============================================================

HELP_TEXT = (
    "🛡️ *Команды стражи:*\n\n"
    "*Управление доступом:*\n"
    "/refresh — перечитать админов из чата\n"
    "/blacklist @user [mode] [reason] — в чёрный список (chat)\n"
    "/removeblacklist @user — из чёрного списка\n"
    "/whitelist — белый список текущего чата\n"
    "/promote2 @user — L2 (только владелец)\n"
    "/removepromote2 @user — убрать L2 (только владелец)\n\n"
    "*Модерация:*\n"
    "/warn @user reason — предупреждение\n"
    "/mute @user [15m|1h|1d] reason — мут\n"
    "/kick @user reason — выдворить\n"
    "/ban @user reason — изгнать (нельзя на админа)\n\n"
    "*Правила и логи:*\n"
    "/rules — правила\n"
    "/logs [type] [limit] — логи текущего чата\n"
)


@router.message(Command("help"))
async def cmd_help(message: types.Message, db, config):
    """Эфемерный список команд для админов."""
    if not await _is_admin(message.from_user.id, db):
        return await message.answer("⛔ У вас нет прав для этой команды")

    await message.answer(HELP_TEXT, parse_mode="Markdown", show_alert=False)


# ============================================================
# /editrules — РЕДАКТИРОВАНИЕ ПРАВИЛ (ТОЛЬКО ВЛАДЕЛЕЦ)
# ============================================================

@router.message(Command("editrules"))
async def cmd_editrules(message: types.Message, bot: types.Bot, db, config):
    """Открыть редактор правил для владельца чата."""
    chat_id = message.chat.id

    is_creator = await _is_creator(message.from_user.id, chat_id, bot)
    if not is_creator:
        return await message.answer("⛔ Эта команда доступна только владельцу чата")

    editing_users[message.from_user.id] = {
        "chat_id": chat_id,
        "state": "waiting_text",
    }

    current_rules = await db.get_rules()

    keyboard = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Сохранить правила"), KeyboardButton(text="Отмена")],
        ],
        resize_keyboard=True
    )

    await message.answer(
        f"✏️ *Редактирование правил*\n\n"
        f"Текущие:\n\n"
        f"{current_rules}\n\n"
        f"Отправьте новый текст.",
        parse_mode="Markdown",
        reply_markup=keyboard
    )


@router.message(F.text, lambda m, db, config: m.from_user.id in editing_users and editing_users[m.from_user.id].get("state") == "waiting_text")
async def handle_editrules_text(message: types.Message, db, config):
    user_id = message.from_user.id
    edit_state = editing_users.get(user_id)
    if not edit_state:
        return

    text = message.text.strip()
    keyboard = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Сохранить правила"), KeyboardButton(text="Отмена")],
        ],
        resize_keyboard=True
    )

    if text == "Отмена":
        del editing_users[user_id]
        await message.answer("❌ Отменено.")
        return

    edit_state["pending_text"] = text
    edit_state["state"] = "waiting_confirm"

    keyboard = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="✓ Сохранить"), KeyboardButton(text="✕ Отмена")],
        ],
        resize_keyboard=True
    )

    preview = text[:500] + ("..." if len(text) > 500 else "")
    await message.answer(
        f"👁️ *Предпросмотр:*\n\n"
        f"`{preview}`\n\n"
        f"«✓ Сохранить» или «✕ Отмена».",
        parse_mode="Markdown",
        reply_markup=keyboard
    )


@router.message(F.text, lambda m, db, config: m.from_user.id in editing_users and editing_users[m.from_user.id].get("state") == "waiting_confirm")
async def handle_editrules_confirm(message: types.Message, db, config):
    user_id = message.from_user.id
    edit_state = editing_users.get(user_id)
    if not edit_state:
        return

    if message.text in ("✓ Сохранить", "Сохранить правила"):
        new_text = edit_state.get("pending_text", "")
        await db.set_rules(new_text)
        del editing_users[user_id]
        await message.answer("✅ Правила обновлены!")
        logger.info("Правила обновлены пользователем %s", user_id)
    elif message.text in ("✕ Отмена", "Отмена"):
        del editing_users[user_id]
        await message.answer("❌ Отменено.")


# ============================================================
# УТИЛИТЫ
# ============================================================

async def _is_admin(user_id: int, db) -> bool:
    return await db.is_admin(user_id)


async def _is_creator(user_id: int, chat_id: int, bot: types.Bot) -> bool:
    """Проверить, что пользователь — создатель чата."""
    try:
        administrators = await bot.get_chat_administrators(chat_id)
        for admin in administrators:
            if admin.user.id == user_id and admin.status == 'creator':
                return True
        return False
    except Exception:
        return False
