"""Хендлеры для Benami Bot."""

from aiogram import Dispatcher


def register_handlers(dp: Dispatcher):
    """Регистрация всех хендлеров."""
    from . import admin, requests, moderation, start

