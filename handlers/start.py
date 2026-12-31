"""Стартовый хендлер и команда /start."""

import logging
from aiogram import Router, types
from aiogram.filters import Command

from config import load_config

router = Router()
logger = logging.getLogger(__name__)


@router.message(Command("start"))
async def cmd_start(message: types.Message, db, config):
    """Стартовая команда: /start"""
    is_admin = await db.is_admin(message.from_user.id)

    text = "👋 Добро пожаловать в Benami Bot!\n\n"
    text += "Я управляю чатом и следю за порядком.\n\n"

    if is_admin:
        text += "👑 Вы — администратор. Доступные команды:\n"
        text += "• /addadmin @user — добавить админа\n"
        text += "• /removeadmin @user — удалить админа\n"
        text += "• /addblacklist @user [mode] [reason] — добавить в чёрный\n"
        text += "• /removeblacklist @user — удалить из чёрного\n"
        text += "• /addwhitelist @user — добавить в белый\n"
        text += "• /removewhitelist @user — удалить из белого\n"
        text += "• /warn @user reason — предупреждение\n"
        text += "• /mute @user [time] reason — мут\n"
        text += "• /kick @user reason — выгнать\n"
        text += "• /ban @user reason — изгнать\n"
        text += "• /whitelist — показать белый список\n"
        text += "• /blacklist — показать чёрный список\n"
        text += "• /admins — показать админов\n"
        text += "• /logs [type] [limit] — показать логи\n"
    else:
        text += "Команды администраторов доступны только для @admins.\n"

    text += "\nПравила: /rules"
    await message.answer(text)
