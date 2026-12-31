"""Репосты: определение источника, списки источников и проверка правил."""

import logging
import re
from typing import Optional
from urllib.parse import urlsplit

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

logger = logging.getLogger(__name__)

USERNAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{2,31}")


def _user_source(user) -> dict:
    title = " ".join(
        part for part in (getattr(user, "first_name", None), getattr(user, "last_name", None)) if part
    ) or getattr(user, "username", None) or f"ID {user.id}"
    return {
        "source_id": user.id,
        "source_type": "user",
        "title": title,
        "username": getattr(user, "username", None),
    }


def _chat_source(chat) -> dict:
    return {
        "source_id": chat.id,
        "source_type": "channel",
        "title": getattr(chat, "title", None) or str(chat.id),
        "username": getattr(chat, "username", None),
    }


def extract_forward_source(message) -> Optional[dict]:
    """Вернуть источник пересланного сообщения или None, если оно не переслано."""
    origin = getattr(message, "forward_origin", None)
    if origin is not None:
        kind = getattr(origin, "type", None)
        if kind == "user":
            user = getattr(origin, "sender_user", None)
            if user is not None:
                return _user_source(user)
        elif kind == "channel":
            chat = getattr(origin, "chat", None)
            if chat is not None:
                return _chat_source(chat)
        elif kind == "chat":
            chat = getattr(origin, "sender_chat", None)
            if chat is not None:
                return _chat_source(chat)
        elif kind == "hidden_user":
            name = getattr(origin, "sender_user_name", None) or "скрытый пользователь"
            return {"source_id": None, "source_type": "hidden", "title": name, "username": None}
        return None
    chat = getattr(message, "forward_from_chat", None)
    if chat is not None:
        return _chat_source(chat)
    user = getattr(message, "forward_from", None)
    if user is not None:
        return _user_source(user)
    name = getattr(message, "forward_sender_name", None)
    if name:
        return {"source_id": None, "source_type": "hidden", "title": name, "username": None}
    return None


def format_source(source: dict) -> str:
    icon = "👤" if source.get("source_type") == "user" else "📢"
    name = source.get("title") or "без названия"
    username = source.get("username")
    if username:
        name += f" (@{username})"
    source_id = source.get("source_id")
    if source_id is not None:
        name += f" — ID {source_id}"
    return f"{icon} {name}"


async def repost_block_reason(db, chat_id: int, message) -> Optional[str]:
    """Причина блокировки репоста или None, если репост разрешён/не репост."""
    if getattr(message, "is_automatic_forward", False):
        return None
    source = extract_forward_source(message)
    if source is None:
        return None
    source_id = source.get("source_id")
    list_type = await db.get_repost_list_type(chat_id, source_id) if source_id is not None else None
    if list_type == "black":
        return "источник в чёрном списке репостов"
    if list_type == "white":
        return None
    if await db.get_reposts_allowed(chat_id):
        return None
    return "репосты в этой группе запрещены"


async def resolve_repost_source(bot: Bot, db, chat_id: int, raw_arg: Optional[str],
                                replied_message) -> tuple[Optional[dict], Optional[str]]:
    """Определить источник репоста по @username, ссылке, ID или пересланному сообщению."""
    raw = (raw_arg or "").strip()
    if not raw:
        if replied_message is not None:
            source = extract_forward_source(replied_message)
            if source is None:
                return None, "Это сообщение не переслано из канала или от пользователя."
            if source.get("source_id") is None:
                return None, "Источник скрыт — его нельзя добавить в список."
            return source, None
        return None, "Укажи @username, ссылку t.me/…, числовой ID или ответь командой на пересланное сообщение источника."
    if "t.me/" in raw or "telegram.me/" in raw:
        try:
            parts = urlsplit(raw if "://" in raw else "https://" + raw)
        except ValueError:
            parts = None
        if parts is not None and parts.netloc.lower() in {"t.me", "telegram.me"}:
            segment = parts.path.lstrip("/").split("/")[0]
            if segment == "c":
                return None, "Из этой ссылки не получается узнать ID канала. Укажи числовой ID или ответь на пересланное сообщение."
            if segment and not segment.startswith("+") and segment.lower() != "joinchat":
                raw = "@" + segment
    if raw.startswith("@"):
        name = raw[1:].strip()
        if not USERNAME_RE.fullmatch(name):
            return None, "Не похоже на username. Пример: @channel или @user."
        existing = await db.find_repost_source_by_username(chat_id, name)
        try:
            chat = await bot.get_chat("@" + name)
        except TelegramAPIError:
            known_id = await db.find_user_by_username(chat_id, "@" + name)
            if known_id is not None and known_id > 0:
                return {"source_id": known_id, "source_type": "user", "title": name,
                        "username": name}, None
            if existing is not None:
                return existing, None
            return None, f"Не нашёл @{name}. Для приватного канала или пользователя укажи числовой ID или ответь на пересланное сообщение."
        chat_type = getattr(chat, "type", None)
        username = getattr(chat, "username", None) or name
        if chat_type == "private":
            title = " ".join(
                part for part in (getattr(chat, "first_name", None), getattr(chat, "last_name", None)) if part
            ) or username
            return {"source_id": chat.id, "source_type": "user", "title": title, "username": username}, None
        return {"source_id": chat.id, "source_type": "channel",
                "title": getattr(chat, "title", None) or username, "username": username}, None
    if re.fullmatch(r"-?\d+", raw):
        source_id = int(raw)
        if source_id == 0 or abs(source_id) > 10 ** 15:
            return None, "Не похоже на корректный Telegram ID."
        source = {
            "source_id": source_id,
            "source_type": "user" if source_id > 0 else "channel",
            "title": f"ID {source_id}",
            "username": None,
        }
        try:
            chat = await bot.get_chat(source_id)
        except TelegramAPIError:
            return source, None
        if getattr(chat, "type", None) == "private":
            source["source_type"] = "user"
            source["title"] = " ".join(
                part for part in (getattr(chat, "first_name", None), getattr(chat, "last_name", None)) if part
            ) or source["title"]
            source["username"] = getattr(chat, "username", None)
        else:
            source["source_type"] = "channel"
            source["title"] = getattr(chat, "title", None) or source["title"]
            source["username"] = getattr(chat, "username", None)
        return source, None
    return None, "Не понял источник. Укажи @username, ссылку t.me/…, числовой ID или ответь на пересланное сообщение."
