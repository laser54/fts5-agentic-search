"""SQLite connection management, schema initialization, and CRUD helpers."""

import json
import sqlite3
from collections.abc import Callable, Iterable
from pathlib import Path

from app.schemas import (
    AdminChatLogItem,
    AdminDocumentItem,
    AdminSessionSummary,
    ChatResponse,
    DocumentInput,
    SourceFileInfo,
    TgSession,
)

KNOWLEDGE_DDL = """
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

CREATE TABLE IF NOT EXISTS document_categories (
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    category TEXT NOT NULL,
    PRIMARY KEY (document_id, category)
);

CREATE INDEX IF NOT EXISTS idx_document_categories_category
    ON document_categories(category, document_id);

CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
    title_lemma,
    tags_lemma,
    category_lemma,
    body_lemma,
    content='documents',
    content_rowid='id',
    tokenize='unicode61'
);

CREATE VIRTUAL TABLE IF NOT EXISTS documents_trigram USING fts5(
    title,
    tags,
    category,
    body,
    content='documents',
    content_rowid='id',
    tokenize='trigram'
);

CREATE TRIGGER IF NOT EXISTS documents_ai AFTER INSERT ON documents BEGIN
    INSERT INTO documents_fts(rowid, title_lemma, tags_lemma, category_lemma, body_lemma)
    VALUES (new.id, new.title_lemma, new.tags_lemma, new.category_lemma, new.body_lemma);

    INSERT INTO documents_trigram(rowid, title, tags, category, body)
    VALUES (new.id, new.title, new.tags, new.category, new.body);
END;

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
"""

CHECKPOINTS_DDL = """
CREATE TABLE IF NOT EXISTS tg_sessions (
    user_id INTEGER PRIMARY KEY,
    active_thread_id TEXT NOT NULL,
    profile TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS chat_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    thread_id TEXT NOT NULL,
    profile TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT 'web',
    client_id TEXT NOT NULL DEFAULT '',
    user_message TEXT NOT NULL,
    status TEXT NOT NULL,
    answer TEXT NOT NULL,
    citations_json TEXT NOT NULL DEFAULT '[]',
    tried_queries_json TEXT NOT NULL DEFAULT '[]',
    loaded_doc_ids_json TEXT NOT NULL DEFAULT '[]',
    from_cache INTEGER NOT NULL DEFAULT 0,
    step_count INTEGER NOT NULL DEFAULT 0,
    latency_ms REAL NOT NULL DEFAULT 0.0,
    total_tokens INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_chat_logs_created_at ON chat_logs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_chat_logs_thread_id ON chat_logs(thread_id, id ASC);
CREATE INDEX IF NOT EXISTS idx_chat_logs_profile ON chat_logs(profile);
"""


def get_connection(db_path: Path) -> sqlite3.Connection:
    """Open a SQLite connection with WAL mode, busy timeout, and foreign keys enabled."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    return conn


def init_knowledge_db(db_path: Path) -> None:
    """Initialize knowledge base tables, FTS5/trigram virtual tables, and sync triggers."""
    with get_connection(db_path) as conn:
        cols = {
            str(row["name"])
            for row in conn.execute("PRAGMA table_info(documents)").fetchall()
        }
        if cols:
            if "source_file" not in cols:
                conn.execute(
                    "ALTER TABLE documents ADD COLUMN source_file TEXT NOT NULL DEFAULT ''"
                )
            if "category_lemma" not in cols:
                conn.execute(
                    "ALTER TABLE documents ADD COLUMN category_lemma TEXT NOT NULL DEFAULT ''"
                )
        conn.executescript(KNOWLEDGE_DDL)
        if cols:
            # Backfill document_categories for legacy databases created before this table existed.
            has_links = conn.execute("SELECT 1 FROM document_categories LIMIT 1").fetchone()
            if has_links is None:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO document_categories (document_id, category)
                    SELECT id, category FROM documents
                    """
                )


def init_checkpoints_db(db_path: Path) -> None:
    """Initialize checkpoints database tables (tg_sessions)."""
    with get_connection(db_path) as conn:
        conn.executescript(CHECKPOINTS_DDL)


def _resolve_categories(doc: DocumentInput) -> list[str]:
    source = doc.categories if doc.categories else [doc.category]
    resolved: list[str] = []
    seen: set[str] = set()
    for raw in source:
        cleaned = " ".join(str(raw).split()).strip()
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key not in seen:
            seen.add(key)
            resolved.append(cleaned)
    return resolved or ["general"]


def _sync_document_categories(
    conn: sqlite3.Connection,
    doc_id: int,
    categories: list[str],
) -> None:
    conn.execute("DELETE FROM document_categories WHERE document_id = ?", (doc_id,))
    conn.executemany(
        "INSERT INTO document_categories (document_id, category) VALUES (?, ?)",
        [(doc_id, cat) for cat in categories],
    )


def _prepare_document_params(
    doc: DocumentInput,
    lemmatize_fn: Callable[[str], str],
) -> tuple[tuple[str, str, str, str, str, str, str, str, str, str | None], list[str]]:
    categories = _resolve_categories(doc)
    display_category = ", ".join(categories)
    params = (
        doc.title,
        doc.tags,
        doc.body,
        display_category,
        doc.source_file,
        lemmatize_fn(doc.title),
        lemmatize_fn(doc.tags),
        lemmatize_fn(" ".join(categories)),
        lemmatize_fn(doc.body),
        doc.updated_at,
    )
    return params, categories


def _insert_document_row(
    conn: sqlite3.Connection,
    doc: DocumentInput,
    lemmatize_fn: Callable[[str], str],
) -> int:
    params, categories = _prepare_document_params(doc, lemmatize_fn)
    if doc.id is not None:
        conn.execute(
            """
            INSERT INTO documents (
                id, title, tags, body, category, source_file,
                title_lemma, tags_lemma, category_lemma, body_lemma, updated_at
            )
            VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                COALESCE(?, strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
            )
            """,
            (doc.id, *params),
        )
        doc_id = doc.id
    else:
        cursor = conn.execute(
            """
            INSERT INTO documents (
                title, tags, body, category, source_file,
                title_lemma, tags_lemma, category_lemma, body_lemma, updated_at
            )
            VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?,
                COALESCE(?, strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
            )
            """,
            params,
        )
        assert cursor.lastrowid is not None
        doc_id = int(cursor.lastrowid)
    _sync_document_categories(conn, doc_id, categories)
    return doc_id


def _update_document_row(
    conn: sqlite3.Connection,
    doc_id: int,
    doc: DocumentInput,
    lemmatize_fn: Callable[[str], str],
) -> bool:
    params, categories = _prepare_document_params(doc, lemmatize_fn)
    cursor = conn.execute(
        """
        UPDATE documents
        SET title = ?,
            tags = ?,
            body = ?,
            category = ?,
            source_file = ?,
            title_lemma = ?,
            tags_lemma = ?,
            category_lemma = ?,
            body_lemma = ?,
            updated_at = COALESCE(?, strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
        WHERE id = ?
        """,
        (*params, doc_id),
    )
    if cursor.rowcount > 0:
        _sync_document_categories(conn, doc_id, categories)
        return True
    return False


def insert_document(
    conn: sqlite3.Connection,
    doc: DocumentInput,
    lemmatize_fn: Callable[[str], str],
) -> int:
    """Insert a single document with precomputed lemmas and return its row id."""
    with conn:
        return _insert_document_row(conn, doc, lemmatize_fn)


def insert_documents_bulk(
    conn: sqlite3.Connection,
    docs: Iterable[DocumentInput],
    lemmatize_fn: Callable[[str], str],
) -> int:
    """Insert multiple documents in a single transaction and return inserted count."""
    doc_list = list(docs)
    if not doc_list:
        return 0
    with conn:
        for doc in doc_list:
            _insert_document_row(conn, doc, lemmatize_fn)
    return len(doc_list)


def update_document(
    conn: sqlite3.Connection,
    doc_id: int,
    doc: DocumentInput,
    lemmatize_fn: Callable[[str], str],
) -> bool:
    """Update an existing document and recompute its lemmas; return True if found."""
    with conn:
        return _update_document_row(conn, doc_id, doc, lemmatize_fn)


def delete_document(conn: sqlite3.Connection, doc_id: int) -> bool:
    """Delete a document by id; return True if a row was removed."""
    with conn:
        cursor = conn.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
        return cursor.rowcount > 0


def upsert_documents_by_title(
    conn: sqlite3.Connection,
    docs: Iterable[DocumentInput],
    lemmatize_fn: Callable[[str], str],
) -> tuple[int, int]:
    """Insert or update documents matching normalized title (casefold+trim) in one transaction."""
    inserted = 0
    updated = 0
    with conn:
        existing_rows = conn.execute("SELECT id, title FROM documents").fetchall()
        title_to_id: dict[str, int] = {
            str(row["title"]).strip().casefold(): int(row["id"]) for row in existing_rows
        }
        for doc in docs:
            norm_key = doc.title.strip().casefold()
            existing_id = title_to_id.get(norm_key)
            if existing_id is not None:
                _update_document_row(conn, existing_id, doc, lemmatize_fn)
                updated += 1
            else:
                new_id = _insert_document_row(conn, doc, lemmatize_fn)
                title_to_id[norm_key] = new_id
                inserted += 1
    return inserted, updated


def upsert_documents_by_id(
    conn: sqlite3.Connection,
    docs: Iterable[DocumentInput],
    lemmatize_fn: Callable[[str], str],
) -> tuple[int, int]:
    """Insert or update documents matching explicit script id in one transaction."""
    inserted = 0
    updated = 0
    with conn:
        existing_ids = {
            int(row["id"]) for row in conn.execute("SELECT id FROM documents").fetchall()
        }
        for doc in docs:
            if doc.id is not None and doc.id in existing_ids:
                _update_document_row(conn, doc.id, doc, lemmatize_fn)
                updated += 1
            else:
                new_id = _insert_document_row(conn, doc, lemmatize_fn)
                existing_ids.add(new_id)
                inserted += 1
    return inserted, updated


def replace_documents_for_source(
    conn: sqlite3.Connection,
    source_file: str,
    docs: Iterable[DocumentInput],
    lemmatize_fn: Callable[[str], str],
) -> tuple[int, int]:
    """Replace all documents belonging to source_file in one transaction."""
    doc_list = list(docs)
    replaced = 0
    inserted = 0
    with conn:
        if source_file:
            cursor = conn.execute(
                "DELETE FROM documents WHERE source_file = ?",
                (source_file,),
            )
            replaced = int(cursor.rowcount)
        for doc in doc_list:
            _insert_document_row(conn, doc, lemmatize_fn)
            inserted += 1
    return inserted, replaced


def list_sources(conn: sqlite3.Connection) -> list[SourceFileInfo]:
    """Return imported source files summary ordered by last update descending."""
    rows = conn.execute(
        """
        SELECT
            CASE WHEN source_file = '' THEN '(без имени файла)' ELSE source_file END AS src_name,
            source_file AS raw_source,
            COUNT(*) AS doc_count,
            MAX(updated_at) AS latest_update
        FROM documents
        GROUP BY source_file
        ORDER BY latest_update DESC, src_name ASC
        """
    ).fetchall()

    results: list[SourceFileInfo] = []
    for row in rows:
        raw_src = str(row["raw_source"])
        cat_rows = conn.execute(
            """
            SELECT DISTINCT dc.category
            FROM document_categories dc
            JOIN documents d ON d.id = dc.document_id
            WHERE d.source_file = ?
            ORDER BY dc.category ASC
            """,
            (raw_src,),
        ).fetchall()
        results.append(
            SourceFileInfo(
                source_file=str(row["src_name"]),
                doc_count=int(row["doc_count"]),
                categories=[str(c["category"]) for c in cat_rows],
                updated_at=str(row["latest_update"]),
            )
        )
    return results


def delete_documents_by_source(conn: sqlite3.Connection, source_file: str) -> int:
    """Delete all documents originating from source_file and return deleted count."""
    target = "" if source_file == "(без имени файла)" else source_file
    with conn:
        cursor = conn.execute("DELETE FROM documents WHERE source_file = ?", (target,))
        return int(cursor.rowcount)


def _fetch_categories_map(conn: sqlite3.Connection, doc_ids: list[int]) -> dict[int, list[str]]:
    if not doc_ids:
        return {}
    placeholders = ", ".join("?" for _ in doc_ids)
    rows = conn.execute(
        f"""
        SELECT document_id, category
        FROM document_categories
        WHERE document_id IN ({placeholders})
        ORDER BY category ASC
        """,
        doc_ids,
    ).fetchall()
    mapping: dict[int, list[str]] = {doc_id: [] for doc_id in doc_ids}
    for row in rows:
        mapping.setdefault(int(row["document_id"]), []).append(str(row["category"]))
    return mapping


def _row_to_admin_item(row: sqlite3.Row, cats_map: dict[int, list[str]]) -> AdminDocumentItem:
    doc_id = int(row["id"])
    cat_str = str(row["category"])
    cats = cats_map.get(doc_id) or [
        part.strip() for part in cat_str.split(",") if part.strip()
    ]
    return AdminDocumentItem(
        id=doc_id,
        title=str(row["title"]),
        body=str(row["body"]),
        category=cat_str,
        categories=cats,
        tags=str(row["tags"]),
        source_file=str(row["source_file"]),
        updated_at=str(row["updated_at"]),
    )


def get_document_admin(conn: sqlite3.Connection, doc_id: int) -> AdminDocumentItem | None:
    """Return a single editable document record with its categories list."""
    row = conn.execute(
        """
        SELECT id, title, body, category, tags, source_file, updated_at
        FROM documents
        WHERE id = ?
        """,
        (doc_id,),
    ).fetchone()
    if row is None:
        return None
    cats_map = _fetch_categories_map(conn, [doc_id])
    return _row_to_admin_item(row, cats_map)


def list_documents_admin(
    conn: sqlite3.Connection,
    q: str = "",
    category: str = "",
    source_file: str = "",
    limit: int = 25,
    offset: int = 0,
) -> tuple[list[AdminDocumentItem], int, list[str]]:
    """List paginated KB records filtered by search string, category, or source file."""
    where_clauses: list[str] = []
    params: list[object] = []

    cleaned_q = q.strip()
    if cleaned_q:
        numeric_q = cleaned_q.lstrip("#").strip()
        like_val = f"%{cleaned_q}%"
        if numeric_q.isdigit():
            where_clauses.append(
                "(d.id = ? OR LOWER(d.title) LIKE LOWER(?) OR LOWER(d.body) LIKE LOWER(?) "
                "OR LOWER(d.tags) LIKE LOWER(?) OR LOWER(d.category) LIKE LOWER(?))"
            )
            params.extend([int(numeric_q), like_val, like_val, like_val, like_val])
        else:
            where_clauses.append(
                "(LOWER(d.title) LIKE LOWER(?) OR LOWER(d.body) LIKE LOWER(?) "
                "OR LOWER(d.tags) LIKE LOWER(?) OR LOWER(d.category) LIKE LOWER(?))"
            )
            params.extend([like_val, like_val, like_val, like_val])

    cleaned_cat = category.strip()
    if cleaned_cat:
        where_clauses.append(
            "EXISTS (SELECT 1 FROM document_categories dc "
            "WHERE dc.document_id = d.id AND dc.category = ?)"
        )
        params.append(cleaned_cat)

    cleaned_src = source_file.strip()
    if cleaned_src:
        target_src = "" if cleaned_src == "(без имени файла)" else cleaned_src
        where_clauses.append("d.source_file = ?")
        params.append(target_src)

    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

    total = int(
        conn.execute(f"SELECT COUNT(*) FROM documents d {where_sql}", params).fetchone()[0]
    )
    rows = conn.execute(
        f"""
        SELECT d.id, d.title, d.body, d.category, d.tags, d.source_file, d.updated_at
        FROM documents d
        {where_sql}
        ORDER BY d.id ASC
        LIMIT ? OFFSET ?
        """,
        (*params, limit, offset),
    ).fetchall()

    doc_ids = [int(row["id"]) for row in rows]
    cats_map = _fetch_categories_map(conn, doc_ids)
    items = [_row_to_admin_item(row, cats_map) for row in rows]

    all_cats = [
        str(r["category"])
        for r in conn.execute(
            "SELECT DISTINCT category FROM document_categories ORDER BY category ASC"
        ).fetchall()
    ]
    return items, total, all_cats


def get_tg_session(conn: sqlite3.Connection, user_id: int) -> TgSession | None:
    """Return active Telegram session for user_id or None if not registered."""
    row = conn.execute(
        "SELECT user_id, active_thread_id, profile, updated_at FROM tg_sessions WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    if row is None:
        return None
    return TgSession(
        user_id=int(row["user_id"]),
        active_thread_id=str(row["active_thread_id"]),
        profile=str(row["profile"]),
        updated_at=str(row["updated_at"]),
    )


def upsert_tg_session(
    conn: sqlite3.Connection,
    user_id: int,
    active_thread_id: str,
    profile: str,
) -> TgSession:
    """Create or update Telegram user's active_thread_id and profile."""
    with conn:
        conn.execute(
            """
            INSERT INTO tg_sessions (user_id, active_thread_id, profile, updated_at)
            VALUES (?, ?, ?, strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
            ON CONFLICT(user_id) DO UPDATE SET
                active_thread_id = excluded.active_thread_id,
                profile = excluded.profile,
                updated_at = excluded.updated_at
            """,
            (user_id, active_thread_id, profile),
        )
    session = get_tg_session(conn, user_id)
    assert session is not None
    return session


def _decode_json_int_list(raw: str | None) -> list[int]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []
    out: list[int] = []
    for item in parsed:
        try:
            out.append(int(item))
        except (TypeError, ValueError):
            continue
    return out


def _decode_json_str_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item) for item in parsed]


def insert_chat_log(
    conn: sqlite3.Connection,
    *,
    thread_id: str,
    profile: str,
    channel: str,
    client_id: str,
    user_message: str,
    response: ChatResponse,
) -> int:
    """Persist a single completed chat turn for admin session auditing."""
    with conn:
        cursor = conn.execute(
            """
            INSERT INTO chat_logs (
                thread_id, profile, channel, client_id, user_message,
                status, answer, citations_json, tried_queries_json,
                loaded_doc_ids_json, from_cache, step_count, latency_ms, total_tokens
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                thread_id,
                profile,
                channel,
                client_id,
                user_message,
                response.status,
                response.answer,
                json.dumps(response.citations, ensure_ascii=False),
                json.dumps(response.tried_queries, ensure_ascii=False),
                json.dumps(response.loaded_doc_ids, ensure_ascii=False),
                1 if response.from_cache else 0,
                int(response.step_count),
                float(response.latency_ms),
                int(response.usage.total_tokens),
            ),
        )
        assert cursor.lastrowid is not None
        return int(cursor.lastrowid)


def list_admin_sessions(
    conn: sqlite3.Connection,
    *,
    q: str = "",
    profile: str = "",
    status_filter: str = "",
    channel: str = "",
    limit: int = 30,
    offset: int = 0,
) -> tuple[list[AdminSessionSummary], int, int, int, list[str]]:
    """Return paginated session summaries, aggregate counts, and seen profiles."""
    stats_row = conn.execute(
        """
        SELECT
            COUNT(*) AS total_turns,
            COALESCE(SUM(CASE WHEN status = 'NOT_FOUND' THEN 1 ELSE 0 END), 0) AS not_found_turns
        FROM chat_logs
        """
    ).fetchone()
    total_turns = int(stats_row["total_turns"]) if stats_row else 0
    not_found_turns = int(stats_row["not_found_turns"]) if stats_row else 0
    profiles = [
        str(r["profile"])
        for r in conn.execute(
            "SELECT DISTINCT profile FROM chat_logs ORDER BY profile ASC"
        ).fetchall()
    ]

    where_clauses: list[str] = []
    params: list[object] = []

    cleaned_profile = profile.strip()
    if cleaned_profile:
        where_clauses.append("l.profile = ?")
        params.append(cleaned_profile)

    cleaned_channel = channel.strip().lower()
    if cleaned_channel:
        where_clauses.append("LOWER(l.channel) = ?")
        params.append(cleaned_channel)

    cleaned_status = status_filter.strip().upper()
    if cleaned_status in {"ANSWER", "NOT_FOUND"}:
        where_clauses.append(
            "EXISTS (SELECT 1 FROM chat_logs sl WHERE sl.thread_id = s.thread_id AND sl.status = ?)"
        )
        params.append(cleaned_status)

    cleaned_q = q.strip()
    if cleaned_q:
        like_val = f"%{cleaned_q}%"
        where_clauses.append(
            "EXISTS (SELECT 1 FROM chat_logs ql WHERE ql.thread_id = s.thread_id AND ("
            "LOWER(ql.user_message) LIKE LOWER(?) OR LOWER(ql.answer) LIKE LOWER(?) "
            "OR LOWER(ql.thread_id) LIKE LOWER(?) OR LOWER(ql.client_id) LIKE LOWER(?)"
            "))"
        )
        params.extend([like_val, like_val, like_val, like_val])

    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

    base_cte = """
        WITH session_agg AS (
            SELECT
                thread_id,
                COUNT(*) AS turn_count,
                SUM(CASE WHEN status = 'NOT_FOUND' THEN 1 ELSE 0 END) AS not_found_count,
                MIN(id) AS first_id,
                MAX(id) AS last_id,
                COALESCE(SUM(total_tokens), 0) AS total_tokens,
                MIN(created_at) AS started_at,
                MAX(created_at) AS last_activity_at
            FROM chat_logs
            GROUP BY thread_id
        )
    """

    total_row = conn.execute(
        f"""
        {base_cte}
        SELECT COUNT(*) AS cnt
        FROM session_agg s
        JOIN chat_logs l ON l.id = s.last_id
        {where_sql}
        """,
        params,
    ).fetchone()
    total_sessions = int(total_row["cnt"]) if total_row else 0

    rows = conn.execute(
        f"""
        {base_cte}
        SELECT
            s.thread_id,
            l.profile,
            l.channel,
            l.client_id,
            s.turn_count,
            s.not_found_count,
            f.user_message AS first_query,
            l.user_message AS last_query,
            l.status AS last_status,
            s.total_tokens,
            s.started_at,
            s.last_activity_at
        FROM session_agg s
        JOIN chat_logs f ON f.id = s.first_id
        JOIN chat_logs l ON l.id = s.last_id
        {where_sql}
        ORDER BY s.last_id DESC
        LIMIT ? OFFSET ?
        """,
        (*params, limit, offset),
    ).fetchall()

    items = [
        AdminSessionSummary(
            thread_id=str(row["thread_id"]),
            profile=str(row["profile"]),
            channel=str(row["channel"]),
            client_id=str(row["client_id"]),
            turn_count=int(row["turn_count"]),
            not_found_count=int(row["not_found_count"]),
            first_query=str(row["first_query"]),
            last_query=str(row["last_query"]),
            last_status="NOT_FOUND" if str(row["last_status"]) == "NOT_FOUND" else "ANSWER",
            total_tokens=int(row["total_tokens"]),
            started_at=str(row["started_at"]),
            last_activity_at=str(row["last_activity_at"]),
        )
        for row in rows
    ]
    return items, total_sessions, total_turns, not_found_turns, profiles


def get_admin_session_turns(conn: sqlite3.Connection, thread_id: str) -> list[AdminChatLogItem]:
    """Return all logged turns for thread_id in chronological order."""
    rows = conn.execute(
        """
        SELECT
            id, created_at, thread_id, profile, channel, client_id, user_message,
            status, answer, citations_json, tried_queries_json, loaded_doc_ids_json,
            from_cache, step_count, latency_ms, total_tokens
        FROM chat_logs
        WHERE thread_id = ?
        ORDER BY id ASC
        """,
        (thread_id,),
    ).fetchall()
    return [
        AdminChatLogItem(
            id=int(row["id"]),
            created_at=str(row["created_at"]),
            thread_id=str(row["thread_id"]),
            profile=str(row["profile"]),
            channel=str(row["channel"]),
            client_id=str(row["client_id"]),
            user_message=str(row["user_message"]),
            status="NOT_FOUND" if str(row["status"]) == "NOT_FOUND" else "ANSWER",
            answer=str(row["answer"]),
            citations=_decode_json_int_list(row["citations_json"]),
            tried_queries=_decode_json_str_list(row["tried_queries_json"]),
            loaded_doc_ids=_decode_json_int_list(row["loaded_doc_ids_json"]),
            from_cache=bool(row["from_cache"]),
            step_count=int(row["step_count"]),
            latency_ms=float(row["latency_ms"]),
            total_tokens=int(row["total_tokens"]),
        )
        for row in rows
    ]
