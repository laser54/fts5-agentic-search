<!-- HEADER -->
<div align="center">

# Agentic Search — SQLite FTS5 & LangGraph

**Zero-Infra Agentic Knowledge Base** — умный многошаговый и диалоговый поиск по базе знаний в одном файле SQLite без внешней векторной БД, эмбеддингов и переиндексации.

[Архитектура](docs/architecture.md) · [Методология Golden Eval](docs/evals.md) · [Правила разработки](AGENTS.md) · [Шаблон SKILL.md](skills/support-qa/SKILL.md)

</div>

<div align="center">

![Status](https://img.shields.io/badge/Status-MVP_Ready-brightgreen?style=for-the-badge)
![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)
![SQLite FTS5](https://img.shields.io/badge/SQLite-FTS5_%2B_BM25-003B57?style=for-the-badge&logo=sqlite&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-Multi--turn-1C3C3C?style=for-the-badge)
![FastAPI](https://img.shields.io/badge/FastAPI-REST_%2B_SSE-009688?style=for-the-badge&logo=fastapi&logoColor=white)
![Aiogram](https://img.shields.io/badge/Aiogram-3.x-26A5E4?style=for-the-badge&logo=telegram&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?style=for-the-badge&logo=docker&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-green?style=for-the-badge)

</div>

---

> [!IMPORTANT]
> **Статус проекта — MVP Ready (деплой и боевая эксплуатация).**
> Реализованы и протестированы слой хранения/поиска **SQLite FTS5** (`pymorphy3` + `trigram` + **RRF** + мультикатегории), мультиисточниковый импортер (`.xlsx/.xlsm`, `.csv`, `.pdf`, `.docx`, `.md/.txt`, `.jsonl`), ускоренное ядро **LangGraph** (`SqliteSaver`, `loaded_docs`, fast-path верификация, `x-opencode-session`), **FastAPI** (REST + SSE + `/api/llm/status`), **Web UI** с историей диалогов, трассировкой поиска и защищённым менеджером БЗ + ИИ-генератором `SKILL.md`, тонкий **Telegram-бот** на `aiogram 3.x`, два доменных профиля (`support-qa`, `sadd-qa`) и Docker/Coolify-конфигурация. Остаётся собрать и прогнать расширенный **Golden Eval** (`evals/golden_dataset.json`, `evals/run.py`).

<details>
  <summary>Содержание</summary>
  <ol>
    <li><a href="#о-проекте-почему-без-векторной-бд">О проекте: почему без векторной БД</a></li>
    <li><a href="#ключевые-возможности">Ключевые возможности</a></li>
    <li><a href="#архитектура">Архитектура</a></li>
    <li><a href="#технологический-стек">Технологический стек</a></li>
    <li><a href="#структура-репозитория">Структура репозитория</a></li>
    <li><a href="#быстрый-старт">Быстрый старт</a></li>
    <li><a href="#golden-eval">Golden Eval</a></li>
    <li><a href="#дорожная-карта-mvp">Дорожная карта MVP</a></li>
    <li><a href="#лицензия">Лицензия</a></li>
  </ol>
</details>

---

## О проекте: почему без векторной БД

Для баз знаний малого и среднего размера (~500–10 000 документов — регламенты поддержки, банковские тарифы, внутренняя документация) классический RAG на связке `векторная БД + эмбеддинги + внешний реранкер` часто избыточен. Он требует оплаты и поддержки внешнего индекса, страдает от рассинхронизации при правке документов и нередко путает строгие условия вроде *«до 14 дней»* и *«более 14 дней»*.

В этом проекте поиск решается без внешней векторной инфраструктуры:

| Критерий | Классический Vector RAG ([`assist-craft-qna`](https://github.com/laser54/assist-craft-qna)) | Голый SQLite FTS5 | Agentic FTS5 Search (этот проект) |
|---|---|---|---|
| **Инфраструктура** | Pinecone / Qdrant + embeddings API + reranker | Один файл SQLite | Один файл SQLite + LLM API |
| **Синхронизация при правках** | Ручная переиндексация / риск рассинхрона | Атомарно через SQL-триггеры | Атомарно через SQL-триггеры |
| **Разговорный сленг и перефразирования** | Хорошо за счёт эмбеддингов | Слабо при несовпадении слов | LLM декомпозирует запрос в 2–3 термина БЗ + `list_catalog` |
| **Опечатки** | Средне | Требуется настройка | Запасной индекс `trigram` + нормализация |
| **Пороги, сроки, отрицания** | Часто смешивает похожие чанки | Только находит текст, не проверяет | Агент читает полный текст и сверяет условия и конфликты |
| **Честный отказ (`NOT_FOUND`)** | Склонен додумывать из близких векторов | Зависит от порога score | Структурированный `NOT_FOUND` со списком проверенных запросов |

Принцип переносимости: доменные термины, словарь сленга, категории и правила проверки порогов вынесены в файл `skills/<profile>/SKILL.md`. Переключение на другую базу знаний выполняется сменой профиля без изменения Python-кода.

---

## Ключевые возможности

- **Умный SQLite FTS5 в одном файле (`<profile>.db`):** русская лемматизация через `pymorphy3`, запасной индекс `trigram` от опечаток, 4-колоночные веса BM25 (`title = 10.0`, `tags = 6.0`, `category = 2.0`, `body = 1.0`), **RRF (Reciprocal Rank Fusion)** между подзапросами, связующая таблица мультикатегорий `document_categories`, отслеживание источников `source_file` и атомарная синхронизация SQL-триггерами.
- **Мультиформатный импорт и управление БЗ через Web UI / CLI:** загрузка `.xlsx` / `.xlsm`, `.csv`, `.pdf` (`pypdf`), `.docx` (`python-docx`), `.md` / `.txt` и `.jsonl` через окно **«Управление БЗ»** (Drag & Drop, защита паролем `ADMIN_ACCESS_CODE` с rate limit, удаление отдельных файлов-источников, ручной **редактор записей БД** с переиндексацией, редактор и **ИИ-автогенерация `SKILL.md`** по сэмплу базы).
- **Multi-turn LangGraph (`SqliteSaver`):** история диалога и кэш уже открытых документов (`loaded_docs`) сохраняются по `thread_id` (при этом `tried_queries` сбрасывается на каждый новый вопрос). Мягкий поиск по категории с глобальным фолбэком гарантирует, что релевантные документы из соседних рубрик не теряются.
- **Жёсткий бюджет и ускоренный fast-path:** максимум `3` поисковых шага на сообщение, приоритетный показ свежих кандидатов, объединённый шаг верификации и формирования ответа (`read_and_verify`), а также проброс `x-opencode-session` по `thread_id` для шлюза OpenCode Go.
- **Проверка условий и честный отказ (`Abstention`):** агент читает `1–3` полных документа, сверяет числовые пороги/отрицания/конфликты, а при отсутствии данных возвращает `NOT_FOUND` со списком `tried_queries`.
- **Два тонких клиента поверх одного FastAPI:** статический **Web UI** (история диалогов в `localStorage`, инспектор **Search Trace**, инспектор документов `[#id]`, живой индикатор статуса и латентности LLM `/api/llm/status`, вкладка **«Eval-табло»**) и приватный **Telegram-бот** на `aiogram 3.x` с `allowlist`.

---

## Архитектура

### Поисковый граф LangGraph и слой инструментов

Граф работает поверх трёх детерминированных инструментов SQLite (`app/search.py`):
1. `search_fts5(queries, category)` — поиск по BM25 (с fallback на `trigram`), возвращает только `id`, `title`, `category` и короткие сниппеты.
2. `list_catalog(category)` — страховка при промахе по словам: отдаёт оглавление категорий или заголовков документов, чтобы агент нашёл нужный `doc_id` по смыслу.
3. `get_documents(doc_ids)` — точечная загрузка полных текстов `1–3` выбранных документов.

```mermaid
flowchart TD
    A["Сообщение + thread_id"] --> B["SqliteSaver + Load Skill"]
    B --> C{"Route & Rewrite"}
    C -->|"Ответ уже есть в loaded_docs"| G["Ответ с цитатами и doc_id"]
    C -->|"Нужны новые данные"| D["Standalone-запрос -> 2–3 FTS5-запроса"]
    D --> E["Search FTS5 / list_catalog"]
    E --> F{"Хватает данных?"}
    F -->|"Нет и шагов < 3"| D
    F -->|"Нашли кандидатов"| H["Read Full Docs + loaded_docs + проверка условий и конфликтов"]
    F -->|"Ничего не найдено / лимит 3 шага"| I["Честный отказ NOT_FOUND + tried_queries"]
    H --> G
```

### Два интерфейса поверх единого FastAPI

| Элемент | Web UI (`FastAPI` + `Alpine.js` + `Tailwind`) | Telegram-бот (`aiogram 3.x`, Bot API 9.5) |
|---|---|---|
| **Хранение `thread_id`** | В браузере (`localStorage`) | Таблица `tg_sessions` в `checkpoints.db` |
| **Продолжение диалога** | Обычная отправка сообщения в чате | Любое сообщение уходит в активный `active_thread_id` |
| **Новый вопрос** | Кнопка «Новый вопрос» в шапке -> новый UUID | Кнопка «🔄 Новый вопрос» (`/new`, стилизованная `ButtonStyle`) -> новый UUID |
| **Прогресс поиска** | Панель Search Trace через SSE | Стриминг через `sendMessageDraft` (Bot API 9.5) + индикатор `typing` (fallback на `edit_text`) |
| **Переключение базы** | Выпадающий список баз и скиллов | Кнопка «📚 Сменить базу» (`/profile`) и статус `/status` |
| **Доступ** | Открытая витрина (или инвайт-код для живых запросов) + `/docs/` | Приватный `allowlist` по `telegram_user_id` |

Детальные SQL-схемы, контракты SSE-событий и типизация `AgentState` вынесены в [docs/architecture.md](docs/architecture.md).

---

## Технологический стек

- **Язык и валидация:** Python 3.12+, Pydantic v2
- **Оркестрация агента:** LangGraph (`StateGraph`, `SqliteSaver`, streaming), LLM через OpenAI-compatible API
- **Поиск и хранилище:** SQLite, FTS5 (`bm25`, `trigram`), `pymorphy3`
- **Backend и клиенты:** FastAPI (REST + SSE), статический фронтенд (`Alpine.js` + `Tailwind CSS` локально в `static/vendor/` + `MkDocs Material` на `/docs/`), `aiogram 3.x` (long polling, Bot API 9.5 `sendMessageDraft` + `ButtonStyle`)
- **Деплой:** Docker Compose (`api` + `bot`) на VPS под HTTPS

---

## Структура репозитория

```text
fts5-agentic-search/
  AGENTS.md                     # Архитектурные инварианты и правила разработки
  README.md                     # Обзор проекта (этот файл)
  LICENSE                       # Лицензия MIT
  docs/
    architecture.md             # SQL DDL, инструменты, LangGraph, API-контракты
    evals.md                    # Методология Golden Eval и критерий sqlite-vec
  skills/
    support-qa/SKILL.md         # Доменный профиль 1: служба поддержки
    sadd-qa/SKILL.md            # Доменный профиль 2: скрипты САДД / ДЕЛО-Web
  app/
    config.py                   # Настройки окружения и build_llm_extra_headers
    db.py                       # Подключения sqlite3 (WAL), document_categories, триггеры, tg_sessions
    search.py                   # Лемматизация pymorphy3, RRF, санитизация MATCH, 3 инструмента поиска
    importer.py                 # Импорт .xlsx/.xlsm, .csv, .pdf, .docx, .md/.txt, .jsonl и legacy DB
    schemas.py                  # Pydantic v2 контракты данных, трассировки, чата и админки
    skill_generator.py          # Сэмплирование корпуса и ИИ-генерация SKILL.md
    graph.py                    # Ядро LangGraph StateGraph, SqliteSaver, loaded_docs, fast-path
    api.py                      # FastAPI: REST + SSE, /api/llm/status, админка БЗ и tg_session
    bot.py                      # Telegram-бот aiogram 3.x (allowlist, статусы, смена базы)
  scripts/
    docker_entrypoint.py        # Старт контейнера: сидинг встроенных скиллов в /app/skills + Uvicorn
    seed_support_db.py          # CLI-импорт всех поддерживаемых форматов / демо-генератор 500 док.
    baseline_fts5.py            # Baseline-замер Raw FTS5 (Recall@3, p50/p95)
  tests/                        # Модульные тесты pytest (БД, RRF, импортёр, граф, API и бот)
  evals/                        # Golden Dataset и раннер оценки Baseline vs Agentic (в работе)
  mkdocs.yml                    # Портал документации (/docs/) на MkDocs Material (zero CDN)
  static/
    index.html                  # Web UI (история, чат, Search Trace, Инспектор, Управление БЗ, ссылка на GitHub)
    app.js                      # Клиентская логика (Alpine.js): SSE, localStorage-треды, админка БЗ и LLM-статус
    styles.css                  # Стилизация тем, citation pills и диалогов
    vendor/                     # Локальные alpine.min.js, tailwindcss.js и woff2-шрифты (без внешних CDN)
  data/                         # Локальные файлы *.db (исключены из Git)
  .env.example                  # Шаблон переменных окружения для self-host запуска
  .dockerignore                 # Исключения Docker-контекста (.venv, .env, data/, *.db)
  pyproject.toml                # Зависимости (uv), настройки ruff и pytest
  Dockerfile                    # Образ python:3.12-slim + uv + healthcheck
  compose.yml                   # Сервис api + опциональный bot (profile bot), тома /app/data и /app/skills
```

---

## Быстрый старт

### 1. Подготовка окружения (`.env`, опционально)

Клонируйте репозиторий и создайте локальный `.env` из шаблона (в Coolify / PaaS файл `.env` не нужен — переменные передаются напрямую через окружение):

```bash
git clone https://github.com/laser54/fts5-agentic-search.git
cd fts5-agentic-search
cp .env.example .env
```

Для запуска **API + Web UI** достаточно заполнить только три переменные блока LLM. Параметры Telegram нужны исключительно при запуске сервиса `bot`.

| Переменная | Обязательна? | Описание и где получить | По умолчанию / пример |
|---|---|---|---|
| `LLM_API_KEY` | **Да** | API-ключ OpenAI-compatible провайдера (OpenCode Go, OpenRouter, OpenAI, DeepSeek или заглушка для Ollama) | `sk-replace-me` |
| `LLM_BASE_URL` | **Да** | Базовый URL API провайдера (например, OpenCode Go, OpenRouter или OpenAI) | `https://opencode.ai/zen/go/v1` |
| `LLM_MODEL` | **Да** | Идентификатор быстрой модели (например, `deepseek-v4.1-flash` в OpenCode Go или `openai/gpt-6-luna` в OpenRouter) | `deepseek-v4.1-flash` |
| `DEFAULT_PROFILE` | Нет | Активный профиль БЗ (`data/<profile>.db` + `skills/<profile>/SKILL.md`) | `support` |
| `DATA_DIR` | Нет | Каталог с SQLite-базами знаний и `checkpoints.db` | `./data` |
| `SKILLS_DIR` | Нет | Каталог с доменными профилями `SKILL.md` | `./skills` |
| `API_HOST` / `API_PORT` | Нет | Хост и порт HTTP-сервера FastAPI | `0.0.0.0` / `8000` |
| `WEB_ACCESS_CODE` | Нет | Инвайт-код для отправки запросов в Web UI (защищает LLM-баланс на публичной витрине; если пусто — вход свободный) | *(пусто)* |
| `ADMIN_ACCESS_CODE` | Нет | Пароль администратора для загрузки файлов БЗ, удаления источников, редактирования и ИИ-генерации `SKILL.md` в Web UI | *(пусто)* |
| `ENABLE_WEB_UPLOAD` | Нет | Включить управление базой знаний и загрузку файлов через Web UI (`true`/`false`) | `true` |
| `MAX_UPLOAD_MB` | Нет | Максимальный размер одного загружаемого файла через Web UI (МБ) | `25` |
| `TELEGRAM_BOT_TOKEN` | Для бота | Токен бота от `@BotFather` | *(пусто)* |
| `TELEGRAM_ALLOWLIST` | Для бота | Разрешённые `telegram_user_id` через запятую, либо `*` для публичного бота (пусто = доступ закрыт) | `123456789` или `*` |
| `API_BASE_URL` | Для бота | Адрес ядра FastAPI для тонкого клиента бота (`http://api:8000` в Compose, `http://127.0.0.1:8000` локально) | `http://api:8000` |

### 2. Запуск через Docker Compose

- **Только API + Web UI (по умолчанию, `TELEGRAM_BOT_TOKEN` не требуется):**

```bash
docker compose up --build -d
```

- **Полный стек (API + Web UI + Telegram-бот):**

```bash
docker compose --profile bot up --build -d
```

После старта Web UI и вкладка **«Eval-табло»** будут доступны на `http://localhost:8000`.

### 3. Локальный запуск для разработки, проверки и тестов

```bash
uv sync
uv run uvicorn app.api:app --reload --port 8000
uv run ruff check . && uv run pytest
```

### 4. Подключение собственной базы знаний

Перенос системы на свой домен выполняется без изменения Python-кода одним из двух способов:

1. **Через Web UI («Управление БЗ»):** нажмите иконку базы знаний в шапке (при заданном `ADMIN_ACCESS_CODE` откроется форма входа), выберите существующий или создайте новый профиль, перетащите один или несколько файлов (`.xlsx/.xlsm`, `.csv`, `.pdf`, `.docx`, `.md/.txt`, `.jsonl`), а на соседней вкладке отредактируйте или **сгенерируйте `SKILL.md` с помощью ИИ**.
2. **Через CLI:**

```bash
uv run python scripts/seed_support_db.py --input path/to/scripts.xlsx --profile sadd --overwrite
```

- Создайте или адаптируйте файл правил `skills/<my_domain>-qa/SKILL.md` по образцу [skills/support-qa/SKILL.md](skills/support-qa/SKILL.md) или [skills/sadd-qa/SKILL.md](skills/sadd-qa/SKILL.md).
- Укажите `DEFAULT_PROFILE=<my_domain>` в `.env` (или выберите профиль в списке Web UI / Telegram-бота). Для быстрой демонстрации без своих файлов запустите `uv run python scripts/seed_support_db.py --overwrite` — скрипт сгенерирует 500 синтетических регламентов.

> [!TIP]
> **Деплой через Coolify и внешние менеджеры секретов:** `compose.yml` проектируется так, чтобы не требовать наличия файла `.env` на диске сервера — все переменные могут передаваться напрямую из среды PaaS (Coolify) и менеджера секретов (например, Bitwarden Secrets Manager `bws`). Подробнее о продакшен-контуре — в [docs/architecture.md](docs/architecture.md#7-деплой-и-конфигурация).

---

## Golden Eval

Для объективного доказательства эффективности собирается тестовый набор `evals/golden_dataset.json` (**30–50 сложных запросов** с эталонными `doc_id`), включающий:
- синонимы и разговорный сленг;
- опечатки;
- сложные условия, сроки и отрицания (*«больше 14 дней»*, *«без чека»*, *«для юрлиц»*);
- уточняющие follow-up реплики в рамках одного диалога;
- вопросы строго вне базы знаний (проверка честного отказа `NOT_FOUND`).

Ключевые метрики сравнения **Голый FTS5** vs **Agentic Search** (и референс на классический Vector RAG + reranker из [Assist Craft Q&A](https://github.com/laser54/assist-craft-qna)): `Recall@3`, точность честных отказов (`Abstention Accuracy`), латентность `p50 / p95` и средняя стоимость 1 запроса. Сводка автоматически отображается во вкладке **«Eval-табло»** в Web UI. Если замеры покажут просадку на перефразированиях, в тот же файл SQLite добавляется локальное векторное расширение `sqlite-vec`. Подробнее — в [docs/evals.md](docs/evals.md).

---

## Дорожная карта MVP

- [x] **Этап 0. Архитектура и документация:** зафиксированы схема данных, граф LangGraph, контракты API/SSE, правила разработки ([AGENTS.md](AGENTS.md)), спецификация оценки ([docs/evals.md](docs/evals.md)) и шаблоны доменных скиллов.
- [x] **Дни 1–3 — SQLite FTS5:** схема БД, триггеры синхронизации, `pymorphy3` + `trigram`, санитизация `MATCH`, 3 инструмента (`search_fts5`, `list_catalog`, `get_documents`), RRF-ранжирование и мультикатегории (`document_categories`), baseline-замер (`80.0%` Recall@3, `p50 = 4.97 ms`).
- [x] **Дни 4–6 — LangGraph Multi-turn + Skill:** `StateGraph` с `SqliteSaver`, кэш `loaded_docs`, `Route & Rewrite`, мягкий поиск по категориям, цикл до 3 шагов, ускоренный fast-path `read_and_verify` и честный отказ `NOT_FOUND`.
- [x] **Дни 7–10 — FastAPI + Web UI + Telegram + Загрузка БЗ:** REST/SSE API (`app/api.py`), статический Web UI (история диалогов, живой Search Trace, инспектор документов, индикатор статуса LLM, защищённый менеджер БЗ для `.xlsx/.csv/.pdf/.docx/.md/.jsonl` + ИИ-генератор `SKILL.md`) и `aiogram`-бот (`app/bot.py`).
- [x] **Деплой и 2-й домен:** профиль `sadd-qa`, `Dockerfile`, `compose.yml`, `scripts/docker_entrypoint.py`, деплой в Coolify с автодеплоем по `push` в `main` и секретами из `bws`.
- [ ] **Golden Eval:** сборка 30–50 eval-кейсов (`evals/golden_dataset.json`) и автоматический сравнительный раннер `evals/run.py` (Baseline vs Agentic Search).

**Перспективы post-MVP:**
- Гибридный поиск `FTS5 + sqlite-vec` в том же SQLite-файле (при подтверждённой необходимости по результатам Golden Eval).
- Уточнение неоднозначных запросов (`Disambiguation`) через `interrupt()` в LangGraph, когда поиск находит 2–3 разные ветки правил.

---

## Лицензия

Проект распространяется под лицензией MIT — подробности в файле [LICENSE](LICENSE).
