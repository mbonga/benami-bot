"""Хендлеры для Benami Bot."""

from aiogram import Dispatcher


def register_handlers(dp: Dispatcher):
    """Регистрация всех хендлеров."""
    from . import admin, requests, moderation, start, music_upload, chats
    from .discovery import ChatDiscoveryMiddleware

    discovery = ChatDiscoveryMiddleware()
    dp.message.outer_middleware(discovery)
    dp.chat_join_request.outer_middleware(discovery)
    dp.include_routers(start.router, admin.router, chats.router, requests.router, moderation.router,
                       music_upload.router)
