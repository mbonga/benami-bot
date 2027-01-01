"""Команды владельца бота: известные чаты и их добавление в разрешённые."""

import logging
from pathlib import Path

from aiogram import Bot, Router, types
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject

from config import add_discovered_chat

logger = logging.getLogger(__name__)
router = Router()

OWNER_USERNAME = "mortieraxd"
GROUP_TYPES = {"group", "supergroup"}
CHAT_CHAR_LIMIT = 4095
REQUIRED_RIGHTS = (
    ("can_delete_messages", "удалять сообщения"),
    ("can_restrict_members", "ограничивать участников"),
    ("can_invite_users", "приглашать участников"),
    ("can_pin_messages", "закреплять сообщения"),
    ("can_promote_members", "назначать администраторов"),
)


def _is_owner(message: types.Message) -> bool:
    user = message.from_user
    return bool(
        user and not message.sender_chat and not user.is_bot
        and (user.username or "").casefold() == OWNER_USERNAME
    )


def _short_error(error: TelegramAPIError) -> str:
    message = getattr(error, "message", None) or str(error)
    return message.strip()[:200]


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _pack_lines(lines: list[str]) -> str:
    text = ""
    omitted = False
    for line in lines:
        candidate = line if not text else text + "\n" + line
        if _utf16_len(candidate) <= CHAT_CHAR_LIMIT:
            text = candidate
        else:
            omitted = True
    if omitted:
        note = "… Часть списка не поместилась в сообщение."
        candidate = note if not text else text + "\n" + note
        if _utf16_len(candidate) <= CHAT_CHAR_LIMIT:
            text = candidate
    return text


async def _inspect_chat(bot: Bot, chat_id: int, title_hint: str | None, managed: bool):
    """Вернуть (название, работает_ли, причина_проблемы)."""
    title = title_hint or f"ID {chat_id}"
    try:
        chat = await bot.get_chat(chat_id)
    except TelegramAPIError as error:
        return title, False, f"не смог открыть чат: {_short_error(error)}"
    title = chat.title or title
    try:
        member = await bot.get_chat_member(chat_id, bot.id)
    except TelegramAPIError as error:
        reasons = []
        if not managed:
            reasons.append("не добавлен в разрешённые")
        reasons.append(f"не смог проверить статус бота: {_short_error(error)}")
        return title, False, "; ".join(reasons)

    status = str(member.status)
    reasons = []
    if not managed:
        reasons.append("не добавлен в разрешённые")
    if status in {"creator", "administrator"}:
        if status != "creator":
            missing = [label for field, label in REQUIRED_RIGHTS
                       if not getattr(member, field, False)]
            if missing:
                reasons.append("не хватает прав: " + ", ".join(missing))
    elif status in {"left", "kicked"}:
        reasons.append("бот не в чате")
    else:
        reasons.append("бот не администратор")
    if reasons:
        return title, False, "; ".join(reasons)
    return title, True, ""


async def _build_chat_report(bot: Bot, db, config: dict) -> str:
    managed = []
    for chat_id in config.get("chats", []):
        if type(chat_id) is int and chat_id not in managed:
            managed.append(chat_id)
    known = await db.get_known_chats()
    known_map = {row["chat_id"]: row["title"] for row in known}
    chat_ids = list(managed)
    for row in known:
        if row["chat_id"] not in chat_ids:
            chat_ids.append(row["chat_id"])
    working = []
    problems = []
    for chat_id in chat_ids:
        title, ok, reason = await _inspect_chat(
            bot, chat_id, known_map.get(chat_id), chat_id in managed,
        )
        label = f"{title} — ID {chat_id}"
        if ok:
            working.append(f"• {label}")
        else:
            problems.append(f"• {label} — {reason}")
    lines = ["🛡️ Доклад Бен-Ами о чатах, где я нёс или несу службу:"]
    if working:
        lines.append("✅ Работают:")
        lines.extend(working)
    else:
        lines.append("✅ Работающих чатов пока нет.")
    if problems:
        lines.append("⚠️ Добавлен, но работать не могу:")
        lines.extend(problems)
    else:
        lines.append("⚠️ Проблемных чатов нет.")
    if problems:
        lines.append("Добавить чат в разрешённые: /allowchat ID")
    return _pack_lines(lines)


@router.my_chat_member()
async def remember_bot_chat(event: types.ChatMemberUpdated, db):
    """Запомнить чат, даже если бота только добавили и он ещё не администратор."""
    chat = event.chat
    if chat.type not in GROUP_TYPES or db is None:
        return
    try:
        await db.remember_chat(
            chat.id, getattr(chat, "title", None), chat.type,
            getattr(chat, "username", None),
        )
    except Exception:
        logger.warning("Не удалось запомнить чат из my_chat_member %s", chat.id, exc_info=True)


@router.message(Command("chats"))
async def cmd_chats(message: types.Message, bot: Bot, db, config):
    if not _is_owner(message):
        return await message.answer("Список чатов доступен только хозяину бота @mortieraxd.", parse_mode=None)
    text = await _build_chat_report(bot, db, config)
    if message.chat.type == "private":
        return await message.answer(text, parse_mode=None)
    try:
        await bot.send_message(message.from_user.id, text, parse_mode=None)
    except TelegramAPIError:
        return await message.answer(
            "Не смог прислать список в личку. Открой диалог со мной и повтори /chats.",
            parse_mode=None,
        )
    await message.answer("Список чатов отправил тебе в личку.", parse_mode=None)


@router.message(Command("allowchat", "addchat"))
async def cmd_allowchat(message: types.Message, command: CommandObject,
                        bot: Bot, db, config):
    if not _is_owner(message):
        return await message.answer("Эта команда доступна только хозяину бота @mortieraxd.", parse_mode=None)
    args = (command.args or "").split()
    if len(args) > 1:
        return await message.answer("Использование: /allowchat ID", parse_mode=None)
    if args:
        try:
            chat_id = int(args[0])
        except ValueError:
            chat_id = 0
        if chat_id >= 0:
            return await message.answer("ID группы должен быть отрицательным числом.", parse_mode=None)
    elif message.chat.type in GROUP_TYPES:
        chat_id = message.chat.id
    else:
        return await message.answer("Укажи ID чата: /allowchat -100…", parse_mode=None)

    managed = config.get("chats")
    if not isinstance(managed, list):
        managed = config["chats"] = []
    if chat_id in managed:
        return await message.answer("Этот чат уже в разрешённых.", parse_mode=None)
    known = await db.get_known_chats()
    known_titles = {row["chat_id"]: row["title"] for row in known}
    if chat_id not in known_titles:
        return await message.answer(
            "Этого чата нет в /chats. Напиши в нём любую команду, чтобы я его увидел, и повтори.",
            parse_mode=None,
        )
    config_path = config.get("_config_path")
    if not config_path:
        return await message.answer("Не могу сохранить чат: не задан путь к конфигурации.", parse_mode=None)
    try:
        add_discovered_chat(chat_id, Path(config_path))
    except OSError:
        logger.exception("Не удалось сохранить чат %s в разрешённые", chat_id)
        return await message.answer("Не смог сохранить чат в разрешённые. Попробуй ещё раз.", parse_mode=None)
    managed.append(chat_id)
    title, ok, reason = await _inspect_chat(
        bot, chat_id, known_titles.get(chat_id), True,
    )
    if ok:
        try:
            await db.refresh_admins_from_chat(bot, chat_id)
        except Exception:
            logger.warning("Не удалось обновить администраторов чата %s", chat_id, exc_info=True)
        return await message.answer(
            f"✅ Чат «{title}» (ID {chat_id}) добавлен в разрешённые. Права в порядке — работаю.",
            parse_mode=None,
        )
    return await message.answer(
        f"✅ Чат «{title}» (ID {chat_id}) добавлен в разрешённые, но пока работать не могу: {reason}.",
        parse_mode=None,
    )
