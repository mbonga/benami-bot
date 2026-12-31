"""Конфигурация для Benami Bot.

Загрузка из config.yaml и переменной окружения TG_BENAMI_TOKEN.
Путь к конфигу можно задать в переменной ENV BENAMI_CONFIG_PATH.
"""

import logging
import os
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = Path.home() / '.config' / 'benami-bot' / 'config.yaml'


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
        logger.info("Конфигурация загружена: %s", config_path)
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
