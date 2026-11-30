"""SQLite connection management, schema initialization, and CRUD helpers."""

import sqlite3
from collections.abc import Callable, Iterable
from pathlib import Path

from app.schemas import DocumentInput, TgSession

KNOWLEDGE_DDL = """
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

CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
    title_lemma,
    tags_lemma,
    body_lemma,
    content='documents',
    content_rowid='id',
    tokenize='unicode61'
);

CREATE VIRTUAL TABLE IF NOT EXISTS documents_trigram USING fts5(
    title,
    tags,
    body,
    content='documents',
    content_rowid='id',
    tokenize='trigram'
);

CREATE TRIGGER IF NOT EXISTS documents_ai AFTER INSERT ON documents BEGIN
    INSERT INTO documents_fts(rowid, title_lemma, tags_lemma, body_lemma)
    VALUES (new.id, new.title_lemma, new.tags_lemma, new.body_lemma);

    INSERT INTO documents_trigram(rowid, title, tags, body)
    VALUES (new.id, new.title, new.tags, new.body);
END;

CREATE TRIGGER IF NOT EXISTS documents_ad AFTER DELETE ON documents BEGIN
    INSERT INTO documents_fts(documents_fts, rowid, title_lemma, tags_lemma, body_lemma)
    VALUES ('delete', old.id, old.title_lemma, old.tags_lemma, old.body_lemma);

    INSERT INTO documents_trigram(documents_trigram, rowid, title, tags, body)
    VALUES ('delete', old.id, old.title, old.tags, old.body);
END;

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
"""

CHECKPOINTS_DDL = """
CREATE TABLE IF NOT EXISTS tg_sessions (
    user_id INTEGER PRIMARY KEY,
    active_thread_id TEXT NOT NULL,
    profile TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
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
        conn.executescript(KNOWLEDGE_DDL)


def init_checkpoints_db(db_path: Path) -> None:
    """Initialize checkpoints database tables (tg_sessions)."""
    with get_connection(db_path) as conn:
        conn.executescript(CHECKPOINTS_DDL)


def _prepare_document_params(
    doc: DocumentInput,
    lemmatize_fn: Callable[[str], str],
) -> tuple[str, str, str, str, str, str, str, str | None]:
    return (
        doc.title,
        doc.tags,
        doc.body,
        doc.category,
        lemmatize_fn(doc.title),
        lemmatize_fn(doc.tags),
        lemmatize_fn(doc.body),
        doc.updated_at,
    )


def insert_document(
    conn: sqlite3.Connection,
    doc: DocumentInput,
    lemmatize_fn: Callable[[str], str],
) -> int:
    """Insert a single document with precomputed lemmas and return its row id."""
    params = _prepare_document_params(doc, lemmatize_fn)
    with conn:
        cursor = conn.execute(
            """
            INSERT INTO documents (
                title, tags, body, category,
                title_lemma, tags_lemma, body_lemma, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, COALESCE(?, strftime('%Y-%m-%dT%H:%M:%SZ', 'now')))
            """,
            params,
        )
        assert cursor.lastrowid is not None
        return int(cursor.lastrowid)


def insert_documents_bulk(
    conn: sqlite3.Connection,
    docs: Iterable[DocumentInput],
    lemmatize_fn: Callable[[str], str],
) -> int:
    """Insert multiple documents in a single transaction and return inserted count."""
    rows = [_prepare_document_params(doc, lemmatize_fn) for doc in docs]
    if not rows:
        return 0
    with conn:
        conn.executemany(
            """
            INSERT INTO documents (
                title, tags, body, category,
                title_lemma, tags_lemma, body_lemma, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, COALESCE(?, strftime('%Y-%m-%dT%H:%M:%SZ', 'now')))
            """,
            rows,
        )
    return len(rows)


def update_document(
    conn: sqlite3.Connection,
    doc_id: int,
    doc: DocumentInput,
    lemmatize_fn: Callable[[str], str],
) -> bool:
    """Update an existing document and recompute its lemmas; return True if found."""
    params = (*_prepare_document_params(doc, lemmatize_fn), doc_id)
    with conn:
        cursor = conn.execute(
            """
            UPDATE documents
            SET title = ?,
                tags = ?,
                body = ?,
                category = ?,
                title_lemma = ?,
                tags_lemma = ?,
                body_lemma = ?,
                updated_at = COALESCE(?, strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
            WHERE id = ?
            """,
            params,
        )
        return cursor.rowcount > 0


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
            params = _prepare_document_params(doc, lemmatize_fn)
            existing_id = title_to_id.get(norm_key)
            if existing_id is not None:
                conn.execute(
                    """
                    UPDATE documents
                    SET title = ?,
                        tags = ?,
                        body = ?,
                        category = ?,
                        title_lemma = ?,
                        tags_lemma = ?,
                        body_lemma = ?,
                        updated_at = COALESCE(?, strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
                    WHERE id = ?
                    """,
                    (*params, existing_id),
                )
                updated += 1
            else:
                cursor = conn.execute(
                    """
                    INSERT INTO documents (
                        title, tags, body, category,
                        title_lemma, tags_lemma, body_lemma, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, COALESCE(?, strftime('%Y-%m-%dT%H:%M:%SZ', 'now')))
                    """,
                    params,
                )
                assert cursor.lastrowid is not None
                title_to_id[norm_key] = int(cursor.lastrowid)
                inserted += 1
    return inserted, updated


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
