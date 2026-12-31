#!/usr/bin/env python3
"""Бен-Ами — страж ворот и модератор управляемых групп Telegram."""

import asyncio
import logging
import os
from contextlib import suppress

from aiogram import Bot, Dispatcher

from config import load_config
from db import Database
from handlers import register_handlers
from handlers.cleanup import cancel_rule_cleanups
from handlers.group_schedule import load_schedule_settings, schedule_loop
from handlers.requests import close_checks

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(name)s: %(message)s')
logger = logging.getLogger(__name__)


async def sync_admins(bot: Bot, db: Database, chats: list[int], *, force=False):
    for chat_id in chats:
        try:
            if force or await db.needs_sync(chat_id):
                await db.refresh_admins_from_chat(bot, chat_id)
        except Exception:
            logger.exception("Не удалось обновить состав стражи чата %s", chat_id)


async def sync_admins_loop(bot: Bot, db: Database, chats: list[int]):
    while True:
        await asyncio.sleep(60)
        await sync_admins(bot, db, chats)


async def main():
    config = load_config()
    bot_token = os.environ.get('TG_BENAMI_TOKEN') or config.get('bot_token')
    if not bot_token:
        raise SystemExit('Укажи TG_BENAMI_TOKEN или bot_token в настройках')
    chats = config.get('chats')
    if not isinstance(chats, list) or any(type(c) is not int or c >= 0 for c in chats):
        raise ValueError('В chats нужен список числовых ID групп Telegram (отрицательные числа)')
    if not chats and not config.get('discover_chats'):
        raise ValueError('Список chats пуст: укажи ID групп или включи discover_chats: true')
    schedule_settings = load_schedule_settings(config)

    # Без глобальной разметки: имена гостей, причины и правила — обычный текст.
    async with Bot(token=bot_token) as bot:
        db = Database(config.get('database_uri', 'sqlite:///bot.db'))
        try:
            await db.initialize()
            dp = Dispatcher(db=db, config=config)
            register_handlers(dp)
            await sync_admins(bot, db, chats, force=True)
            worker = asyncio.create_task(sync_admins_loop(bot, db, chats))
            schedule_task = (asyncio.create_task(schedule_loop(bot, db, config, schedule_settings))
                             if schedule_settings['enabled'] else None)
            try:
                await dp.start_polling(bot, close_bot_session=False)
            finally:
                for task in (worker, schedule_task):
                    if task is not None:
                        task.cancel()
                for task in (worker, schedule_task):
                    if task is not None:
                        with suppress(asyncio.CancelledError):
                            await task
                await close_checks(bot)
                await cancel_rule_cleanups()
        finally:
            await db.close()


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
