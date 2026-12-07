# Установка, настройка и деплой

Система работает в двух одинаково простых режимах — локально через `uv` и в контейнере Docker / Coolify — без внешних баз данных и без обязательного `.env` на сервере.

---

## 1. Локальный запуск (для разработки и тестирования)

```bash
git clone https://github.com/laser54/fts5-agentic-search.git
cd fts5-agentic-search
cp .env.example .env
```

Заполните `LLM_API_KEY`, `LLM_BASE_URL` и `LLM_MODEL` в `.env`, установите зависимости и запустите API:

```bash
uv sync --group docs
uv run --group docs mkdocs build --strict -d docs_site
uv run uvicorn app.api:app --reload --port 8000
```

После запуска:
- **Веб-интерфейс:** `http://127.0.0.1:8000/`
- **Портал документации (MkDocs Material):** `http://127.0.0.1:8000/docs/`
- **OpenAPI / Swagger UI:** `http://127.0.0.1:8000/api/docs`

### Демо-данные и тестирование

```bash
# Сгенерировать 500 синтетических регламентов в data/support.db
uv run python scripts/seed_support_db.py --overwrite

# Линтер и юнит-тесты
uv run ruff check .
uv run pytest
```

---

## 2. Запуск через Docker Compose

- **Только API + Web UI + `/docs/` (по умолчанию):**

```bash
docker compose up --build -d
```

- **Полный стек (включая Telegram-бота на `aiogram 3.x`):**

```bash
docker compose --profile bot up --build -d
```

---

## 3. Переменные окружения

| Переменная | Назначение | По умолчанию / пример |
|---|---|---|
| `LLM_API_KEY` | Ключ OpenAI-compatible шлюза (OpenCode Go, OpenRouter, OpenAI, DeepSeek) | `sk-...` (для локальной Ollama можно пусто) |
| `LLM_BASE_URL` | Базовый URL LLM API | `https://opencode.ai/zen/go/v1` |
| `LLM_MODEL` | Идентификатор быстрой модели | `deepseek-v4.1-flash` |
| `DEFAULT_PROFILE` | Профиль по умолчанию (`data/<profile>.db` + `skills/<profile>-qa/SKILL.md`) | `support` |
| `DATA_DIR` | Каталог SQLite-файлов БД и `checkpoints.db` | `./data` (`/app/data` в Docker) |
| `SKILLS_DIR` | Каталог доменных профилей `SKILL.md` | `./skills` (`/app/skills` в Docker) |
| `WEB_ACCESS_CODE` | Опциональный инвайт-код для доступа к чату Web UI | *(пусто — чат открыт)* |
| `ADMIN_ACCESS_CODE` | Пароль администратора для загрузки БЗ, редактора записей БД и `SKILL.md` | *(на публичном сервере задать обязательно)* |
| `ENABLE_WEB_UPLOAD` | Включить ли админ-панель «Управление БЗ» в Web UI | `true` |
| `MAX_UPLOAD_MB` | Максимальный размер одного загружаемого файла (МБ) | `25` |
| `TELEGRAM_BOT_TOKEN` | Токен Telegram-бота от `@BotFather` (для профиля `bot`) | *(пусто)* |
| `TELEGRAM_ALLOWLIST` | Числовые `telegram_user_id` через запятую или `*` для публичного доступа (пусто = закрыт) | `*` или `123456789` |
| `API_BASE_URL` | Адрес FastAPI-ядра для контейнера `bot` | `http://api:8000` |

---

## 4. Production-деплой в Coolify

1. Подключите репозиторий с веткой `main` (сборка по `Dockerfile` или `compose.yml` — во время сборки автоматически выполняется `mkdocs build --strict -d /app/docs_site`).
2. Примонтируйте два постоянных тома (**Persistent Storage**):
   - `/app/data` — SQLite-базы знаний (`*.db`) и треды `checkpoints.db`;
   - `/app/skills` — профили `SKILL.md` (скрипт `scripts/docker_entrypoint.py` копирует встроенные шаблоны при первом запуске и не перезаписывает ваши правки).
3. Передайте секреты (`LLM_API_KEY`, `ADMIN_ACCESS_CODE`) через Environment Variables в Coolify или внешний менеджер секретов (например, Bitwarden Secrets Manager `bws`).
4. Убедитесь, что reverse-proxy настроен на внутренний порт `8000` и не буферизует SSE-ответы маршрута `/api/chat/stream`.
