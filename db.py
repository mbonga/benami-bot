"""База данных (SQLite) для Benami Bot.

Таблицы:
- admins: пользователи-админы
- whitelist: доверенные пользователи
- blacklist: заблокированные пользователи
- join_logs: лог заявок на вход
- moderation_logs: лог модерации
- mute_log: история мутов
"""

import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


class Database:
    """Управление SQLite базой данных."""

    def __init__(self, uri: str = 'sqlite:///bot.db'):
        """
        Args:
            uri: SQLAlchemy-style URI или путь к файлу.
        """
        if uri.startswith('sqlite:///'):
            self.db_path = uri.replace('sqlite:///', '', 1)
        else:
            self.db_path = uri
        self._conn: Optional[sqlite3.Connection] = None

    async def initialize(self):
        """Создать таблицы, если не существуют."""
        conn = self._get_conn()
        conn.execute('''
            CREATE TABLE IF NOT EXISTS admins (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                added_by INTEGER,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS whitelist (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                added_by INTEGER,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS blacklist (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                reason TEXT,
                mode TEXT DEFAULT 'reject',
                added_by INTEGER,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS join_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                action TEXT NOT NULL,
                reason TEXT,
                admin_id INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS moderation_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                action TEXT NOT NULL,
                reason TEXT,
                admin_id INTEGER,
                message_id INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS mute_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                muted_until TIMESTAMP,
                reason TEXT,
                admin_id INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        conn.commit()
        logger.info("База данных инициализирована")

    def _get_conn(self) -> sqlite3.Connection:
        """Получить соединение с БД."""
        if self._conn is None:
            self._conn = sqlite3.connect(self.db_path)
            self._conn.row_factory = sqlite3.Row
        return self._conn

    async def close(self):
        """Закрыть соединение."""
        if self._conn:
            self._conn.close()
            self._conn = None

    # --- Админы ---

    async def add_admin(self, user_id: int, username: Optional[str] = None, added_by: Optional[int] = None):
        conn = self._get_conn()
        conn.execute(
            'INSERT OR IGNORE INTO admins (user_id, username, added_by) VALUES (?, ?, ?)',
            (user_id, username, added_by)
        )
        conn.commit()

    async def remove_admin(self, user_id: int):
        conn = self._get_conn()
        conn.execute('DELETE FROM admins WHERE user_id = ?', (user_id,))
        conn.commit()

    async def is_admin(self, user_id: int) -> bool:
        conn = self._get_conn()
        cursor = conn.execute('SELECT 1 FROM admins WHERE user_id = ?', (user_id,))
        return cursor.fetchone() is not None

    async def get_admins(self) -> list:
        conn = self._get_conn()
        return list(conn.execute('SELECT * FROM admins').fetchall())

    # --- Whitelist ---

    async def add_to_whitelist(self, user_id: int, username: Optional[str] = None, added_by: Optional[int] = None):
        conn = self._get_conn()
        conn.execute(
            'INSERT OR IGNORE INTO whitelist (user_id, username, added_by) VALUES (?, ?, ?)',
            (user_id, username, added_by)
        )
        conn.commit()

    async def remove_from_whitelist(self, user_id: int):
        conn = self._get_conn()
        conn.execute('DELETE FROM whitelist WHERE user_id = ?', (user_id,))
        conn.commit()

    async def is_whitelisted(self, user_id: int) -> bool:
        conn = self._get_conn()
        cursor = conn.execute('SELECT 1 FROM whitelist WHERE user_id = ?', (user_id,))
        return cursor.fetchone() is not None

    async def get_whitelist(self) -> list:
        conn = self._get_conn()
        return list(conn.execute('SELECT * FROM whitelist').fetchall())

    # --- Blacklist ---

    async def add_to_blacklist(self, user_id: int, username: Optional[str] = None,
                               reason: Optional[str] = None, mode: str = 'reject',
                               added_by: Optional[int] = None):
        conn = self._get_conn()
        conn.execute(
            '''INSERT OR IGNORE INTO blacklist 
               (user_id, username, reason, mode, added_by) VALUES (?, ?, ?, ?, ?)''',
            (user_id, username, reason, mode, added_by)
        )
        conn.commit()

    async def remove_from_blacklist(self, user_id: int):
        conn = self._get_conn()
        conn.execute('DELETE FROM blacklist WHERE user_id = ?', (user_id,))
        conn.commit()

    async def is_blacklisted(self, user_id: int) -> Optional[str]:
        """Возвращает режим блокировки или None."""
        conn = self._get_conn()
        cursor = conn.execute('SELECT mode FROM blacklist WHERE user_id = ?', (user_id,))
        row = cursor.fetchone()
        return row['mode'] if row else None

    async def get_blacklist(self) -> list:
        conn = self._get_conn()
        return list(conn.execute('SELECT * FROM blacklist').fetchall())

    # --- Join Logs ---

    async def log_join(self, user_id: int, username: Optional[str], action: str,
                      reason: Optional[str] = None, admin_id: Optional[int] = None):
        conn = self._get_conn()
        conn.execute(
            '''INSERT INTO join_logs (user_id, username, action, reason, admin_id) 
               VALUES (?, ?, ?, ?, ?)''',
            (user_id, username, action, reason, admin_id)
        )
        conn.commit()

    async def get_join_logs(self, limit: int = 50) -> list:
        conn = self._get_conn()
        return list(conn.execute(
            'SELECT * FROM join_logs ORDER BY created_at DESC LIMIT ?', (limit,)
        ).fetchall())

    # --- Moderation Logs ---

    async def log_moderation(self, user_id: int, username: Optional[str], action: str,
                            reason: Optional[str] = None, admin_id: Optional[int] = None,
                            message_id: Optional[int] = None):
        conn = self._get_conn()
        conn.execute(
            '''INSERT INTO moderation_logs (user_id, username, action, reason, admin_id, message_id) 
               VALUES (?, ?, ?, ?, ?, ?)''',
            (user_id, username, action, reason, admin_id, message_id)
        )
        conn.commit()

    async def get_moderation_logs(self, limit: int = 50) -> list:
        conn = self._get_conn()
        return list(conn.execute(
            'SELECT * FROM moderation_logs ORDER BY created_at DESC LIMIT ?', (limit,)
        ).fetchall())

    # --- Mute Log ---

    async def log_mute(self, user_id: int, username: Optional[str], muted_until: str,
                      reason: Optional[str] = None, admin_id: Optional[int] = None):
        conn = self._get_conn()
        conn.execute(
            '''INSERT INTO mute_log (user_id, username, muted_until, reason, admin_id) 
               VALUES (?, ?, ?, ?, ?)''',
            (user_id, username, muted_until, reason, admin_id)
        )
        conn.commit()

    async def get_mute_log(self, limit: int = 50) -> list:
        conn = self._get_conn()
        return list(conn.execute(
            'SELECT * FROM mute_log ORDER BY created_at DESC LIMIT ?', (limit,)
        ).fetchall())

    # --- Helpers ---

    async def reset_all(self):
        """Очистить все таблицы (для отладки)."""
        conn = self._get_conn()
        for table in ['admins', 'whitelist', 'blacklist', 'join_logs', 'moderation_logs', 'mute_log']:
            conn.execute(f'DELETE FROM {table}')
        conn.commit()
