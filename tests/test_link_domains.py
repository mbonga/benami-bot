"""Нормализация доменов и сопоставление ссылок с белым списком."""

import unittest
from types import SimpleNamespace

from handlers.link_domains import clean_url, extract_urls, host_allowed, normalize_domain, url_host


class LinkDomainTests(unittest.TestCase):
    def test_normalize_domain(self):
        self.assertEqual(normalize_domain('https://Example.COM/path?q=1'), 'example.com')
        self.assertEqual(normalize_domain('www.example.com.'), 'www.example.com')
        self.assertEqual(normalize_domain('пример.рф'), 'xn--e1afmkfd.xn--p1ai')
        self.assertIsNone(normalize_domain('localhost'))
        self.assertIsNone(normalize_domain('http://'))
        self.assertIsNone(normalize_domain('bad_domain.com'))
        self.assertIsNone(normalize_domain('127.0.0.1'))
        self.assertIsNone(normalize_domain('a..b'))

    def test_url_host_and_matching(self):
        self.assertEqual(url_host('https://sub.Example.com:8080/a'), 'sub.example.com')
        self.assertIsNone(url_host('tg://user?id=1'))
        self.assertIsNone(url_host('http://127.0.0.1/'))
        domains = ['example.com']
        self.assertTrue(host_allowed('example.com', domains))
        self.assertTrue(host_allowed('sub.example.com', domains))
        self.assertTrue(host_allowed('www.example.com', domains))
        self.assertFalse(host_allowed('notexample.com', domains))
        self.assertFalse(host_allowed('example.com.evil.net', domains))
        self.assertFalse(host_allowed('example.org', domains))

    def test_extract_urls_from_text_and_entities(self):
        entities = [
            SimpleNamespace(type='text_link', url='https://hidden.example/path', offset=0, length=4),
            SimpleNamespace(type='url', url=None, offset=0, length=33),
        ]
        text = 'https://shown.example/page here'
        urls = extract_urls(text, entities)
        self.assertIn('https://hidden.example/path', urls)
        self.assertIn('https://shown.example/page', urls)
        self.assertEqual(clean_url('https://example.com/path).,'), 'https://example.com/path')


if __name__ == '__main__':
    unittest.main()
