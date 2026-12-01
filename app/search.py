"""Deterministic Russian lemmatization, FTS5 sanitization, and 3 SQLite search tools."""

import re
import sqlite3
from functools import lru_cache

from pymorphy3 import MorphAnalyzer

from app.schemas import CatalogItem, CatalogResult, CategorySummary, DocumentRecord, SearchHit

_TOKEN_RE = re.compile(r"[a-zа-яё0-9]+", re.IGNORECASE)
_CYRILLIC_RE = re.compile(r"^[а-я]+$")
_FTS5_RESERVED = frozenset({"and", "or", "not", "near"})


@lru_cache(maxsize=1)
def _get_morph() -> MorphAnalyzer:
    return MorphAnalyzer()


@lru_cache(maxsize=50_000)
def _lemmatize_word(token: str) -> str:
    if _CYRILLIC_RE.match(token):
        return _get_morph().parse(token)[0].normal_form.replace("ё", "е")
    return token


def _extract_raw_tokens(text: str) -> list[str]:
    normalized = text.lower().replace("ё", "е")
    return [
        tok
        for tok in _TOKEN_RE.findall(normalized)
        if tok not in _FTS5_RESERVED
    ]


def lemmatize_text(text: str) -> str:
    """Normalize text to space-joined lemmas for FTS5 indexing and querying."""
    tokens = _extract_raw_tokens(text)
    return " ".join(_lemmatize_word(tok) for tok in tokens)


def sanitize_fts5_tokens(query: str) -> list[str]:
    """Strip FTS5 syntax operators/keywords and return deduplicated normalized tokens."""
    seen: set[str] = set()
    result: list[str] = []
    for raw_token in _extract_raw_tokens(query):
        lemma = _lemmatize_word(raw_token)
        if lemma not in seen:
            seen.add(lemma)
            result.append(lemma)
    return result


def _build_fts5_match(tokens: list[str], use_or: bool = False) -> str:
    quoted = [f'"{tok}"' for tok in tokens]
    return " OR ".join(quoted) if use_or else " ".join(quoted)


def _build_trigram_match(query: str) -> str | None:
    """Split raw query tokens into overlapping 3-char chunks connected with OR.

    FTS5 trigram requires every trigram in a quoted phrase to match consecutively,
    so a single typo breaks exact phrase matching. Breaking tokens into OR-joined
    3-char grams lets bm25 rank the closest misspelled match highest.
    """
    trigrams: list[str] = []
    seen: set[str] = set()
    for token in _extract_raw_tokens(query):
        if len(token) < 3:
            continue
        for idx in range(len(token) - 2):
            gram = token[idx : idx + 3]
            if gram not in seen:
                seen.add(gram)
                trigrams.append(f'"{gram}"')
    if not trigrams:
        return None
    # Cap trigrams to avoid overly broad expressions on very long queries.
    return " OR ".join(trigrams[:24])


def build_snippet(body: str, query_tokens: list[str], max_chars: int = 260) -> str:
    """Extract a compact snippet from the original document body preserving numbers/negations."""
    clean_body = " ".join(body.split())
    if len(clean_body) <= max_chars:
        return clean_body

    lower_body = clean_body.lower().replace("ё", "е")
    match_pos = -1
    for tok in query_tokens:
        stem = tok[: max(3, len(tok) - 2)] if len(tok) > 4 else tok
        pos = lower_body.find(stem)
        if pos != -1 and (match_pos == -1 or pos < match_pos):
            match_pos = pos

    if match_pos == -1 or match_pos < max_chars // 3:
        return clean_body[: max_chars - 3].rstrip() + "..."

    start = max(0, match_pos - max_chars // 4)
    if start > 0:
        next_space = clean_body.find(" ", start)
        if next_space != -1 and next_space < match_pos:
            start = next_space + 1
    end = start + max_chars - (6 if start > 0 else 3)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(clean_body) else ""
    return f"{prefix}{clean_body[start:end].rstrip()}{suffix}"


def _query_fts_table(
    conn: sqlite3.Connection,
    table: str,
    match_expr: str,
    category: str | None,
    limit: int,
) -> list[sqlite3.Row]:
    sql = f"""
        SELECT
            d.id,
            d.title,
            d.category,
            d.body,
            bm25({table}, 10.0, 6.0, 2.0, 1.0) AS score
        FROM {table}
        JOIN documents d ON d.id = {table}.rowid
        WHERE {table} MATCH ?
    """
    params: list[object] = [match_expr]
    if category is not None:
        sql += """
            AND EXISTS (
                SELECT 1 FROM document_categories dc
                WHERE dc.document_id = d.id AND dc.category = ?
            )
        """
        params.append(category)
    sql += " ORDER BY score ASC LIMIT ?"
    params.append(limit)
    return conn.execute(sql, params).fetchall()


def search_fts5(
    conn: sqlite3.Connection,
    queries: list[str],
    category: str | None = None,
    limit: int = 5,
) -> list[SearchHit]:
    """Search documents using BM25 over lemmatized FTS5 with trigram fallback for typos."""
    if limit <= 0 or not queries:
        return []

    best_hits: dict[int, SearchHit] = {}
    rrf_scores: dict[int, float] = {}
    fetch_limit = max(limit * 2, limit)
    rrf_k = 20.0

    for query in queries:
        tokens = sanitize_fts5_tokens(query)
        raw_tokens = _extract_raw_tokens(query)
        rows: list[sqlite3.Row] = []
        source: str = "fts5"

        if tokens:
            rows = _query_fts_table(
                conn,
                "documents_fts",
                _build_fts5_match(tokens, use_or=False),
                category,
                fetch_limit,
            )
            if len(rows) < limit and len(tokens) > 1:
                or_rows = _query_fts_table(
                    conn,
                    "documents_fts",
                    _build_fts5_match(tokens, use_or=True),
                    category,
                    fetch_limit,
                )
                seen_ids = {int(r["id"]) for r in rows}
                rows.extend(r for r in or_rows if int(r["id"]) not in seen_ids)

        if not rows:
            trigram_expr = _build_trigram_match(query)
            if trigram_expr is not None:
                source = "trigram"
                rows = _query_fts_table(
                    conn,
                    "documents_trigram",
                    trigram_expr,
                    category,
                    fetch_limit,
                )

        snippet_tokens = tokens or raw_tokens
        weight = 1.0 if source == "fts5" else 0.5
        for rank, row in enumerate(rows, start=1):
            doc_id = int(row["id"])
            rrf_scores[doc_id] = rrf_scores.get(doc_id, 0.0) + (weight / (rrf_k + rank))
            candidate = SearchHit(
                id=doc_id,
                title=str(row["title"]),
                category=str(row["category"]),
                score=float(row["score"]),
                snippet=build_snippet(str(row["body"]), snippet_tokens),
                match_source="trigram" if source == "trigram" else "fts5",
            )
            existing = best_hits.get(doc_id)
            if existing is None or (
                existing.match_source == "trigram" and candidate.match_source == "fts5"
            ):
                best_hits[doc_id] = candidate

    for doc_id, hit in best_hits.items():
        hit.score = round(-rrf_scores[doc_id], 6)

    ranked = sorted(
        best_hits.values(),
        key=lambda hit: (0 if hit.match_source == "fts5" else 1, hit.score, hit.id),
    )
    return ranked[:limit]


def list_catalog(
    conn: sqlite3.Connection,
    category: str | None = None,
) -> CatalogResult:
    """Return category overview when category is None, or document headers in that category."""
    if category is None:
        cat_rows = conn.execute(
            """
            SELECT category, COUNT(*) AS doc_count
            FROM document_categories
            GROUP BY category
            ORDER BY category ASC
            """
        ).fetchall()
        summaries: list[CategorySummary] = []
        for row in cat_rows:
            cat_name = str(row["category"])
            sample_rows = conn.execute(
                """
                SELECT d.title
                FROM documents d
                JOIN document_categories dc ON dc.document_id = d.id
                WHERE dc.category = ?
                ORDER BY d.id ASC
                LIMIT 3
                """,
                (cat_name,),
            ).fetchall()
            summaries.append(
                CategorySummary(
                    category=cat_name,
                    doc_count=int(row["doc_count"]),
                    sample_titles=[str(r["title"]) for r in sample_rows],
                )
            )
        return CatalogResult(mode="categories", categories=summaries)

    doc_rows = conn.execute(
        """
        SELECT d.id, d.title, d.tags, d.category
        FROM documents d
        JOIN document_categories dc ON dc.document_id = d.id
        WHERE dc.category = ?
        ORDER BY d.id ASC
        """,
        (category,),
    ).fetchall()
    return CatalogResult(
        mode="documents",
        category=category,
        documents=[
            CatalogItem(
                id=int(row["id"]),
                title=str(row["title"]),
                tags=str(row["tags"]),
                category=str(row["category"]),
            )
            for row in doc_rows
        ],
    )


def get_documents(
    conn: sqlite3.Connection,
    doc_ids: list[int],
    max_docs: int = 5,
) -> list[DocumentRecord]:
    """Fetch full document bodies by id, preserving deduplicated input order up to max_docs."""
    if not doc_ids or max_docs <= 0:
        return []

    ordered_unique: list[int] = []
    seen: set[int] = set()
    for doc_id in doc_ids:
        if doc_id not in seen:
            seen.add(doc_id)
            ordered_unique.append(doc_id)
            if len(ordered_unique) >= max_docs:
                break

    placeholders = ", ".join("?" for _ in ordered_unique)
    rows = conn.execute(
        f"""
        SELECT id, title, tags, body, category, source_file, updated_at
        FROM documents
        WHERE id IN ({placeholders})
        """,
        ordered_unique,
    ).fetchall()
    by_id = {
        int(row["id"]): DocumentRecord(
            id=int(row["id"]),
            title=str(row["title"]),
            tags=str(row["tags"]),
            body=str(row["body"]),
            category=str(row["category"]),
            source_file=str(row["source_file"]),
            updated_at=str(row["updated_at"]),
        )
        for row in rows
    }
    return [by_id[doc_id] for doc_id in ordered_unique if doc_id in by_id]
