"""Закрытие и открытие групп: команды, расписание и музыка с защитой от повторов."""

import asyncio
import json
import logging
import random
from datetime import date, datetime, timedelta, time
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from aiogram import Bot, types
from aiogram.exceptions import TelegramAPIError

from .production_calendar import (
    NIGHT_MESSAGE, morning_message, special_music_exclude, special_music_filename,
    special_night_message,
)

logger = logging.getLogger(__name__)

DEFAULT_TZ = "Europe/Moscow"
DEFAULT_LOCK_TIME = "00:00"
DEFAULT_UNLOCK_TIME = "07:00"
DEFAULT_REPEAT_DAYS = 7
AUDIO_SUFFIXES = {".mp3", ".m4a", ".flac", ".ogg", ".opus", ".wav", ".aac"}
SEND_FIELDS = (
    "can_send_messages", "can_send_audios", "can_send_documents", "can_send_photos",
    "can_send_videos", "can_send_video_notes", "can_send_voice_notes", "can_send_polls",
    "can_send_other_messages", "can_add_web_page_previews",
)
DEFAULT_OPEN_PERMISSIONS = {field: True for field in SEND_FIELDS}


def _parse_time(value: str) -> time:
    try:
        return datetime.strptime(str(value), "%H:%M").time()
    except ValueError as exc:
        raise ValueError(f"Неверное время {value!r}; нужен формат HH:MM") from exc


def _config_dir(config: dict) -> Path:
    config_path = config.get("_config_path")
    return Path(config_path).parent if config_path else Path.home() / ".config" / "benami-bot"


def _resolve_dir(config: dict, value: str) -> Path:
    path = Path(str(value)).expanduser()
    if not path.is_absolute():
        path = _config_dir(config) / path
    return path


def load_schedule_settings(config: dict) -> dict:
    """Прочитать настройки расписания и музыки; неверные значения дают ValueError."""
    section = config.get("schedule")
    if not isinstance(section, dict):
        section = {}
    tz_name = str(section.get("timezone") or DEFAULT_TZ)
    try:
        tz = ZoneInfo(tz_name)
    except Exception as exc:
        raise ValueError(f"Неверный часовой пояс schedule.timezone: {tz_name!r}") from exc
    lock_time = _parse_time(section.get("lock_time", DEFAULT_LOCK_TIME))
    unlock_time = _parse_time(section.get("unlock_time", DEFAULT_UNLOCK_TIME))
    if lock_time == unlock_time:
        raise ValueError("schedule.lock_time и schedule.unlock_time не должны совпадать")
    try:
        repeat_days = int(section.get("repeat_days", DEFAULT_REPEAT_DAYS))
    except (TypeError, ValueError) as exc:
        raise ValueError("schedule.repeat_days должен быть целым числом") from exc
    if repeat_days < 0:
        raise ValueError("schedule.repeat_days должен быть неотрицательным")
    return {
        "timezone": tz,
        "lock_time": lock_time,
        "unlock_time": unlock_time,
        "night_music_dir": _resolve_dir(config, section.get("night_music_dir", "night")),
        "morning_music_dir": _resolve_dir(config, section.get("morning_music_dir", "morning")),
        "special_music_dir": _resolve_dir(config, section.get("special_music_dir", "special")),
        "repeat_days": repeat_days,
    }


def _permissions_dict(permissions) -> Optional[dict]:
    if permissions is None:
        return None
    if hasattr(permissions, "model_dump"):
        data = permissions.model_dump(exclude_none=True)
    elif isinstance(permissions, dict):
        data = permissions
    else:
        return None
    fields = set(types.ChatPermissions.model_fields)
    return {key: bool(value) for key, value in data.items() if key in fields and value is not None}


async def _send_random_music(bot: Bot, db, chat_id: int, kind: str, directory: Path,
                             repeat_days: int, exclude: Optional[set[str]] = None) -> Optional[str]:
    try:
        files = sorted(
            path for path in directory.iterdir()
            if path.is_file() and not path.name.startswith(".")
            and path.suffix.lower() in AUDIO_SUFFIXES
        )
    except OSError:
        logger.warning("Папка с музыкой %s недоступна", directory)
        return None
    if exclude:
        files = [path for path in files if path.name not in exclude]
    if not files:
        logger.warning("В папке %s нет подходящих аудиофайлов", directory)
        return None
    recent = set(await db.recent_music_filenames(chat_id, kind, repeat_days)) if repeat_days > 0 else set()
    candidates = [path for path in files if path.name not in recent]
    if not candidates:
        last = await db.last_music_played(chat_id, kind)
        oldest = min(last.get(path.name, "") for path in files)
        candidates = [path for path in files if last.get(path.name, "") == oldest] or files
    choice = random.choice(candidates)
    try:
        await bot.send_audio(chat_id, audio=types.FSInputFile(str(choice)), title=choice.stem)
    except TelegramAPIError:
        logger.warning("Не удалось отправить аудио %s в чат %s", choice.name, chat_id, exc_info=True)
        return None
    await db.remember_music(chat_id, kind, choice.name)
    return choice.name


async def _send_specific_music(bot: Bot, db, chat_id: int, kind: str, directory: Path,
                               filename: str, repeat_days: int,
                               exclude: Optional[set[str]] = None) -> Optional[str]:
    path = directory / filename
    if not path.is_file():
        logger.warning("Файл %s не найден в %s; беру случайный трек", filename, directory)
        return await _send_random_music(bot, db, chat_id, kind, directory, repeat_days,
                                        exclude=exclude)
    try:
        await bot.send_audio(chat_id, audio=types.FSInputFile(str(path)), title=path.stem)
    except TelegramAPIError:
        logger.warning("Не удалось отправить аудио %s в чат %s", path.name, chat_id, exc_info=True)
        return None
    await db.remember_music(chat_id, kind, path.name)
    return path.name


async def _send_text(bot: Bot, chat_id: int, text: str):
    try:
        await bot.send_message(chat_id, text)
    except TelegramAPIError:
        logger.warning("Не удалось отправить сообщение в чат %s", chat_id, exc_info=True)


async def lock_group(bot: Bot, db, chat_id: int, *, night_dir: Path,
                     repeat_days: int = 7, send_music: bool = True) -> Optional[str]:
    """Закрыть группу для обычных участников; вернуть имя проигранного трека."""
    state = await db.get_chat_lock(chat_id)
    if state and state.get("locked"):
        return None
    chat = await bot.get_chat(chat_id)
    current = _permissions_dict(getattr(chat, "permissions", None))
    if not current:
        current = dict(DEFAULT_OPEN_PERMISSIONS)
    locked = dict(current)
    locked.update({field: False for field in SEND_FIELDS})
    await bot.set_chat_permissions(chat_id, types.ChatPermissions(**locked))
    await db.set_chat_lock(chat_id, True, json.dumps(current, ensure_ascii=False))
    await _send_text(bot, chat_id, NIGHT_MESSAGE)
    if not send_music:
        return None
    return await _send_random_music(bot, db, chat_id, "night", night_dir, repeat_days)


async def _restore_permissions(bot: Bot, db, chat_id: int) -> bool:
    state = await db.get_chat_lock(chat_id)
    if not state or not state.get("locked"):
        return False
    saved = None
    if state.get("saved_permissions"):
        try:
            parsed = json.loads(state["saved_permissions"])
            if isinstance(parsed, dict):
                saved = _permissions_dict(parsed)
        except ValueError:
            logger.warning("Повреждённые сохранённые права чата %s", chat_id)
    permissions = saved if saved else dict(DEFAULT_OPEN_PERMISSIONS)
    await bot.set_chat_permissions(chat_id, types.ChatPermissions(**permissions))
    await db.set_chat_lock(chat_id, False, None)
    return True


async def unlock_group(bot: Bot, db, chat_id: int, *, morning_dir: Path,
                       repeat_days: int = 7, now: Optional[datetime] = None,
                       force: bool = False, send_music: bool = True,
                       restore_permissions: bool = True) -> Optional[str]:
    """Открыть группу, восстановив сохранённые права; вернуть имя трека."""
    restored = await _restore_permissions(bot, db, chat_id) if restore_permissions else False
    if not restored and not force:
        return None
    day = now.date() if now is not None else datetime.now(ZoneInfo(DEFAULT_TZ)).date()
    await _send_text(bot, chat_id, morning_message(day))
    if not send_music:
        return None
    return await _send_random_music(bot, db, chat_id, "morning", morning_dir, repeat_days)


async def special_night_group(bot: Bot, db, chat_id: int, *, day: date, special_dir: Path,
                              repeat_days: int = 7, restore_permissions: bool = True,
                              send_music: bool = True) -> Optional[str]:
    """Праздничная ночь: не закрывать чат, поздравить и включить музыку из special."""
    if restore_permissions:
        await _restore_permissions(bot, db, chat_id)
    greeting = special_night_message(day)
    if greeting:
        await _send_text(bot, chat_id, greeting)
    if not send_music:
        return None
    exclude = special_music_exclude(day)
    filename = special_music_filename(day)
    if filename:
        return await _send_specific_music(bot, db, chat_id, "special", special_dir,
                                          filename, repeat_days, exclude=exclude)
    return await _send_random_music(bot, db, chat_id, "special", special_dir, repeat_days,
                                    exclude=exclude)


def _latest_boundary(now: datetime, settings: dict):
    """Последняя точка расписания (вчера или сегодня), наступившая к now."""
    events = []
    for day in (now.date() - timedelta(days=1), now.date()):
        for action, at in (("lock", settings["lock_time"]), ("unlock", settings["unlock_time"])):
            moment = datetime.combine(day, at, tzinfo=settings["timezone"])
            if moment <= now:
                events.append((moment, action))
    return max(events) if events else None


def _night_date_for_lock(moment: datetime, settings: dict) -> date:
    """Дата утра, к которому относится ночная блокировка (для «в ночь на …»)."""
    if settings["lock_time"] < settings["unlock_time"]:
        return moment.date()
    return (moment + timedelta(days=1)).date()


async def run_schedule_once(bot: Bot, db, config: dict, settings: Optional[dict] = None,
                            now: Optional[datetime] = None):
    settings = settings or load_schedule_settings(config)
    now = now or datetime.now(settings["timezone"])
    latest = _latest_boundary(now, settings)
    if latest is None:
        return
    moment, action = latest
    day = moment.date().isoformat()
    for chat_id in list(config.get("chats", [])):
        try:
            if await db.schedule_event_done(chat_id, action, day):
                continue
            guard = await db.get_guard_settings(chat_id)
            lock_enabled = bool(guard.get("night_lock_enabled"))
            music_enabled = bool(guard.get("schedule_music_enabled"))
            if not lock_enabled and not music_enabled:
                await db.mark_schedule_event(chat_id, action, day)
                continue
            if action == "lock":
                night_day = _night_date_for_lock(moment, settings)
                if special_night_message(night_day) is not None:
                    await special_night_group(bot, db, chat_id, day=night_day,
                                              special_dir=settings["special_music_dir"],
                                              repeat_days=settings["repeat_days"],
                                              restore_permissions=lock_enabled,
                                              send_music=music_enabled)
                elif lock_enabled:
                    await lock_group(bot, db, chat_id, night_dir=settings["night_music_dir"],
                                     repeat_days=settings["repeat_days"],
                                     send_music=music_enabled)
                else:
                    await _send_random_music(
                        bot, db, chat_id, "night", settings["night_music_dir"],
                        settings["repeat_days"],
                    )
            else:
                await unlock_group(bot, db, chat_id, morning_dir=settings["morning_music_dir"],
                                   repeat_days=settings["repeat_days"], now=now,
                                   force=True, send_music=music_enabled,
                                   restore_permissions=lock_enabled)
            await db.mark_schedule_event(chat_id, action, day)
        except Exception:
            logger.exception("Не удалось выполнить расписание %s для чата %s", action, chat_id)


async def schedule_loop(bot: Bot, db, config: dict, settings: Optional[dict] = None):
    settings = settings or load_schedule_settings(config)
    while True:
        try:
            await run_schedule_once(bot, db, config, settings)
        except Exception:
            logger.exception("Ошибка цикла расписания")
        await asyncio.sleep(15)
