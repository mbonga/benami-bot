"""Стартовый хендлер и команда /start."""

import logging
from aiogram import Router, types
from aiogram.filters import Command

router = Router()
logger = logging.getLogger(__name__)


@router.message(Command("start"))
async def cmd_start(message: types.Message, db, config):
    """Стартовая команда: /start"""
    is_admin = await db.is_admin(message.from_user.id)

    text = "👋 Добро пожаловать в Benami Bot!\n\n"
    text += "Я управляю чатом и следю за порядком.\n\n"

    if is_admin:
        text += "👑 Вы — администратор.\n"
        text += "Команды доступны в чате: /refresh, /blacklist, /whitelist, /warn, /mute, /kick, /ban, /logs, /help\n\n"
    else:
        text += "Команды администраторов доступны только для @admins.\n\n"
        text += "📜 Чтобы принять правила и войти в чат, нажмите кнопку, которую я пришлю при входе.\n"

    text += "\nПравила: /rules"
    await message.answer(text)
