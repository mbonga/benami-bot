"""Приём музыкальных файлов лично от владельца @mortieraxd."""

import logging
import os
from pathlib import Path

from aiogram import Bot, F, Router, types

from .group_schedule import AUDIO_SUFFIXES, load_schedule_settings

logger = logging.getLogger(__name__)
router = Router()

UPLOADER_USERNAME = "mortieraxd"
MIME_EXTENSIONS = {
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/flac": ".flac",
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/aac": ".aac",
}


def _caption_mark(message) -> str:
    caption = (message.caption or "").strip().casefold().strip(".!")
    return caption if caption in {"утро", "вечер"} else ""


def _safe_filename(media, is_audio: bool) -> str | None:
    mime = (getattr(media, "mime_type", "") or "").split(";")[0].strip().lower()
    audio_like = is_audio or mime.startswith("audio/")
    raw = getattr(media, "file_name", None)
    if raw:
        name = Path(str(raw).replace("\\", "/")).name.replace("\x00", "").strip()
        if name in {"", ".", ".."}:
            name = ""
    else:
        name = ""
    if not name:
        if not audio_like:
            return None
        stem = getattr(media, "file_unique_id", None) or "track"
        return f"{stem}{MIME_EXTENSIONS.get(mime, '.mp3')}"
    if Path(name).suffix.lower() in AUDIO_SUFFIXES:
        return name
    if audio_like:
        return Path(name).stem + MIME_EXTENSIONS.get(mime, ".mp3")
    return None


def _count_tracks(directory: Path) -> int:
    try:
        return sum(
            1 for path in directory.iterdir()
            if path.is_file() and not path.name.startswith(".")
            and path.suffix.lower() in AUDIO_SUFFIXES
        )
    except OSError:
        return 0


@router.message(F.chat.type == "private")
async def handle_private_music(message: types.Message, bot: Bot, config):
    user = message.from_user
    if not user or (user.username or "").casefold() != UPLOADER_USERNAME:
        return
    mark = _caption_mark(message)
    media = message.audio or message.document
    if media is None:
        if mark:
            await message.answer("Пришли музыкальный файл с подписью «утро» или «вечер» — сохраню в нужную папку.")
        return
    if not mark:
        await message.answer("Укажи в подписи к файлу «утро» или «вечер» — тогда сохраню.")
        return
    filename = _safe_filename(media, message.audio is not None)
    if not filename:
        await message.answer("Это не похоже на музыкальный файл. Поддерживаются: .mp3, .m4a, .flac, .ogg, .opus, .wav, .aac.")
        return
    settings = load_schedule_settings(config)
    directory = settings["morning_music_dir"] if mark == "утро" else settings["night_music_dir"]
    destination = directory / filename
    temporary = directory / (filename + ".part")
    try:
        directory.mkdir(parents=True, exist_ok=True)
        await bot.download(media.file_id, destination=temporary)
        os.replace(temporary, destination)
    except Exception:
        logger.warning("Не удалось сохранить музыкальный файл %s", filename, exc_info=True)
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        await message.answer("Не смог сохранить файл — попробуй ещё раз.")
        return
    morning_count = _count_tracks(settings["morning_music_dir"])
    night_count = _count_tracks(settings["night_music_dir"])
    await message.answer(
        f"✅ Трек «{filename}» принят и сохранён в папку «{mark}». "
        f"Файлов в папках: утро — {morning_count}, вечер — {night_count}."
    )
