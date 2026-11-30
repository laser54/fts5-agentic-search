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
    title_lemma TEXT NOT NULL DEFAULT '',
    tags_lemma TEXT NOT NULL DEFAULT '',
    body_lemma TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_documents_category ON documents(category);

-- Основной полнотекстовый индекс по леммам (русская морфология через pymorphy3)
CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
    title_lemma,
    tags_lemma,
    body_lemma,
    content='documents',
    content_rowid='id',
    tokenize='unicode61'
);

-- Запасной триграммный индекс для нечёткого поиска и отлова опечаток
CREATE VIRTUAL TABLE IF NOT EXISTS documents_trigram USING fts5(
    title,
    tags,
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
    INSERT INTO documents_fts(rowid, title_lemma, tags_lemma, body_lemma)
    VALUES (new.id, new.title_lemma, new.tags_lemma, new.body_lemma);

    INSERT INTO documents_trigram(rowid, title, tags, body)
    VALUES (new.id, new.title, new.tags, new.body);
END;

-- Удаление документа
CREATE TRIGGER IF NOT EXISTS documents_ad AFTER DELETE ON documents BEGIN
    INSERT INTO documents_fts(documents_fts, rowid, title_lemma, tags_lemma, body_lemma)
    VALUES ('delete', old.id, old.title_lemma, old.tags_lemma, old.body_lemma);

    INSERT INTO documents_trigram(documents_trigram, rowid, title, tags, body)
    VALUES ('delete', old.id, old.title, old.tags, old.body);
END;

-- Обновление документа
CREATE TRIGGER IF NOT EXISTS documents_au AFTER UPDATE ON documents BEGIN
    INSERT INTO documents_fts(documents_fts, rowid, title_lemma, tags_lemma, body_lemma)
    VALUES ('delete', old.id, old.title_lemma, old.tags_lemma, old.body_lemma);
    INSERT INTO documents_fts(rowid, title_lemma, tags_lemma, body_lemma)
    VALUES (new.id, new.title_lemma, new.tags_lemma, new.body_lemma);

    INSERT INTO documents_trigram(documents_trigram, rowid, title, tags, body)
    VALUES ('delete', old.id, old.title, old.tags, old.body);
    INSERT INTO documents_trigram(rowid, title, tags, body)
    VALUES (new.id, new.title, new.tags, new.body);
END;
```

### 2.4 Веса BM25, лемматизация и санитизация запросов

1. **Настройка весов BM25:** при запросе к `documents_fts` используется встроенная функция `bm25(documents_fts, 10.0, 5.0, 1.0)`, где совпадение в заголовке (`title_lemma`) весит `10.0`, в тегах (`tags_lemma`) — `5.0`, в основном тексте (`body_lemma`) — `1.0`. В SQLite FTS5 `bm25()` возвращает отрицательные значения (чем меньше число, тем выше релевантность), поэтому сортировка выполняется по `ORDER BY score ASC`.
2. **Пайплайн нормализации (`pymorphy3`):**
   - приведение к нижнему регистру, замена `ё` -> `е`;
   - выделение алфавитно-цифровых токенов (с сохранением чисел и сроков, например `14`, `30`);
   - получение нормальной формы (`parse(token)[0].normal_form`) для русских слов;
   - одинаковая функция вызывается как при индексации документа, так и при формировании поискового запроса.
3. **Санитизация под FTS5 `MATCH`:**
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
| `get_documents` | `get_documents(doc_ids: list[int])` | Загрузка полных текстов 1–3 отобранных документов для проверки условий и цитирования | Полные записи (`id`, `title`, `category`, `tags`, `body`, `updated_at`) |

Такое разделение защищает контекстное окно LLM: на этапе поиска модель видит только заголовки и короткие сниппеты, а полные тексты загружаются точечно.

---

## 4. Ядро LangGraph (`app/graph.py`)

### 4.1 Состояние графа (`AgentState`)

Состояние диалога сохраняется в `SqliteSaver` по ключу `thread_id`.

```python
class AgentState(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]
    profile: str
    skill_instructions: str
    loaded_docs: dict[int, dict[str, Any]]  # кэш уже прочитанных документов в текущем thread_id
    tried_queries: list[str]                # история FTS5-запросов для защиты от повторов
    step_count: int                         # счётчик поисковых итераций в рамках текущего хода (0..3)
    standalone_query: str                   # переписанный самостоятельный запрос с учётом истории
    planned_queries: list[str]              # 2–3 точечных запроса для search_fts5
    target_category: str | None
    use_catalog: bool
    candidates: list[dict[str, Any]]        # найденные кандидаты (id, title, snippet)
    selected_doc_ids: list[int]             # выбранные для чтения 1–3 документа
    status: Literal["ANSWER", "NOT_FOUND"]
    citations: list[int]
    conflict_note: str | None
```

### 4.2 Топология графа и жизненный цикл запроса

```mermaid
flowchart TD
    Start(["Сообщение + thread_id + profile"]) --> Load["Load Skill & Restore State (SqliteSaver)"]
    Load --> Route{"Route & Rewrite"}
    Route -->|"Достаточно данных в loaded_docs"| Answer["Generate Answer + Citations [#id]"]
    Route -->|"Нужен поиск: Standalone -> 2–3 запроса"| Search["Execute Search (search_fts5 / list_catalog)"]
    Search --> Decide{"Оценка кандидатов"}
    Decide -->|"Нет нужных кандидатов и step_count < 3"| Search
    Decide -->|"Найдены 1–3 релевантных doc_id"| Read["Read Full Docs (get_documents) + Verify"]
    Decide -->|"Ничего не найдено / лимит step_count = 3 исчерпан"| NotFound["Abstention: NOT_FOUND + tried_queries"]
    Read --> Verify{"Данных достаточно?"}
    Verify -->|"Да (условия и конфликты проверены)"| Answer
    Verify -->|"Нет и step_count < 3"| Search
    Verify -->|"Нет и step_count = 3"| NotFound
```

### 4.3 Описание узлов и ключевых механик

1. **Load Skill (`load_skill`):** считывает `skills/<profile>/SKILL.md` и сбрасывает счётчики одного хода (`step_count = 0`, `candidates = []`, `selected_doc_ids = []`), сохраняя при этом `messages`, `loaded_docs` и `tried_queries` из предыдущих реплик этого `thread_id`.
2. **Route & Rewrite (`route_and_rewrite`):**
   - При наличии истории диалога и непустого `loaded_docs` проверяет, достаточно ли уже открытых документов для ответа на уточняющий вопрос (например, *«А если прошло больше 20 дней?»* или *«А для юрлиц?»*). При попадании в кэш граф сразу переходит к `Generate Answer` без лишних обращений к поиску.
   - Если данных не хватает — разворачивает реплику в самодостаточный `standalone_query` и декомпозирует его в 2–3 точечных поисковых запроса на языке базы знаний с опорой на словарь/правила из `SKILL.md`.
3. **Execute Search (`execute_search`):**
   - Фильтрует уже выполнявшиеся запросы из `tried_queries`, инкрементирует `step_count`.
   - Выполняет `search_fts5` (или `list_catalog`, если предыдущий шаг не дал релевантных кандидатов или модель решила просмотреть оглавление).
4. **Read & Verify (`read_and_verify`):**
   - Загружает полные тексты 1–3 лучших кандидатов через `get_documents` (пропуская те `id`, что уже лежат в `loaded_docs`) и дополняет `loaded_docs`.
   - Проверяет числовые пороги, даты/сроки, исключения, отрицания и противоречия между двумя документами (фиксирует конфликт в `conflict_note`, если правила расходятся).
   - Если открытые документы не отвечают на вопрос, а `step_count < 3`, возвращает управление на следующую итерацию поиска с уточнённой формулировкой.
5. **Generate Answer / Abstention:**
   - При статусе `ANSWER` формирует ответ строго по текстам `loaded_docs` с кликабельными ссылками `[#doc_id]` и явным предупреждением при наличии конфликта.
   - При статусе `NOT_FOUND` возвращает структурированный честный отказ без додумывания и прикладывает `tried_queries` + `profile`, фиксируя пробел в базе знаний.

### 4.4 Продолжение диалога и сброс контекста

- Любое новое сообщение с тем же `thread_id` продолжает диалог в том же состоянии (`messages` + `loaded_docs`).
- Нажатие кнопки **«Новый вопрос»** в Web UI или Telegram генерирует новый UUID для `thread_id`. Старая ветка остаётся в `checkpoints.db` для аудита и отладки, но новый диалог стартует с чистым `loaded_docs`.

---

## 5. Контракт FastAPI и SSE-стриминг (`app/api.py`)

Сервис `api` экспонирует REST-эндпоинты и поток Server-Sent Events для отображения живой трассировки поиска.

| Метод и путь | Назначение | Основные поля запроса / ответа |
|---|---|---|
| `GET /health` | Проверка готовности сервиса и доступности SQLite | `{"status": "ok", "profiles": [...]}` |
| `GET /api/profiles` | Список доступных баз знаний и их скиллов | `[{"id": "support", "title": "...", "doc_count": 500}]` |
| `POST /api/chat` | Синхронный запрос к графу (используется в evals и простых клиентах) | Запрос: `message`, `thread_id`, `profile`. Ответ: `status`, `answer`, `citations`, `tried_queries`, `trace` |
| `POST /api/chat/stream` | SSE-поток шагов графа и ответа (для Web UI и Telegram) | События: `step`, `search`, `read_docs`, `token`, `done`, `error` |
| `GET /api/documents/{profile}/{doc_id}` | Получение полного текста документа по ссылке `[#doc_id]` из UI | `id`, `title`, `category`, `tags`, `body`, `updated_at` |
| `GET /api/evals/latest` | Последний отчёт прогона Golden Eval для вкладки «Eval-табло» | Метрики Baseline vs Agentic Search и разбивка по категориям |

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

| Характеристика | Web UI (`static/index.html`) | Telegram-бот (`app/bot.py`) |
|---|---|---|
| **Стек клиента** | Статический HTML + локальные `Alpine.js` и `Tailwind CSS` (`static/vendor/`) | `aiogram 3.x` в режиме long polling |
| **Хранение `thread_id`** | `localStorage` в браузере | Таблица `tg_sessions` в `data/checkpoints.db` |
| **Выбор профиля БЗ** | Выпадающий список баз/скиллов в шапке | Кнопка **«📚 Сменить базу»** |
| **Сброс диалога** | Кнопка **«Новый вопрос»** -> генерация нового UUID | Кнопка **«🔄 Новый вопрос»** или команда `/new` -> новый UUID |
| **Индикация хода поиска** | Левая колонка **Search Trace** с живыми шагами SSE, запросами и прочитанными `doc_id` | Редактирование одного статусного сообщения (`🔍 Ищу...` -> `📄 Читаю #142...`) по событиям SSE |
| **Дополнительные функции** | Модальный/боковой просмотр документа по `[#id]` + вкладка **«Eval-табло»** | Приватный `allowlist` по `telegram_user_id` |

---

## 7. Деплой и конфигурация

Сервис проектируется так, чтобы один и тот же `compose.yml` без изменений поддерживал два сценария развёртывания: локальный **Self-Hosted** для сторонних пользователей публичного репозитория и наш основной продакшен-контур (**Coolify + Hermes + `bws`**).

### 7.1 Архитектура контейнеров

В Docker Compose поднимаются два контейнера из одного образа (`Dockerfile`):

- `api` — FastAPI + Uvicorn на внутреннем порту `8000` (обслуживает Web UI, SSE и REST API; работает автономно даже без настроенного Telegram-бота);
- `bot` — `python -m app.bot`, обращающийся к `API_BASE_URL=http://api:8000` (опциональный сервис).

Для сохранности SQLite-баз в режиме `WAL` и сессий `checkpoints.db` между деплоями монтируются постоянные директории `/app/data` (persistent volume) и `/app/skills`.

### 7.2 Режим 1: Self-Hosted для пользователей публичного репозитория

Сторонний пользователь разворачивает проект у себя по инструкции из [README.md](../README.md):
1. Копирует [.env.example](../.env.example) в `.env` и заполняет минимум три переменные LLM (`LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL`).
2. Запускает полный стек (`docker compose up --build -d`) или только веб-интерфейс и API (`docker compose up --build -d api`).
3. Подключает собственную базу знаний через `data/<profile>.db` + `skills/<profile>/SKILL.md`.

### 7.3 Режим 2: Production-контур проекта (`Coolify + Hermes + bws`)

В нашем основном окружении на VPS файл `.env` вручную на сервере не создаётся и не хранится:
- **Coolify** разворачивает Compose-стек из GitHub, отвечает за HTTPS reverse-proxy на `api:8000`, healthcheck (`GET /health`) и persistent volume для `/app/data`.
- **Bitwarden Secrets Manager (`bws`)** выступает единым источником секретов (`LLM_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWLIST`, `WEB_ACCESS_CODE`).
- **Hermes** автоматизирует доставку секретов из `bws` и оркестрацию выкладки в Coolify без ручных операций на хосте.

### 7.4 Контракт конфигурации (`compose.yml` и код)

1. Код считывает конфигурацию из `os.environ` (через `pydantic-settings`); локальный `.env` подключается только как опциональный источник при наличии файла.
2. В `compose.yml` переменные пробрасываются через секцию `environment:` с безопасными значениями по умолчанию (`${VAR:-default}`), без жёсткой зависимости от `env_file: .env`.
3. Все секреты и идентификаторы внешнего окружения (`bws`, адреса VPS, приватные ключи) исключены из репозитория через [.gitignore](../.gitignore).

Полный перечень переменных окружения и их значения по умолчанию приведены в [.env.example](../.env.example).

---

## 8. Фиксация открытых вопросов перед реализацией

Перед стартом кодирования MVP уточняются следующие детали:
1. **Выбор второго домена (`domain2-qa`):** публичные банковские тарифы/регламенты или техническая документация (критерий — наличие числовых условий, исключений и терминологии для проверки переносимости `SKILL.md`).
2. **Выбор быстрой LLM:** модель для узлов `Route & Rewrite`, декомпозиции и верификации с целевой суммарной латентностью ответа 1–2 с и минимальной стоимостью запроса.
3. **Необходимость гибридного поиска (`sqlite-vec`):** принимается исключительно по результатам [Golden Eval](evals.md) — если связка `FTS5 + list_catalog + LLM` просядет на семантических перефразированиях, в тот же файл `data/<profile>.db` добавляется локальный индекс `sqlite-vec` без изменения клиентского контура.
