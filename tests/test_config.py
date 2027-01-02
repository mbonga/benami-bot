"""Автоматически запомненные группы соседствуют с ручным списком."""

import tempfile
import unittest
from pathlib import Path

from config import add_discovered_chat, is_bot_owner, load_config, load_discovered_chats


class DiscoveryConfigTests(unittest.TestCase):
    def test_bot_owner_is_configured_by_numeric_id(self):
        self.assertTrue(is_bot_owner(144416695, {'owner_id': 144416695}))
        self.assertFalse(is_bot_owner(144416695, {'owner_id': '144416695'}))
        self.assertFalse(is_bot_owner(1, {}))

    def test_discovered_chats_merge_with_configured_and_survive_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.yaml'
            path.write_text('chats:\n  - -1001\ndiscover_chats: true\n', encoding='utf-8')
            self.assertTrue(add_discovered_chat(-1002, path))
            self.assertFalse(add_discovered_chat(-1002, path))
            self.assertEqual(load_discovered_chats(path), [-1002])
            config = load_config(path)
            self.assertEqual(config['chats'], [-1001, -1002])
            self.assertTrue(config['discover_chats'])

    def test_corrupted_discovery_file_does_not_break_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.yaml'
            path.write_text('chats:\n  - -1001\n', encoding='utf-8')
            (Path(tmp) / 'discovered_chats.json').write_text('not json', encoding='utf-8')
            self.assertEqual(load_discovered_chats(path), [])
            self.assertEqual(load_config(path)['chats'], [-1001])


if __name__ == '__main__':
    unittest.main()
