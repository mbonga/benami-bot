"""База данных (SQLite) для Benami Bot.

Таблицы:
- admins: пользователи-админы из чата (synced_at для автообновления)
- whitelist: доверенные пользователи (level 1 = авто, level 2 = ручной) с привязкой к чату
- blacklist: заблокированные с привязкой к чату
- join_logs: история заявок на вход с привязкой к чату
- moderation_logs: история модерации с привязкой к чату
- mute_log: история мутов с привязкой к чату
- rules: правила чата
- user_attempts: попытки пользователей при проверке правил

Привязка к чату: chat_id — уникальный идентификатор чата Telegram.
Большинство таблиц содержат chat_id для разделения данных между чатами.
"""

import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

ADMIN_SYNC_INTERVAL = 3600  # 1 час


class Database:
    """Управление SQLite базой данных."""

    def __init__(self, uri: str = 'sqlite:///bot.db'):
        if uri.startswith('sqlite:///'):
            self.db_path = uri.replace('sqlite:///', '', 1)
        else:
            self.db_path = uri
        self._conn: Optional[sqlite3.Connection] = None

    async def initialize(self):
        """Создать таблицы, если не существуют."""
        conn = self._get_conn()

        # Админы — synced_at для автообновления
        conn.execute('''
            CREATE TABLE IF NOT EXISTS admins (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                synced_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # Whitelist — level 1 (авто) и level 2 (ручной), привязка к чату
        conn.execute('''
            CREATE TABLE IF NOT EXISTS whitelist (
                user_id INTEGER,
                chat_id INTEGER,
                username TEXT,
                level INTEGER NOT NULL DEFAULT 1,
                added_by INTEGER,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, chat_id)
            )
        ''')

        # Чёрный список — привязка к чату
        conn.execute('''
            CREATE TABLE IF NOT EXISTS blacklist (
                user_id INTEGER,
                chat_id INTEGER,
                username TEXT,
                reason TEXT,
                mode TEXT DEFAULT 'reject',
                added_by INTEGER,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, chat_id)
            )
        ''')

        # Лог заявок на вход — с привязкой к чату
        conn.execute('''
            CREATE TABLE IF NOT EXISTS join_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER,
                user_id INTEGER NOT NULL,
                username TEXT,
                action TEXT NOT NULL,
                reason TEXT,
                admin_id INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # Лог модерации — с привязкой к чату
        conn.execute('''
            CREATE TABLE IF NOT EXISTS moderation_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER,
                user_id INTEGER NOT NULL,
                username TEXT,
                action TEXT NOT NULL,
                reason TEXT,
                admin_id INTEGER,
                message_id INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # Лог мутов — с привязкой к чату
        conn.execute('''
            CREATE TABLE IF NOT EXISTS mute_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER,
                user_id INTEGER NOT NULL,
                username TEXT,
                muted_until TIMESTAMP,
                reason TEXT,
                admin_id INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # Правила чата — общие для всех
        conn.execute('''
            CREATE TABLE IF NOT EXISTS rules (
                id INTEGER PRIMARY KEY DEFAULT 1,
                text TEXT NOT NULL DEFAULT '',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # Попытки пользователей при проверке правил — привязка к чату
        conn.execute('''
            CREATE TABLE IF NOT EXISTS user_attempts (
                user_id INTEGER,
                chat_id INTEGER,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_attempt TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                passed INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, chat_id)
            )
        ''')

        conn.commit()
        logger.info("База данных инициализирована")

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = sqlite3.connect(self.db_path)
            self._conn.row_factory = sqlite3.Row
        return self._conn

    async def close(self):
        if self._conn:
            self._conn.close()
            self._conn = None

    # ========================================================
    # АДМИНЫ
    # ========================================================

    async def get_all_admins(self) -> list:
        """Получить всех админов из БД."""
        conn = self._get_conn()
        return list(conn.execute('SELECT * FROM admins').fetchall())

    async def get_admins_count(self) -> int:
        conn = self._get_conn()
        cursor = conn.execute('SELECT COUNT(*) AS cnt FROM admins')
        return cursor.fetchone()['cnt']

    async def is_admin(self, user_id: int) -> bool:
        conn = self._get_conn()
        cursor = conn.execute('SELECT 1 FROM admins WHERE user_id = ?', (user_id,))
        return cursor.fetchone() is not None

    async def set_admins(self, admins_data: list):
        """
        Обновить список админов.
        admins_data: [(user_id, username, synced_at), ...]
        synced_at = UTC timestamp (int).
        """
        conn = self._get_conn()
        now = datetime.now(timezone.utc).isoformat()
        conn.execute('DELETE FROM admins')
        for uid, uname in admins_data:
            conn.execute(
                'INSERT INTO admins (user_id, username, synced_at) VALUES (?, ?, ?)',
                (uid, uname, now)
            )
        conn.commit()

    async def add_to_admins(self, user_id: int, username: Optional[str] = None):
        """Добавить пользователя в админы (если ещё нет)."""
        conn = self._get_conn()
        now = datetime.now(timezone.utc).isoformat()
        existing = conn.execute('SELECT 1 FROM admins WHERE user_id = ?', (user_id,)).fetchone()
        if not existing:
            conn.execute(
                'INSERT INTO admins (user_id, username, synced_at) VALUES (?, ?, ?)',
                (user_id, username, now)
            )
            conn.commit()

    async def needs_sync(self, bot, chat_id: int) -> bool:
        """Нужно ли обновить список админов для этого чата?"""
        conn = self._get_conn()
        cursor = conn.execute('SELECT synced_at FROM admins ORDER BY synced_at DESC LIMIT 1')
        row = cursor.fetchone()
        if not row:
            return True
        try:
            synced = datetime.fromisoformat(row['synced_at'])
            if synced.tzinfo is None:
                synced = synced.replace(tzinfo=timezone.utc)
            elapsed = (datetime.now(timezone.utc) - synced).total_seconds()
            return elapsed >= ADMIN_SYNC_INTERVAL
        except Exception:
            return True

    async def refresh_admins_from_chat(self, bot, chat_id: int) -> int:
        """Получить список админов из чата и обновить БД."""
        try:
            administrators = await bot.get_chat_administrators(chat_id)
            admins_data = []
            for admin in administrators:
                user = admin.user
                username = user.username
                admins_data.append((user.id, username))

            await self.set_admins(admins_data)
            count = len(admins_data)
            logger.info(f"Обновлено {count} админов из чата {chat_id}")
            return count
        except Exception as e:
            logger.error(f"Не удалось получить админов чата {chat_id}: {e}")
            return 0

    # ========================================================
    # WHITELIST — привязка к чату
    # ========================================================

    async def add_to_whitelist(self, user_id: int, username: Optional[str] = None,
                               level: int = 1, added_by: Optional[int] = None,
                               chat_id: Optional[int] = None):
        conn = self._get_conn()
        conn.execute(
            'INSERT OR IGNORE INTO whitelist (user_id, chat_id, username, level, added_by) VALUES (?, ?, ?, ?, ?)',
            (user_id, chat_id, username, level, added_by)
        )
        conn.commit()

    async def remove_from_whitelist(self, user_id: int, chat_id: Optional[int] = None):
        conn = self._get_conn()
        if chat_id is not None:
            conn.execute('DELETE FROM whitelist WHERE user_id = ? AND chat_id = ?', (user_id, chat_id))
        else:
            conn.execute('DELETE FROM whitelist WHERE user_id = ?', (user_id,))
        conn.commit()

    async def is_whitelisted(self, user_id: int, chat_id: Optional[int] = None) -> Optional[int]:
        """Возвращает уровень белого списка или None."""
        conn = self._get_conn()
        if chat_id is not None:
            cursor = conn.execute('SELECT level FROM whitelist WHERE user_id = ? AND chat_id = ?', (user_id, chat_id))
        else:
            cursor = conn.execute('SELECT level FROM whitelist WHERE user_id = ?', (user_id,))
        row = cursor.fetchone()
        return row['level'] if row else None

    async def get_whitelist(self, chat_id: Optional[int] = None) -> list:
        conn = self._get_conn()
        if chat_id is not None:
            return list(conn.execute('SELECT * FROM whitelist WHERE chat_id = ? ORDER BY level, user_id', (chat_id,)).fetchall())
        return list(conn.execute('SELECT * FROM whitelist ORDER BY level, user_id').fetchall())

    # ========================================================
    # BLACKLIST — привязка к чату
    # ========================================================

    async def add_to_blacklist(self, user_id: int, username: Optional[str] = None,
                               reason: Optional[str] = None, mode: str = 'reject',
                               added_by: Optional[int] = None, chat_id: Optional[int] = None):
        conn = self._get_conn()
        conn.execute(
            '''INSERT OR IGNORE INTO blacklist (user_id, chat_id, username, reason, mode, added_by) 
               VALUES (?, ?, ?, ?, ?, ?)''',
            (user_id, chat_id, username, reason, mode, added_by)
        )
        conn.commit()

    async def remove_from_blacklist(self, user_id: int, chat_id: Optional[int] = None):
        conn = self._get_conn()
        if chat_id is not None:
            conn.execute('DELETE FROM blacklist WHERE user_id = ? AND chat_id = ?', (user_id, chat_id))
        else:
            conn.execute('DELETE FROM blacklist WHERE user_id = ?', (user_id,))
        conn.commit()

    async def is_blacklisted(self, user_id: int, chat_id: Optional[int] = None) -> Optional[str]:
        conn = self._get_conn()
        if chat_id is not None:
            cursor = conn.execute('SELECT mode FROM blacklist WHERE user_id = ? AND chat_id = ?', (user_id, chat_id))
        else:
            cursor = conn.execute('SELECT mode FROM blacklist WHERE user_id = ?', (user_id,))
        row = cursor.fetchone()
        return row['mode'] if row else None

    async def get_blacklist(self, chat_id: Optional[int] = None) -> list:
        conn = self._get_conn()
        if chat_id is not None:
            return list(conn.execute('SELECT * FROM blacklist WHERE chat_id = ?', (chat_id,)).fetchall())
        return list(conn.execute('SELECT * FROM blacklist').fetchall())

    # ========================================================
    # RULES
    # ========================================================

    async def get_rules(self) -> str:
        """Получить текст правил."""
        conn = self._get_conn()
        cursor = conn.execute('SELECT text FROM rules WHERE id = 1')
        row = cursor.fetchone()
        if row and row['text']:
            return row['text']
        # Дефолтные правила
        default = ("📜 Правила дворца:\n\n"
                   "1. Уважайте друг друга\n"
                   "2. Без спама и рекламы\n"
                   "3. Без неприемлемого контента\n"
                   "4. Без ссылок (если не разрешено)\n"
                   "5. Без флуда и частых сообщений\n"
                   "6. Выполняйте команды администраторов\n\n"
                   "Нарушение правил ведёт к предупреждению, муту или бану.")
        await self.set_rules(default)
        return default

    async def set_rules(self, text: str):
        """Сохранить новые правила."""
        conn = self._get_conn()
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            'UPDATE rules SET text = ?, updated_at = ? WHERE id = 1',
            (text, now)
        )
        if conn.changes == 0:
            conn.execute(
                'INSERT INTO rules (id, text, updated_at) VALUES (1, ?, ?)',
                (text, now)
            )
        conn.commit()

    # ========================================================
    # USER ATTEMPTS (проверка правил) — привязка к чату
    # ========================================================

    async def get_user_attempts(self, user_id: int, chat_id: int) -> dict:
        """Получить попытки пользователя."""
        conn = self._get_conn()
        cursor = conn.execute(
            'SELECT * FROM user_attempts WHERE user_id = ? AND chat_id = ?',
            (user_id, chat_id)
        )
        row = cursor.fetchone()
        if row:
            return dict(row)
        return {'user_id': user_id, 'chat_id': chat_id, 'attempts': 0, 'passed': 0, 'last_attempt': None}

    async def increment_attempts(self, user_id: int, chat_id: int):
        """Увеличить счётчик попыток."""
        conn = self._get_conn()
        now = datetime.now(timezone.utc).isoformat()
        existing = conn.execute(
            'SELECT attempts, passed FROM user_attempts WHERE user_id = ? AND chat_id = ?',
            (user_id, chat_id)
        ).fetchone()
        if existing and existing['passed']:
            return  # Уже прошёл
        current = existing['attempts'] if existing else 0
        if existing:
            conn.execute(
                'UPDATE user_attempts SET attempts = ?, last_attempt = ? WHERE user_id = ? AND chat_id = ?',
                (current + 1, now, user_id, chat_id)
            )
        else:
            conn.execute(
                'INSERT INTO user_attempts (user_id, chat_id, attempts, last_attempt) VALUES (?, ?, ?, ?)',
                (user_id, chat_id, current + 1, now)
            )
        conn.commit()

    async def mark_passed(self, user_id: int, chat_id: int):
        """Пометить что пользователь прошёл проверку."""
        conn = self._get_conn()
        conn.execute(
            'UPDATE user_attempts SET passed = 1, attempts = 0 WHERE user_id = ? AND chat_id = ?',
            (user_id, chat_id)
        )
        conn.commit()

    async def reset_attempts(self, user_id: int, chat_id: int):
        """Сбросить попытки пользователя."""
        conn = self._get_conn()
        conn.execute(
            'DELETE FROM user_attempts WHERE user_id = ? AND chat_id = ?',
            (user_id, chat_id)
        )
        conn.commit()

    # ========================================================
    # JOIN LOGS — с привязкой к чату
    # ========================================================

    async def log_join(self, user_id: int, username: Optional[str], action: str,
                       reason: Optional[str] = None, admin_id: Optional[int] = None,
                       chat_id: Optional[int] = None):
        conn = self._get_conn()
        conn.execute(
            'INSERT INTO join_logs (chat_id, user_id, username, action, reason, admin_id) VALUES (?, ?, ?, ?, ?, ?)',
            (chat_id, user_id, username, action, reason, admin_id)
        )
        conn.commit()

    async def get_join_logs(self, limit: int = 50, chat_id: Optional[int] = None) -> list:
        conn = self._get_conn()
        if chat_id is not None:
            return list(conn.execute(
                'SELECT * FROM join_logs WHERE chat_id = ? ORDER BY created_at DESC LIMIT ?',
                (chat_id, limit)
            ).fetchall())
        return list(conn.execute(
            'SELECT * FROM join_logs ORDER BY created_at DESC LIMIT ?', (limit,)
        ).fetchall())

    # ========================================================
    # MODERATION LOGS — с привязкой к чату
    # ========================================================

    async def log_moderation(self, user_id: int, username: Optional[str], action: str,
                             reason: Optional[str] = None, admin_id: Optional[int] = None,
                             message_id: Optional[int] = None,
                             chat_id: Optional[int] = None):
        conn = self._get_conn()
        conn.execute(
            'INSERT INTO moderation_logs (chat_id, user_id, username, action, reason, admin_id, message_id) VALUES (?, ?, ?, ?, ?, ?, ?)',
            (chat_id, user_id, username, action, reason, admin_id, message_id)
        )
        conn.commit()

    async def get_moderation_logs(self, limit: int = 50, chat_id: Optional[int] = None) -> list:
        conn = self._get_conn()
        if chat_id is not None:
            return list(conn.execute(
                'SELECT * FROM moderation_logs WHERE chat_id = ? ORDER BY created_at DESC LIMIT ?',
                (chat_id, limit)
            ).fetchall())
        return list(conn.execute(
            'SELECT * FROM moderation_logs ORDER BY created_at DESC LIMIT ?', (limit,)
        ).fetchall())

    # ========================================================
    # MUTE LOG — с привязкой к чату
    # ========================================================

    async def log_mute(self, user_id: int, username: Optional[str], muted_until: str,
                       reason: Optional[str] = None, admin_id: Optional[int] = None,
                       chat_id: Optional[int] = None):
        conn = self._get_conn()
        conn.execute(
            'INSERT INTO mute_log (chat_id, user_id, username, muted_until, reason, admin_id) VALUES (?, ?, ?, ?, ?, ?)',
            (chat_id, user_id, username, muted_until, reason, admin_id)
        )
        conn.commit()

    async def get_mute_log(self, limit: int = 50, chat_id: Optional[int] = None) -> list:
        conn = self._get_conn()
        if chat_id is not None:
            return list(conn.execute(
                'SELECT * FROM mute_log WHERE chat_id = ? ORDER BY created_at DESC LIMIT ?',
                (chat_id, limit)
            ).fetchall())
        return list(conn.execute(
            'SELECT * FROM mute_log ORDER BY created_at DESC LIMIT ?', (limit,)
        ).fetchall())

    # ========================================================
    # HELPERS
    # ========================================================

    async def reset_all(self):
        """Очистить все таблицы (для отладки)."""
        conn = self._get_conn()
        for table in ['admins', 'whitelist', 'blacklist', 'join_logs',
                      'moderation_logs', 'mute_log', 'rules', 'user_attempts']:
            conn.execute(f'DELETE FROM {table}')
        conn.commit()
