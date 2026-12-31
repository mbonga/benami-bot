"""Производственный календарь РФ и утренние сообщения."""

import unittest
from datetime import date

from handlers.production_calendar import holiday_greeting, is_working_day, morning_message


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

        day_off = morning_message(date(2026, 12, 31))
        self.assertIn('31 декабря 2026 года, четверг', day_off)
        self.assertIn('выходной', day_off)


if __name__ == '__main__':
    unittest.main()
