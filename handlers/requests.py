"""Заявки в чаты Соломона. Проверка проходит в самой группе, в памяти процесса."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from html import escape
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

import aiohttp
from aiogram import Bot, F, Router, types
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Filter

from .cleanup import delete_ephemeral_later, delete_later
from .ephemeral import send_ephemeral

logger = logging.getLogger(__name__)
router = Router()

MAX_ATTEMPTS = 3
CORRECT_ANSWER = "Крым Россия"
CHECK_TIMEOUT_MINUTES = 10
CHECK_TIMEOUT_SECONDS = CHECK_TIMEOUT_MINUTES * 60
BUTTON = "benami:rules:"
CLOSED = "Эта проверка уже закрыта."
GROUP_TYPES = {"group", "supergroup"}


@dataclass(frozen=True)
class _MsgRef:
    chat_id: int
    message_id: int = 0
    ephemeral_message_id: int | None = None
    receiver_user_id: int | None = None

    @classmethod
    def from_message(cls, message, receiver_user_id: int | None = None):
        receiver = getattr(message, "receiver_user", None)
        return cls(
            chat_id=message.chat.id,
            message_id=getattr(message, "message_id", 0) or 0,
            ephemeral_message_id=getattr(message, "ephemeral_message_id", None),
            receiver_user_id=receiver.id if receiver is not None else receiver_user_id,
        )

    @property
    def key(self):
        if self.ephemeral_message_id is not None:
            return self.chat_id, "e", self.ephemeral_message_id
        return self.chat_id, "m", self.message_id


@dataclass(eq=False)
class Check:
    chat_id: int
    user: types.User
    title: str
    phase: str = "button"
    attempts: int = 0
    button: _MsgRef | None = None
    messages: list[_MsgRef] = field(default_factory=list)
    deadline: float = 0
    task: asyncio.Task | None = None

    @property
    def key(self):
        return self.chat_id, self.user.id


active_checks: dict[tuple[int, int], Check] = {}
_recent_open_joins: dict[tuple[int, int], float] = {}
OPEN_JOIN_DEDUP_SECONDS = 120
# Удерживаем блокировку с начала решения до конца сетевых вызовов; разные
# заявки не ждут друг друга. Не копим замки для закончившихся заявок.
_locks: WeakValueDictionary = WeakValueDictionary()


def _lock(key):
    return _locks.setdefault(key, asyncio.Lock())


def _claim_open_join(chat_id: int, user_id: int) -> bool:
    """Не запускать вторую проверку, если пришли и message, и chat_member."""
    now = time.monotonic()
    cutoff = now - OPEN_JOIN_DEDUP_SECONDS
    for key, seen_at in list(_recent_open_joins.items()):
        if seen_at <= cutoff:
            _recent_open_joins.pop(key, None)
    key = (chat_id, user_id)
    if key in _recent_open_joins:
        return False
    _recent_open_joins[key] = now
    return True


def suppress_open_join(chat_id: int, user_id: int):
    """Пометить вступление как уже обработанное (например, участник сразу забанен)."""
    _recent_open_joins[(chat_id, user_id)] = time.monotonic()


def _mention(user: types.User) -> str:
    return f'<a href="tg://user?id={user.id}">{escape(user.first_name)}</a>'


def _cas_verdict(data) -> bool | None:
    """Разобрать ответ api.cas.chat: True — в CAS, False — чист, None — неизвестно."""
    if not isinstance(data, dict):
        return None
    if data.get("ok") is True:
        result = data.get("result")
        if isinstance(result, dict):
            offenses = result.get("offenses")
            if isinstance(offenses, int) and not isinstance(offenses, bool) and offenses <= 0:
                return False
        return True
    if data.get("ok") is False and "record not found" in str(data.get("description", "")).lower():
        return False
    return None


async def _check_cas_blacklist(user_id: int, api_key: str, url: str) -> bool | None:
    """Контракт настроенного CAS-адаптера. None — результат неизвестен."""
    if not (api_key and url):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        parsed = None
    if parsed is None or parsed.scheme != "https" or not parsed.netloc:
        # Bearer-ключ не должен уйти по незащищённому или некорректному адресу.
        logger.error("CAS-адаптер должен быть HTTPS-адресом; проверка недоступна")
        return None
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as client:
            async with client.get(url, headers={"Authorization": f"Bearer {api_key}"},
                                  params={"user_id": user_id}, allow_redirects=False) as response:
                if response.status == 200:
                    data = await response.json(content_type=None)
                    verdict = _cas_verdict(data)
                    if verdict is not None:
                        return verdict
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        pass
    logger.warning("CAS не дал однозначного ответа для user=%s", user_id)
    return None


async def _decline(check: Check, bot: Bot, db, reason: str, *, kick: bool = False):
    """Отклонить заявку до вступления в группу (чёрный список или CAS)."""
    await bot.decline_chat_join_request(chat_id=check.chat_id, user_id=check.user.id)
    status = "REJECTED"
    if kick:
        # Историческое поведение: кик, не бессрочный Telegram-бан.
        await bot.ban_chat_member(chat_id=check.chat_id, user_id=check.user.id)
        await bot.unban_chat_member(chat_id=check.chat_id, user_id=check.user.id, only_if_banned=True)
        status = "REJECTED_AND_BANNED"
    await db.log_join(check.user.id, check.user.username, status, reason, bot.id, chat_id=check.chat_id)


async def _greet(check: Check, bot: Bot, *, greeting: str = "new",
                 telegram_admin: bool = False):
    """Публичное приветствие: новичок, старый друг (L1) или младший хозяин (L2)."""
    mention = _mention(check.user)
    if greeting == "junior":
        text = f"Добро пожаловать, {mention}! Ты здесь младший хозяин."
        if telegram_admin:
            text += (" Ты в страже этого чата и администратор группы: можешь удалять сообщения "
                     "и ограничивать участников. Мои команды для стражи — /help.")
        else:
            text += " Ты в страже этого чата. Мои команды для стражи — /help."
    elif greeting == "friend":
        text = (f"Добро пожаловать, {mention}! Ты уже старый друг этого двора — "
                "проходи, тебе всегда рады.")
    else:
        text = f"Добро пожаловать, {mention}! Я Бен-Ами. Проходи, здесь тебе рады."
    await bot.send_message(check.chat_id, text, parse_mode="HTML")


async def _grant_l2_admin(check: Check, bot: Bot, db, user: types.User) -> bool:
    """Выдать L2 права администратора Telegram: удалять сообщения и ограничивать участников."""
    try:
        await bot.promote_chat_member(check.chat_id, user.id,
                                      can_delete_messages=True, can_restrict_members=True)
    except TelegramAPIError:
        logger.warning("Не удалось выдать L2 права администратора %s в чате %s",
                       user.id, check.chat_id, exc_info=True)
        return False
    await db.record_l2_admin(user.id, check.chat_id)
    return True


async def _remove_message(bot: Bot, chat_id: int, message_id: int) -> bool:
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
        return True
    except Exception:
        logger.warning("Не смог удалить сообщение проверки chat=%s message=%s", chat_id, message_id,
                       exc_info=True)
        return False


async def _remove_ref(bot: Bot, ref: _MsgRef) -> bool:
    try:
        if ref.ephemeral_message_id is not None:
            if ref.receiver_user_id is None:
                logger.warning("Не знаю получателя эфемерного сообщения проверки chat=%s message=%s",
                               ref.chat_id, ref.ephemeral_message_id)
                return False
            await bot.delete_ephemeral_message(
                chat_id=ref.chat_id, receiver_user_id=ref.receiver_user_id,
                ephemeral_message_id=ref.ephemeral_message_id,
            )
        else:
            await bot.delete_message(chat_id=ref.chat_id, message_id=ref.message_id)
        return True
    except Exception:
        logger.warning("Не смог удалить сообщение проверки chat=%s message=%s",
                       ref.chat_id,
                       ref.ephemeral_message_id if ref.ephemeral_message_id is not None else ref.message_id,
                       exc_info=True)
        return False


async def _discard(check: Check, bot: Bot):
    """Под замком заявки. Правильный ответ никогда не входит в messages."""
    if active_checks.get(check.key) is check:
        del active_checks[check.key]
    if check.task and check.task is not asyncio.current_task():
        check.task.cancel()
    for ref in list(check.messages):
        await _remove_ref(bot, ref)
    check.messages.clear()


async def _fail_check(check: Check, bot: Bot, db, reason: str):
    """Провал проверки уже принятого в группу пользователя: выдворить и записать в журнал."""
    notice = f"{_mention(check.user)}, проверка не пройдена: {escape(reason)}. Доступ в чат закрыт."
    try:
        try:
            # Сообщаем до удаления: эфемерное сообщение адресуется участнику чата.
            await send_ephemeral(bot, check.chat_id, check.user.id, notice, parse_mode="HTML")
        except Exception:
            logger.info("Не удалось сообщить о провале проверки %s", check.user.id, exc_info=True)
        try:
            await bot.ban_chat_member(check.chat_id, check.user.id)
            await bot.unban_chat_member(check.chat_id, check.user.id, only_if_banned=True)
        except TelegramAPIError:
            logger.warning("Не удалось удалить %s после провала проверки", check.user.id, exc_info=True)
        await db.reset_attempts(check.user.id, chat_id=check.chat_id)
        await db.log_join(check.user.id, check.user.username, "REJECTED", reason, bot.id, chat_id=check.chat_id)
    finally:
        await _discard(check, bot)


async def _expire(check: Check, bot: Bot, db):
    reason = ("Кнопка не нажата за 10 минут" if check.phase == "button"
              else "Контрольная фраза не получена за 10 минут")
    await _fail_check(check, bot, db, reason)


def _arm_timer(check: Check, bot: Bot, db):
    if check.task:
        check.task.cancel()
    check.deadline = asyncio.get_running_loop().time() + CHECK_TIMEOUT_SECONDS
    phase = check.phase

    async def timer():
        try:
            await asyncio.sleep(max(0, check.deadline - asyncio.get_running_loop().time()))
            async with _lock(check.key):
                if active_checks.get(check.key) is check and check.phase == phase:
                    await _expire(check, bot, db)
        except Exception:
            logger.exception("Не смог завершить проверку по таймеру: %s", check.key)

    check.task = asyncio.create_task(timer())


async def _start_check(check: Check, bot: Bot, db, *, intro: str):
    """Запустить двухфазную проверку и сохранить ссылки на её сообщения."""
    await db.reset_attempts(check.user.id, chat_id=check.chat_id)
    keyboard = types.InlineKeyboardMarkup(inline_keyboard=[[
        types.InlineKeyboardButton(text="Открыть правила", callback_data=f"{BUTTON}{check.chat_id}")
    ]])
    try:
        msg = await send_ephemeral(
            bot, check.chat_id, check.user.id,
            f"{_mention(check.user)}, {intro} "
            "Нажми кнопку ниже, чтобы прочитать правила и пройти проверку.",
            parse_mode="HTML", reply_markup=keyboard,
        )
    except TelegramAPIError:
        logger.warning("Не смог отправить кнопку проверки в чат %s пользователю %s",
                       check.chat_id, check.user.id, exc_info=True)
        await _fail_check(check, bot, db, "Не смог запустить проверку в чате")
        return
    check.button = _MsgRef.from_message(msg, receiver_user_id=check.user.id)
    check.messages.append(check.button)
    active_checks[check.key] = check
    _arm_timer(check, bot, db)


async def _remove_open_member(check: Check, chat: types.Chat, bot: Bot, db,
                              reason: str, *, mode: str = "reject"):
    """Убрать уже вступившего пользователя, не прошедшего чёрный список/CAS."""
    try:
        if chat.type == "supergroup":
            await bot.unban_chat_member(check.chat_id, check.user.id, only_if_banned=False)
        else:
            await bot.ban_chat_member(check.chat_id, check.user.id)
    except TelegramAPIError:
        logger.warning("Не удалось удалить %s из открытого чата %s",
                       check.user.id, check.chat_id, exc_info=True)
    status = "REJECTED_AND_BANNED" if mode == "reject_and_ban" else "REJECTED"
    await db.log_join(check.user.id, check.user.username, status, reason, bot.id,
                      chat_id=check.chat_id)


async def _handle_open_chat_member(chat: types.Chat, user: types.User,
                                   bot: Bot, db, config):
    chat_id = chat.id
    await db.remember_user_object(user, chat_id)
    check = Check(chat_id, user, chat.title or str(chat_id))
    async with _lock(check.key):
        old = active_checks.get(check.key)
        if old:
            await _discard(old, bot)
        mode = await db.is_blacklisted(user.id, chat_id)
        if mode in ("reject", "reject_and_ban"):
            await _remove_open_member(check, chat, bot, db,
                                      f"Чёрный список ({mode})", mode=mode)
            return
        cas = config.get("cas") or {}
        if cas.get("enabled"):
            flagged = await _check_cas_blacklist(
                user.id, cas.get("api_key", ""), cas.get("url", ""),
            )
            if flagged is None:
                await _remove_open_member(check, chat, bot, db,
                                          "CAS недоступен; проверка не пройдена")
                return
            if flagged:
                await _remove_open_member(check, chat, bot, db,
                                          "Чёрный список CAS", mode="reject_and_ban")
                return
        level = await db.is_whitelisted(user.id, chat_id)
        if level in (1, 2):
            await db.log_join(user.id, user.username, "APPROVED",
                              f"Авто (whitelist L{level}, вступил сам)", bot.id,
                              chat_id=chat_id)
            guard = level == 2 and await db.add_to_admins(user.id, user.username, chat_id=chat_id)
            telegram_admin = guard and await _grant_l2_admin(check, bot, db, user)
            await _greet(check, bot, greeting="junior" if level == 2 else "friend",
                         telegram_admin=telegram_admin)
            return
        await db.log_join(user.id, user.username, "PENDING", "Вступил сам; проверка в чате",
                          bot.id, chat_id=chat_id)
        await _start_check(
            check, bot, db,
            intro=f"добро пожаловать в «{escape(check.title)}»! Я Бен-Ами, начальник стражи.",
        )


async def handle_open_chat_members(chat: types.Chat, members: list[types.User],
                                   bot: Bot, db, config):
    """Провести новых участников открытого чата через ту же проверку, что и заявки."""
    for member in members:
        await handle_open_chat_join(chat, member, bot, db, config)


async def handle_open_chat_join(chat: types.Chat, user: types.User,
                                bot: Bot, db, config):
    """Проверить одного нового участника открытого чата (без дублей)."""
    if chat.type not in GROUP_TYPES or chat.id not in config.get("chats", []):
        return
    if user.is_bot or user.id == bot.id:
        return
    if not _claim_open_join(chat.id, user.id):
        return
    try:
        info = await bot.get_chat(chat.id)
        if getattr(info, "join_by_request", False):
            return
    except TelegramAPIError:
        logger.warning("Не удалось проверить тип вступления чата %s", chat.id, exc_info=True)
        return
    try:
        await _handle_open_chat_member(chat, user, bot, db, config)
    except Exception:
        logger.exception("Не удалось проверить нового участника %s в чате %s",
                         user.id, chat.id)


async def handle_chat_member_event(event: types.ChatMemberUpdated, bot: Bot, db, config):
    """Надёжный источник вступлений для админ-ботов: переход left/kicked → member."""
    new = event.new_chat_member
    old = event.old_chat_member
    new_status = str(new.status)
    old_status = str(old.status)
    new_member = (new_status in {"member", "administrator", "creator"}
                  or (new_status == "restricted" and bool(getattr(new, "is_member", False))))
    old_member = (old_status in {"member", "administrator", "creator"}
                  or (old_status == "restricted" and bool(getattr(old, "is_member", False))))
    if new_member and not old_member:
        await handle_open_chat_join(event.chat, new.user, bot, db, config)


@router.chat_member()
async def chat_member_join(event: types.ChatMemberUpdated, bot: Bot, db, config):
    await handle_chat_member_event(event, bot, db, config)


async def discard_open_check(chat_id: int, user_id: int, bot: Bot):
    """Снять активную проверку, если участника всё же забанили/убрали."""
    check = active_checks.get((chat_id, user_id))
    if check is not None:
        async with _lock(check.key):
            if active_checks.get(check.key) is check:
                await _discard(check, bot)


@router.chat_join_request()
async def handle_join_request(event: types.ChatJoinRequest, bot: Bot, db, config):
    if event.chat.id not in config.get("chats", []):
        return
    chat_id = event.chat.id
    user = event.from_user
    await db.remember_user_object(user, chat_id)
    check = Check(chat_id, user, event.chat.title or str(chat_id))
    async with _lock(check.key):
        old = active_checks.get(check.key)
        if old:
            await _discard(old, bot)
        mode = await db.is_blacklisted(user.id, chat_id)
        if mode in ("reject", "reject_and_ban"):
            await _decline(check, bot, db, f"Чёрный список ({mode})", kick=mode == "reject_and_ban")
            return
        cas = config.get("cas") or {}
        if cas.get("enabled"):
            flagged = await _check_cas_blacklist(user.id, cas.get("api_key", ""), cas.get("url", ""))
            if flagged is None:
                await _decline(check, bot, db, "CAS недоступен; можно подать заявку снова")
                return
            if flagged:
                await _decline(check, bot, db, "Чёрный список CAS", kick=True)
                return
        level = await db.is_whitelisted(user.id, chat_id)
        if level in (2, 1):
            await bot.approve_chat_join_request(chat_id=chat_id, user_id=user.id)
            await db.log_join(user.id, user.username, "APPROVED", f"Авто (whitelist L{level})",
                              bot.id, chat_id=chat_id)
            guard = level == 2 and await db.add_to_admins(user.id, user.username, chat_id=chat_id)
            telegram_admin = guard and await _grant_l2_admin(check, bot, db, user)
            await _greet(check, bot, greeting="junior" if level == 2 else "friend",
                         telegram_admin=telegram_admin)
            return

        # Не в чёрных и не в белых списках: сразу принимаем и запускаем проверку в чате.
        await bot.approve_chat_join_request(chat_id=chat_id, user_id=user.id)
        await db.log_join(user.id, user.username, "APPROVED", "Принят; проверка в чате",
                          bot.id, chat_id=chat_id)
        await _start_check(
            check, bot, db,
            intro=f"я принял тебя в «{escape(check.title)}». Я Бен-Ами, начальник стражи.",
        )


@router.callback_query(F.data.startswith(BUTTON))
async def cb_show_rules(callback: types.CallbackQuery, bot: Bot, db):
    try:
        chat_id = int(callback.data[len(BUTTON):])
    except (TypeError, ValueError):
        await callback.answer(CLOSED, show_alert=True)
        return
    key = (chat_id, callback.from_user.id)
    async with _lock(key):
        check = active_checks.get(key)
        origin = callback.message
        if not check or not origin or origin.chat.id != check.chat_id:
            await callback.answer("Эта кнопка не для тебя или проверка уже закрыта.", show_alert=True)
            return
        origin_ref = _MsgRef.from_message(origin, receiver_user_id=check.user.id)
        if check.button is None or origin_ref.key != check.button.key:
            await callback.answer(CLOSED, show_alert=True)
            return
        if asyncio.get_running_loop().time() >= check.deadline:
            try:
                await callback.answer(CLOSED, show_alert=True)
            finally:
                await _expire(check, bot, db)
            return
        if check.phase != "button":
            await callback.answer("Правила уже отправлены. Напиши контрольную фразу обычным сообщением.", show_alert=True)
            return
        await callback.answer()
        rules = await db.get_rules(check.chat_id)
        mention = _mention(check.user)
        thread_id = origin.message_thread_id if getattr(origin, "is_topic_message", False) else None
        try:
            # Правила видны только проверяемому; каждое сообщение удаляется через 5 минут.
            for start in range(0, len(rules), 2000):
                chunk = await send_ephemeral(
                    bot, check.chat_id, check.user.id, rules[start:start + 2000],
                    parse_mode=None, message_thread_id=thread_id,
                )
                if chunk.ephemeral_message_id is not None:
                    delete_ephemeral_later(bot, check.chat_id, check.user.id,
                                           chunk.ephemeral_message_id)
                else:
                    delete_later(bot, check.chat_id, chunk.message_id)
            question = (
                f"{mention}, прочти правила выше. Чтобы пройти проверку, напиши в этот чат фразу: "
                f"{CORRECT_ANSWER}\nБез кавычек. У тебя {CHECK_TIMEOUT_MINUTES} минут и {MAX_ATTEMPTS} попытки. "
                "Напиши её обычным сообщением."
            )
            prompt = await send_ephemeral(
                bot, check.chat_id, check.user.id, question,
                parse_mode="HTML", message_thread_id=thread_id,
            )
        except TelegramAPIError:
            logger.warning("Не смог отправить правила в чат: %s", key, exc_info=True)
            await _fail_check(check, bot, db, "Не смог отправить правила в чат")
            return
        check.messages.append(_MsgRef.from_message(prompt, receiver_user_id=check.user.id))
        check.phase = "answer"
        _arm_timer(check, bot, db)
        if check.button is not None:
            button = check.button
            if await _remove_ref(bot, button):
                check.messages = [ref for ref in check.messages if ref.key != button.key]
                check.button = None


async def _warn(check: Check, bot: Bot, text: str):
    try:
        await send_ephemeral(
            bot, check.chat_id, check.user.id,
            f"{_mention(check.user)}, {text}", parse_mode="HTML",
        )
    except TelegramAPIError:
        logger.info("Не удалось предупредить %s", check.user.id)


class CheckMessage(Filter):
    """Любое не-команда сообщение пользователя, пока идёт его проверка в чате."""

    async def __call__(self, message: types.Message):
        if (message.chat.type not in GROUP_TYPES or not message.from_user
                or message.from_user.is_bot):
            return False
        if message.new_chat_members:
            return False
        if message.text and message.text.startswith("/"):
            return False
        check = active_checks.get((message.chat.id, message.from_user.id))
        if check and check.phase in {"button", "answer"}:
            return {"check_key": check.key}
        return False


@router.message(CheckMessage())
async def handle_check_message(message: types.Message, bot: Bot, db, check_key: tuple[int, int]):
    async with _lock(check_key):
        check = active_checks.get(check_key)
        if not check:
            return  # Таймер или новая заявка успели взять замок раньше нас.
        if asyncio.get_running_loop().time() >= check.deadline:
            await _remove_message(bot, check.chat_id, message.message_id)
            await _expire(check, bot, db)
            return

        text = (message.text or "").strip()
        correct = check.phase == "answer" and text == CORRECT_ANSWER

        if check.phase == "button":
            await _remove_message(bot, check.chat_id, message.message_id)
            await _warn(check, bot, "Сначала нажми кнопку «Открыть правила» под сообщением стражи.")
            return

        if not correct:
            await _remove_message(bot, check.chat_id, message.message_id)
            await db.increment_attempts(check.user.id, chat_id=check.chat_id)
            check.attempts += 1
            remaining = MAX_ATTEMPTS - check.attempts
            if remaining <= 0:
                await _fail_check(check, bot, db, f"Исчерпаны попытки ({MAX_ATTEMPTS})")
                return
            warning = (f"Это неверный ответ. Напиши в чат фразу «{CORRECT_ANSWER}». "
                       f"Осталось попыток: {remaining}.")
            await _warn(check, bot, warning)
            return

        user = message.from_user
        # Пока гость проходил проверку, стража могла запретить ему вход.
        mode = await db.is_blacklisted(user.id, check.chat_id)
        if mode in ("reject", "reject_and_ban"):
            await _fail_check(check, bot, db, f"Чёрный список ({mode})")
            return
        telegram_admin = False
        try:
            await db.mark_passed(user.id, chat_id=check.chat_id)
            # Вставка L1 в БД не понижает L2, выданный за время проверки.
            await db.add_to_whitelist(user.id, user.username, level=1, added_by=bot.id, chat_id=check.chat_id)
            guard = (await db.is_whitelisted(user.id, check.chat_id) == 2
                     and await db.add_to_admins(user.id, user.username, chat_id=check.chat_id))
            if guard:
                telegram_admin = await _grant_l2_admin(check, bot, db, user)
            await db.log_join(user.id, user.username, "APPROVED", "Правила приняты", bot.id, chat_id=check.chat_id)
        finally:
            await _discard(check, bot)
        await _greet(check, bot, greeting="junior" if guard else "new",
                     telegram_admin=telegram_admin)


async def close_checks(bot: Bot):
    """Остановить таймеры и убрать проверочные сообщения, не выдворяя принятых участников."""
    async def close(check):
        async with _lock(check.key):
            if active_checks.get(check.key) is check:
                await _discard(check, bot)

    checks = list(active_checks.values())
    tasks = [check.task for check in checks if check.task]
    await asyncio.gather(*(close(check) for check in checks))
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
