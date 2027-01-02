"""Конфигурация для Benami Bot.

Загрузка из config.yaml и переменной окружения TG_BENAMI_TOKEN.
Путь к конфигу можно задать в переменной ENV BENAMI_CONFIG_PATH.
"""

import json
import logging
import os
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = Path.home() / '.config' / 'benami-bot' / 'config.yaml'
DISCOVERED_CHATS_NAME = 'discovered_chats.json'


def is_bot_owner(user_id: int, config: dict) -> bool:
    """Является ли пользователь владельцем бота, указанным в owner_id."""
    owner_id = config.get('owner_id')
    return type(owner_id) is int and owner_id > 0 and user_id == owner_id


def _discovered_chats_path(config_path: Path = None) -> Path:
    """Файл с группами, которые бот добавил сам (лежит рядом с конфигом)."""
    return (config_path or DEFAULT_CONFIG_PATH).with_name(DISCOVERED_CHATS_NAME)


def load_discovered_chats(config_path: Path = None) -> list[int]:
    """Прочитать ID групп, запомненных ботом. Битый файл не роняет запуск."""
    path = _discovered_chats_path(config_path)
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (FileNotFoundError, OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    result = []
    for chat_id in data:
        if type(chat_id) is int and chat_id < 0 and chat_id not in result:
            result.append(chat_id)
    return result


def add_discovered_chat(chat_id: int, config_path: Path = None) -> bool:
    """Запомнить новую группу. Возвращает True, если ID появился впервые."""
    ids = load_discovered_chats(config_path)
    if chat_id in ids:
        return False
    ids.append(chat_id)
    path = _discovered_chats_path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(ids, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return True


def load_config(path: Path = None) -> dict:
    """Загрузка конфигурации.

    Args:
        path: Путь к файлу конфигурации. По умолчанию ~/.config/benami-bot/config.yaml
    """
    config_path = path or DEFAULT_CONFIG_PATH

    if not config_path.exists():
        logger.warning("Файл конфигурации не найден: %s", config_path)
        logger.info("Создайте файл: %s", config_path)
        logger.info("Пример файла: see README.md")
        return {}

    try:
        with open(config_path, 'r', encoding='utf-8') as f:
            config = yaml.safe_load(f) or {}
        # Группы, запомненные ботом по первому сообщению, дополняют ручной список.
        chats = config.get('chats')
        if not isinstance(chats, list):
            chats = []
        merged = list(chats)
        for chat_id in load_discovered_chats(config_path):
            if chat_id not in merged:
                merged.append(chat_id)
        config['chats'] = merged
        config['_config_path'] = str(config_path)
        logger.info("Конфигурация загружена: %s (групп: %d)", config_path, len(merged))
        return config
    except Exception as e:
        logger.error("Ошибка загрузки конфигурации: %s", e)
        return {}


def save_config(config: dict, path: Path = None):
    """Сохранение конфигурации.

    Args:
        config: Словарь с конфигурацией.
        path: Путь к файлу конфигурации.
    """
    config_path = path or DEFAULT_CONFIG_PATH
    config_path.parent.mkdir(parents=True, exist_ok=True)

    with open(config_path, 'w', encoding='utf-8') as f:
        yaml.dump(config, f, default_flow_style=False, allow_unicode=True)

    logger.info("Конфигурация сохранена: %s", config_path)
