"""Команды стражи и автоматическая модерация управляемых групп."""

import logging
import re
import time
from collections import OrderedDict, deque
from datetime import datetime, timedelta
from html import escape
from zoneinfo import ZoneInfo

from aiogram import Bot, F, Router, types
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject

from config import is_bot_owner

from .access import is_guard
from .cleanup import delete_later
from .ephemeral import send_ephemeral
from .link_domains import clean_url, extract_urls, host_allowed, url_host
from .reposts import repost_block_reason
from .targets import resolve_username

router = Router()
logger = logging.getLogger(__name__)
MSK = ZoneInfo("Europe/Moscow")
GROUP_TYPES = {"group", "supergroup"}


def _managed(message: types.Message, config: dict) -> bool:
    return message.chat.type in GROUP_TYPES and message.chat.id in config.get("chats", [])


def _name(user: types.User) -> str:
    """Кликабельное имя участника для HTML-сообщений Telegram."""
    parts = (getattr(user, "first_name", None), getattr(user, "last_name", None))
    display = " ".join(part.strip() for part in parts if part and part.strip())
    if not display:
        display = getattr(user, "username", None) or "участник"
    return f'<a href="tg://user?id={user.id}">{escape(display, quote=False)}</a>'


def _with_reason(text: str, reason: str, *, html: bool = False) -> str:
    limit = 4096
    if not reason:
        return text if len(text) <= limit else text[:limit - 1] + "…"
    if not html:
        full = f"{text}\nПричина: {reason}"
        return full if len(full) <= limit else full[:limit - 1] + "…"
    prefix = f"{text}\nПричина: "
    budget = limit - len(prefix)
    safe_reason = escape(reason, quote=False)
    if len(safe_reason) > budget:
        # Обрезаем исходную причину до экранирования, чтобы не разорвать HTML-сущность.
        low, high = 0, len(reason)
        while low < high:
            mid = (low + high + 1) // 2
            if len(escape(reason[:mid], quote=False)) + 1 <= budget:
                low = mid
            else:
                high = mid - 1
        safe_reason = escape(reason[:low], quote=False) + "…"
    return prefix + safe_reason


async def _prepare(message: types.Message, command: CommandObject, bot: Bot, db, config):
    """Вернуть (проверенный участник, остальные аргументы) или объяснить отказ."""
    if not _managed(message, config):
        await message.answer("Здесь я не на страже. Отправь команду в группу, которую я охраняю.", parse_mode=None)
        return None
    if message.sender_chat or not message.from_user:
        await message.answer("Отправь команду от своего имени: я должен узнать стражника.", parse_mode=None)
        return None
    chat_id = message.chat.id
    if (not is_bot_owner(message.from_user.id, config)
            and not await is_guard(bot, db, chat_id, message.from_user.id)):
        await message.answer("Такой приказ я принимаю только от стражи этой группы.", parse_mode=None)
        return None

    args = (command.args or "").strip()
    reply = message.reply_to_message
    if reply:
        if reply.sender_chat or not reply.from_user:
            await message.answer("За именем чата я не вижу гостя. Отправь команду без ответа и укажи его числовой ID.", parse_mode=None)
            return None
        target_id = reply.from_user.id
    else:
        parts = args.split(maxsplit=1)
        first = parts[0] if parts else ""
        if first.startswith('@') and len(first) > 1:
            target_id = await resolve_username(bot, db, chat_id, first)
            if target_id is None:
                await message.answer("Не нашёл этого участника ни в Telegram, ни среди известных мне в группе. Ответь на его сообщение или укажи числовой ID.", parse_mode=None)
                return None
            args = parts[1] if len(parts) > 1 else ""
        elif re.fullmatch(r"[1-9][0-9]{0,15}", first):
            target_id = int(first)
            args = parts[1] if len(parts) > 1 else ""
        else:
            await message.answer("Ответь на сообщение гостя, укажи его числовой ID или @имя того, кого я уже видел в группе.", parse_mode=None)
            return None

    # В старом сообщении может остаться автор, который уже ушёл или забанен.
    # Особенно важно для /kick: уже выданный бан снимать нельзя.
    try:
        member = await bot.get_chat_member(chat_id, target_id)
    except TelegramAPIError:
        logger.warning("Не удалось проверить участника %s в чате %s", target_id, chat_id, exc_info=True)
        await message.answer("Я не смог проверить участника. Уточни его ID и мои права в группе.", parse_mode=None)
        return None
    await db.remember_user_object(member.user, chat_id)
    if member.status in {"left", "kicked"} or (member.status == "restricted" and not member.is_member):
        await message.answer("Сейчас этого гостя нет в группе. Я ничего не изменил.", parse_mode=None)
        return None
    if (member.user.is_bot or member.status in {"creator", "administrator"}
            or is_bot_owner(target_id, config) or await db.is_local_guard(target_id, chat_id)):
        await message.answer("Я не применяю эту меру к стражникам и ботам.", parse_mode=None)
        return None
    return member.user, args


async def _log(message: types.Message, db, user: types.User, action: str, reason: str, *, automatic: bool = False):
    await db.log_moderation(
        user.id, user.username, action, reason or None,
        admin_id=None if automatic else message.from_user.id,
        chat_id=message.chat.id, message_id=message.message_id,
    )


async def _kick_user(bot: Bot, chat: types.Chat, user_id: int) -> bool:
    try:
        if chat.type == "supergroup":
            # Исключение без постоянной блокировки.
            await bot.unban_chat_member(chat.id, user_id, only_if_banned=False)
        else:
            await bot.ban_chat_member(chat.id, user_id)
        return True
    except TelegramAPIError:
        logger.warning("Не удалось исключить участника %s из чата %s", user_id, chat.id, exc_info=True)
        return False


def _matches_forbidden(text: str, pattern: str | None) -> bool:
    if not text or not pattern:
        return False
    try:
        return re.search(pattern, text, re.IGNORECASE) is not None
    except re.error:
        logger.warning("Некорректное регулярное выражение запрещённых слов", exc_info=True)
        return False


async def _issue_warning(message: types.Message, bot: Bot, db, user: types.User,
                         reason: str, *, kind: str,
                         admin_user: types.User | None = None,
                         config: dict | None = None):
    """Добавить предупреждение и опубликовать его. На стражу не действует."""
    chat_id = message.chat.id
    await db.remember_user_object(user, chat_id)
    if ((config is not None and is_bot_owner(user.id, config))
            or await is_guard(bot, db, chat_id, user.id)):
        return None
    settings = await db.get_guard_settings(chat_id)
    limit = max(1, int(settings["warn_limit"]))
    await db.add_warning(
        user.id, user.username, reason or None, kind,
        admin_id=admin_user.id if admin_user else None,
        ttl_months=int(settings["warn_ttl_months"]), chat_id=chat_id,
    )
    count = await db.count_active_warnings(user.id, chat_id)
    final = count >= limit
    shown_reason = reason if len(reason) <= 700 else reason[:699] + "…"
    if admin_user is not None:
        text = (f"⚠️ {_name(user)}, страж {_name(admin_user)} считает, что это нарушение правил: "
                f"{escape(shown_reason, quote=False)}.")
    else:
        text = (f"⚠️ {_name(user)}, стража зафиксировала нарушение правил: "
                f"{escape(shown_reason, quote=False)}.")
    text += f" Действующих предупреждений: {count} из {limit}."
    if final:
        text += " Это финальное предупреждение — двери для тебя закрываются."
    try:
        await message.answer(text, parse_mode="HTML")
    except TelegramAPIError:
        logger.warning("Не удалось опубликовать предупреждение %s в чате %s",
                       user.id, chat_id, exc_info=True)
    await _log(message, db, user, "WARN", reason, automatic=admin_user is None)
    if final:
        await db.remove_l1_from_whitelist(user.id, chat_id)
        if await _kick_user(bot, message.chat, user.id):
            await _log(message, db, user, "KICK", f"Финальное предупреждение ({count}/{limit})",
                       automatic=True)
    return count, limit, final


@router.message(Command("warn"))
async def cmd_warn(message: types.Message, command: CommandObject, bot: Bot, db, config):
    target = await _prepare(message, command, bot, db, config)
    if not target:
        return
    user, reason = target
    if not reason:
        return await message.answer("Мне нужна причина. В ответе гостю напиши /warn причина, а без ответа — /warn ID причина.", parse_mode=None)
    result = await _issue_warning(message, bot, db, user, reason, kind="admin",
                                  admin_user=message.from_user, config=config)
    if result is None:
        return await message.answer("На стражу предупреждения не действуют.", parse_mode=None)
    count, limit, _ = result
    try:
        notice = (f"⚠️ Говорит Бен-Ами. Я оставил тебе предупреждение в группе "
                  f"«{message.chat.title}». Действующих предупреждений: {count} из {limit}.")
        await bot.send_message(user.id, _with_reason(notice, reason), parse_mode=None)
    except TelegramAPIError:
        # Участник не обязан открывать личку с ботом; предупреждение в группе уже доставлено.
        logger.info("Не доставлено личное предупреждение участнику %s", user.id)


@router.message(Command("unwarn"))
async def cmd_unwarn(message: types.Message, command: CommandObject, bot: Bot, db, config):
    target = await _prepare(message, command, bot, db, config)
    if not target:
        return
    user, _ = target
    chat_id = message.chat.id
    if not await db.remove_oldest_active_warning(user.id, chat_id):
        return await message.answer(
            f"У {_name(user)} нет действующих предупреждений.", parse_mode="HTML")
    count = await db.count_active_warnings(user.id, chat_id)
    limit = int((await db.get_guard_settings(chat_id))["warn_limit"])
    await _log(message, db, user, "UNWARN", None)
    await message.answer(
        f"🛡️ С {_name(user)} снято одно старое предупреждение. "
        f"Действующих предупреждений: {count} из {limit}.",
        parse_mode="HTML",
    )


def _mute_args(args: str) -> tuple[timedelta | None, str]:
    parts = args.split(maxsplit=1)
    if not parts or not re.match(r"[+\-]?\d", parts[0]):
        return None, args
    # Не превращать опечатку вроде 0m или 10s в бессрочный мут. Telegram
    # считает сроки менее 30 секунд и более 366 дней бессрочными.
    match = re.fullmatch(r"([0-9]{1,6})([mhd])", parts[0])
    if not match:
        raise ValueError("duration")
    amount, unit = match.groups()
    minutes = int(amount) * {"m": 1, "h": 60, "d": 1440}[unit]
    if not 1 <= minutes <= 365 * 1440:
        raise ValueError("duration")
    return timedelta(minutes=minutes), parts[1] if len(parts) > 1 else ""


@router.message(Command("mute"))
async def cmd_mute(message: types.Message, command: CommandObject, bot: Bot, db, config):
    target = await _prepare(message, command, bot, db, config)
    if not target:
        return
    user, args = target
    if message.chat.type != "supergroup":
        return await message.answer("Я могу ограничить отправку сообщений только в супергруппе.", parse_mode=None)
    try:
        duration, reason = _mute_args(args)
    except ValueError:
        return await message.answer("Я не разобрал срок. Укажи от минуты до 365 дней: например, 15m, 1h или 1d.", parse_mode=None)
    until = datetime.now(MSK).replace(microsecond=0) + duration if duration else None
    try:
        await bot.restrict_chat_member(
            message.chat.id, user.id, permissions=types.ChatPermissions(can_send_messages=False),
            until_date=int(until.timestamp()) if until else None,
        )
    except TelegramAPIError:
        logger.warning("Не удалось ограничить участника %s в чате %s", user.id, message.chat.id, exc_info=True)
        return await message.answer("Я не смог ограничить отправку. Проверь моё право ограничивать участников.", parse_mode=None)
    await db.log_mute(user.id, user.username, until.isoformat() if until else None, reason or None,
                      admin_id=message.from_user.id, chat_id=message.chat.id)
    await _log(message, db, user, "MUTE", reason)
    term = f"до {until:%d.%m.%Y %H:%M} МСК" if until else "до снятия ограничения"
    notice = f"🔇 {_name(user)}, побудь слушателем во дворе. Писать в группе нельзя {term}."
    await message.answer(_with_reason(notice, reason, html=True), parse_mode="HTML")


@router.message(Command("ban"))
async def cmd_ban(message: types.Message, command: CommandObject, bot: Bot, db, config):
    target = await _prepare(message, command, bot, db, config)
    if not target:
        return
    user, reason = target
    try:
        await bot.ban_chat_member(message.chat.id, user.id)
    except TelegramAPIError:
        logger.warning("Не удалось заблокировать участника %s в чате %s", user.id, message.chat.id, exc_info=True)
        return await message.answer("Не удалось закрыть ворота. Проверь моё право исключать участников.", parse_mode=None)
    await _log(message, db, user, "BAN", reason)
    if message.chat.type == "supergroup":
        text = f"🚪 {_name(user)}, я закрыл ворота. Вход в эту группу для тебя запрещён."
    else:
        text = f"🚪 {_name(user)}, я проводил тебя за ворота этой группы."
    await message.answer(_with_reason(text, reason, html=True), parse_mode="HTML")


@router.message(Command("kick"))
async def cmd_kick(message: types.Message, command: CommandObject, bot: Bot, db, config):
    target = await _prepare(message, command, bot, db, config)
    if not target:
        return
    user, reason = target
    try:
        if message.chat.type == "supergroup":
            # unbanChatMember в этом режиме исключает действующего участника
            # без запрета на повторный вход и без пары «бан → разбан».
            await bot.unban_chat_member(message.chat.id, user.id, only_if_banned=False)
        else:
            # В обычной группе banChatMember исключает без постоянного запрета.
            await bot.ban_chat_member(message.chat.id, user.id)
    except TelegramAPIError:
        logger.warning("Не удалось исключить участника %s из чата %s", user.id, message.chat.id, exc_info=True)
        return await message.answer("Я не смог исключить гостя. Проверь моё право исключать участников.", parse_mode=None)
    await _log(message, db, user, "KICK", reason)
    await message.answer(_with_reason(f"{_name(user)}, я проводил тебя за ворота. Ты можешь вернуться в группу.", reason, html=True), parse_mode="HTML")


@router.message(Command("rules"))
async def cmd_rules(message: types.Message, bot: Bot, db, config):
    if not _managed(message, config):
        return await message.answer("Отправь /rules в группе, которую я охраняю. Там я покажу её действующие правила.", parse_mode=None)
    rules = await db.get_rules(message.chat.id)
    if not rules.strip():
        return await message.answer("Свиток пока пуст. Спроси о правилах у хозяина двора.", parse_mode=None)
    for start in range(0, len(rules), 4096):
        sent = await message.answer(rules[start:start + 4096], parse_mode=None)
        delete_later(bot, message.chat.id, sent.message_id)


class _RollingLimit:
    """Независимое скользящее окно; храним только недавние пары (чат, автор)."""

    def __init__(self):
        self.recent: OrderedDict[tuple[int, int], deque[float]] = OrderedDict()

    def exceeded(self, key: tuple[int, int], now: float, window: int, limit: int) -> bool:
        if window <= 0 or limit <= 0:
            return False
        cutoff = now - window
        while self.recent and next(iter(self.recent.values()))[-1] <= cutoff:
            self.recent.popitem(last=False)
        events = self.recent.pop(key, deque())
        while events and events[0] <= cutoff:
            events.popleft()
        exceeded = len(events) >= limit
        events.append(now)
        while len(events) > limit:
            events.popleft()
        self.recent[key] = events
        return exceeded


_spam = _RollingLimit()
_frequency = _RollingLimit()


def _has_profanity(text: str, settings: dict) -> bool:
    if not settings.get("enabled"):
        return False
    pattern = settings.get("pattern")
    if pattern:
        try:
            return re.search(pattern, text, re.IGNORECASE) is not None
        except re.error:
            logger.warning("Некорректное регулярное выражение фильтра лексики", exc_info=True)
            return False
    return any(word and word.casefold() in text.casefold() for word in settings.get("words", []))


async def _has_disallowed_links(db, chat_id: int, text: str, entities) -> bool:
    urls = extract_urls(text, entities)
    if not urls:
        return False
    allowed = await db.get_allowed_domains(chat_id)
    for raw in urls:
        host = url_host(clean_url(raw))
        if host is None or not host_allowed(host, allowed):
            return True
    return False


@router.message(F.chat.type.in_(GROUP_TYPES), F.is_automatic_forward)
async def unpin_channel_post(message: types.Message, bot: Bot, config):
    """Автоматически откреплять новые записи канала в привязанном чате."""
    if message.chat.id not in config.get("chats", []):
        return
    try:
        await bot.unpin_chat_message(chat_id=message.chat.id, message_id=message.message_id)
    except TelegramAPIError:
        logger.debug("Не удалось открепить запись канала %s в чате %s",
                     message.message_id, message.chat.id, exc_info=True)


async def _moderate_message(message: types.Message, bot: Bot, db, config):
    if not _managed(message, config) or message.sender_chat or not message.from_user or message.from_user.is_bot:
        return
    text = message.text or message.caption or ""
    entities = message.entities or message.caption_entities or []
    settings = config.get("moderation", {})
    guard_settings = await db.get_guard_settings(message.chat.id)
    spam = settings.get("spam", {})
    per_minute = settings.get("frequency", {}).get("max_per_minute", 0)
    key = (message.chat.id, message.from_user.id)
    now = time.monotonic()
    # Каждый текст учитывается ровно один раз в каждом включённом окне.
    if text:
        burst = _spam.exceeded(key, now, spam.get("time_window", 0), spam.get("max_messages", 0))
        frequent = _frequency.exceeded(key, now, 60, per_minute)
    else:
        burst = frequent = False
    profanity = _has_profanity(text, settings.get("profanity", {}))
    forbidden = _matches_forbidden(text, guard_settings.get("forbidden_pattern"))
    warning_kind = None
    repost_reason = await repost_block_reason(db, message.chat.id, message)
    if repost_reason:
        action, reason, notice = (
            "REPOST_BLOCK", repost_reason,
            f"я убрал репост: {repost_reason}. Так нельзя. "
            "Если очень хочется — принеси скриншот.",
        )
    elif burst:
        action, reason, notice = "SPAM", "Превышен лимит за окно", "я убрал твоё сообщение. Не спеши, дай другим высказаться."
    elif (settings.get("links", {}).get("allow") is False
          and await _has_disallowed_links(db, message.chat.id, text, entities)):
        action, reason, notice = (
            "LINK_BLOCK", "Запрещённая ссылка",
            "я убрал твою ссылку. Здесь ссылки нельзя. "
            "Если очень хочется — принеси скриншот.",
        )
    elif profanity or forbidden:
        if profanity and guard_settings.get("profanity_warn"):
            action, reason, notice = "PROFANITY", "Недопустимая лексика", "я убрал твоё сообщение. Скажи это без брани."
            warning_kind = "profanity"
        elif forbidden:
            action, reason, notice = "FORBIDDEN_WORD", "Запрещённые слова", "я убрал твоё сообщение: здесь такие слова запрещены."
            warning_kind = "forbidden"
        else:
            action, reason, notice = "PROFANITY", "Недопустимая лексика", "я убрал твоё сообщение. Скажи это без брани."
    elif frequent:
        action, reason, notice = "FREQUENCY", f"Превышен лимит {per_minute}/мин", "я убрал твоё сообщение. Подожди минуту, прежде чем снова взять слово."
    else:
        return
    try:
        await message.delete()
    except TelegramAPIError:
        logger.warning("Не удалось удалить сообщение %s в чате %s", message.message_id, message.chat.id, exc_info=True)
        return
    await _log(message, db, message.from_user, action, reason, automatic=True)
    if warning_kind:
        warned = await _issue_warning(
            message, bot, db, message.from_user, reason, kind=warning_kind,
            admin_user=None, config=config,
        )
        if warned is not None:
            return
    # Эфемерное уведомление видит только нарушитель и бот; тему форума сохраняем.
    thread_id = message.message_thread_id if message.is_topic_message else None
    try:
        await send_ephemeral(
            bot, message.chat.id, message.from_user.id,
            f"{_name(message.from_user)}, {notice}",
            parse_mode="HTML", message_thread_id=thread_id,
        )
    except TelegramAPIError:
        logger.warning("Не удалось уведомить участника %s в чате %s",
                       message.from_user.id, message.chat.id, exc_info=True)


@router.message(F.chat.type.in_(GROUP_TYPES), F.new_chat_members)
async def added_members_restriction(message: types.Message, bot: Bot, db, config):
    """Запрет добавления и проверка новых участников открытых чатов."""
    if not _managed(message, config):
        return
    added = [member for member in (message.new_chat_members or []) if member.id != bot.id]
    if not added:
        return
    banned_ids = set()
    adder = message.from_user
    can_restrict = (
        not message.sender_chat and adder is not None and not adder.is_bot
        and adder.id not in {member.id for member in added}
    )
    if can_restrict:
        settings = await db.get_guard_settings(message.chat.id)
        if ((settings["block_add_users"] or settings["block_add_bots"])
                and not is_bot_owner(adder.id, config)
                and not await is_guard(bot, db, message.chat.id, adder.id)):
            to_ban = []
            parts = []
            users = [member for member in added if not member.is_bot]
            bots = [member for member in added if member.is_bot]
            if settings["block_add_users"] and users:
                to_ban.extend(users)
                parts.append("новых пользователей")
            if settings["block_add_bots"] and bots:
                to_ban.extend(bots)
                parts.append("ботов")
            if to_ban:
                banned_ids = {member.id for member in to_ban}
                for member in to_ban:
                    try:
                        await bot.ban_chat_member(message.chat.id, member.id)
                    except TelegramAPIError:
                        logger.warning("Не удалось забанить добавленного %s в чате %s",
                                       member.id, message.chat.id, exc_info=True)
                from .requests import discard_open_check, suppress_open_join
                for member in to_ban:
                    suppress_open_join(message.chat.id, member.id)
                    await discard_open_check(message.chat.id, member.id, bot)
                reason = "добавление " + " и ".join(parts) + " запрещено"
                await _log(message, db, adder, "INVITE_BLOCK", reason, automatic=True)
                await _issue_warning(message, bot, db, adder, reason, kind="invite",
                                     admin_user=None, config=config)
    remaining = [member for member in added if member.id not in banned_ids]
    if remaining:
        from .requests import handle_open_chat_members
        await handle_open_chat_members(message.chat, remaining, bot, db, config)


@router.message(F.chat.type.in_(GROUP_TYPES),
                F.forward_origin | F.forward_from | F.forward_from_chat | F.forward_sender_name)
async def forwarded_message_moderation(message: types.Message, bot: Bot, db, config):
    await _moderate_message(message, bot, db, config)


@router.message(F.chat.type.in_(GROUP_TYPES), F.text | F.caption)
async def message_moderation(message: types.Message, bot: Bot, db, config):
    await _moderate_message(message, bot, db, config)
