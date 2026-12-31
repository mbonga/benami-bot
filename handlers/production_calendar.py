"""Производственный календарь РФ и тексты приветствий для расписания."""

import logging
from datetime import date

from .production_calendar_data import NONWORKING_DAYS

logger = logging.getLogger(__name__)

NIGHT_MESSAGE = (
    "🌙 Спите спокойно, жители Багдада. Ворота дворца царя Соломона закрыты до утра — "
    "Бен-Ами и его стража не спят."
)

MONTHS_GENITIVE = (
    "", "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)
WEEKDAYS = (
    "понедельник", "вторник", "среда", "четверг",
    "пятница", "суббота", "воскресенье",
)
HOLIDAY_GREETINGS = {
    (1, 1): "С Новым годом!",
    (1, 2): "С Новым годом!",
    (1, 3): "С Новым годом!",
    (1, 4): "С Новым годом!",
    (1, 5): "С Новым годом!",
    (1, 6): "С Новым годом!",
    (1, 7): "С Рождеством Христовым!",
    (1, 8): "С Новым годом!",
    (2, 23): "С Днём защитника Отечества!",
    (3, 8): "С Международным женским днём!",
    (5, 1): "С Праздником Весны и Труда!",
    (5, 9): "С Днём Победы!",
    (6, 12): "С Днём России!",
    (11, 4): "С Днём народного единства!",
}


def is_working_day(day: date) -> bool:
    """Рабочий ли день по производственному календарю РФ (с учётом переносов)."""
    year_days = NONWORKING_DAYS.get(day.year)
    if year_days is None:
        logger.warning("Нет производственного календаря на %s год; использую день недели", day.year)
        return day.weekday() < 5
    return day.isoformat() not in year_days


def holiday_greeting(day: date) -> str | None:
    """Поздравление, если дата — официальный праздник из производственного календаря."""
    year_days = NONWORKING_DAYS.get(day.year)
    if year_days is None or day.isoformat() not in year_days:
        return None
    return HOLIDAY_GREETINGS.get((day.month, day.day))


def format_date_ru(day: date) -> str:
    return f"{day.day} {MONTHS_GENITIVE[day.month]} {day.year} года"


def morning_message(day: date) -> str:
    weekday = WEEKDAYS[day.weekday()]
    status = "рабочий день" if is_working_day(day) else "выходной"
    text = f"Доброго утра! Сегодня {format_date_ru(day)}, {weekday}, и, значит, {status}."
    greeting = holiday_greeting(day)
    if greeting:
        text += f" {greeting}"
    return text
