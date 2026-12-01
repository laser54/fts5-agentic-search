<!-- HEADER -->
<div align="center">

# Agentic Search — SQLite FTS5 & LangGraph

**Zero-Infra Agentic Knowledge Base** — умный многошаговый и диалоговый поиск по базе знаний в одном файле SQLite без внешней векторной БД, эмбеддингов и переиндексации.

[Архитектура](docs/architecture.md) · [Методология Golden Eval](docs/evals.md) · [Правила разработки](AGENTS.md) · [Шаблон SKILL.md](skills/support-qa/SKILL.md)

</div>

<div align="center">

![Status](https://img.shields.io/badge/Status-Architecture_%2F_WIP-orange?style=for-the-badge)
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
> **Статус проекта — MVP Interface Ready (Этапы 0–3 готовы).**
> Реализованы и протестированы слой хранения/поиска **SQLite FTS5** (`pymorphy3` + `trigram` + `.xlsx`-импортер), многошаговое ядро **LangGraph** (`SqliteSaver`, `loaded_docs`), единый **FastAPI** (REST + SSE), статический **Web UI** в стиле AgenticUI и тонкий **Telegram-бот** на `aiogram 3.x`. Финальный шаг — **Дни 11–14** (Golden Eval, 2-й домен и Docker Compose деплой).

<details>
  <summary>Содержание</summary>
  <ol>
    <li><a href="#о-проекте-почему-без-векторной-бд">О проекте: почему без векторной БД</a></li>
    <li><a href="#ключевые-возможности">Ключевые возможности</a></li>
    <li><a href="#архитектура">Архитектура</a></li>
    <li><a href="#технологический-стек">Технологический стек</a></li>
    <li><a href="#целевая-структура-репозитория">Целевая структура репозитория</a></li>
    <li><a href="#быстрый-старт-целевой-контур-mvp">Быстрый старт (целевой контур MVP)</a></li>
    <li><a href="#golden-eval">Golden Eval</a></li>
    <li><a href="#дорожная-карта-mvp">Дорожная карта MVP</a></li>
    <li><a href="#лицензия">Лицензия</a></li>
  </ol>
</details>

---

## О проекте: почему без векторной БД

Для баз знаний малого и среднего размера (~500–10 000 документов — регламенты поддержки, банковские тарифы, внутренняя документация) классический RAG на связке `векторная БД + эмбеддинги + внешний реранкер` часто избыточен. Он требует оплаты и поддержки внешнего индекса, страдает от рассинхронизации при правке документов и нередко путает строгие условия вроде *«до 14 дней»* и *«более 14 дней»*.

В этом проекте поиск решается без внешней векторной инфраструктуры:

| Критерий | Классический Vector RAG | Голый SQLite FTS5 | Agentic FTS5 Search (этот проект) |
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

- **Умный SQLite FTS5 в одном файле (`knowledge.db`):** русская лемматизация через `pymorphy3`, запасной индекс `trigram` от опечаток, настроенные веса BM25 (`title = 10.0`, `tags = 5.0`, `body = 1.0`), санитизация спецсимволов запроса и атомарная синхронизация SQL-триггерами.
- **Multi-turn LangGraph (`SqliteSaver`):** история диалога, кэш уже открытых документов (`loaded_docs`) и список проверенных запросов (`tried_queries`) сохраняются по `thread_id`. На уточняющие вопросы (*«А если прошло больше 20 дней?»*) агент отвечает мгновенно из `loaded_docs` или разворачивает их в самостоятельный запрос.
- **Жёсткий бюджет и защита от циклов:** максимум `3` поисковых шага на одно сообщение пользователя, запрет повторных запросов.
- **Проверка условий и противоречий:** агент дочитывает `1–3` полных документа, сверяет числовые пороги/отрицания и явно подсвечивает конфликт, если два документа противоречат друг другу.
- **Строгий честный отказ (`Abstention`):** при отсутствии данных в базе знаний возвращается `NOT_FOUND` со списком выполненных запросов — LLM не додумывает регламенты.
- **Два тонких клиента поверх одного ядра FastAPI:** статический **Web UI** (чат + живая трассировка поиска через SSE + вкладка **«Eval-табло»**) и приватный **Telegram-бот** на `aiogram 3.x` с `allowlist`.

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

| Элемент | Web UI (`FastAPI` + `Alpine.js` + `Tailwind`) | Telegram-бот (`aiogram 3.x`) |
|---|---|---|
| **Хранение `thread_id`** | В браузере (`localStorage`) | Таблица `tg_sessions` в `checkpoints.db` |
| **Продолжение диалога** | Обычная отправка сообщения в чате | Любое сообщение уходит в активный `active_thread_id` |
| **Новый вопрос** | Кнопка «Новый вопрос» в шапке -> новый UUID | Кнопка «🔄 Новый вопрос» (и `/new`) -> новый UUID |
| **Прогресс поиска** | Левая колонка Search Trace через SSE | Редактирование одного статусного сообщения (`🔍 Ищу...` -> `📄 Читаю #142...`) |
| **Переключение базы** | Выпадающий список баз и скиллов | Кнопка «📚 Сменить базу» |
| **Доступ** | Открытая витрина (или инвайт-код для живых запросов) | Приватный `allowlist` по `telegram_user_id` |

Детальные SQL-схемы, контракты SSE-событий и типизация `AgentState` вынесены в [docs/architecture.md](docs/architecture.md).

---

## Технологический стек

- **Язык и валидация:** Python 3.12+, Pydantic v2
- **Оркестрация агента:** LangGraph (`StateGraph`, `SqliteSaver`, streaming), LLM через OpenAI-compatible API
- **Поиск и хранилище:** SQLite, FTS5 (`bm25`, `trigram`), `pymorphy3`
- **Backend и клиенты:** FastAPI (REST + SSE), статический фронтенд (`Alpine.js` + `Tailwind CSS` локально в `static/vendor/`), `aiogram 3.x` (long polling)
- **Деплой:** Docker Compose (`api` + `bot`) на VPS под HTTPS

---

## Целевая структура репозитория

```text
fts5-agentic-search/
  AGENTS.md                     # Архитектурные инварианты и правила разработки
  README.md                     # Обзор проекта (этот файл)
  LICENSE                       # Лицензия MIT
  docs/
    architecture.md             # SQL DDL, инструменты, LangGraph, API-контракты
    evals.md                    # Методология Golden Eval и критерий sqlite-vec
  skills/
    support-qa/SKILL.md         # Доменный профиль 1: скрипты поддержки
    domain2-qa/SKILL.md         # Доменный профиль 2: проверка переноса без правок кода (план)
  app/
    config.py                   # Настройки окружения (pydantic-settings, опциональный .env)
    db.py                       # Подключения sqlite3 (WAL), триггеры FTS5/trigram, tg_sessions
    search.py                   # Лемматизация pymorphy3, санитизация MATCH, 3 инструмента поиска
    importer.py                 # Импорт единого .xlsx-файла и перенос legacy qa_pairs SQLite
    schemas.py                  # Pydantic v2 контракты данных, трассировки и чата
    graph.py                    # Ядро LangGraph StateGraph, SqliteSaver, loaded_docs, SKILL.md
    api.py                      # FastAPI: REST + SSE-стриминг трассировки + tg_sessions
    bot.py                      # Telegram-бот aiogram 3.x (allowlist, статусы, смена базы)
  scripts/
    seed_support_db.py          # Загрузчик .xlsx / .jsonl / legacy DB / демо-генератор 500 док.
    baseline_fts5.py            # Baseline-замер Raw FTS5 (Recall@3, p50/p95)
  tests/                        # Модульные тесты БД, поиска, импортера, графа, API и бота
  evals/                        # Golden Dataset (30–50 кейсов) и раннер оценки (план — Дни 11–14)
  static/
    index.html                  # Web UI в стиле AgenticUI (чат + Search Trace + Eval-табло)
    styles.css                  # Стилизация тем, citation pills и нативного <dialog>
    vendor/                     # Локальные бандлы Alpine.js и Tailwind CSS (без CDN)
  data/                         # Локальные файлы *.db (исключены из Git)
  .env.example                  # Шаблон переменных окружения для self-host запуска
  pyproject.toml                # Зависимости, настройки ruff и pytest
  Dockerfile                    # (план — Дни 11–14)
  compose.yml                   # (план — Дни 11–14)
```

---

## Быстрый старт (целевой контур MVP)

> [!NOTE]
> Секция описывает целевые команды запуска и настройку переменных окружения для самостоятельного развёртывания (self-host) после завершения сборки кода MVP. Сейчас в репозитории готовы документация, [.env.example](.env.example) и шаблон доменного скилла.

### 1. Подготовка окружения (`.env`)

Клонируйте репозиторий и создайте локальный `.env` из шаблона:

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
| `TELEGRAM_ALLOWLIST` | Для бота | Разрешённые числовые `telegram_user_id` через запятую (пусто = доступ закрыт всем) | `123456789` |
| `API_BASE_URL` | Для бота | Адрес ядра FastAPI для тонкого клиента бота (`http://api:8000` в Compose, `http://127.0.0.1:8000` локально) | `http://api:8000` |

### 2. Запуск через Docker Compose

- **Полный стек (API + Web UI + Telegram-бот):**

```bash
docker compose up --build -d
```

- **Только API + Web UI (без Telegram-бота):**

```bash
docker compose up --build -d api
```

После старта Web UI и вкладка **«Eval-табло»** будут доступны на `http://localhost:8000`.

### 3. Локальный запуск для разработки и прогон Golden Eval

```bash
uv sync
uv run uvicorn app.api:app --reload --port 8000
uv run python -m evals.run --profile support --dataset evals/golden_dataset.json
```

### 4. Подключение собственной базы знаний

Перенос системы на свой домен выполняется без изменения Python-кода:
1. Основной формат загрузки — **один Excel-файл (`.xlsx`)**, где каждая строка первого листа содержит скрипт Q&A (колонки `question` / `answer`, а также опциональные `language`, `category`, `tags`):

```bash
uv run python scripts/seed_support_db.py --input path/to/scripts.xlsx --profile support --overwrite
```

2. Создайте или адаптируйте файл правил `skills/<my_domain>/SKILL.md` по образцу [skills/support-qa/SKILL.md](skills/support-qa/SKILL.md) (категории, словарь сленга, пороги и исключения).
3. Укажите `DEFAULT_PROFILE=<my_domain>` в `.env` (или выберите профиль в списке Web UI / Telegram-бота). Для быстрой демонстрации без своего Excel можно запустить `uv run python scripts/seed_support_db.py --overwrite` — скрипт сгенерирует 500 синтетических регламентов.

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

Ключевые метрики сравнения **Голый FTS5** vs **Agentic Search**: `Recall@3`, точность честных отказов (`Abstention Accuracy`), латентность `p50 / p95` и средняя стоимость 1 запроса. Сводка автоматически отображается во вкладке **«Eval-табло»** в Web UI. Если замеры покажут просадку на перефразированиях, в тот же файл SQLite добавляется локальное векторное расширение `sqlite-vec`. Подробнее — в [docs/evals.md](docs/evals.md).

---

## Дорожная карта MVP

- [x] **Этап 0. Архитектура и документация:** зафиксированы схема данных, граф LangGraph, контракты API/SSE, правила разработки ([AGENTS.md](AGENTS.md)), спецификация оценки ([docs/evals.md](docs/evals.md)) и шаблон доменного скилла ([skills/support-qa/SKILL.md](skills/support-qa/SKILL.md)).
- [x] **Дни 1–3 — SQLite FTS5:** схема БД, триггеры синхронизации, `pymorphy3` + `trigram`, санитизация `MATCH`, 3 инструмента (`search_fts5`, `list_catalog`, `get_documents`), импортёр единого `.xlsx` и baseline-замер (`80.0%` Recall@3, `p50 = 4.97 ms`).
- [x] **Дни 4–6 — LangGraph Multi-turn + Skill:** `StateGraph` с `SqliteSaver`, кэш `loaded_docs`, узел `Route & Rewrite`, цикл поиска до 3 шагов, проверка конфликтов и честный отказ `NOT_FOUND`.
- [x] **Дни 7–10 — FastAPI + Web UI + Telegram:** REST/SSE API (`app/api.py`), статический Web UI в стиле AgenticUI (`static/index.html`, живой Search Trace, инспектор документов, вкладка «Eval-табло») и тонкий `aiogram`-бот (`app/bot.py`).
- [ ] **Дни 11–14 — Golden Eval + перенос скилла + VPS:** сборка 30–50 eval-кейсов, скрипт `evals/run.py`, подключение 2-й независимой базы знаний (`domain2-qa/SKILL.md`), `Dockerfile`, `compose.yml` и деплой через **Coolify + Hermes + `bws`**.

**Перспективы post-MVP:**
- Гибридный поиск `FTS5 + sqlite-vec` в том же SQLite-файле (при подтверждённой необходимости по результатам Golden Eval).
- Уточнение неоднозначных запросов (`Disambiguation`) через `interrupt()` в LangGraph, когда поиск находит 2–3 разные ветки правил.

---

## Лицензия

Проект распространяется под лицензией MIT — подробности в файле [LICENSE](LICENSE).
