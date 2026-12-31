"""Хендлеры для Benami Bot."""

from aiogram import Dispatcher


def register_handlers(dp: Dispatcher):
    """Регистрация всех хендлеров."""
    from . import admin, requests, moderation, start

    # Последний роутер проверяет обычный текст в группах на спам.
    dp.include_routers(start.router, admin.router, requests.router, moderation.router)
