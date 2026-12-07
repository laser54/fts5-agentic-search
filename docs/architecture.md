# Архитектурная спецификация

Документ фиксирует техническую архитектуру MVP **fts5-agentic-search** — системы многошагового и диалогового поиска по базе знаний на базе **SQLite FTS5** и **LangGraph** без внешних векторных баз данных и сервисов переранжирования.

---

## 1. Обзор и границы системы

Система спроектирована для баз знаний малого и среднего размера (~500–10 000 документов) с высокими требованиями к точности условий (сроки, пороги, исключения, отрицания) и нулевой инфраструктурной нагрузке (**Zero-Infra**).

```mermaid
flowchart LR
    Web["Web UI (Alpine.js + Tailwind)"] -->|REST / SSE| API["FastAPI Core (app/api.py)"]
    TG["Telegram Bot (aiogram 3.x)"] -->|HTTP / SSE| API
    API --> Graph["LangGraph StateGraph (app/graph.py)"]
    Graph <-->|thread_id / loaded_docs| CP[("checkpoints.db (SqliteSaver + tg_sessions)")]
    Graph -->|load| Skill["skills/{profile}/SKILL.md"]
    Graph -->|tools| Search["Search Tools (app/search.py)"]
    Search --> DB[("data/{profile}.db (SQLite FTS5 + trigram)")]
    Graph <-->|OpenAI-compatible API| LLM["LLM Provider"]
```

Ключевой принцип: оба клиентских интерфейса (**Web UI** и **Telegram-бот**) не содержат поисковой логики и работают с единым ядром в сервисе `api`.

---

## 2. Слой хранения данных (SQLite)

### 2.1 Разделение файлов БД

В каталоге `data/` хранятся два независимых типа SQLite-файлов:
1. `data/<profile>.db` (например, `data/support.db`, `data/domain2.db`) — база знаний конкретного профиля и её поисковые индексы. Такое разделение позволяет переключать, обновлять и резервировать базы знаний независимо от истории диалогов.
2. `data/checkpoints.db` — состояние диалогов `LangGraph` (`SqliteSaver`) и таблица маппинга пользователей Telegram (`tg_sessions`).

При открытии каждого соединения применяются обязательные `PRAGMA`:

```sql
PRAGMA journal_mode = WAL;
PRAGMA busy_timeout = 5000;
PRAGMA foreign_keys = ON;
PRAGMA synchronous = NORMAL;
```

### 2.2 Схема базы знаний (`data/<profile>.db`)

Чтобы SQL-триггеры работали автономно (в том числе при чтении файла стандартным `sqlite3` без регистрации пользовательских Python-функций), лемматизированные представления текста вычисляются в Python через `pymorphy3` при вставке или обновлении документа и сохраняются в отдельные колонки `*_lemma`.

```sql
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    tags TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'general',
    source_file TEXT NOT NULL DEFAULT '',
    title_lemma TEXT NOT NULL DEFAULT '',
    tags_lemma TEXT NOT NULL DEFAULT '',
    category_lemma TEXT NOT NULL DEFAULT '',
    body_lemma TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_documents_category ON documents(category);
CREATE INDEX IF NOT EXISTS idx_documents_source_file ON documents(source_file);

-- Мультикатегории (например, при импорте ячеек Excel с несколькими категориями)
CREATE TABLE IF NOT EXISTS document_categories (
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    category TEXT NOT NULL,
    PRIMARY KEY (document_id, category)
);

CREATE INDEX IF NOT EXISTS idx_document_categories_category
    ON document_categories(category, document_id);

-- Основной полнотекстовый индекс по леммам (русская морфология через pymorphy3)
CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
    title_lemma,
    tags_lemma,
    category_lemma,
    body_lemma,
    content='documents',
    content_rowid='id',
    tokenize='unicode61'
);

-- Запасной триграммный индекс для нечёткого поиска и отлова опечаток
CREATE VIRTUAL TABLE IF NOT EXISTS documents_trigram USING fts5(
    title,
    tags,
    category,
    body,
    content='documents',
    content_rowid='id',
    tokenize='trigram'
);
```

### 2.3 Атомарная синхронизация индексов через триггеры

Оба виртуальных индекса (`documents_fts` и `documents_trigram`) синхронизируются автоматически на уровне SQLite, что исключает рассинхрон между таблицей документов и поисковым индексом:

```sql
-- Вставка документа
CREATE TRIGGER IF NOT EXISTS documents_ai AFTER INSERT ON documents BEGIN
    INSERT INTO documents_fts(rowid, title_lemma, tags_lemma, category_lemma, body_lemma)
    VALUES (new.id, new.title_lemma, new.tags_lemma, new.category_lemma, new.body_lemma);

    INSERT INTO documents_trigram(rowid, title, tags, category, body)
    VALUES (new.id, new.title, new.tags, new.category, new.body);
END;

-- Удаление документа
CREATE TRIGGER IF NOT EXISTS documents_ad AFTER DELETE ON documents BEGIN
    INSERT INTO documents_fts(
        documents_fts, rowid, title_lemma, tags_lemma, category_lemma, body_lemma
    )
    VALUES (
        'delete', old.id, old.title_lemma, old.tags_lemma, old.category_lemma, old.body_lemma
    );

    INSERT INTO documents_trigram(documents_trigram, rowid, title, tags, category, body)
    VALUES ('delete', old.id, old.title, old.tags, old.category, old.body);
END;

-- Обновление документа
CREATE TRIGGER IF NOT EXISTS documents_au AFTER UPDATE ON documents BEGIN
    INSERT INTO documents_fts(
        documents_fts, rowid, title_lemma, tags_lemma, category_lemma, body_lemma
    )
    VALUES (
        'delete', old.id, old.title_lemma, old.tags_lemma, old.category_lemma, old.body_lemma
    );
    INSERT INTO documents_fts(rowid, title_lemma, tags_lemma, category_lemma, body_lemma)
    VALUES (new.id, new.title_lemma, new.tags_lemma, new.category_lemma, new.body_lemma);

    INSERT INTO documents_trigram(documents_trigram, rowid, title, tags, category, body)
    VALUES ('delete', old.id, old.title, old.tags, old.category, old.body);
    INSERT INTO documents_trigram(rowid, title, tags, category, body)
    VALUES (new.id, new.title, new.tags, new.category, new.body);
END;
```

### 2.4 Веса BM25, RRF-слияние и санитизация запросов

1. **Настройка весов BM25:** при запросе к `documents_fts` (и `documents_trigram`) используется функция `bm25(table, 10.0, 6.0, 2.0, 1.0)`, где совпадение в заголовке (`title_lemma`) весит `10.0`, в тегах (`tags_lemma`) — `6.0`, в категориях (`category_lemma`) — `2.0`, в основном тексте (`body_lemma`) — `1.0`. В SQLite FTS5 `bm25()` возвращает отрицательные значения (чем меньше число, тем выше релевантность), поэтому сортировка внутри подзапроса выполняется по `ORDER BY score ASC`.
2. **Объединение подзапросов через RRF (Reciprocal Rank Fusion):** при передаче нескольких переписанных запросов в `search_fts5` итоговый скор документа вычисляется как `-sum(weight / (20.0 + rank))` (`weight = 1.0` для `fts5`, `0.5` для `trigram`), а не по сырому `bm25()`. Это не даёт длинным второстепенным запросам вытеснить короткие точные совпадения.
3. **Пайплайн нормализации (`pymorphy3`):**
   - приведение к нижнему регистру, замена `ё` -> `е`;
   - выделение алфавитно-цифровых токенов (с сохранением чисел и сроков, например `14`, `30`);
   - получение нормальной формы (`parse(token)[0].normal_form`) для русских слов;
   - одинаковая функция вызывается как при индексации документа, так и при формировании поискового запроса.
4. **Санитизация под FTS5 `MATCH`:**
   - удаление или экранирование спецсимволов синтаксиса FTS5 (`"`, `*`, `:`, `^`, `(`, `)`, `-`, `+`, `{`, `}`);
   - фильтрация/экранирование зарезервированных операторов (`AND`, `OR`, `NOT`, `NEAR`), чтобы пользовательский текст не вызывал `sqlite3.OperationalError`;
   - объединение очищенных токенов в безопасное выражение (например, `"токен1" "токен2"` или `OR`-связка внутри контролируемого шаблона);
   - если запрос слишком короткий для `trigram` (менее 3 символов в каждом слове), триграммный fallback пропускается.

### 2.5 Сессии Telegram (`data/checkpoints.db`)

```sql
CREATE TABLE IF NOT EXISTS tg_sessions (
    user_id INTEGER PRIMARY KEY,
    active_thread_id TEXT NOT NULL,
    profile TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
```

---

## 3. Инструменты поиска (`app/search.py`)

Агенту предоставляются ровно три детерминированных Python-инструмента поверх `sqlite3`:

| Инструмент | Сигнатура | Назначение | Что возвращает |
|---|---|---|---|
| `search_fts5` | `search_fts5(queries: list[str], category: str \| None = None, limit: int = 5)` | Поиск по `documents_fts` с весами BM25; при пустом/слабом отклике — fallback на `documents_trigram` | Список кандидатов: `id`, `title`, `category`, `score`, короткий `snippet` (без полного текста `body`) |
| `list_catalog` | `list_catalog(category: str \| None = None)` | Страховка при расхождении терминологии и промахе по ключевым словам | При `category=None` — список категорий и количество документов в каждой; при заданной категории — список `(id, title, tags)` |
| `get_documents` | `get_documents(doc_ids: list[int])` | Загрузка полных текстов 1–3 отобранных документов для проверки условий и цитирования | Полные записи (`id`, `title`, `category`, `tags`, `body`, `source_file`, `updated_at`) |

Такое разделение защищает контекстное окно LLM: на этапе поиска модель видит только заголовки и короткие сниппеты, а полные тексты загружаются точечно.

---

## 4. Ядро LangGraph (`app/graph.py`)

### 4.1 Состояние графа (`AgentState`)

Состояние диалога сохраняется в `SqliteSaver` по ключу `thread_id`.

```python
class AgentState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    thread_id: str                          # пробрасывается напрямую в LLM (x-opencode-session)
    profile: str
    skill_instructions: str
    loaded_docs: dict[int, dict[str, Any]]  # кэш уже прочитанных документов в текущем thread_id
    tried_queries: list[str]                # выполненные FTS5-запросы в рамках текущего вопроса
    step_count: int                         # счётчик поисковых итераций в рамках текущего хода (0..3)
    from_cache: bool
    standalone_query: str                   # переписанный самостоятельный запрос с учётом истории
    planned_queries: list[str]              # 2–3 точечных запроса для search_fts5
    target_category: str | None
    use_catalog: bool
    catalog_snapshot: str
    candidates: list[dict[str, Any]]        # накопленные кандидаты (id, title, snippet)
    latest_candidate_ids: list[int]         # свежие кандидаты последнего шага (в приоритете)
    selected_doc_ids: list[int]             # выбранные для чтения 1–3 документа
    status: Literal["SEARCHING", "ANSWER", "NOT_FOUND"]
    answer: str
    citations: list[int]
    conflict_note: str | None
    trace: list[dict[str, Any]]
    usage: dict[str, int]
```

### 4.2 Топология графа и жизненный цикл запроса

```mermaid
flowchart TD
    Start(["Сообщение + thread_id + profile"]) --> Load["Load Skill & Restore State (SqliteSaver)"]
    Load --> Route{"Route & Rewrite"}
    Route -->|"Достаточно данных в loaded_docs"| Answer["Generate Answer + Citations [#id]"]
    Route -->|"Нужен поиск: Standalone -> 2–3 запроса"| Search["Execute Search (RRF FTS5 / Soft Category / list_catalog)"]
    Search --> Decide{"Оценка кандидатов"}
    Decide -->|"Нет нужных кандидатов и step_count < 3"| Search
    Decide -->|"Найдены 1–3 релевантных doc_id"| Read["Read Full Docs (get_documents) + Verify"]
    Decide -->|"Ничего не найдено / лимит step_count = 3 исчерпан"| NotFound["Abstention: NOT_FOUND + tried_queries"]
    Read --> Verify{"Данных достаточно?"}
    Verify -->|"Да + готов answer (fast-path)"| End(["END (ANSWER)"])
    Verify -->|"Да (нужен отдельный формат)"| Answer
    Verify -->|"Нет и step_count < 3"| Search
    Verify -->|"Нет и step_count = 3"| NotFound
```

### 4.3 Описание узлов и ключевых механик

1. **Load Skill (`load_skill`):** считывает `skills/<profile>-qa/SKILL.md` (или `skills/<profile>/SKILL.md`), сбрасывает счётчики и историю запросов одного вопроса (`step_count = 0`, `tried_queries = []`, `candidates = []`, `latest_candidate_ids = []`, `selected_doc_ids = []`), сохраняя при этом `messages` и `loaded_docs` из предыдущих реплик этого `thread_id`.
2. **Route & Rewrite (`route_and_rewrite`):**
   - При наличии истории диалога и непустого `loaded_docs` проверяет, достаточно ли уже открытых документов для ответа на уточняющий вопрос (*«А если прошло больше 20 дней?»*, *«А для юрлиц?»*). При попадании в кэш граф сразу переходит к `Generate Answer` без лишних обращений к поиску.
   - Если данных не хватает — разворачивает реплику в самодостаточный `standalone_query` и декомпозирует его в 2–3 точечных поисковых запроса с опорой на словарь и правила из `SKILL.md`.
3. **Execute Search (`execute_search`):**
   - Фильтрует уже выполнявшиеся запросы из `tried_queries`, инкрементирует `step_count`.
   - При указанном `target_category` выполняет **мягкий категорийный поиск**: запускает `search_fts5` одновременно по `target_category` (буст `-0.015`) и глобально по всей базе (`category=None`), чтобы промах в классификации рубрики не скрывал нужный документ.
   - На 1-м шаге (если переписанные запросы уже дали непустую выдачу) дополнительно подмешивает в RRF исходную фразу пользователя, чтобы не терять точные сокращения и редкие термины. При 0 хитах — автоматически загружает оглавление `list_catalog`.
4. **Evaluate Candidates (`evaluate_candidates`):**
   - Поднимает в верхние 15 позиций свежие кандидаты последнего шага (`latest_candidate_ids`), исключая уже прочитанные в `loaded_docs`, и использует компактную выдержку `SKILL.md` для отбора `1–3` `doc_id`.
5. **Read & Verify (`read_and_verify`):**
   - Загружает полные тексты кандидатов через `get_documents` (пропуская те `id`, что уже лежат в `loaded_docs`) и дополняет `loaded_docs`.
   - Проверяет числовые пороги, даты/сроки, исключения, отрицания и противоречия между документами (`conflict_note`).
   - **Fast-path ответа:** если данных достаточно (`sufficient=true`, `status='ANSWER'`), верификатор сразу заполняет `answer` с цитатами `[#doc_id]` и завершает граф в один LLM-вызов (без дополнительного шага `generate_answer`); если ответ не сформирован или запрос пришёл из кэша `route_and_rewrite`, срабатывает узел `generate_answer`.
   - При недостатке данных и `step_count < 3` возвращает управление на следующую итерацию поиска; при исчерпании бюджета узел `not_found` возвращает структурированный честный отказ со списком `tried_queries`.
6. **Изоляция `thread_id` для OpenCode Go:** ID сессии передаётся явно через `AgentState["thread_id"]` в `complete_json(..., session_id=...)` и `build_llm_extra_headers(...)` для заголовка `x-opencode-session` — без `ContextVar`, что безопасно для многопоточного SSE-стриминга.

### 4.4 Продолжение диалога и сброс контекста

- Любое новое сообщение с тем же `thread_id` продолжает диалог в том же состоянии (`messages` + `loaded_docs`).
- Нажатие кнопки **«Новый вопрос»** в Web UI или Telegram генерирует новый UUID для `thread_id`. Старая ветка остаётся в `checkpoints.db` для аудита и отладки, но новый диалог стартует с чистым `loaded_docs`.

---

## 5. Контракт FastAPI и SSE-стриминг (`app/api.py`)

Сервис `api` экспонирует REST-эндпоинты и поток Server-Sent Events для отображения живой трассировки поиска.

| Метод и путь | Назначение | Основные поля запроса / ответа |
|---|---|---|
| `GET /health` | Проверка готовности сервиса, профилей и настроек LLM/админки | `status`, `profiles`, `auth_required`, `admin_auth_required`, `web_upload_enabled`, `max_upload_mb`, `llm_model`, `llm_provider`, `llm_configured` |
| `GET /api/llm/status` | Живая проверка доступности шлюза LLM (кэш 60 с, `?refresh=true`) | `status` (`active`/`auth_error`/`unconfigured`/…), `model`, `provider`, `latency_ms`, `detail` |
| `GET /api/profiles` | Список доступных баз знаний и их скиллов | `id`, `title`, `doc_count`, `has_skill` |
| `POST /api/chat` | Синхронный запрос к графу (evals и простые клиенты; опц. `X-Access-Code`) | Запрос: `message`, `thread_id`, `profile`. Ответ: `status`, `answer`, `citations`, `tried_queries`, `trace` |
| `POST /api/chat/stream` | SSE-поток шагов графа и ответа (для Web UI и Telegram) | События: `step`, `search`, `read_docs`, `done`, `error` |
| `GET /api/documents/{profile}/{doc_id}` | Получение полного текста документа по ссылке `[#doc_id]` из UI | `id`, `title`, `category`, `tags`, `body`, `source_file`, `updated_at` |
| `GET /api/evals/latest` | Последний отчёт прогона Golden Eval для вкладки «Eval-табло» | Метрики Baseline vs Agentic Search и разбивка по категориям |
| `GET` / `PUT /api/tg/session/{user_id}` | Чтение и сохранение активного треда/профиля Telegram-бота | `user_id`, `active_thread_id`, `profile`, `updated_at` |
| `POST /api/admin/verify` | Проверка `X-Admin-Code` (с rate limit от перебора) | `{"ok": true}` |
| `POST /api/profiles/{profile}/import` | Админская загрузка `.xlsx/.xlsm/.csv/.pdf/.docx/.md/.txt/.jsonl` (`X-Admin-Code`) | Multipart `files[]`, `overwrite`, `default_category` -> `BatchImportResponse` |
| `GET` / `DELETE /api/profiles/{profile}/sources` | Список загруженных источников и удаление документов по `source_file` (`X-Admin-Code`) | `SourceFileInfo[]` / `{"deleted": N, "total_in_db": M}` |
| `GET` / `POST /api/profiles/{profile}/documents` | Поиск, фильтрация и создание записей в БД профиля (`X-Admin-Code`) | `AdminDocumentListResponse` / `AdminDocumentWriteRequest` -> `AdminDocumentItem` |
| `PUT` / `DELETE /api/profiles/{profile}/documents/{doc_id}` | Редактирование и удаление записи с пересчётом лемм и FTS5 (`X-Admin-Code`) | `AdminDocumentItem` / `{"deleted": true, "id": doc_id, "total_in_db": M}` |
| `GET` / `PUT /api/profiles/{profile}/skill` | Чтение и редактирование `skills/<profile>-qa/SKILL.md` (`X-Admin-Code`) | `profile`, `exists`, `path`, `content` |
| `POST /api/profiles/{profile}/skill/generate` | ИИ-генерация черновика `SKILL.md` по сэмплу документов БЗ (`X-Admin-Code`) | `user_notes` -> `content`, `sampled_docs`, `usage` |

Пример структуры SSE-событий в потоке `/api/chat/stream`:

```text
event: step
data: {"node": "route_and_rewrite", "detail": "Переписываю уточнение с учётом диалога", "step": 0}

event: search
data: {"queries": ["возврат срок 14 дней", "обмен без чека"], "hits": 4, "step": 1}

event: read_docs
data: {"doc_ids": [142, 189], "from_cache": false}

event: done
data: {"status": "ANSWER", "answer": "...", "citations": [142], "tried_queries": [...], "latency_ms": 1240}
```

---

## 6. Два тонких клиента поверх одного API

| Характеристика | Web UI (`static/index.html`, `static/app.js`, `static/styles.css`) | Telegram-бот (`app/bot.py`) |
|---|---|---|
| **Стек клиента** | Статический HTML/JS + локальные `Alpine.js`, `Tailwind CSS` и шрифты `Inter` / `JetBrains Mono` (`static/vendor/`) | `aiogram 3.x` в режиме long polling |
| **Хранение диалогов** | Сворачиваемая левая панель истории диалогов и `thread_id` в `localStorage` | Таблица `tg_sessions` в `data/checkpoints.db` через REST API |
| **Выбор профиля БЗ** | Выпадающий список баз/скиллов в шапке | Кнопка **«📚 Сменить базу»** |
| **Сброс диалога** | Кнопка **«Новый диалог»** -> новый UUID с сохранением старой ветки в истории | Кнопка **«🔄 Новый вопрос»** или команда `/new` -> новый UUID |
| **Индикация хода поиска** | Правый инспектор **Search Trace & Context** (SSE-шаги, запросы, `loaded_docs` и статус LLM) | Редактирование одного статусного сообщения (`🔍 Ищу...` -> `📄 Читаю #142...`) по событиям SSE |
| **Управление БЗ и доп. функции** | Просмотр документа по `[#id]`, вкладка **«Eval-табло»**, индикатор `/api/llm/status` и защищённое `ADMIN_ACCESS_CODE` окно загрузки БЗ + ИИ-редактора `SKILL.md` | Приватный `allowlist` по `telegram_user_id` |

---

## 7. Деплой и конфигурация

Сервис проектируется так, чтобы один и тот же `compose.yml` без изменений поддерживал два сценария развёртывания: локальный **Self-Hosted** для сторонних пользователей публичного репозитория и наш основной продакшен-контур (**Coolify + Hermes + `bws`**).

### 7.1 Архитектура контейнеров

В Docker Compose поднимаются сервисы из одного образа (`Dockerfile`, `scripts/docker_entrypoint.py`):

- `api` — FastAPI + Uvicorn на внутреннем порту `8000` (обслуживает Web UI, SSE и REST API; работает автономно без Telegram-бота). При старте `docker_entrypoint.py` копирует недостающие встроенные скиллы из `/app/skills_seed` в `/app/skills`, не перезаписывая правки пользователя.
- `bot` — `python -m app.bot`, обращающийся к `API_BASE_URL=http://api:8000` (вынесен в `profiles: ["bot"]`, чтобы отсутствие `TELEGRAM_BOT_TOKEN` не мешало базовому старту `api`).

Для сохранности SQLite-баз в режиме `WAL`, сессий `checkpoints.db` и редактируемых через UI файлов `SKILL.md` между деплоями монтируются постоянные тома `/app/data` и `/app/skills`.

### 7.2 Режим 1: Self-Hosted для пользователей публичного репозитория

Сторонний пользователь разворачивает проект у себя по инструкции из [Установка и деплой](deployment.md):
1. Копирует [`.env.example`](https://github.com/laser54/fts5-agentic-search/blob/main/.env.example) в `.env` и заполняет минимум переменные LLM (`LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL`, при публикации в сеть — `ADMIN_ACCESS_CODE`).
2. Запускает API + Web UI (`docker compose up --build -d`) или полный стек с Telegram-ботом (`docker compose --profile bot up --build -d`).
3. Загружает файлы БЗ через окно **«Управление БЗ»** в Web UI либо через `scripts/seed_support_db.py`.

### 7.3 Режим 2: Production-контур проекта (`Coolify + Hermes + bws`)

В основном окружении на VPS файл `.env` вручную на сервере не создаётся и не хранится:
- **Coolify** разворачивает сервис `api` из GitHub (с автодеплоем по `push` в `main`), отвечает за HTTPS reverse-proxy на порт `8000` (без буферизации SSE для `/api/chat/stream`), healthcheck (`GET /health`) и persistent volumes для `/app/data` и `/app/skills`.
- **Bitwarden Secrets Manager (`bws`)** выступает единым источником секретов (`LLM_API_KEY`, `ADMIN_ACCESS_CODE`, при необходимости `WEB_ACCESS_CODE`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWLIST`).
- **Hermes** автоматизирует доставку секретов из `bws` и оркестрацию выкладки/проверки в Coolify.

### 7.4 Контракт конфигурации (`compose.yml` и код)

1. Код считывает конфигурацию из `os.environ` (через `pydantic-settings`); локальный `.env` подключается только как опциональный источник при наличии файла.
2. В `compose.yml` переменные пробрасываются через секцию `environment:` с безопасными значениями по умолчанию (`${VAR:-default}`), без жёсткой зависимости от `env_file: .env`.
3. Все секреты и идентификаторы внешнего окружения (`bws`, домены VPS, приватные ключи и выгрузки БД) исключены из репозитория через [`.gitignore`](https://github.com/laser54/fts5-agentic-search/blob/main/.gitignore) и [`.dockerignore`](https://github.com/laser54/fts5-agentic-search/blob/main/.dockerignore).

Полный перечень переменных окружения и их значения по умолчанию приведены в [`.env.example`](https://github.com/laser54/fts5-agentic-search/blob/main/.env.example) и разделе [Установка и деплой](deployment.md).

---

## 8. Статус ключевых решений и планы post-MVP

1. **Второй домен подключён (`sadd-qa`):** реальная база скриптов поддержки САДД / ДЕЛО-Web подтвердила переносимость движка и вдохновила 4-колоночные веса BM25, мультикатегории и мягкий поиск по категориям без хардкода домена в Python.
2. **Быстрая LLM и fast-path ответа:** объединённый узел `read_and_verify` (формирование ответа сразу при `sufficient=true`) сократил количество последовательных вызовов модели, а явная передача `session_id` (`x-opencode-session`) обеспечила совместимость с OpenCode Go.
3. **Необходимость гибридного поиска (`sqlite-vec`):** решение остаётся привязанным к результатам [Golden Eval](evals.md) — если связка `FTS5 (RRF) + list_catalog + LLM` просядет на семантических перефразированиях, в тот же файл `data/<profile>.db` может быть добавлен локальный индекс `sqlite-vec` без изменения клиентского контура.
