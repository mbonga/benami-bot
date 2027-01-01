"""Производственный календарь РФ и тексты приветствий для расписания."""

import logging
from datetime import date, timedelta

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
    if not greeting and day.month == 1 and 9 <= day.day <= 13:
        greeting = "С Новым годом!"
    if not greeting and day == orthodox_easter(day.year):
        greeting = "Христос воскрес! Со светлой Пасхой!"
    if greeting:
        text += f" {greeting}"
    return text


def orthodox_easter(year: int) -> date:
    """Дата православной Пасхи (юлианский расчёт; для 1900–2099 + 13 дней)."""
    a = year % 4
    b = year % 7
    c = year % 19
    d = (19 * c + 15) % 30
    e = (2 * a + 4 * b - d + 34) % 7
    month = (d + e + 114) // 31
    day = (d + e + 114) % 31 + 1
    return date(year, month, day) + timedelta(days=13)


NEW_YEAR_SONG = "1 - С первого по тринадцатое.mp3"
NATIVITY_SONG = "2 - Богородице Дево_ радуйся.mp3"
EASTER_SONG = "23 - Христос воскресе.mp3"


def special_night_message(day: date) -> str | None:
    """Поздравление для ночи, когда чат не закрывается (иначе None)."""
    if (day.month, day.day) == (1, 7):
        return ("✨ С Рождеством Христовым, жители Багдада! В эту ночь ворота дворца царя Соломона "
                "не запираются — стража празднует вместе с вами.")
    if day.month == 1 and 1 <= day.day <= 13:
        return ("🎄 С Новым годом, жители Багдада! В эту ночь ворота дворца царя Соломона "
                "не запираются — стража празднует вместе с вами.")
    if day == orthodox_easter(day.year):
        return ("🕊 Христос воскрес! Со светлой Пасхой, жители Багдада! В эту ночь ворота дворца "
                "царя Соломона не запираются — стража празднует вместе с вами.")
    return None


def special_music_filename(day: date) -> str | None:
    if day.month == 1 and day.day in (1, 13):
        return NEW_YEAR_SONG
    if day.month == 1 and day.day == 7:
        return NATIVITY_SONG
    if day == orthodox_easter(day.year):
        return EASTER_SONG
    return None


def special_music_exclude(day: date) -> set[str]:
    """Какие праздничные треки нельзя брать в этот день (чтобы не играть чужой праздник)."""
    if day.month == 1 and day.day in (1, 13):
        return {NATIVITY_SONG, EASTER_SONG}
    if day.month == 1 and day.day == 7:
        return {NEW_YEAR_SONG, EASTER_SONG}
    if day == orthodox_easter(day.year):
        return {NEW_YEAR_SONG, NATIVITY_SONG}
    if day.month == 1 and 1 <= day.day <= 13:
        return {NEW_YEAR_SONG, NATIVITY_SONG, EASTER_SONG}
    return set()
