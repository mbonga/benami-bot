# Benami Bot

Бот для управления чатом в Telegram. Обрабатывает заявки на вход, следит за порядком, выполняет команды администраторов.

## Возможности

### Управление доступом
- **Белый список** — автоматическое одобрение заявок от доверенных пользователей
- **Чёрный список** — 2 режима:
  - `reject` — заявки отклоняются
  - `reject_and_ban` — заявки отклоняются И пользователь сразу банится
- **Гибридный режим** — белый список авто, чёрный авто, остальные вручную

### Команды администраторов
- `/addadmin @user` — добавить админа
- `/removeadmin @user` — удалить админа
- `/addblacklist @user [mode] [reason]` — добавить в чёрный список
- `/removeblacklist @user` — удалить из чёрного списка
- `/addwhitelist @user` — добавить в белый список
- `/removewhitelist @user` — удалить из белого списка
- `/warn @user reason` — предупреждение
- `/mute @user [time] reason` — запретить писать (1h, 30m, 1d)
- `/kick @user reason` — выдворить из чата
- `/ban @user reason` — изгнать из дворца
- `/whitelist` — показать белый список
- `/blacklist` — показать чёрный список
- `/admins` — показать список админов
- `/logs [type] [limit]` — показать логи (join, moderation, mute, all)
- `/rules` — показать правила дворца

### Автоматическая модерация
- Спам (ограничение на количество сообщений за время)
- Ссылки (блокировка)
- Мат (фильтрация по словам)
- Частые сообщения (ограничение на сообщения в минуту)

## Установка

### 1. Клонируйте репозиторий
```bash
git clone <your-repo-url>
cd benami_bot
```

### 2. Установите зависимости
```bash
pip install -r requirements.txt
```

### 3. Настройте токен
Создайте файл `~/.config/benami-bot/config.yaml`:
```yaml
bot_token: "123456789:ABCdefGhIjKlMnOpQrStUvWxYz"
chats:
  - -100XXXXXXXXXX
admins:
  - @your_username
```

ИЛИ используйте переменную окружения:
```bash
export TG_BENAMI_TOKEN="123456789:ABCdefGhIjKlMnOpQrStUvWxYz"
```

### 4. Настройте бота в Telegram
1. Откройте @BotFather в Telegram
2. Создайте нового бота командой `/newbot`
3. Получите токен
4. Добавьте бота в чат с правами администратора
5. Включите **Group Bots → Allow Join Requests** для ручного одобрения

### 5. Запуск
```bash
python3 main.py
```

## Конфигурация

Полная конфигурация в файле `config.yaml` рядом с `main.py`:

```yaml
# Токен бота
bot_token: "YOUR_TOKEN_HERE"

# Чаты, которыми управляет бот
chats:
  - -100XXXXXXXXXX

# Администраторы
admins:
  - @your_username

# Белый список
whitelist:
  - @trusted_user1

# Чёрный список
blacklist:
  mode: "reject_and_ban"
  users: []

# Настройки заявок на вход
join_requests:
  mode: "hybrid"
  notify_admin: true

# Настройки модерации
moderation:
  spam:
    max_messages: 5
    time_window: 30
  links:
    allow: false
  profanity:
    enabled: true
    words: []
  frequency:
    max_per_minute: 10
```

## Архитектура

```
benami_bot/
├── main.py              # Точка входа
├── config.py            # Загрузка конфигурации
├── db.py                # SQLite база данных
├── handlers/
│   ├── __init__.py      # Регистрация хендлеров
│   ├── admin.py         # Команды администраторов
│   ├── requests.py      # Заявки на вход
│   ├── moderation.py    # Автоматическая модерация
│   └── start.py         # Стартовый хендлер
├── config.yaml          # Конфигурация
├── requirements.txt     # Зависимости
└── README.md            # Документация
```

## База данных

Используется SQLite (`bot.db`). Хранит:
- Администраторов
- Белый список
- Чёрный список
- Логи заявок на вход
- Логи модерации
- Логи мутов
