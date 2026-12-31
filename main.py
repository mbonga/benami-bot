#!/usr/bin/env python3
"""Benami Bot — управление чатом в Telegram.

Обрабатывает заявки на вход, следит за порядком, выполняет команды админов.
Токен берётся из переменной окружения TG_BENAMI_TOKEN или из config.yaml.
Конфиг хранится в ~/.config/benami-bot/config.yaml или config.yaml рядом с файлом.
Данные — SQLite (bot.db).

Запуск: python3 main.py
"""

import asyncio
import logging
import os
import sys
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from config import load_config
from db import Database
from handlers import register_handlers

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
)
logger = logging.getLogger(__name__)


async def sync_admins_loop(bot: Bot, db: Database, config: dict):
    """Периодическая синхронизация админов из чата."""
    while True:
        await asyncio.sleep(7200)  # каждые 2 часа
        for chat_id in config.get('chats', []):
            needs = await db.needs_sync(bot, chat_id)
            if needs:
                count = await db.refresh_admins_from_chat(bot, chat_id)
                logger.info("Авто-синхронизация админов: %s чат — %s админов", chat_id, count)
            else:
                logger.info("Админы в чате %s уже свежи", chat_id)


async def main():
    """Запуск бота."""
    # Загрузка конфига
    config = load_config()

    # Токен из env или конфига
    bot_token = config.get('bot_token') or os.environ.get('TG_BENAMI_TOKEN')
    if not bot_token:
        logger.error(
            "Токен не найден! Установите TG_BENAMI_TOKEN в окружении "
            "или укажите bot_token в config.yaml"
        )
        sys.exit(1)

    # Инициализация бота и диспетчера
    bot = Bot(
        token=bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()

    # Инициализация базы данных
    db_path = config.get('database_uri', 'sqlite:///bot.db')
    db = Database(db_path)
    await db.initialize()
    logger.info("База данных инициализирована: %s", db_path)

    # Сохраняем данные в диспетчер для доступа из хендлеров
    dp['bot'] = bot
    dp['db'] = db
    dp['config'] = config

    # Регистрация хендлеров
    register_handlers(dp)

    logger.info("Бот запущен! Отправьте /start для проверки")

    # Запуск фоновой синхронизации админов
    asyncio.create_task(sync_admins_loop(bot, db, config))

    # Обработка сигналов завершения
    try:
        await dp.start_polling(bot)
    except asyncio.CancelledError:
        logger.info("Бот остановлен")
    finally:
        await bot.session.close()


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Бот остановлен пользователем")
    except Exception as e:
        logger.critical(f"Бот упал с ошибкой: {e}", exc_info=True)
