"""Заявки в чаты Соломона. Незавершённые проверки живут в одном процессе."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from html import escape
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

import aiohttp
from aiogram import Bot, F, Router, types
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Filter

logger = logging.getLogger(__name__)
router = Router()

MAX_ATTEMPTS = 3
CORRECT_ANSWER = "Крым Россия"
CHECK_TIMEOUT_MINUTES = 10
CHECK_TIMEOUT_SECONDS = CHECK_TIMEOUT_MINUTES * 60
BUTTON = "benami:rules:"
CLOSED = "Эта кнопка уже не действует. Если заявка всё ещё ждёт решения, отзови её и подай новую."


@dataclass(eq=False)
class Check:
    chat_id: int             # Группа, в которую просят вступить (БД и решения).
    dm_id: int               # ChatJoinRequest.user_chat_id, только для лички.
    user: types.User
    title: str
    phase: str = "button"
    attempts: int = 0
    button_id: int | None = None
    prompt_id: int | None = None
    messages: list[int] = field(default_factory=list)
    deadline: float = 0
    task: asyncio.Task | None = None

    @property
    def key(self):
        return self.chat_id, self.user.id


active_checks: dict[tuple[int, int], Check] = {}
# Удерживаем блокировку с начала решения до конца сетевых вызовов; разные
# заявки не ждут друг друга. Не копим замки для закончившихся заявок.
_locks: WeakValueDictionary = WeakValueDictionary()


def _lock(key):
    return _locks.setdefault(key, asyncio.Lock())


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
                    data = await response.json()
                    if isinstance(data, dict) and isinstance(data.get("blacklisted"), bool):
                        return data["blacklisted"]
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        pass
    logger.warning("CAS не дал однозначного ответа для user=%s", user_id)
    return None


async def _decline(check: Check, bot: Bot, db, reason: str, *, kick: bool = False):
    await bot.decline_chat_join_request(chat_id=check.chat_id, user_id=check.user.id)
    status = "REJECTED"
    if kick:
        # Историческое поведение: кик, не бессрочный Telegram-бан.
        await bot.ban_chat_member(chat_id=check.chat_id, user_id=check.user.id)
        await bot.unban_chat_member(chat_id=check.chat_id, user_id=check.user.id, only_if_banned=True)
        status = "REJECTED_AND_BANNED"
    await db.log_join(check.user.id, check.user.username, status, reason, bot.id, chat_id=check.chat_id)


async def _greet(check: Check, bot: Bot, *, guard: bool = False, telegram_admin: bool = False):
    mention = f'<a href="tg://user?id={check.user.id}">{escape(check.user.first_name)}</a>'
    text = f"Добро пожаловать, {mention}!"
    if guard and telegram_admin:
        text += " Ты в страже этого чата и администратор группы: можешь удалять сообщения и ограничивать участников. Мои команды для стражи — /help."
    elif guard:
        text += " Ты в страже этого чата. Мои команды для стражи — /help."
    else:
        text += " Я Бен-Ами. Проходи, здесь тебе рады."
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


async def _remove_message(bot: Bot, dm_id: int, message_id: int) -> bool:
    try:
        await bot.delete_message(chat_id=dm_id, message_id=message_id)
        return True
    except Exception:
        logger.warning("Не смог удалить сообщение проверки chat=%s message=%s", dm_id, message_id,
                       exc_info=True)
        return False


async def _discard(check: Check, bot: Bot):
    """Под замком заявки. Правильный ответ никогда не входит в messages."""
    if active_checks.get(check.key) is check:
        del active_checks[check.key]
    if check.task and check.task is not asyncio.current_task():
        check.task.cancel()
    for message_id in check.messages:
        await _remove_message(bot, check.dm_id, message_id)
    check.messages.clear()


async def _reject_check(check: Check, bot: Bot, db, reason: str, *, kick: bool = False):
    try:
        await _decline(check, bot, db, reason, kick=kick)
        await db.reset_attempts(check.user.id, chat_id=check.chat_id)
    finally:
        await _discard(check, bot)


async def _expire(check: Check, bot: Bot, db):
    reason = "Не открыты правила за 10 минут" if check.phase == "button" else "Нет верного ответа за 10 минут"
    await _reject_check(check, bot, db, reason)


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


@router.chat_join_request()
async def handle_join_request(event: types.ChatJoinRequest, bot: Bot, db, config):
    if event.chat.id not in config.get("chats", []):
        return
    check = Check(event.chat.id, event.user_chat_id, event.from_user, event.chat.title or str(event.chat.id))
    user = check.user
    async with _lock(check.key):
        old = active_checks.get(check.key)
        if old:
            await _discard(old, bot)
        mode = await db.is_blacklisted(user.id, check.chat_id)
        if mode in ("reject", "reject_and_ban"):
            await _decline(check, bot, db, f"Чёрный список ({mode})", kick=mode == "reject_and_ban")
            return
        cas = config.get("cas") or {}
        if cas.get("enabled"):
            flagged = await _check_cas_blacklist(user.id, cas.get("api_key", ""), cas.get("url", ""))
            if flagged is None:
                try:
                    await bot.send_message(check.dm_id, f"Я пока не смог проверить заявку в «{check.title}». "
                                           "Подай её ещё раз чуть позже.", parse_mode=None)
                except Exception:
                    logger.warning("Не смог предупредить о недоступности CAS: %s", check.key, exc_info=True)
                await _decline(check, bot, db, "CAS недоступен; можно подать заявку снова")
                return
            if flagged:
                await _decline(check, bot, db, "Чёрный список CAS", kick=True)
                return
        level = await db.is_whitelisted(user.id, check.chat_id)
        if level in (2, 1):
            await bot.approve_chat_join_request(chat_id=check.chat_id, user_id=user.id)
            await db.log_join(user.id, user.username, "APPROVED", f"Авто (whitelist L{level})",
                              bot.id, chat_id=check.chat_id)
            guard = level == 2 and await db.add_to_admins(user.id, user.username, chat_id=check.chat_id)
            telegram_admin = guard and await _grant_l2_admin(check, bot, db, user)
            await _greet(check, bot, guard=guard, telegram_admin=telegram_admin)
            return

        await db.reset_attempts(user.id, chat_id=check.chat_id)
        keyboard = types.InlineKeyboardMarkup(inline_keyboard=[[
            types.InlineKeyboardButton(text="Открыть правила", callback_data=f"{BUTTON}{check.chat_id}")
        ]])
        try:
            msg = await bot.send_message(
                check.dm_id, f"Привет, {user.first_name}! Я Бен-Ами, начальник стражи Соломона. "
                f"Вижу твою заявку в «{check.title}». У тебя {CHECK_TIMEOUT_MINUTES} минут, чтобы открыть правила кнопкой ниже.",
                parse_mode=None, reply_markup=keyboard,
            )
        except Exception:
            logger.warning("Не смог отправить кнопку в личку: %s", check.key, exc_info=True)
            await _decline(check, bot, db, "Не смог доставить проверку в личку")
            return
        check.button_id = msg.message_id
        check.messages.append(msg.message_id)
        active_checks[check.key] = check
        _arm_timer(check, bot, db)
        await db.log_join(user.id, user.username, "PENDING", "Жду, когда откроешь правила",
                          bot.id, chat_id=check.chat_id)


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
        if not check or not origin or origin.chat.id != check.dm_id:
            await callback.answer(CLOSED, show_alert=True)
            return
        if origin.message_id != check.button_id:
            await callback.answer("Это старая кнопка. Найди моё последнее сообщение для этого чата.", show_alert=True)
            return
        if asyncio.get_running_loop().time() >= check.deadline:
            try:
                await callback.answer(CLOSED, show_alert=True)
            finally:
                await _expire(check, bot, db)
            return
        if check.phase != "button":
            await callback.answer("Правила уже у тебя. Ответь на сообщение с ними.")
            return
        await callback.answer()
        rules = await db.get_rules(check.chat_id)
        question = (f"Если согласен, выбери «Ответить» у этого сообщения и напиши: {CORRECT_ANSWER}\n"
                    f"Без кавычек. У тебя {CHECK_TIMEOUT_MINUTES} минут и {MAX_ATTEMPTS} попытки. "
                    "Если ошибёшься, ответь на это же сообщение ещё раз.")
        body = f"Правила чата «{check.title}»:\n\n{rules}\n\n"
        # Длинные правила не ломают лимит Telegram. Вопрос целиком в последней части.
        try:
            while len(body) + len(question) > 2000:
                msg = await bot.send_message(check.dm_id, body[:2000], parse_mode=None)
                check.messages.append(msg.message_id)
                body = body[2000:]
            msg = await bot.send_message(check.dm_id, body + question, parse_mode=None,
                                         reply_markup=types.ForceReply(force_reply=True))
        except Exception:
            # Временное окно для первой переписки в Telegram короче нашего таймера.
            logger.warning("Не смог доставить правила: %s", key, exc_info=True)
            await _reject_check(check, bot, db, "Не смог доставить правила в личку")
            return
        check.messages.append(msg.message_id)
        check.prompt_id = msg.message_id
        check.phase = "answer"
        _arm_timer(check, bot, db)
        if await _remove_message(bot, check.dm_id, check.button_id):
            check.messages.remove(check.button_id)


def _matches_reply(check: Check, message: types.Message):
    reference = check.prompt_id if check.phase == "answer" else check.button_id
    return (message.chat.id == check.dm_id and message.from_user.id == check.user.id
            and message.reply_to_message.message_id == reference)


class CheckReply(Filter):
    """Только ответ конкретному сообщению стражи в личке, не команды и не весь текст."""

    async def __call__(self, message: types.Message):
        if (message.chat.type != "private" or not message.from_user or not message.reply_to_message
                or (message.text or "").startswith("/")):
            return False
        for check in active_checks.values():
            if _matches_reply(check, message):
                return {"check_key": check.key}
        return False


@router.message(CheckReply())
async def handle_rules_text(message: types.Message, bot: Bot, db, check_key: tuple[int, int]):
    async with _lock(check_key):
        check = active_checks.get(check_key)
        if not check or not _matches_reply(check, message):
            return  # Таймер или новая заявка успели взять замок раньше нас.
        correct = check.phase == "answer" and message.text == CORRECT_ANSWER
        if not correct and not await _remove_message(bot, check.dm_id, message.message_id):
            check.messages.append(message.message_id)  # Ещё одна попытка очистки при завершении.
        if asyncio.get_running_loop().time() >= check.deadline:
            await _expire(check, bot, db)
            return
        if check.phase == "button":
            return
        if not correct:
            await db.increment_attempts(check.user.id, chat_id=check.chat_id)
            check.attempts += 1
            if check.attempts >= MAX_ATTEMPTS:
                await _reject_check(check, bot, db, f"Исчерпаны попытки ({MAX_ATTEMPTS})")
            return

        user = message.from_user
        # Пока гость читал правила, стража могла запретить ему вход.
        mode = await db.is_blacklisted(user.id, check.chat_id)
        if mode in ("reject", "reject_and_ban"):
            await _reject_check(check, bot, db, f"Чёрный список ({mode})", kick=mode == "reject_and_ban")
            return
        await bot.approve_chat_join_request(chat_id=check.chat_id, user_id=user.id)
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
        await _greet(check, bot, guard=guard, telegram_admin=telegram_admin)


async def close_checks(bot: Bot):
    """Остановить таймеры и убрать проверочные сообщения, не решая заявки при выходе."""
    async def close(check):
        async with _lock(check.key):
            if active_checks.get(check.key) is check:
                await _discard(check, bot)

    checks = list(active_checks.values())
    tasks = [check.task for check in checks if check.task]
    await asyncio.gather(*(close(check) for check in checks))
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
