"""Команды стражи в управляемых группах. Владелец меняет только свой чат."""

import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from html import escape
from zoneinfo import ZoneInfo

from aiogram import Bot, F, Router, types
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import KeyboardButton, ReplyKeyboardMarkup, ReplyKeyboardRemove

from config import is_bot_owner

from .access import is_guard
from .cleanup import delete_later
from .ephemeral import send_ephemeral
from .group_schedule import load_schedule_settings, lock_group, unlock_group
from .link_domains import normalize_domain
from .reposts import format_source, resolve_repost_source
from .targets import resolve_username

router = Router()
logger = logging.getLogger(__name__)

SAVE = "Сохранить правила"
CANCEL = "Отмена"
MODES = {"reject", "reject_and_ban"}
MAX_LOG_DAYS = 30
DEFAULT_LOG_DAYS = 7
LOG_CHAR_LIMIT = 4095
MSK = ZoneInfo("Europe/Moscow")

L2_ADMIN_RIGHTS = {"can_delete_messages": True, "can_restrict_members": True}
DEMOTE_RIGHTS = {
    name: False for name in (
        "is_anonymous", "can_manage_chat", "can_delete_messages", "can_manage_video_chats",
        "can_restrict_members", "can_promote_members", "can_change_info", "can_invite_users",
        "can_post_stories", "can_edit_stories", "can_delete_stories", "can_post_messages",
        "can_edit_messages", "can_pin_messages", "can_manage_topics",
        "can_manage_direct_messages", "can_manage_tags", "can_send_welcome_messages",
    )
}

# Один владелец может одновременно редактировать правила двух разных групп.
# None означает ожидание текста, строка — черновик, готовый к подтверждению.
editing_users: dict[tuple[int, int], str | None] = {}


async def _say(message: types.Message, text: str):
    # Причины, имена и правила — обычный текст, даже при глобальном HTML-режиме.
    return await message.answer(text, parse_mode=None)


async def _say_ephemeral(message: types.Message, bot: Bot, text: str, *, parse_mode=None):
    thread_id = message.message_thread_id if message.is_topic_message else None
    return await send_ephemeral(
        bot, message.chat.id, message.from_user.id, text,
        parse_mode=parse_mode, message_thread_id=thread_id,
    )


def _display_name(user) -> str:
    parts = (getattr(user, "first_name", None), getattr(user, "last_name", None))
    display = " ".join(part.strip() for part in parts if part and part.strip())
    return display or getattr(user, "username", None) or f"ID {user.id}"


def _html_name(user) -> str:
    return f'<a href="tg://user?id={user.id}">{escape(_display_name(user), quote=False)}</a>'


def _on_off(value: str) -> bool | None:
    value = (value or "").strip().lower()
    if value in {"on", "вкл", "включить", "да", "1"}:
        return True
    if value in {"off", "выкл", "выключить", "нет", "0"}:
        return False
    return None


@router.message.middleware()
async def _handle_service_error(handler, event: types.Message, data):
    try:
        return await handler(event, data)
    except (TelegramAPIError, sqlite3.Error):
        logger.exception("Ошибка административной команды в чате %s", event.chat.id)
        await _say(event, "Не могу подтвердить результат. Проверь, что изменилось, прежде чем повторить команду.")


async def _allowed(message: types.Message, bot: Bot, db, config, *, owner=False) -> bool:
    chat_id = message.chat.id
    if message.chat.type not in ("group", "supergroup") or chat_id not in config.get("chats", []):
        return False
    if message.sender_chat or not message.from_user or message.from_user.is_bot:
        await _say(message, "Напиши от своего имени: по сообщению от имени чата я не могу проверить твои права.")
        return False
    user_id = message.from_user.id
    if is_bot_owner(user_id, config):
        return True
    if owner:
        try:
            member = await bot.get_chat_member(chat_id, user_id)
        except TelegramAPIError:
            logger.warning("Telegram не подтвердил владельца в чате %s", chat_id, exc_info=True)
            await _say(message, "Не смог сверить твои права с Telegram. Попробуй позже.")
            return False
        if member.status == "creator":
            return True
        await _say(message, "Эту команду я принимаю только от владельца группы.")
        return False
    if await is_guard(bot, db, chat_id, user_id):
        return True
    await _say(message, "Эта команда для стражи этой группы. Если тебе нужны права, обратись к владельцу.")
    return False


@dataclass(frozen=True)
class _Target:
    id: int
    username: str | None = None
    is_bot: bool = False

    @property
    def label(self):
        return f"@{self.username}" if self.username else f"ID {self.id}"


async def _target(message: types.Message, command: CommandObject, bot: Bot, db, *, blacklist=False):
    """Цель: автор сообщения-ответа, числовой ID или известный чату @username."""
    words = (command.args or "").split()
    usage = f"/{command.command} ID" + (" [режим] [причина]" if blacklist else "")
    if message.reply_to_message:
        replied = message.reply_to_message
        if replied.sender_chat or not replied.from_user:
            await _say(message, "У сообщения нет подписи участника. Ответь на его личное сообщение в группе или укажи числовой ID без ответа.")
            return None
        user = _Target(replied.from_user.id, replied.from_user.username, replied.from_user.is_bot)
    else:
        value = words.pop(0) if words else ""
        if value.startswith('@') and len(value) > 1:
            found_id = await resolve_username(bot, db, message.chat.id, value)
            if found_id is None:
                await _say(
                    message,
                    f"Не нашёл {value} ни в Telegram, ни среди известных мне участников этой группы. "
                    f"Ответь на его сообщение командой "
                    f"/{command.command} или укажи числовой ID: {usage}."
                )
                return None
            user = _Target(found_id, value.lstrip('@'))
        elif value.isascii() and value.isdecimal() and len(value) <= 16 and 0 < int(value) < 2**52:
            user = _Target(int(value))
        else:
            await _say(message, f"Ответь командой на сообщение участника, укажи числовой ID или @имя — попробую найти его в Telegram. Например: {usage}.")
            return None
    if words and not blacklist:
        await _say(message, f"В ответе на сообщение достаточно /{command.command}. Без ответа напиши {usage}.")
        return None
    return user, words


async def _resolve_whois_user(message: types.Message, command: CommandObject,
                              bot: Bot, db) -> types.User | None:
    parsed = await _target(message, command, bot, db)
    if not parsed:
        return None
    target, _ = parsed
    replied = message.reply_to_message
    if replied is not None and replied.from_user and replied.from_user.id == target.id:
        await db.remember_user_object(replied.from_user, message.chat.id)
        return replied.from_user
    try:
        chat = await bot.get_chat(target.id)
    except TelegramAPIError:
        chat = None
    known = await db.get_known_user(target.id, message.chat.id) or {}
    username = (target.username or getattr(chat, "username", None)
                or known.get("username") or None)
    first_name = (getattr(chat, "first_name", None) or known.get("first_name")
                  or username or f"ID {target.id}")
    user = types.User(
        id=target.id, is_bot=target.is_bot, first_name=first_name,
        last_name=getattr(chat, "last_name", None) or known.get("last_name"),
        username=username,
        language_code=getattr(chat, "language_code", None) or known.get("language_code"),
    )
    await db.remember_user_object(user, message.chat.id)
    return user


async def _send_user_card(message: types.Message, bot: Bot, db, user: types.User):
    chat_id = message.chat.id
    await db.remember_user_object(user, chat_id)
    known = await db.get_known_user(user.id, chat_id) or {}
    entry = await db.get_whitelist_entry(user.id, chat_id)
    warnings = await db.count_active_warnings(user.id, chat_id)
    limit = int((await db.get_guard_settings(chat_id))["warn_limit"])
    username = getattr(user, "username", None) or known.get("username") or None
    name_line = f"Имя: {_html_name(user)}"
    if username:
        name_line += f" (@{escape(username, quote=False)})"
    try:
        member = await bot.get_chat_member(chat_id, user.id)
        member_status = str(member.status)
    except TelegramAPIError:
        member_status = None
    if member_status == "creator":
        chat_status = "владелец"
    elif member_status == "administrator":
        chat_status = "администратор"
    elif entry:
        chat_status = f"в белом списке (L{entry['level']})"
    else:
        chat_status = "нет"
    lines = [
        "🛡️ Доклад стражи Бен-Ами:",
        name_line,
        f"ID: <code>{user.id}</code>",
        f"Статус в чате: {chat_status}",
    ]
    language = getattr(user, "language_code", None) or known.get("language_code")
    if language:
        lines.append(f"Язык: {escape(language, quote=False)}")
    if entry:
        lines.append(f"Белый список: L{entry['level']} с {_log_date(entry['added_at'])}")
    else:
        lines.append("Белый список: не состоит")
    lines.append(f"Действующих предупреждений: {warnings} из {limit}")
    await _say_ephemeral(message, bot, "\n".join(lines), parse_mode="HTML")


@router.message(Command("whoami"))
async def cmd_whoami(message: types.Message, bot: Bot, db, config):
    if (message.chat.type not in ("group", "supergroup")
            or message.chat.id not in config.get("chats", [])):
        return await _say(message, "Напиши /whoami в группе, которую я охраняю.")
    if message.sender_chat or not message.from_user:
        return await _say(message, "За подписью чата я не вижу, кто спрашивает.")
    await _send_user_card(message, bot, db, message.from_user)


@router.message(Command("whois"))
async def cmd_whois(message: types.Message, command: CommandObject, bot: Bot, db, config):
    if not await _allowed(message, bot, db, config):
        return
    user = await _resolve_whois_user(message, command, bot, db)
    if user is None:
        return
    await _send_user_card(message, bot, db, user)


@router.message(Command("refresh"))
async def cmd_refresh(message: types.Message, bot: Bot, db, config):
    if not await _allowed(message, bot, db, config):
        return
    count = await db.refresh_admins_from_chat(bot, message.chat.id)
    await _say(message, f"Сверил список стражи с Telegram. Администраторов в группе: {count}.")


@router.message(Command("blacklist"))
async def cmd_blacklist(message: types.Message, command: CommandObject, bot: Bot, db, config):
    if not await _allowed(message, bot, db, config):
        return
    parsed = await _target(message, command, bot, db, blacklist=True)
    if not parsed:
        return
    user, words = parsed
    mode = words[0] if words else config.get("blacklist", {}).get("mode", "reject")
    if mode not in MODES:
        return await _say(message, "Выбери reject, чтобы я отклонял заявки, или reject_and_ban, чтобы я ещё и удалил участника. Причину напиши после режима.")
    reason = " ".join(words[1:]) or None
    chat_id = message.chat.id
    if user.is_bot or await db.is_local_guard(user.id, chat_id):
        return await _say(message, "Ботов и стражу этой группы я не вношу в чёрный список.")
    try:
        member = await bot.get_chat_member(chat_id, user.id)
    except TelegramBadRequest as error:
        # Можно заранее отклонять заявки по ID, которого Telegram ещё не знает.
        # Недоступность чата, нехватку прав и сбои связи за отсутствие участника не принимаем.
        if not any(s in error.message.lower() for s in ("user not found", "member not found", "participant_id_invalid", "user_id_invalid")):
            raise
        member = None
    if member is not None:
        if member.status in ("creator", "administrator") or member.user.is_bot:
            return await _say(message, "Ботов, владельца и администраторов этой группы я не вношу в чёрный список.")
        user = _Target(user.id, member.user.username)
    await db.add_to_blacklist(user.id, user.username, reason, mode, message.from_user.id, chat_id=chat_id)
    text = f"Внёс {user.label} в чёрный список этой группы. Его заявки буду отклонять."
    if mode == "reject_and_ban" and member is not None and member.status == "kicked":
        text += " Действующую блокировку в Telegram оставил как есть."
    elif mode == "reject_and_ban" and (member is None or not (member.status == "member" or
                                           (member.status == "restricted" and member.is_member))):
        text += " Сейчас я не вижу его среди участников, поэтому не удалял и не снимал блокировку."
    elif mode == "reject_and_ban":
        try:
            await bot.ban_chat_member(chat_id, user.id)
        except TelegramAPIError:
            logger.exception("Не удалось удалить %s из чата %s", user.id, chat_id)
            text += " Удалить его из группы не удалось. Проверь мои права на удаление участников."
        else:
            try:
                await bot.unban_chat_member(chat_id, user.id, only_if_banned=True)
            except TelegramAPIError:
                logger.exception("Не удалось снять блокировку %s в чате %s", user.id, chat_id)
                text += " Участника удалил, но не смог снять блокировку в Telegram. Проверь список заблокированных."
            else:
                text += " Участника удалил без постоянной блокировки в Telegram."
    await _say(message, text)


@router.message(Command("removeblacklist"))
async def cmd_remove_blacklist(message: types.Message, command: CommandObject, bot: Bot, db, config):
    if not await _allowed(message, bot, db, config):
        return
    parsed = await _target(message, command, bot, db)
    if parsed:
        user, _ = parsed
        await db.remove_from_blacklist(user.id, chat_id=message.chat.id)
        await _say(message, f"{user.label} больше не в чёрном списке этой группы. Отдельную блокировку Telegram я не менял.")


async def _send_lines(message: types.Message, heading: str, lines):
    page = heading
    for line in lines:
        # Одна запись не должна вытеснять все следующие. Лимит с запасом для UTF-16.
        if len(line) > 500:
            line = line[:499] + "…"
        if len((page + "\n" + line).encode("utf-16-le")) > 8000:
            await _say(message, page)
            page = heading
        page += "\n" + line
    await _say(message, page)


@router.message(Command("whitelist"))
async def cmd_whitelist_list(message: types.Message, bot: Bot, db, config):
    if not await _allowed(message, bot, db, config):
        return
    users = await db.get_whitelist(message.chat.id)
    if not users:
        return await _say(message, "В белом списке этой группы пока никого нет.")
    lines = (f"• {_Target(u['user_id'], u['username']).label} — L{u['level']}" for u in users)
    await _send_lines(message, "Вот кого я пропускаю без проверки. L1 — свободный вход; L2 — администратор группы (удаляет сообщения и ограничивает участников) и команды стражи бота.", lines)


@router.message(Command("promote2"))
async def cmd_promote2(message: types.Message, command: CommandObject, bot: Bot, db, config):
    if not await _allowed(message, bot, db, config, owner=True):
        return
    parsed = await _target(message, command, bot, db)
    if not parsed:
        return
    user, _ = parsed
    chat_id = message.chat.id
    if message.chat.type != "supergroup":
        return await _say(message, "Права администратора я выдаю только в супергруппе. Преобразуй группу в супергруппу и повтори команду.")
    try:
        member = await bot.get_chat_member(chat_id, user.id)
    except TelegramAPIError:
        logger.warning("Не удалось проверить %s перед L2 в чате %s", user.id, chat_id, exc_info=True)
        return await _say(message, "Не смог проверить участника в Telegram. L2 не выдавал — попробуй позже.")
    username = member.user.username or user.username
    label = f"@{username}" if username else f"ID {user.id}"
    if member.user.is_bot:
        return await _say(message, "Ботам права администратора я не выдаю.")
    if member.status == "creator":
        return await _say(message, f"{label} — владелец группы, он и так выше стражи. Ничего не менял.")
    granted = False
    if member.status == "administrator":
        if not (member.can_delete_messages and member.can_restrict_members):
            return await _say(message, f"{label} уже администратор, но без обоих нужных прав: удалять сообщения и ограничивать участников. Включи их в настройках группы и повтори /promote2.")
    elif member.status in {"left", "kicked"} or (member.status == "restricted" and not member.is_member):
        await db.add_to_whitelist(user.id, username, level=2, added_by=message.from_user.id, chat_id=chat_id)
        await db.add_to_admins(user.id, username, chat_id=chat_id)
        await db.log_moderation(user.id, username, "WHITELIST_PROMOTE2",
                                "Владелец назначил L2 (участника пока нет в группе)",
                                message.from_user.id, chat_id=chat_id)
        return await _say(message, f"{label} сейчас не в группе. Записал L2: при входе пропущу без проверки и выдам права администратора — удалять сообщения и ограничивать участников.")
    else:
        try:
            await bot.promote_chat_member(chat_id, user.id, **L2_ADMIN_RIGHTS)
        except TelegramAPIError:
            logger.warning("Не удалось выдать L2 права администратора %s в чате %s", user.id, chat_id,
                           exc_info=True)
            return await _say(message, f"Не смог сделать {label} администратором. Проверь, что у меня в этой группе включено право «Назначать администраторов»; L2 пока не записывал.")
        granted = True
    await db.add_to_whitelist(user.id, username, level=2, added_by=message.from_user.id, chat_id=chat_id)
    await db.add_to_admins(user.id, username, chat_id=chat_id)
    if granted:
        await db.record_l2_admin(user.id, chat_id=chat_id)
    await db.log_moderation(user.id, username, "WHITELIST_PROMOTE2",
                            "Владелец выдал права администратора через L2" if granted
                            else "Владелец назначил L2 (уже администратор)",
                            message.from_user.id, chat_id=chat_id)
    if granted:
        await _say(message, f"Готово: {label} теперь администратор этой группы. Может удалять сообщения и ограничивать участников (кик и бан). L2 записан, команды стражи бота открыты.")
    else:
        await _say(message, f"{label} уже администратор с нужными правами. Записал L2 и открыл команды стражи бота; права Telegram не менял.")


@router.message(Command("removepromote2"))
async def cmd_remove_promote2(message: types.Message, command: CommandObject, bot: Bot, db, config):
    if not await _allowed(message, bot, db, config, owner=True):
        return
    parsed = await _target(message, command, bot, db)
    if not parsed:
        return
    user, _ = parsed
    chat_id = message.chat.id
    if await db.is_whitelisted(user.id, chat_id) != 2:
        return await _say(message, f"У {user.label} нет L2 в этой группе. Ничего не менял.")
    had_grant = await db.has_l2_admin_grant(user.id, chat_id)
    demoted = False
    if had_grant:
        try:
            await bot.promote_chat_member(chat_id, user.id, **DEMOTE_RIGHTS)
            demoted = True
        except TelegramAPIError:
            logger.warning("Не удалось снять права администратора у %s в чате %s", user.id, chat_id,
                           exc_info=True)
            try:
                current = await bot.get_chat_member(chat_id, user.id)
            except TelegramAPIError:
                current = None
            if current is not None and current.status == "administrator":
                return await _say(message, f"Не смог снять права администратора у {user.label}. Проверь мои права в группе; L2 пока оставил.")
    await db.remove_from_whitelist(user.id, chat_id=chat_id)
    await db.clear_l2_admin_grant(user.id, chat_id=chat_id)
    await db.log_moderation(user.id, user.username, "WHITELIST_REMOVE",
                            "Владелец снял L2 и права администратора" if demoted
                            else "Владелец снял L2", message.from_user.id, chat_id=chat_id)
    if demoted:
        await _say(message, f"Снял у {user.label} L2 и права администратора этой группы. Теперь он обычный участник.")
    elif had_grant:
        await _say(message, f"Снял L2 у {user.label}. Администратором Telegram он уже не был — права не менял.")
    else:
        await _say(message, f"Снял L2 у {user.label} в этой группе. Права администратора Telegram не менял — они выданы не мной.")


@router.message(Command("lock"))
async def cmd_lock(message: types.Message, bot: Bot, db, config):
    if not await _allowed(message, bot, db, config):
        return
    chat_id = message.chat.id
    state = await db.get_chat_lock(chat_id)
    if state and state.get("locked"):
        return await _say(message, "Группа уже закрыта. Открыть — /unlock.")
    settings = load_schedule_settings(config)
    guard = await db.get_guard_settings(chat_id)
    try:
        await lock_group(bot, db, chat_id, night_dir=settings["night_music_dir"],
                         repeat_days=settings["repeat_days"],
                         send_music=guard["schedule_music_enabled"])
    except TelegramAPIError:
        logger.warning("Не удалось закрыть группу %s", chat_id, exc_info=True)
        return await _say(message, "Не смог закрыть группу. Проверь, что у меня есть право ограничивать участников.")


@router.message(Command("unlock"))
async def cmd_unlock(message: types.Message, bot: Bot, db, config):
    if not await _allowed(message, bot, db, config):
        return
    chat_id = message.chat.id
    state = await db.get_chat_lock(chat_id)
    if not state or not state.get("locked"):
        return await _say(message, "Группа уже открыта.")
    settings = load_schedule_settings(config)
    guard = await db.get_guard_settings(chat_id)
    try:
        await unlock_group(bot, db, chat_id, morning_dir=settings["morning_music_dir"],
                           repeat_days=settings["repeat_days"], now=datetime.now(settings["timezone"]),
                           send_music=guard["schedule_music_enabled"])
    except TelegramAPIError:
        logger.warning("Не удалось открыть группу %s", chat_id, exc_info=True)
        return await _say(message, "Не смог открыть группу. Проверь мои права в группе.")


@router.message(Command("allowlink"))
async def cmd_allowlink(message: types.Message, command: CommandObject, bot: Bot, db, config):
    if not await _allowed(message, bot, db, config, owner=True):
        return
    args = (command.args or "").strip().split()
    if not args:
        return await _say(message, "Использование: /allowlink example.com — разрешить ссылки на домен и все его поддомены.")
    domain = normalize_domain(args[0])
    if domain is None:
        return await _say(message, f"Не похоже на домен: {args[0]}. Пример: /allowlink example.com")
    added = await db.add_allowed_domain(message.chat.id, domain, added_by=message.from_user.id)
    if added:
        return await _say(message, f"✅ Домен {domain} добавлен в белый список ссылок этой группы. Разрешены ссылки на него и его поддомены.")
    await _say(message, f"Домен {domain} уже есть в белом списке ссылок.")


@router.message(Command("unallowlink"))
async def cmd_unallowlink(message: types.Message, command: CommandObject, bot: Bot, db, config):
    if not await _allowed(message, bot, db, config, owner=True):
        return
    args = (command.args or "").strip().split()
    if not args:
        return await _say(message, "Использование: /unallowlink example.com — убрать домен из белого списка.")
    domain = normalize_domain(args[0])
    if domain is None:
        return await _say(message, f"Не похоже на домен: {args[0]}. Пример: /unallowlink example.com")
    if await db.remove_allowed_domain(message.chat.id, domain):
        return await _say(message, f"✅ Домен {domain} убран из белого списка ссылок этой группы.")
    await _say(message, f"Домена {domain} нет в белом списке ссылок этой группы.")


@router.message(Command("linkdomains"))
async def cmd_linkdomains(message: types.Message, bot: Bot, db, config):
    if not await _allowed(message, bot, db, config, owner=True):
        return
    domains = await db.get_allowed_domains(message.chat.id)
    if not domains:
        return await _say(message, "Белый список доменов для ссылок этой группы пуст.")
    await _say(message, "Разрешённые домены ссылок (включая поддомены):\n" +
                 "\n".join(f"• {domain}" for domain in domains))


@router.message(Command("settings"))
async def cmd_settings(message: types.Message, command: CommandObject, bot: Bot, db, config):
    if not await _allowed(message, bot, db, config, owner=True):
        return
    chat_id = message.chat.id
    raw = (command.args or "").strip()
    parts = raw.split(maxsplit=1)
    sub = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""
    allowed = await db.get_reposts_allowed(chat_id)
    white = await db.get_repost_sources(chat_id, "white")
    black = await db.get_repost_sources(chat_id, "black")
    guard = await db.get_guard_settings(chat_id)
    if not sub:
        return await _say(
            message,
            f"⚙️ Настройки этой группы\n\n"
            f"Репосты: {'✅ разрешены' if allowed else '⛔ запрещены'}\n"
            f"Белый список репостов: {len(white)}\nЧёрный список репостов: {len(black)}\n"
            f"Добавление пользователей: {'⛔ запрещено' if guard['block_add_users'] else '✅ разрешено'}\n"
            f"Добавление ботов: {'⛔ запрещено' if guard['block_add_bots'] else '✅ разрешено'}\n"
            f"Ночная блокировка: {'✅ включена' if guard['night_lock_enabled'] else '⛔ выключена'}\n"
            f"Песни: {'✅ включены' if guard['schedule_music_enabled'] else '⛔ выключены'}\n"
            f"Предупреждения: лимит {guard['warn_limit']}, срок {guard['warn_ttl_months']} мес.\n"
            f"Предупреждать за мат: {'✅ да' if guard['profanity_warn'] else '⛔ нет'}\n"
            f"Запрещённые слова (regex): {guard['forbidden_pattern'] or 'не заданы'}\n\n"
            "Команды владельца:\n"
            "/settings reposts on|off — разрешить/запретить репосты\n"
            "/settings allow @user|@channel|ID — добавить в белый список\n"
            "/settings block @user|@channel|ID — добавить в чёрный список\n"
            "/settings unallow @user|@channel|ID — убрать из белого списка\n"
            "/settings unblock @user|@channel|ID — убрать из чёрного списка\n"
            "/settings white — белый список\n"
            "/settings black — чёрный список\n\n"
            "/settings nightlock on|off — закрывать и открывать чат по расписанию\n"
            "/settings music on|off — высылать песни (ночью, утром, в праздники и при /lock, /unlock)\n"
            "/settings addusers on|off — разрешить/запретить добавлять пользователей "
            "(on — можно, off — запрещено; стража не ограничена)\n"
            "/settings addbots on|off — разрешить/запретить добавлять ботов "
            "(on — можно, off — запрещено; стража не ограничена)\n"
            "/settings warnlimit N — лимит действующих предупреждений (сейчас "
            f"{guard['warn_limit']})\n"
            "/settings warnexpire N — срок действия предупреждения в месяцах (сейчас "
            f"{guard['warn_ttl_months']})\n"
            "/settings profanity on|off — выдавать предупреждение за мат\n"
            "/settings stopwords <regex>|off — запрещённые слова регулярным выражением\n\n"
            "Вместо @username или ID можно ответить командой на пересланное сообщение источника. "
            "Белый список разрешает источник даже при запрете репостов, чёрный — запрещает даже при разрешении."
        )
    if sub in {"reposts", "repost"}:
        if rest.lower() in {"on", "вкл", "включить", "да", "1"}:
            await db.set_reposts_allowed(chat_id, True)
            return await _say(message, "✅ Репосты в этой группе разрешены (чёрный список продолжает действовать).")
        if rest.lower() in {"off", "выкл", "выключить", "нет", "0"}:
            await db.set_reposts_allowed(chat_id, False)
            return await _say(message, "⛔ Репосты в этой группе запрещены (белый список продолжает действовать).")
        return await _say(message, "Использование: /settings reposts on|off")
    if sub in {"nightlock", "night"}:
        value = _on_off(rest)
        if value is None:
            return await _say(message, "Использование: /settings nightlock on|off")
        await db.update_guard_settings(chat_id, night_lock_enabled=value)
        return await _say(
            message,
            "✅ Ночная блокировка включена: чат будет закрываться и открываться по расписанию."
            if value else "✅ Ночная блокировка выключена: расписание не меняет права чата.",
        )
    if sub in {"music", "songs"}:
        value = _on_off(rest)
        if value is None:
            return await _say(message, "Использование: /settings music on|off")
        await db.update_guard_settings(chat_id, schedule_music_enabled=value)
        return await _say(
            message,
            "✅ Песни включены (ночью, утром, в праздники и при ручном закрытии/открытии)."
            if value else "✅ Песни выключены.",
        )
    if sub in {"addusers", "addbots"}:
        value = _on_off(rest)
        if value is None:
            return await _say(message, f"Использование: /settings {sub} on|off")
        key = "block_add_users" if sub == "addusers" else "block_add_bots"
        await db.update_guard_settings(chat_id, **{key: not value})
        what = "пользователей" if sub == "addusers" else "ботов"
        if value:
            return await _say(message, f"✅ Добавлять {what} в этот чат снова разрешено.")
        return await _say(
            message,
            f"⛔ Добавлять {what} в этот чат запрещено. На стражу запрет не действует; "
            "нарушителя ждёт предупреждение, а добавленного — бан.",
        )
    if sub == "warnlimit":
        try:
            limit = int(rest)
        except ValueError:
            limit = 0
        if not 1 <= limit <= 20:
            return await _say(message, "Использование: /settings warnlimit N, где N от 1 до 20.")
        await db.update_guard_settings(chat_id, warn_limit=limit)
        return await _say(message, f"✅ Лимит предупреждений: {limit}. На этом числе предупреждение становится финальным.")
    if sub == "warnexpire":
        try:
            months = int(rest)
        except ValueError:
            months = 0
        if not 1 <= months <= 24:
            return await _say(message, "Использование: /settings warnexpire N, где N — месяцев от 1 до 24.")
        await db.update_guard_settings(chat_id, warn_ttl_months=months)
        return await _say(message, f"✅ Предупреждения действуют {months} мес. с момента выдачи.")
    if sub == "profanity":
        value = _on_off(rest)
        if value is None:
            return await _say(message, "Использование: /settings profanity on|off")
        await db.update_guard_settings(chat_id, profanity_warn=value)
        return await _say(message, "✅ За матерщину теперь ставится предупреждение." if value
                          else "✅ За матерщину предупреждения больше не ставится (сообщение всё равно удаляется).")
    if sub == "stopwords":
        if not rest:
            return await _say(message, "Использование: /settings stopwords <regex> или /settings stopwords off")
        if rest.lower() in {"off", "выкл", "нет", "0", "очистить"}:
            await db.update_guard_settings(chat_id, forbidden_pattern=None)
            return await _say(message, "✅ Список запрещённых слов очищен.")
        if len(rest) > 1000:
            return await _say(message, "Слишком длинное выражение: максимум 1000 символов.")
        try:
            re.compile(rest, re.IGNORECASE)
        except re.error as error:
            return await _say(message, f"Некорректное регулярное выражение: {error}")
        await db.update_guard_settings(chat_id, forbidden_pattern=rest)
        return await _say(
            message,
            "✅ Запрещённые слова заданы. Совпадение проверяется без учёта регистра; "
            "за нарушение будет предупреждение.",
        )
    if sub in {"white", "black"}:
        rows = white if sub == "white" else black
        title = "Белый список репостов" if sub == "white" else "Чёрный список репостов"
        if not rows:
            return await _say(message, f"{title}: пуст.")
        text = title + ":\n" + "\n".join("• " + format_source(src) for src in rows)
        return await _say(message, text[:4096])
    if sub in {"allow", "block", "unallow", "unblock"}:
        raw_ref = rest.split()[0] if rest else None
        source, error = await resolve_repost_source(bot, db, chat_id, raw_ref, message.reply_to_message)
        if error or not source or source.get("source_id") is None:
            return await _say(message, error or "Не удалось определить источник.")
        source_id = source["source_id"]
        current = await db.get_repost_list_type(chat_id, source_id)
        label = format_source(source)
        if sub == "allow":
            if current == "white":
                return await _say(message, f"{label} уже в белом списке репостов.")
            await db.set_repost_source(chat_id, source_id, source["source_type"], source.get("title"),
                                       source.get("username"), "white", message.from_user.id)
            moved = " Перенёс из чёрного списка." if current == "black" else ""
            return await _say(message, f"✅ {label} добавлен в белый список репостов.{moved}")
        if sub == "block":
            if current == "black":
                return await _say(message, f"{label} уже в чёрном списке репостов.")
            await db.set_repost_source(chat_id, source_id, source["source_type"], source.get("title"),
                                       source.get("username"), "black", message.from_user.id)
            moved = " Перенёс из белого списка." if current == "white" else ""
            return await _say(message, f"⛔ {label} добавлен в чёрный список репостов.{moved}")
        if sub == "unallow":
            if current != "white":
                return await _say(message, f"{label} нет в белом списке репостов.")
            await db.remove_repost_source(chat_id, source_id)
            return await _say(message, f"✅ {label} убран из белого списка репостов.")
        if current != "black":
            return await _say(message, f"{label} нет в чёрном списке репостов.")
        await db.remove_repost_source(chat_id, source_id)
        return await _say(message, f"✅ {label} убран из чёрного списка репостов.")
    return await _say(message, "Неизвестная подкоманда. Напиши /settings без аргументов, чтобы увидеть справку.")


LOG_SECTIONS = {"join": "Заявки", "moderation": "Решения стражи", "mute": "Ограничения переписки"}
ACTIONS = {
    "WARN": "предупреждение", "MUTE": "ограничение переписки", "BAN": "блокировка",
    "KICK": "удаление из группы", "WHITELIST_PROMOTE2": "назначение L2", "WHITELIST_REMOVE": "снятие L2",
    "APPROVED": "вход разрешён", "REJECTED": "заявка отклонена", "PENDING": "заявка на проверке",
    "REJECTED_AND_BANNED": "заявка отклонена с удалением", "LINK_BLOCK": "ссылка скрыта",
    "PROFANITY": "брань", "SPAM": "повтор сообщений", "FREQUENCY": "слишком частые сообщения",
    "REPOST_BLOCK": "репост удалён", "FORBIDDEN_WORD": "запрещённые слова",
    "UNWARN": "снятие предупреждения", "INVITE_BLOCK": "запрет добавления",
}


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _fit_log_lines(heading: str, lines: list[str]) -> str:
    """Набрать максимум целых строк в пределах 4095 символов Telegram."""
    text = heading
    omitted = False
    for line in lines:
        candidate = text + "\n" + line
        if _utf16_len(candidate) <= LOG_CHAR_LIMIT:
            text = candidate
        else:
            omitted = True
    if omitted:
        note = "\n… Часть записей не поместилась."
        if _utf16_len(text + note) <= LOG_CHAR_LIMIT:
            text += note
    return text


def _log_time(value: str) -> str:
    try:
        return datetime.fromisoformat(value).strftime("%d.%m.%Y %H:%M")
    except (TypeError, ValueError):
        return str(value)


def _log_date(value: str) -> str:
    try:
        return datetime.fromisoformat(value).strftime("%d.%m.%Y")
    except (TypeError, ValueError):
        return str(value)


def _log_user_label(row) -> str:
    first = (row["user_first_name"] or "").strip()
    last = (row["user_last_name"] or "").strip()
    name = " ".join(part for part in (first, last) if part)
    username = row["user_known_username"] or row["username"]
    username = username.lstrip("@") if username else ""
    if name and username:
        return f"{name} (@{username}) — ID {row['user_id']}"
    if name:
        return f"{name} — ID {row['user_id']}"
    if username:
        return f"@{username} — ID {row['user_id']}"
    return f"ID {row['user_id']}"


@router.message(Command("logs"))
async def cmd_logs(message: types.Message, command: CommandObject, bot: Bot, db, config):
    if not await _allowed(message, bot, db, config):
        return
    args = (command.args or "").split()
    section = args[0].lower() if args else "all"
    days_text = args[1] if len(args) >= 2 else str(DEFAULT_LOG_DAYS)
    if (len(args) > 2 or section not in {"all", *LOG_SECTIONS}
            or not days_text.isascii() or not days_text.isdecimal()
            or not 1 <= int(days_text) <= MAX_LOG_DAYS):
        return await _say_ephemeral(
            message, bot,
            f"Напиши /logs [all|join|moderation|mute] [дней]. "
            f"Дней — от 1 до {MAX_LOG_DAYS}, по умолчанию {DEFAULT_LOG_DAYS}. "
            "Например: /logs join 7.",
        )
    days = int(days_text)
    chat_id = message.chat.id
    sections = LOG_SECTIONS if section == "all" else [section]
    since = (datetime.now(MSK) - timedelta(days=days)).isoformat(timespec="microseconds")
    entries = []
    for key in sections:
        if key == "join":
            rows = await db.get_join_logs_since(chat_id, since)
        elif key == "moderation":
            rows = await db.get_moderation_logs_since(chat_id, since)
        else:
            rows = await db.get_mute_log_since(chat_id, since)
        for row in rows:
            entries.append((row["created_at"], row["id"], key, row))
    entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
    if not entries:
        return await _say_ephemeral(message, bot, f"Журнал этой группы за последние {days} дн. пуст.")
    lines = []
    for _, _, key, row in entries:
        action = "MUTE" if key == "mute" else row["action"]
        label = ACTIONS.get(str(action).upper(), action)
        reason = " ".join(str(row["reason"] or "").splitlines()).strip()
        reason_text = f" — {reason}" if reason else ""
        lines.append(
            f"• {_log_time(row['created_at'])} · "
            f"{_log_user_label(row)}: {label}{reason_text}"
        )
    await _say_ephemeral(
        message, bot,
        _fit_log_lines(f"Журнал этой группы за последние {days} дн.:", lines),
    )


HELP_TEXT = (
    "Я Бен-Ами, начальник стражи Соломона. Вот что ты можешь поручить мне в группе.\n\n"
    "/refresh — сверить список администраторов с Telegram\n"
    "/blacklist ID [режим] [причина] — отклонять заявки участника. reject_and_ban ещё и удаляет его из группы; reject только отклоняет заявки.\n"
    "/removeblacklist ID — убрать из чёрного списка\n"
    "/whitelist — показать белый список\n\n"
    "/warn ID причина — предупредить участника\n"
    "/unwarn ID — снять одно самое старое предупреждение\n"
    "/mute ID [срок] [причина] — ограничить переписку. Например, 15m, 1h или 1d; без срока — бессрочно.\n"
    "/kick ID [причина] — удалить без постоянной блокировки\n"
    "/ban ID [причина] — заблокировать\n"
    "/lock — закрыть группу для обычных участников\n"
    "/unlock — открыть группу обратно\n"
    "В ответе на сообщение участника не указывай ID. Можно указать @имя — я поищу его среди известных участников и администраторов этой группы или запрошу в Telegram.\n\n"
    "/rules — прочесть правила группы\n"
    "/whoami — показать свою карточку в этой группе\n"
    "/whois ID — показать карточку участника (только стража)\n"
    "/logs [all|join|moderation|mute] [дней] — эфемерный журнал за период (по умолчанию 7 дней, до 30; не длиннее 4095 символов)\n"
    "/help — получить эту памятку в личку\n\n"
    "Если ты владелец группы:\n"
    "/promote2 ID — сделать администратором группы (удалять сообщения и ограничивать участников) и открыть команды стражи\n"
    "/removepromote2 ID — снять L2 и выданные ботом права администратора\n"
    "/allowlink example.com — разрешить ссылки на домен и все его поддомены\n"
    "/unallowlink example.com — убрать домен из белого списка ссылок\n"
    "/linkdomains — показать разрешённые домены\n"
    "/settings — настройки репостов, расписания, приглашений и предупреждений (владелец)\n"
    "/editrules — изменить правила этой группы\n\n"
    "Только для владельца бота:\n"
    "/chats — список чатов, где я работаю или не могу работать, с причинами\n"
    "/allowchat ID — добавить чат из списка в разрешённые"
)


@router.message(Command("help"))
async def cmd_help(message: types.Message, bot: Bot, db, config):
    if not await _allowed(message, bot, db, config):
        return
    try:
        await bot.send_message(message.from_user.id, HELP_TEXT, parse_mode=None)
    except TelegramAPIError:
        await _say(message, "Не могу написать тебе в личку. Открой диалог со мной, нажми «Старт» и повтори /help здесь.")
    else:
        await _say(message, "Отправил тебе памятку стражи в личку.")


def _keys(*buttons):
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=text) for text in buttons]],
                               resize_keyboard=True, selective=True)


async def _editor_reply(message: types.Message, text: str, *buttons):
    markup = _keys(*buttons) if buttons else ReplyKeyboardRemove(selective=True)
    return await message.reply(text, parse_mode=None, reply_markup=markup)


def _key(message: types.Message):
    return (message.chat.id, message.from_user.id) if message.from_user and not message.sender_chat else None


def _editing(message: types.Message, *, confirm: bool):
    key = _key(message)
    return (key in editing_users and bool(message.text) and not message.text.startswith("/")
            and (editing_users[key] is not None) == confirm)


@router.message(Command("editrules"))
async def cmd_editrules(message: types.Message, bot: Bot, db, config):
    if not await _allowed(message, bot, db, config, owner=True):
        return
    current = await db.get_rules(message.chat.id)
    if current:
        sent = await _say(message, current)
        delete_later(bot, message.chat.id, sent.message_id)
    await _editor_reply(message, "Выше — нынешние правила. Пришли новый текст одним сообщением или нажми «Отмена»." if current
                        else "Правила ещё не записаны. Пришли текст одним сообщением или нажми «Отмена».", CANCEL)
    editing_users[_key(message)] = None


@router.message(F.text, lambda m: _editing(m, confirm=False))
async def handle_editrules_text(message: types.Message, bot: Bot, db, config):
    key = _key(message)
    if not await _allowed(message, bot, db, config, owner=True):
        editing_users.pop(key, None)
        return
    if key not in editing_users or editing_users[key] is not None:
        return
    text = message.text.strip()
    if text == CANCEL:
        editing_users.pop(key)
        return await _editor_reply(message, "Оставил правила без изменений.")
    if not text or text == SAVE:
        return await _editor_reply(message, "Сначала пришли сам текст правил. Если передумал, нажми «Отмена».", CANCEL)
    editing_users[key] = text
    preview = text[:500] + ("…" if len(text) > 500 else "")
    await _editor_reply(message, f"Вот начало записи:\n\n{preview}\n\nСохранить присланный текст целиком?", SAVE, CANCEL)


@router.message(F.text, lambda m: _editing(m, confirm=True))
async def handle_editrules_confirm(message: types.Message, bot: Bot, db, config):
    key = _key(message)
    if not await _allowed(message, bot, db, config, owner=True):
        editing_users.pop(key, None)
        return
    pending = editing_users.get(key)
    if pending is None:
        return
    if message.text == CANCEL:
        editing_users.pop(key)
        return await _editor_reply(message, "Оставил правила без изменений.")
    if message.text != SAVE:
        return await _editor_reply(message, "Черновик готов. Выбери «Сохранить правила» или «Отмена».", SAVE, CANCEL)
    await db.set_rules(pending, chat_id=message.chat.id)
    if editing_users.get(key) == pending:
        editing_users.pop(key)
    await _editor_reply(message, "Записал новые правила этой группы. Их можно прочесть по /rules.")
