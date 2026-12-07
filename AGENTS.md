# AGENTS.md

Руководство и жёсткие архитектурные правила для разработчиков и ИИ-агентов в репозитории `fts5-agentic-search`.

## 1. Обзор проекта

`fts5-agentic-search` (**Zero-Infra Agentic Knowledge Base**) — система многошагового и диалогового (multi-turn) поиска по базе знаний объёмом 500–10 000 документов.

Система заменяет классическую связку `Pinecone + embeddings + reranker` на локальный движок **SQLite FTS5** (`pymorphy3` + `trigram` + настраиваемые веса BM25) под оркестрацией **LangGraph** (`StateGraph`, `SqliteSaver`) и сменных доменных профилей **Agent Skills** (`SKILL.md`). Единое ядро на **FastAPI** обслуживает два тонких клиента: статический **Web UI** и приватный **Telegram-бот** на `aiogram 3.x`.

Подробные спецификации:
- [docs/architecture.md](docs/architecture.md) — SQL-схема, инструменты поиска, граф LangGraph, HTTP/SSE API, инфраструктура.
- [docs/evals.md](docs/evals.md) — методология Golden Eval, формат `golden_dataset.json`, метрики и критерий подключения `sqlite-vec`.
- [skills/support-qa/SKILL.md](skills/support-qa/SKILL.md) — эталонный шаблон доменного скилла.

---

## 2. Жёсткие архитектурные инварианты

Нарушать перечисленные ограничения при разработке MVP запрещено:

1. **Zero-Infra подход (без тяжёлых внешних сервисов):**
   - Запрещены внешние векторные БД (`Pinecone`, `Qdrant`, `Milvus`, `Chroma`, `Weaviate`).
   - Запрещены брокеры и внешние кэши (`Redis`, `Celery`, `RabbitMQ`).
   - Запрещены Node.js/SPA-фреймворки и сборщики (`React`, `Next.js`, `Vite`, `Webpack`). Web UI — это статический `static/index.html` на локальных `Alpine.js` + `Tailwind CSS` (`static/vendor/`) с системными/локальными шрифтами, а документация (`/docs/`) собирается статически через `MkDocs Material` без внешних CDN.
   - Единственное допустимое расширение векторного поиска (строго post-MVP и только если Golden Eval покажет просадку на перефразированиях) — `sqlite-vec` внутри того же файла SQLite.
2. **Строгий запрет галлюцинаций и генерации доменного контента:**
   - LLM отвечает **исключительно** на основании полных текстов документов, полученных через `get_documents` или сохранённых в `loaded_docs` текущего треда, с обязательным указанием ссылок `[#doc_id]`.
   - Если ответа в базе нет или данных недостаточно после исчерпания бюджета поиска, система обязана вернуть структурированный честный отказ `NOT_FOUND` (со списком проверенных запросов `tried_queries`).
   - HITL-генерация новых скриптов/регламентов поверх базы знаний в MVP запрещена.
3. **Единое ядро в сервисе `api`:**
   - Вся логика поиска, загрузки `SKILL.md`, работы с SQLite БЗ и исполнения графа `LangGraph` живёт только в FastAPI-сервисе (`app/`).
   - Telegram-бот (`app/bot.py`) — тонкий клиент, общающийся с `api` по HTTP/SSE (`http://api:8000`). Дублирование поисковых запросов или графа в коде бота запрещено.
4. **Жёсткий бюджет поиска (максимум 3 шага):**
   - На один пользовательский запрос граф может выполнить не более `3` итераций поиска, чтобы гарантировать предсказуемую латентность и защиту от зацикливания/перерасхода токенов.
   - Все выполненные запросы фиксируются в `tried_queries`, повторные идентичные запросы блокируются.
5. **Переносимость домена через `SKILL.md`:**
   - Доменные инструкции, словарь сленга/синонимов, список категорий и правила проверки числовых порогов описываются в `skills/<profile>/SKILL.md` и не зашиваются в Python-код. Переключение базы знаний (`<profile>.db` + `skills/<profile>/SKILL.md`) должно работать без правки кода.
6. **Гигиена публичного репозитория и конфигурация окружения:**
   - Репозиторий планируется к публикации на GitHub: категорически запрещено коммитить и хардкодить реальные API-ключи, токены, внутренние IP/домены, идентификаторы секретов `bws` и приватные выгрузки баз знаний.
   - Настройки приложения читаются из переменных окружения (`os.environ` / `pydantic-settings`). Файл `.env` является **опциональным** источником только для локального self-host запуска по шаблону [.env.example](.env.example).
   - В `compose.yml` запрещено требовать обязательного наличия файла `.env` на диске (использовать проброс `environment:` со значениями `${VAR:-default}` или `env_file` с `required: false`), чтобы один и тот же `compose.yml` работал и у пользователей из GitHub, и в нашем продакшен-контуре (**Coolify + Hermes + Bitwarden Secrets Manager `bws`**) без ручного `.env` на сервере.
   - Любая новая переменная окружения в коде должна синхронно добавляться в [.env.example](.env.example) и в таблицу переменных в [README.md](README.md).
   - Отсутствие `TELEGRAM_BOT_TOKEN` не должно ломать старт и работу сервиса `api` (Web UI должен работать автономно).

---

## 3. Целевая карта файлов и ответственность модулей

```text
fts5-agentic-search/
  AGENTS.md                     # Правила и инварианты репозитория (этот файл)
  README.md                     # Портфельная витрина и навигация
  LICENSE                       # Лицензия MIT
  pyproject.toml                # Зависимости, ruff / pytest настройки
  Dockerfile                    # Образ для сервисов api и bot (python:3.12-slim + uv)
  compose.yml                   # Docker Compose: api + опциональный bot, тома /app/data и /app/skills
  .dockerignore                 # Исключения Docker-контекста
  .env.example                  # Шаблон переменных окружения
  app/
    __init__.py
    config.py                   # Settings (pydantic-settings, опциональный .env) и OpenCode-заголовки
    db.py                       # Подключения sqlite3 (WAL, busy_timeout), DDL, document_categories, tg_sessions
    search.py                   # Лемматизация pymorphy3, RRF, санитизация MATCH, 3 инструмента поиска
    importer.py                 # Импорт .xlsx/.xlsm, .csv, .pdf, .docx, .md/.txt, .jsonl и legacy DB
    schemas.py                  # Pydantic v2 модели: API, SSE-события, документы, чат, админка, Eval
    skill_generator.py          # Сэмплирование корпуса и ИИ-генерация SKILL.md
    graph.py                    # LangGraph StateGraph, SqliteSaver, узлы маршрутизации и верификации
    api.py                      # FastAPI: REST + SSE, /api/llm/status, админ-API БЗ, раздача static/
    bot.py                      # aiogram 3.x: allowlist, статусные сообщения, смена базы и треда
  scripts/
    docker_entrypoint.py        # Сидинг встроенных скиллов в /app/skills + запуск Uvicorn
    seed_support_db.py          # Загрузка поддерживаемых форматов или 500 демо-документов
    baseline_fts5.py            # Baseline-замер Raw FTS5 (Recall@3, p50/p95)
  tests/                        # Модульные тесты pytest (БД, RRF, импортер, LangGraph, API, бот)
  skills/
    support-qa/SKILL.md         # Скилл для базового профиля (скрипты поддержки)
    sadd-qa/SKILL.md            # Скилл для второго профиля (скрипты САДД / ДЕЛО-Web)
  evals/
    golden_dataset.json         # Набор из 30–50 сложных тестовых сценариев (далее)
    run.py                      # Прогон Baseline vs Agentic Search и сохранение отчёта (далее)
  mkdocs.yml                    # Конфигурация статического портала документации (/docs)
  static/
    index.html                  # Web UI: оболочка чата, история диалогов, Search Trace, Инспектор, Управление БЗ
    app.js                      # Клиентская логика (Alpine.js: SSE, localStorage-история, админка БЗ, LLM-статус)
    styles.css                  # Стили и светлая/тёмная темы Web UI
    vendor/                     # Локальные alpine.min.js, tailwindcss.js и woff2-шрифты (без CDN и Node.js)
  data/                         # Базы SQLite (*.db), не отслеживаются в Git
  docs/
    architecture.md             # Подробная архитектурная спецификация
    evals.md                    # Спецификация Golden Eval
```

### Границы ответственности модулей
- `app/db.py`: управляет двумя типами SQLite-файлов — `data/<profile>.db` (таблицы `documents`, `document_categories`, `documents_fts`, `documents_trigram`, триггеры синхронизации) и `data/checkpoints.db` (таблицы `SqliteSaver` и `tg_sessions`). Включает `PRAGMA journal_mode=WAL;`, `PRAGMA busy_timeout=5000;`, `PRAGMA foreign_keys=ON;`.
- `app/search.py`: инкапсулирует токенизацию и лемматизацию (`pymorphy3`), санитизацию поисковых строк, RRF-слияние и три инструмента (`search_fts5`, `list_catalog`, `get_documents`). Никакого LLM-кода внутри `search.py` быть не должно.
- `app/schemas.py`: единый источник истины для контрактов обмена между `graph.py`, `api.py`, `bot.py` и `evals/run.py` (`Pydantic v2`).
- `app/skill_generator.py`: сэмплирует документы профиля и формирует черновик `SKILL.md` через настроенную LLM.
- `app/graph.py`: определяет `AgentState` и компилирует `StateGraph` с `SqliteSaver`. Читает `skills/<profile>-qa/SKILL.md` (или `skills/<profile>/SKILL.md`) в узле `load_skill`, кэширует открытые тексты в `loaded_docs`, контролирует лимит шагов и формирует структурированный результат (`ANSWER` / `NOT_FOUND`).
- `app/api.py`: маршруты FastAPI (`GET /`, `GET /health`, `GET /api/llm/status`, `GET /api/profiles`, `POST /api/chat`, `POST /api/chat/stream`, `GET /api/documents/{profile}/{doc_id}`, `GET /api/evals/latest`, `GET/PUT /api/tg/session/{user_id}` и админские `/api/admin/verify`, `/api/profiles/{profile}/import|sources|documents|skill|skill/generate`), раздача `static/` и `/docs/`.
- `app/bot.py`: long polling на `aiogram 3.x` (Bot API 9.5: стриминг прогресса через `send_message_draft` с fallback на `edit_text`, индикатор `typing`, HTML-форматирование и `ButtonStyle`-кнопки), проверка `telegram_user_id` по `allowlist`, хранение `active_thread_id` и `profile` через API/SQLite (`tg_sessions`), кнопки `🔄 Новый вопрос` (`/new`), `📚 Сменить базу` (`/profile`), `ℹ️ Статус` (`/status`) и открытие первоисточников `[#id]`.

---

## 4. Стандарты кодирования и безопасности FTS5

### Общие правила Python
- Целевая версия: **Python 3.12+**.
- Строгая типизация (аннотации типов на всех функциях и методах), модели данных — на **Pydantic v2**.
- Для форматирования и линтинга использовать `ruff`; для тестирования — `pytest`.
- Документация и комментарии пишутся по существу: поясняйте *почему* (ограничения, инварианты, крайние случаи), а не пересказывайте код.

### Безопасность и корректность SQLite FTS5
- **Санитизация пользовательских запросов обязательна:** любая строка до попадания в `... MATCH ?` должна очищаться от синтаксических операторов FTS5 (`"`, `*`, `:`, `^`, `(`, `)`, `-`, `+`, `{`, `}`) и зарезервированных ключевых слов (`AND`, `OR`, `NOT`, `NEAR`). Это исключает `sqlite3.OperationalError: fts5: syntax error` и инъекции выражений.
- **Единая лемматизация при записи и поиске:** поля `title_lemma`, `tags_lemma`, `category_lemma`, `body_lemma` в таблице `documents` заполняются на стороне Python через `pymorphy3` при импорте/обновлении записи; поисковые токены прогоняются через ту же функцию нормализации. SQL-триггеры синхронизируют предвычисленные леммы в `documents_fts` без зависимости от Python UDF.
- **Запасной путь для опечаток:** при нулевом или слишком слабом результате `documents_fts` инструмент `search_fts5` выполняет fallback-поиск по виртуальной таблице `documents_trigram` (`tokenize='trigram'`).
- **Атомарное управление контекстом:** в `search_fts5` возвращать только `id`, `title`, `category` и короткий `snippet`. Полный текст (`body`) отдаётся исключительно через `get_documents(doc_ids)` для 1–3 отобранных документов.

---

## 5. План поэтапной разработки MVP (2 недели)

1. **[Готово] Дни 1–3 — Слой SQLite FTS5:** `app/config.py`, `app/db.py`, `app/search.py` (4-колоночный BM25 + RRF), `app/importer.py` (`.xlsx/.xlsm`, `.csv`, `.pdf`, `.docx`, `.md/.txt`, `.jsonl`), `scripts/seed_support_db.py`, baseline-замер (`80.0%` Recall@3).
2. **[Готово] Дни 4–6 — Ядро LangGraph + Skill:** `app/schemas.py`, `app/graph.py`, `SqliteSaver`, `loaded_docs`, `Route & Rewrite`, мягкий поиск по категориям, цикл до 3 шагов, fast-path `read_and_verify`, `NOT_FOUND`, `skills/support-qa/SKILL.md`.
3. **[Готово] Дни 7–10 — FastAPI, Web UI, Менеджер БЗ и Telegram-бот:** `app/api.py`, `app/skill_generator.py`, Web UI (`static/index.html`, `static/app.js`, `static/styles.css`, история диалогов, Search Trace, LLM-статус, защищённая загрузка БЗ и редактор/ИИ-генератор `SKILL.md`) и `app/bot.py` (`aiogram 3.x`).
4. **[Готово] 2-й домен и деплой:** `skills/sadd-qa/SKILL.md`, `Dockerfile`, `compose.yml`, `.dockerignore`, `scripts/docker_entrypoint.py`, деплой в Coolify с автодеплоем по `push` в `main` и секретами из `bws`.
5. **[Далее] Golden Eval:** `evals/golden_dataset.json` (30–50 кейсов) и `evals/run.py` (сравнительный прогон Baseline vs Agentic Search).

---

## 6. Целевые команды

```bash
# Установка зависимостей и локальный запуск API
uv sync
uv run uvicorn app.api:app --reload --port 8000

# Запуск Telegram-бота (отдельный процесс)
uv run python -m app.bot

# Линтер и тесты
uv run ruff check .
uv run pytest

# Запуск API + Web UI через Docker Compose
docker compose up --build -d

# Запуск полного стека (включая Telegram-бота)
docker compose --profile bot up --build -d
```
