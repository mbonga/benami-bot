"""Производственный календарь РФ и утренние сообщения."""

import unittest
from datetime import date

from handlers.production_calendar import (
    EASTER_SONG, NATIVITY_SONG, NEW_YEAR_SONG, holiday_greeting, is_working_day,
    morning_message, orthodox_easter, special_music_exclude, special_music_filename,
    special_night_message,
)


class ProductionCalendarTests(unittest.TestCase):
    def test_working_days_weekends_and_transfers(self):
        self.assertFalse(is_working_day(date(2026, 12, 31)))
        self.assertTrue(is_working_day(date(2027, 1, 11)))
        self.assertTrue(is_working_day(date(2027, 2, 20)))   # рабочая суббота
        self.assertFalse(is_working_day(date(2027, 3, 8)))
        self.assertFalse(is_working_day(date(2027, 6, 14)))  # перенос выходного
        self.assertFalse(is_working_day(date(2027, 5, 3)))   # перенос выходного

    def test_holiday_greetings_only_for_named_holidays(self):
        self.assertEqual(holiday_greeting(date(2027, 1, 1)), 'С Новым годом!')
        self.assertEqual(holiday_greeting(date(2027, 1, 7)), 'С Рождеством Христовым!')
        self.assertEqual(holiday_greeting(date(2027, 2, 23)), 'С Днём защитника Отечества!')
        self.assertIsNone(holiday_greeting(date(2027, 1, 9)))   # обычный выходной
        self.assertIsNone(holiday_greeting(date(2027, 5, 3)))   # перенесённый выходной
        self.assertIsNone(holiday_greeting(date(2027, 2, 20)))  # рабочая суббота

    def test_morning_message(self):
        new_year = morning_message(date(2027, 1, 1))
        self.assertIn('Доброго утра! Сегодня 1 января 2027 года, пятница', new_year)
        self.assertIn('выходной', new_year)
        self.assertIn('С Новым годом!', new_year)

        saturday_work = morning_message(date(2027, 2, 20))
        self.assertIn('20 февраля 2027 года, суббота', saturday_work)
        self.assertIn('рабочий день', saturday_work)
        self.assertNotIn('С Днём', saturday_work)

        weekday = morning_message(date(2027, 1, 11))
        self.assertIn('11 января 2027 года, понедельник', weekday)
        self.assertIn('рабочий день', weekday)
        self.assertIn('С Новым годом!', weekday)

        late_holiday = morning_message(date(2027, 1, 9))
        self.assertIn('С Новым годом!', late_holiday)

        easter = morning_message(date(2027, 5, 2))
        self.assertIn('Со светлой Пасхой', easter)

        day_off = morning_message(date(2026, 12, 31))
        self.assertIn('31 декабря 2026 года, четверг', day_off)
        self.assertIn('выходной', day_off)

    def test_orthodox_easter_dates(self):
        self.assertEqual(orthodox_easter(2024), date(2024, 5, 5))
        self.assertEqual(orthodox_easter(2025), date(2025, 4, 20))
        self.assertEqual(orthodox_easter(2026), date(2026, 4, 12))
        self.assertEqual(orthodox_easter(2027), date(2027, 5, 2))

    def test_special_nights_and_song(self):
        self.assertIn('С Новым годом', special_night_message(date(2027, 1, 1)))
        self.assertIn('С Рождеством Христовым', special_night_message(date(2027, 1, 7)))
        self.assertIn('С Новым годом', special_night_message(date(2027, 1, 13)))
        self.assertIsNone(special_night_message(date(2027, 1, 14)))
        self.assertIn('Со светлой Пасхой', special_night_message(date(2027, 5, 2)))
        self.assertIsNone(special_night_message(date(2027, 5, 3)))
        self.assertEqual(special_music_filename(date(2027, 1, 1)), NEW_YEAR_SONG)
        self.assertEqual(special_music_filename(date(2027, 1, 13)), NEW_YEAR_SONG)
        self.assertEqual(special_music_filename(date(2027, 1, 7)), NATIVITY_SONG)
        self.assertIsNone(special_music_filename(date(2027, 1, 8)))
        self.assertEqual(special_music_filename(date(2027, 5, 2)), EASTER_SONG)
        self.assertIsNone(special_music_filename(date(2027, 1, 2)))
        self.assertEqual(special_music_exclude(date(2027, 1, 2)),
                         {NEW_YEAR_SONG, NATIVITY_SONG, EASTER_SONG})
        self.assertEqual(special_music_exclude(date(2027, 1, 7)),
                         {NEW_YEAR_SONG, EASTER_SONG})
        self.assertEqual(special_music_exclude(date(2027, 1, 8)),
                         {NEW_YEAR_SONG, NATIVITY_SONG, EASTER_SONG})
        self.assertEqual(special_music_exclude(date(2027, 5, 2)),
                         {NEW_YEAR_SONG, NATIVITY_SONG})


if __name__ == '__main__':
    unittest.main()
