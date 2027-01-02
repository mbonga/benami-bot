"""SQLite для Бен-Ами. Списки, права, правила, попытки и журналы — по чатам."""

import asyncio
import calendar
import logging
import sqlite3
import time
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

ADMIN_SYNC_INTERVAL = 3600
ADMIN_REFRESH_MARGIN = 300
MSK = ZoneInfo('Europe/Moscow')
DEFAULT_RULES = (
    'Я Бен-Ами, хранитель дворца. Уважай собеседника, даже если не согласен.\n'
    'Не спамь и не флуди. Прежде чем оставить рекламу или ссылку, спроси стражу.'
)
_APPLICATION_ID = 0x42414D49  # BAMI: не принимаем чужую БД с таким же user_version.
_SCHEMA_VERSION = 10
_KNOWN_USERS_TABLE = '''CREATE TABLE known_users (
    chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, username TEXT NOT NULL,
    first_name TEXT, last_name TEXT, language_code TEXT,
    is_premium INTEGER NOT NULL DEFAULT 0, is_bot INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL, PRIMARY KEY (chat_id, user_id))'''
_KNOWN_USERS_INDEX = 'CREATE INDEX known_users_name ON known_users(chat_id, username COLLATE NOCASE)'
_L2_ADMINS_TABLE = '''CREATE TABLE l2_admins (
    chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, granted_at TEXT NOT NULL,
    PRIMARY KEY (chat_id, user_id))'''
_CHAT_LOCK_TABLE = '''CREATE TABLE chat_lock (
    chat_id INTEGER PRIMARY KEY, locked INTEGER NOT NULL DEFAULT 0,
    saved_permissions TEXT, updated_at TEXT NOT NULL)'''
_MUSIC_HISTORY_TABLE = '''CREATE TABLE music_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, kind TEXT NOT NULL,
    filename TEXT NOT NULL, played_at TEXT NOT NULL)'''
_MUSIC_HISTORY_INDEX = 'CREATE INDEX music_history_recent ON music_history(chat_id, kind, played_at)'
_SCHEDULE_EVENTS_TABLE = '''CREATE TABLE schedule_events (
    chat_id INTEGER NOT NULL, action TEXT NOT NULL, day TEXT NOT NULL,
    done_at TEXT NOT NULL, PRIMARY KEY (chat_id, action, day))'''
_ALLOWED_LINK_DOMAINS_TABLE = '''CREATE TABLE allowed_link_domains (
    chat_id INTEGER NOT NULL, domain TEXT NOT NULL, added_by INTEGER,
    added_at TEXT NOT NULL, PRIMARY KEY (chat_id, domain))'''
_REPOST_SETTINGS_TABLE = '''CREATE TABLE repost_settings (
    chat_id INTEGER PRIMARY KEY, allow_reposts INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL)'''
_REPOST_SOURCES_TABLE = '''CREATE TABLE repost_sources (
    chat_id INTEGER NOT NULL, source_id INTEGER NOT NULL, source_type TEXT NOT NULL,
    title TEXT, username TEXT, list_type TEXT NOT NULL CHECK (list_type IN ('white', 'black')),
    added_by INTEGER, added_at TEXT NOT NULL, PRIMARY KEY (chat_id, source_id))'''
_GUARD_SETTINGS_TABLE = '''CREATE TABLE guard_settings (
    chat_id INTEGER PRIMARY KEY, block_add_users INTEGER NOT NULL DEFAULT 0,
    block_add_bots INTEGER NOT NULL DEFAULT 0, warn_limit INTEGER NOT NULL DEFAULT 4,
    warn_ttl_months INTEGER NOT NULL DEFAULT 1, profanity_warn INTEGER NOT NULL DEFAULT 1,
    forbidden_pattern TEXT, night_lock_enabled INTEGER NOT NULL DEFAULT 0,
    schedule_music_enabled INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL)'''
_WARNINGS_TABLE = '''CREATE TABLE warnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
    username TEXT, reason TEXT, kind TEXT NOT NULL, admin_id INTEGER,
    created_at TEXT NOT NULL, expires_at TEXT NOT NULL)'''
_WARNINGS_INDEX = 'CREATE INDEX warnings_user ON warnings(chat_id, user_id, expires_at)'
_KNOWN_CHATS_TABLE = '''CREATE TABLE known_chats (
    chat_id INTEGER PRIMARY KEY, title TEXT, chat_type TEXT, username TEXT,
    first_seen_at TEXT NOT NULL)'''
_SCHEMA = (
    '''CREATE TABLE admins (
        chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, username TEXT,
        PRIMARY KEY (chat_id, user_id))''',
    '''CREATE TABLE admin_sync (
        chat_id INTEGER PRIMARY KEY, synced_at INTEGER NOT NULL)''',
    '''CREATE TABLE whitelist (
        chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, username TEXT,
        level INTEGER NOT NULL CHECK (level IN (1, 2)), added_by INTEGER, added_at TEXT NOT NULL,
        local_guard INTEGER NOT NULL DEFAULT 0 CHECK (local_guard IN (0, 1) AND (local_guard = 0 OR level = 2)),
        PRIMARY KEY (chat_id, user_id))''',
    '''CREATE TABLE blacklist (
        chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, username TEXT, reason TEXT,
        mode TEXT NOT NULL CHECK (mode IN ('reject', 'reject_and_ban')), added_by INTEGER, added_at TEXT NOT NULL,
        PRIMARY KEY (chat_id, user_id))''',
    '''CREATE TABLE rules (
        chat_id INTEGER PRIMARY KEY, text TEXT NOT NULL, updated_at TEXT NOT NULL)''',
    '''CREATE TABLE user_attempts (
        chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
        last_attempt TEXT NOT NULL, passed INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (chat_id, user_id))''',
    '''CREATE TABLE join_logs (
        id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, username TEXT,
        action TEXT NOT NULL, reason TEXT, admin_id INTEGER, created_at TEXT NOT NULL)''',
    '''CREATE TABLE moderation_logs (
        id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, username TEXT,
        action TEXT NOT NULL, reason TEXT, admin_id INTEGER, message_id INTEGER, created_at TEXT NOT NULL)''',
    '''CREATE TABLE mute_log (
        id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, username TEXT,
        muted_until TEXT, reason TEXT, admin_id INTEGER, created_at TEXT NOT NULL)''',
    'CREATE INDEX join_history ON join_logs(chat_id, created_at DESC, id DESC)',
    'CREATE INDEX moderation_history ON moderation_logs(chat_id, created_at DESC, id DESC)',
    'CREATE INDEX mute_history ON mute_log(chat_id, created_at DESC, id DESC)',
    _KNOWN_USERS_TABLE,
    _KNOWN_USERS_INDEX,
    _L2_ADMINS_TABLE,
    _CHAT_LOCK_TABLE,
    _MUSIC_HISTORY_TABLE,
    _MUSIC_HISTORY_INDEX,
    _SCHEDULE_EVENTS_TABLE,
    _ALLOWED_LINK_DOMAINS_TABLE,
    _REPOST_SETTINGS_TABLE,
    _REPOST_SOURCES_TABLE,
    _GUARD_SETTINGS_TABLE,
    _WARNINGS_TABLE,
    _WARNINGS_INDEX,
    _KNOWN_CHATS_TABLE,
)


def _now() -> str:
    """Один формат и часовой пояс для сортировки и показа всех событий."""
    return datetime.now(MSK).isoformat(timespec='microseconds')


def _add_months(moment: datetime, months: int) -> datetime:
    total = moment.month - 1 + months
    year = moment.year + total // 12
    month = total % 12 + 1
    day = min(moment.day, calendar.monthrange(year, month)[1])
    return moment.replace(year=year, month=month, day=day)


class Database:
    def __init__(self, uri: str = 'sqlite:///bot.db'):
        self.db_path = uri.removeprefix('sqlite:///')
        self._conn: Optional[sqlite3.Connection] = None
        self._refresh_locks: dict[int, asyncio.Lock] = {}

    async def initialize(self):
        """Создать схему атомарно. Старую БД не стираем и не наследуем её глобальные права."""
        if self._conn is not None:
            return
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                conn.execute('BEGIN IMMEDIATE')
                version = conn.execute('PRAGMA user_version').fetchone()[0]
                app = conn.execute('PRAGMA application_id').fetchone()[0]
                if app == _APPLICATION_ID and version == 1:
                    # v1 → v2: кэш участников для поиска по @username внутри группы.
                    conn.execute(_KNOWN_USERS_TABLE)
                    conn.execute(_KNOWN_USERS_INDEX)
                    conn.execute('PRAGMA user_version = 2')
                    version = 2
                    logger.info('База данных обновлена до версии 2')
                if app == _APPLICATION_ID and version == 2:
                    # v2 → v3: отметка, что права администратора Telegram выданы ботом через L2.
                    conn.execute(_L2_ADMINS_TABLE)
                    conn.execute('PRAGMA user_version = 3')
                    version = 3
                    logger.info('База данных обновлена до версии 3')
                if app == _APPLICATION_ID and version == 3:
                    # v3 → v4: закрытие группы, расписание и память проигранной музыки.
                    conn.execute(_CHAT_LOCK_TABLE)
                    conn.execute(_MUSIC_HISTORY_TABLE)
                    conn.execute(_MUSIC_HISTORY_INDEX)
                    conn.execute(_SCHEDULE_EVENTS_TABLE)
                    conn.execute('PRAGMA user_version = 4')
                    version = 4
                    logger.info('База данных обновлена до версии 4')
                if app == _APPLICATION_ID and version == 4:
                    # v4 → v5: белый список доменов для ссылок по чатам.
                    conn.execute(_ALLOWED_LINK_DOMAINS_TABLE)
                    conn.execute('PRAGMA user_version = 5')
                    version = 5
                    logger.info('База данных обновлена до версии 5')
                if app == _APPLICATION_ID and version == 5:
                    # v5 → v6: настройка репостов и списки источников по чатам.
                    conn.execute(_REPOST_SETTINGS_TABLE)
                    conn.execute(_REPOST_SOURCES_TABLE)
                    conn.execute('PRAGMA user_version = 6')
                    version = 6
                    logger.info('База данных обновлена до версии 6')
                if app == _APPLICATION_ID and version == 6:
                    # v6 → v7: предупреждения и настройки стражи по чатам.
                    conn.execute(_GUARD_SETTINGS_TABLE)
                    conn.execute(_WARNINGS_TABLE)
                    conn.execute(_WARNINGS_INDEX)
                    conn.execute('PRAGMA user_version = 7')
                    version = 7
                    logger.info('База данных обновлена до версии 7')
                if app == _APPLICATION_ID and version == 7:
                    # v7 → v8: чаты, в которых бот был замечен, для /chats.
                    conn.execute(_KNOWN_CHATS_TABLE)
                    conn.execute('PRAGMA user_version = 8')
                    version = 8
                    logger.info('База данных обновлена до версии 8')
                if app == _APPLICATION_ID and version == 8:
                    # v8 → v9: расширенный профиль пользователей для журналов.
                    existing = {row[1] for row in conn.execute('PRAGMA table_info(known_users)')}
                    if not existing:
                        conn.execute(_KNOWN_USERS_TABLE)
                        conn.execute(_KNOWN_USERS_INDEX)
                    else:
                        for column, definition in (
                            ('first_name', 'TEXT'), ('last_name', 'TEXT'),
                            ('language_code', 'TEXT'),
                            ('is_premium', 'INTEGER NOT NULL DEFAULT 0'),
                            ('is_bot', 'INTEGER NOT NULL DEFAULT 0'),
                        ):
                            if column not in existing:
                                conn.execute(f'ALTER TABLE known_users ADD COLUMN {column} {definition}')
                    conn.execute('PRAGMA user_version = 9')
                    version = 9
                    logger.info('База данных обновлена до версии 9')
                if app == _APPLICATION_ID and version == 9:
                    # v9 → v10: ночная блокировка и музыка — отдельные настройки чата.
                    existing = {row[1] for row in conn.execute('PRAGMA table_info(guard_settings)')}
                    if not existing:
                        conn.execute(_GUARD_SETTINGS_TABLE)
                    else:
                        for column, definition in (
                            ('night_lock_enabled', 'INTEGER NOT NULL DEFAULT 0'),
                            ('schedule_music_enabled', 'INTEGER NOT NULL DEFAULT 0'),
                        ):
                            if column not in existing:
                                conn.execute(f'ALTER TABLE guard_settings ADD COLUMN {column} {definition}')
                    conn.execute('PRAGMA user_version = 10')
                    version = 10
                    logger.info('База данных обновлена до версии 10')
                if (app, version) != (_APPLICATION_ID, _SCHEMA_VERSION):
                    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name NOT GLOB 'sqlite_*' LIMIT 1").fetchone()
                    if exists or version or app:
                        raise RuntimeError(
                            'Несовместимая схема SQLite. Старая БД оставлена без изменений. '
                            'Укажи новый database_uri либо выполни ручную миграцию с привязкой к чатам.'
                        )
                    for statement in _SCHEMA:
                        conn.execute(statement)
                    conn.execute(f'PRAGMA application_id = {_APPLICATION_ID}')
                    conn.execute(f'PRAGMA user_version = {_SCHEMA_VERSION}')
        except BaseException:
            conn.close()
            raise
        self._conn = conn
        logger.info('База данных инициализирована')

    async def close(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _chat_conn(self, chat_id: int) -> sqlite3.Connection:
        if type(chat_id) is not int:
            raise ValueError('Нужен числовой chat_id')
        if self._conn is None:
            raise RuntimeError('Сначала инициализируй базу данных')
        return self._conn

    def _query(self, chat_id: int, sql: str, *args) -> sqlite3.Cursor:
        """Первый параметр запроса всегда chat_id; одиночная запись атомарна."""
        with self._chat_conn(chat_id) as conn:
            return conn.execute(sql, (chat_id, *args))

    def _fresh_admins(self, chat_id: int, max_age: int = ADMIN_SYNC_INTERVAL) -> bool:
        row = self._query(chat_id, 'SELECT synced_at FROM admin_sync WHERE chat_id = ?').fetchone()
        return row is not None and 0 <= time.time() - row['synced_at'] < max_age

    async def needs_sync(self, chat_id: int) -> bool:
        return not self._fresh_admins(chat_id, ADMIN_SYNC_INTERVAL - ADMIN_REFRESH_MARGIN)

    async def set_admins(self, admins_data: list, chat_id: int):
        """Заменить только снимок Telegram одного чата, включая успешный пустой снимок."""
        with self._chat_conn(chat_id) as conn:
            conn.execute('DELETE FROM admins WHERE chat_id = ?', (chat_id,))
            conn.executemany(
                'INSERT INTO admins (chat_id, user_id, username) VALUES (?, ?, ?)',
                ((chat_id, uid, username) for uid, username in admins_data),
            )
            conn.execute(
                '''INSERT INTO admin_sync (chat_id, synced_at) VALUES (?, ?)
                   ON CONFLICT(chat_id) DO UPDATE SET synced_at = excluded.synced_at''',
                (chat_id, int(time.time())),
            )

    async def refresh_admins_from_chat(self, bot, chat_id: int) -> int:
        """Вернуть размер записанного снимка; сетевые и SQL-ошибки не маскировать."""
        self._chat_conn(chat_id)
        # Автообновление и /refresh одной группы не должны записать снимки в обратном порядке.
        lock = self._refresh_locks.setdefault(chat_id, asyncio.Lock())
        async with lock:
            administrators = await bot.get_chat_administrators(chat_id)
            data = [(member.user.id, member.user.username) for member in administrators]
            await self.set_admins(data, chat_id)
            return len(data)

    async def add_to_admins(self, user_id: int, username: Optional[str] = None, *, chat_id: int) -> bool:
        """После входа активировать стражу Бен-Ами, только если владелец не снял L2."""
        result = self._query(chat_id, '''UPDATE whitelist SET local_guard = 1, username = COALESCE(?3, username)
                                        WHERE chat_id = ?1 AND user_id = ?2 AND level = 2''', user_id, username)
        return result.rowcount == 1

    async def is_local_guard(self, user_id: int, chat_id: int) -> bool:
        return self._query(chat_id, 'SELECT 1 FROM whitelist WHERE chat_id = ? AND user_id = ? AND local_guard = 1',
                           user_id).fetchone() is not None

    async def is_admin(self, user_id: int, chat_id: int) -> bool:
        if await self.is_local_guard(user_id, chat_id):
            return True
        return self._fresh_admins(chat_id) and self._query(
            chat_id, 'SELECT 1 FROM admins WHERE chat_id = ? AND user_id = ?', user_id).fetchone() is not None

    async def get_all_admins(self, chat_id: int) -> list:
        fresh = self._fresh_admins(chat_id)
        return self._query(chat_id, '''SELECT chat_id, user_id, MAX(username) AS username FROM (
            SELECT chat_id, user_id, username FROM admins WHERE chat_id = ?1 AND ?2
            UNION ALL SELECT chat_id, user_id, username FROM whitelist WHERE chat_id = ?1 AND local_guard = 1
        ) GROUP BY chat_id, user_id ORDER BY user_id''', fresh).fetchall()

    async def get_admins_count(self, chat_id: int) -> int:
        return len(await self.get_all_admins(chat_id))

    async def add_to_whitelist(self, user_id: int, username: Optional[str] = None,
                               level: int = 1, added_by: Optional[int] = None, *, chat_id: int):
        self._query(chat_id, '''INSERT INTO whitelist (chat_id, user_id, username, level, added_by, added_at)
            VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(chat_id, user_id) DO UPDATE SET
            username = excluded.username, level = excluded.level, added_by = excluded.added_by, added_at = excluded.added_at
            WHERE excluded.level > whitelist.level''', user_id, username, level, added_by, _now())

    async def remove_from_whitelist(self, user_id: int, chat_id: int):
        self._query(chat_id, 'DELETE FROM whitelist WHERE chat_id = ? AND user_id = ?', user_id)

    async def get_whitelist_entry(self, user_id: int, chat_id: int) -> Optional[dict]:
        row = self._query(chat_id, 'SELECT * FROM whitelist WHERE chat_id = ? AND user_id = ?',
                          user_id).fetchone()
        return dict(row) if row else None

    async def remove_l1_from_whitelist(self, user_id: int, chat_id: int) -> bool:
        result = self._query(
            chat_id, 'DELETE FROM whitelist WHERE chat_id = ? AND user_id = ? AND level = 1',
            user_id,
        )
        return result.rowcount > 0

    async def is_whitelisted(self, user_id: int, chat_id: int) -> Optional[int]:
        row = self._query(chat_id, 'SELECT level FROM whitelist WHERE chat_id = ? AND user_id = ?', user_id).fetchone()
        return row['level'] if row else None

    async def get_whitelist(self, chat_id: int) -> list:
        return self._query(chat_id, 'SELECT * FROM whitelist WHERE chat_id = ? ORDER BY level, user_id').fetchall()

    async def add_to_blacklist(self, user_id: int, username: Optional[str] = None,
                               reason: Optional[str] = None, mode: str = 'reject',
                               added_by: Optional[int] = None, *, chat_id: int):
        self._query(chat_id, '''INSERT INTO blacklist (chat_id, user_id, username, reason, mode, added_by, added_at)
            VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(chat_id, user_id) DO UPDATE SET username = excluded.username,
            reason = excluded.reason, mode = excluded.mode, added_by = excluded.added_by, added_at = excluded.added_at''',
            user_id, username, reason, mode, added_by, _now())

    async def remove_from_blacklist(self, user_id: int, chat_id: int):
        self._query(chat_id, 'DELETE FROM blacklist WHERE chat_id = ? AND user_id = ?', user_id)

    async def is_blacklisted(self, user_id: int, chat_id: int) -> Optional[str]:
        row = self._query(chat_id, 'SELECT mode FROM blacklist WHERE chat_id = ? AND user_id = ?', user_id).fetchone()
        return row['mode'] if row else None

    async def get_blacklist(self, chat_id: int) -> list:
        return self._query(chat_id, 'SELECT * FROM blacklist WHERE chat_id = ? ORDER BY user_id').fetchall()

    # ========================================================
    # KNOWN USERS — кэш участников для поиска по @username в этом чате
    # ========================================================

    async def remember_user(self, user_id: int, username: Optional[str], chat_id: int,
                            *, first_name: Optional[str] = None,
                            last_name: Optional[str] = None,
                            language_code: Optional[str] = None,
                            is_premium: bool = False, is_bot: bool = False):
        """Запомнить/обновить профиль участника, виденного в группе."""
        self._query(chat_id, '''INSERT INTO known_users
            (chat_id, user_id, username, first_name, last_name, language_code,
             is_premium, is_bot, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(chat_id, user_id) DO UPDATE SET
            username = CASE WHEN excluded.username <> '' THEN excluded.username
                            ELSE known_users.username END,
            first_name = COALESCE(excluded.first_name, known_users.first_name),
            last_name = COALESCE(excluded.last_name, known_users.last_name),
            language_code = COALESCE(excluded.language_code, known_users.language_code),
            is_premium = excluded.is_premium, is_bot = excluded.is_bot,
            updated_at = excluded.updated_at''',
                    user_id, username.lstrip('@') if username else '',
                    first_name, last_name, language_code,
                    1 if is_premium else 0, 1 if is_bot else 0, _now())

    async def remember_user_object(self, user, chat_id: int):
        """Сохранить все доступные поля Telegram User."""
        await self.remember_user(
            user.id, getattr(user, 'username', None), chat_id,
            first_name=getattr(user, 'first_name', None),
            last_name=getattr(user, 'last_name', None),
            language_code=getattr(user, 'language_code', None),
            is_premium=bool(getattr(user, 'is_premium', False)),
            is_bot=bool(getattr(user, 'is_bot', False)),
        )

    async def get_known_user(self, user_id: int, chat_id: int) -> Optional[dict]:
        row = self._query(
            chat_id, 'SELECT * FROM known_users WHERE chat_id = ? AND user_id = ?',
            user_id,
        ).fetchone()
        return dict(row) if row else None

    async def find_user_by_username(self, chat_id: int, username: str) -> Optional[int]:
        """Найти ID по @username среди знакомых чату людей, списков и журналов."""
        name = username.lstrip('@').strip()
        if not name:
            return None
        queries = (
            '''SELECT user_id FROM known_users
               WHERE chat_id = ? AND username = ? COLLATE NOCASE
               ORDER BY updated_at DESC LIMIT 1''',
            'SELECT user_id FROM admins WHERE chat_id = ? AND username = ? COLLATE NOCASE LIMIT 1',
            'SELECT user_id FROM whitelist WHERE chat_id = ? AND username = ? COLLATE NOCASE LIMIT 1',
            'SELECT user_id FROM blacklist WHERE chat_id = ? AND username = ? COLLATE NOCASE LIMIT 1',
            '''SELECT user_id FROM join_logs
               WHERE chat_id = ? AND username = ? COLLATE NOCASE
               ORDER BY created_at DESC, id DESC LIMIT 1''',
        )
        for query in queries:
            row = self._query(chat_id, query, name).fetchone()
            if row:
                return row['user_id']
        return None

    # ========================================================
    # L2 ADMIN GRANTS — права администратора Telegram, выданные ботом
    # ========================================================

    async def record_l2_admin(self, user_id: int, chat_id: int):
        """Запомнить, что бот выдал участнику права администратора через L2."""
        self._query(chat_id, '''INSERT INTO l2_admins (chat_id, user_id, granted_at) VALUES (?, ?, ?)
            ON CONFLICT(chat_id, user_id) DO UPDATE SET granted_at = excluded.granted_at''',
            user_id, _now())

    async def has_l2_admin_grant(self, user_id: int, chat_id: int) -> bool:
        row = self._query(chat_id, 'SELECT 1 FROM l2_admins WHERE chat_id = ? AND user_id = ?',
                          user_id).fetchone()
        return row is not None

    async def clear_l2_admin_grant(self, user_id: int, chat_id: int):
        self._query(chat_id, 'DELETE FROM l2_admins WHERE chat_id = ? AND user_id = ?', user_id)

    async def get_rules(self, chat_id: int) -> str:
        row = self._query(chat_id, 'SELECT text FROM rules WHERE chat_id = ?').fetchone()
        return row['text'] if row else DEFAULT_RULES

    async def set_rules(self, text: str, chat_id: int):
        self._query(chat_id, '''INSERT INTO rules (chat_id, text, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET text = excluded.text, updated_at = excluded.updated_at''', text, _now())

    async def get_user_attempts(self, user_id: int, chat_id: int) -> dict:
        row = self._query(chat_id, 'SELECT * FROM user_attempts WHERE chat_id = ? AND user_id = ?', user_id).fetchone()
        if row:
            return dict(row)
        return {'user_id': user_id, 'chat_id': chat_id, 'attempts': 0, 'passed': 0, 'last_attempt': None}

    async def increment_attempts(self, user_id: int, chat_id: int):
        self._query(chat_id, '''INSERT INTO user_attempts (chat_id, user_id, attempts, last_attempt) VALUES (?, ?, 1, ?)
            ON CONFLICT(chat_id, user_id) DO UPDATE SET attempts = user_attempts.attempts + 1,
            last_attempt = excluded.last_attempt WHERE user_attempts.passed = 0''', user_id, _now())

    async def mark_passed(self, user_id: int, chat_id: int):
        self._query(chat_id, '''INSERT INTO user_attempts (chat_id, user_id, passed, last_attempt) VALUES (?, ?, 1, ?)
            ON CONFLICT(chat_id, user_id) DO UPDATE SET attempts = 0, passed = 1, last_attempt = excluded.last_attempt''',
            user_id, _now())

    async def reset_attempts(self, user_id: int, chat_id: int):
        self._query(chat_id, 'DELETE FROM user_attempts WHERE chat_id = ? AND user_id = ?', user_id)

    async def log_join(self, user_id: int, username: Optional[str], action: str,
                       reason: Optional[str] = None, admin_id: Optional[int] = None, *, chat_id: int):
        self._query(chat_id, '''INSERT INTO join_logs (chat_id, user_id, username, action, reason, admin_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)''', user_id, username, action, reason, admin_id, _now())

    async def get_join_logs(self, chat_id: int, limit: int = 50) -> list:
        return self._query(chat_id, '''SELECT join_logs.*,
                ku.first_name AS user_first_name, ku.last_name AS user_last_name,
                ku.username AS user_known_username, ku.language_code AS user_language_code,
                ku.is_premium AS user_is_premium, ku.is_bot AS user_is_bot
            FROM join_logs LEFT JOIN known_users ku
              ON ku.chat_id = join_logs.chat_id AND ku.user_id = join_logs.user_id
            WHERE join_logs.chat_id = ? ORDER BY join_logs.created_at DESC, join_logs.id DESC
            LIMIT ?''', limit).fetchall()

    async def get_join_logs_since(self, chat_id: int, since: str, limit: int = 5000) -> list:
        return self._query(chat_id, '''SELECT join_logs.*,
                ku.first_name AS user_first_name, ku.last_name AS user_last_name,
                ku.username AS user_known_username, ku.language_code AS user_language_code,
                ku.is_premium AS user_is_premium, ku.is_bot AS user_is_bot
            FROM join_logs LEFT JOIN known_users ku
              ON ku.chat_id = join_logs.chat_id AND ku.user_id = join_logs.user_id
            WHERE join_logs.chat_id = ? AND join_logs.created_at >= ?
            ORDER BY join_logs.created_at DESC, join_logs.id DESC LIMIT ?''',
                           since, limit).fetchall()

    async def log_moderation(self, user_id: int, username: Optional[str], action: str,
                             reason: Optional[str] = None, admin_id: Optional[int] = None,
                             message_id: Optional[int] = None, *, chat_id: int):
        self._query(chat_id, '''INSERT INTO moderation_logs (chat_id, user_id, username, action, reason, admin_id, message_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)''', user_id, username, action, reason, admin_id, message_id, _now())

    async def get_moderation_logs(self, chat_id: int, limit: int = 50) -> list:
        return self._query(chat_id, '''SELECT moderation_logs.*,
                ku.first_name AS user_first_name, ku.last_name AS user_last_name,
                ku.username AS user_known_username, ku.language_code AS user_language_code,
                ku.is_premium AS user_is_premium, ku.is_bot AS user_is_bot
            FROM moderation_logs LEFT JOIN known_users ku
              ON ku.chat_id = moderation_logs.chat_id AND ku.user_id = moderation_logs.user_id
            WHERE moderation_logs.chat_id = ?
            ORDER BY moderation_logs.created_at DESC, moderation_logs.id DESC LIMIT ?''',
                           limit).fetchall()

    async def get_moderation_logs_since(self, chat_id: int, since: str, limit: int = 5000) -> list:
        return self._query(chat_id, '''SELECT moderation_logs.*,
                ku.first_name AS user_first_name, ku.last_name AS user_last_name,
                ku.username AS user_known_username, ku.language_code AS user_language_code,
                ku.is_premium AS user_is_premium, ku.is_bot AS user_is_bot
            FROM moderation_logs LEFT JOIN known_users ku
              ON ku.chat_id = moderation_logs.chat_id AND ku.user_id = moderation_logs.user_id
            WHERE moderation_logs.chat_id = ? AND moderation_logs.created_at >= ?
            ORDER BY moderation_logs.created_at DESC, moderation_logs.id DESC LIMIT ?''',
                           since, limit).fetchall()

    async def log_mute(self, user_id: int, username: Optional[str], muted_until: Optional[str],
                       reason: Optional[str] = None, admin_id: Optional[int] = None, *, chat_id: int):
        self._query(chat_id, '''INSERT INTO mute_log (chat_id, user_id, username, muted_until, reason, admin_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)''', user_id, username, muted_until, reason, admin_id, _now())

    async def get_mute_log(self, chat_id: int, limit: int = 50) -> list:
        return self._query(chat_id, '''SELECT mute_log.*,
                ku.first_name AS user_first_name, ku.last_name AS user_last_name,
                ku.username AS user_known_username, ku.language_code AS user_language_code,
                ku.is_premium AS user_is_premium, ku.is_bot AS user_is_bot
            FROM mute_log LEFT JOIN known_users ku
              ON ku.chat_id = mute_log.chat_id AND ku.user_id = mute_log.user_id
            WHERE mute_log.chat_id = ?
            ORDER BY mute_log.created_at DESC, mute_log.id DESC LIMIT ?''',
                           limit).fetchall()

    async def get_mute_log_since(self, chat_id: int, since: str, limit: int = 5000) -> list:
        return self._query(chat_id, '''SELECT mute_log.*,
                ku.first_name AS user_first_name, ku.last_name AS user_last_name,
                ku.username AS user_known_username, ku.language_code AS user_language_code,
                ku.is_premium AS user_is_premium, ku.is_bot AS user_is_bot
            FROM mute_log LEFT JOIN known_users ku
              ON ku.chat_id = mute_log.chat_id AND ku.user_id = mute_log.user_id
            WHERE mute_log.chat_id = ? AND mute_log.created_at >= ?
            ORDER BY mute_log.created_at DESC, mute_log.id DESC LIMIT ?''',
                           since, limit).fetchall()

    # ========================================================
    # ЗАКРЫТИЕ ГРУППЫ, РАСПИСАНИЕ И ПАМЯТЬ МУЗЫКИ
    # ========================================================

    async def get_chat_lock(self, chat_id: int) -> Optional[dict]:
        row = self._query(chat_id, 'SELECT * FROM chat_lock WHERE chat_id = ?').fetchone()
        return dict(row) if row else None

    async def set_chat_lock(self, chat_id: int, locked: bool, saved_permissions: Optional[str]):
        self._query(chat_id, '''INSERT INTO chat_lock (chat_id, locked, saved_permissions, updated_at)
            VALUES (?, ?, ?, ?) ON CONFLICT(chat_id) DO UPDATE SET locked = excluded.locked,
            saved_permissions = excluded.saved_permissions, updated_at = excluded.updated_at''',
                    1 if locked else 0, saved_permissions, _now())

    async def schedule_event_done(self, chat_id: int, action: str, day: str) -> bool:
        row = self._query(
            chat_id, 'SELECT 1 FROM schedule_events WHERE chat_id = ? AND action = ? AND day = ?',
            action, day).fetchone()
        return row is not None

    async def mark_schedule_event(self, chat_id: int, action: str, day: str):
        self._query(chat_id, '''INSERT OR IGNORE INTO schedule_events (chat_id, action, day, done_at)
            VALUES (?, ?, ?, ?)''', action, day, _now())

    async def remember_music(self, chat_id: int, kind: str, filename: str):
        self._query(chat_id, 'INSERT INTO music_history (chat_id, kind, filename, played_at) VALUES (?, ?, ?, ?)',
                    kind, filename, _now())

    async def recent_music_filenames(self, chat_id: int, kind: str, days: int) -> list:
        cutoff = (datetime.now(MSK) - timedelta(days=days)).isoformat(timespec='microseconds')
        rows = self._query(chat_id, '''SELECT filename FROM music_history
            WHERE chat_id = ? AND kind = ? AND played_at >= ?
            GROUP BY filename ORDER BY MAX(played_at) DESC''', kind, cutoff).fetchall()
        return [row['filename'] for row in rows]

    async def last_music_played(self, chat_id: int, kind: str) -> dict:
        rows = self._query(chat_id, '''SELECT filename, MAX(played_at) AS last_played FROM music_history
            WHERE chat_id = ? AND kind = ? GROUP BY filename''', kind).fetchall()
        return {row['filename']: row['last_played'] for row in rows}

    # ========================================================
    # БЕЛЫЙ СПИСОК ДОМЕНОВ ДЛЯ ССЫЛОК
    # ========================================================

    async def add_allowed_domain(self, chat_id: int, domain: str,
                                 added_by: Optional[int] = None) -> bool:
        result = self._query(chat_id, '''INSERT OR IGNORE INTO allowed_link_domains
            (chat_id, domain, added_by, added_at) VALUES (?, ?, ?, ?)''',
                             domain, added_by, _now())
        return result.rowcount > 0

    async def remove_allowed_domain(self, chat_id: int, domain: str) -> bool:
        result = self._query(chat_id,
                             'DELETE FROM allowed_link_domains WHERE chat_id = ? AND domain = ?',
                             domain)
        return result.rowcount > 0

    async def get_allowed_domains(self, chat_id: int) -> list:
        rows = self._query(chat_id, '''SELECT domain FROM allowed_link_domains
            WHERE chat_id = ? ORDER BY domain''').fetchall()
        return [row['domain'] for row in rows]

    # ========================================================
    # НАСТРОЙКА РЕПОСТОВ И СПИСКИ ИСТОЧНИКОВ
    # ========================================================

    async def get_reposts_allowed(self, chat_id: int) -> bool:
        row = self._query(chat_id, 'SELECT allow_reposts FROM repost_settings WHERE chat_id = ?').fetchone()
        return bool(row['allow_reposts']) if row else True

    async def set_reposts_allowed(self, chat_id: int, allowed: bool):
        self._query(chat_id, '''INSERT INTO repost_settings (chat_id, allow_reposts, updated_at)
            VALUES (?, ?, ?) ON CONFLICT(chat_id) DO UPDATE SET
            allow_reposts = excluded.allow_reposts, updated_at = excluded.updated_at''',
                    1 if allowed else 0, _now())

    async def get_repost_list_type(self, chat_id: int, source_id: int) -> Optional[str]:
        row = self._query(chat_id,
                          'SELECT list_type FROM repost_sources WHERE chat_id = ? AND source_id = ?',
                          source_id).fetchone()
        return row['list_type'] if row else None

    async def set_repost_source(self, chat_id: int, source_id: int, source_type: str,
                                title: Optional[str], username: Optional[str],
                                list_type: str, added_by: Optional[int] = None):
        self._query(chat_id, '''INSERT INTO repost_sources
            (chat_id, source_id, source_type, title, username, list_type, added_by, added_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, source_id) DO UPDATE SET
            source_type = excluded.source_type, title = excluded.title, username = excluded.username,
            list_type = excluded.list_type, added_by = excluded.added_by, added_at = excluded.added_at''',
                    source_id, source_type, title, username, list_type, added_by, _now())

    async def remove_repost_source(self, chat_id: int, source_id: int) -> bool:
        result = self._query(chat_id,
                             'DELETE FROM repost_sources WHERE chat_id = ? AND source_id = ?',
                             source_id)
        return result.rowcount > 0

    async def get_repost_sources(self, chat_id: int, list_type: Optional[str] = None) -> list:
        if list_type is None:
            rows = self._query(chat_id, '''SELECT * FROM repost_sources WHERE chat_id = ?
                ORDER BY source_type, source_id''').fetchall()
        else:
            rows = self._query(chat_id, '''SELECT * FROM repost_sources WHERE chat_id = ?
                AND list_type = ? ORDER BY source_type, source_id''', list_type).fetchall()
        return [dict(row) for row in rows]

    async def find_repost_source_by_username(self, chat_id: int, username: str) -> Optional[dict]:
        name = username.lstrip('@').strip()
        if not name:
            return None
        row = self._query(chat_id, '''SELECT * FROM repost_sources
            WHERE chat_id = ? AND username = ? COLLATE NOCASE LIMIT 1''', name).fetchone()
        return dict(row) if row else None

    # ========================================================
    # НАСТРОЙКИ СТРАЖИ И ПРЕДУПРЕЖДЕНИЯ
    # ========================================================

    async def get_guard_settings(self, chat_id: int) -> dict:
        row = self._query(chat_id, 'SELECT * FROM guard_settings WHERE chat_id = ?').fetchone()
        if not row:
            return {
                'block_add_users': False, 'block_add_bots': False,
                'warn_limit': 4, 'warn_ttl_months': 1,
                'profanity_warn': True, 'forbidden_pattern': None,
                'night_lock_enabled': False, 'schedule_music_enabled': False,
            }
        return {
            'block_add_users': bool(row['block_add_users']),
            'block_add_bots': bool(row['block_add_bots']),
            'warn_limit': row['warn_limit'],
            'warn_ttl_months': row['warn_ttl_months'],
            'profanity_warn': bool(row['profanity_warn']),
            'forbidden_pattern': row['forbidden_pattern'],
            'night_lock_enabled': bool(row['night_lock_enabled']),
            'schedule_music_enabled': bool(row['schedule_music_enabled']),
        }

    async def update_guard_settings(self, chat_id: int, **changes):
        allowed = {'block_add_users', 'block_add_bots', 'warn_limit',
                   'warn_ttl_months', 'profanity_warn', 'forbidden_pattern',
                   'night_lock_enabled', 'schedule_music_enabled'}
        unknown = set(changes) - allowed
        if unknown:
            raise ValueError(f'Неизвестные настройки: {sorted(unknown)}')
        settings = await self.get_guard_settings(chat_id)
        settings.update(changes)
        boolean_fields = {'block_add_users', 'block_add_bots', 'profanity_warn',
                          'night_lock_enabled', 'schedule_music_enabled'}
        values = [
            (1 if settings[key] else 0) if key in boolean_fields else settings[key]
            for key in ('block_add_users', 'block_add_bots', 'warn_limit',
                        'warn_ttl_months', 'profanity_warn', 'forbidden_pattern',
                        'night_lock_enabled', 'schedule_music_enabled')
        ]
        self._query(chat_id, '''INSERT INTO guard_settings
            (chat_id, block_add_users, block_add_bots, warn_limit, warn_ttl_months,
             profanity_warn, forbidden_pattern, night_lock_enabled,
             schedule_music_enabled, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
            block_add_users = excluded.block_add_users,
            block_add_bots = excluded.block_add_bots,
            warn_limit = excluded.warn_limit,
            warn_ttl_months = excluded.warn_ttl_months,
            profanity_warn = excluded.profanity_warn,
            forbidden_pattern = excluded.forbidden_pattern,
            night_lock_enabled = excluded.night_lock_enabled,
            schedule_music_enabled = excluded.schedule_music_enabled,
            updated_at = excluded.updated_at''', *values, _now())

    async def add_warning(self, user_id: int, username: Optional[str], reason: Optional[str],
                          kind: str, admin_id: Optional[int] = None, ttl_months: int = 1,
                          *, chat_id: int) -> int:
        now = datetime.now(MSK)
        expires = _add_months(now, ttl_months)
        cursor = self._query(chat_id, '''INSERT INTO warnings
            (chat_id, user_id, username, reason, kind, admin_id, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                             user_id, username, reason, kind, admin_id,
                             now.isoformat(timespec='microseconds'),
                             expires.isoformat(timespec='microseconds'))
        return cursor.lastrowid

    async def count_active_warnings(self, user_id: int, chat_id: int) -> int:
        row = self._query(chat_id, '''SELECT COUNT(*) AS count FROM warnings
            WHERE chat_id = ? AND user_id = ? AND expires_at > ?''',
                          user_id, _now()).fetchone()
        return row['count']

    async def remove_oldest_active_warning(self, user_id: int, chat_id: int) -> bool:
        row = self._query(chat_id, '''SELECT id FROM warnings
            WHERE chat_id = ? AND user_id = ? AND expires_at > ?
            ORDER BY created_at ASC, id ASC LIMIT 1''', user_id, _now()).fetchone()
        if not row:
            return False
        self._query(chat_id, 'DELETE FROM warnings WHERE chat_id = ? AND id = ?', row['id'])
        return True

    # ========================================================
    # ЧАТЫ, В КОТОРЫХ БОТА ВИДЕЛИ
    # ========================================================

    async def remember_chat(self, chat_id: int, title: Optional[str], chat_type: Optional[str],
                            username: Optional[str] = None):
        self._query(chat_id, '''INSERT INTO known_chats
            (chat_id, title, chat_type, username, first_seen_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
            title = COALESCE(excluded.title, known_chats.title),
            chat_type = COALESCE(excluded.chat_type, known_chats.chat_type),
            username = COALESCE(excluded.username, known_chats.username)''',
                    title, chat_type, username, _now())

    async def get_known_chats(self) -> list:
        with self._chat_conn(0) as conn:
            return conn.execute('SELECT * FROM known_chats ORDER BY chat_id').fetchall()

    get_mute_logs = get_mute_log
