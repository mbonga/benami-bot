"""Знакомство с Бен-Ами: личка, гости и стража."""

from aiogram import Router, types
from aiogram.filters import Command

router = Router()

INTRO = "🛡️ Я Бен-Ами, начальник стражи царя Соломона. Двадцать лет держу ключи от этих ворот."


@router.message(Command("start"))
async def cmd_start(message: types.Message, db, config):
    if message.chat.type == 'private':
        text = ("Хочешь войти? Открой приглашение в группу и подай заявку. "
                "Если понадобится проверка, я проведу её в самой группе: кнопка, затем контрольная фраза.")
    elif message.chat.id not in config.get('chats', []):
        return
    elif message.from_user and await db.is_admin(message.from_user.id, message.chat.id):
        text = "Ты в дозоре. Команды стражи — /help. Правила этих ворот — /rules."
    else:
        text = "Добро пожаловать во дворец. Правила этих ворот — /rules."
    await message.answer(f"{INTRO}\n\n{text}")
