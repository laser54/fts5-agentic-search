"""Importers for single-file Excel (.xlsx) and legacy assist-craft-qna SQLite databases."""

import datetime as dt
import sqlite3
from pathlib import Path

from openpyxl import load_workbook

from app.db import get_connection, init_knowledge_db, upsert_documents_by_title
from app.schemas import DocumentInput, ImportReport
from app.search import lemmatize_text

_TITLE_HEADERS = ("question", "qestion", "вопрос", "title")
_BODY_HEADERS = ("answer", "ans", "ответ", "body")
_LANG_HEADERS = ("language", "lang", "язык")
_CATEGORY_HEADERS = ("category", "категория")
_TAGS_HEADERS = ("tags", "теги")


def _to_cell_str(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime | dt.date):
        return value.isoformat()
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        text = str(value)
        return text if text else None
    text = str(value).strip()
    return text if text else None


def _pick_field(record: dict[str, str], candidates: tuple[str, ...]) -> str | None:
    for key in candidates:
        value = record.get(key)
        if value:
            return value
    return None


def _merge_tags(raw_tags: str | None, language: str) -> str:
    parts = [part.strip() for part in (raw_tags or "").split(",") if part.strip()]
    lang_tag = f"lang:{language.lower()}"
    if lang_tag not in {p.lower() for p in parts}:
        parts.append(lang_tag)
    return ", ".join(parts)


def _reset_db_files(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{db_path}{suffix}")
        if candidate.exists():
            candidate.unlink()


def parse_xlsx(path: Path) -> tuple[str, list[DocumentInput], int, int, list[str]]:
    """Parse first worksheet of an .xlsx file into DocumentInput items.

    Returns (sheet_name, docs, total_rows, skipped_empty, errors).
    """
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        if not workbook.sheetnames:
            raise ValueError(f"XLSX file '{path}' contains no sheets.")
        sheet_name = workbook.sheetnames[0]
        sheet = workbook[sheet_name]
        rows_iter = sheet.iter_rows(values_only=True)

        header_row = next(rows_iter, None)
        if header_row is None:
            raise ValueError(f"XLSX file '{path}' is empty.")

        headers = [(_to_cell_str(val) or "").lower() for val in header_row]
        docs: list[DocumentInput] = []
        total_rows = 0
        skipped_empty = 0
        errors: list[str] = []

        for row_num, row_values in enumerate(rows_iter, start=2):
            total_rows += 1
            record: dict[str, str] = {}
            for col_idx, header in enumerate(headers):
                if not header or col_idx >= len(row_values):
                    continue
                cell_val = _to_cell_str(row_values[col_idx])
                if cell_val is not None:
                    record[header] = cell_val

            if not record:
                skipped_empty += 1
                continue

            title = _pick_field(record, _TITLE_HEADERS)
            body = _pick_field(record, _BODY_HEADERS)
            if not title or not body:
                missing = (
                    "question and answer"
                    if not title and not body
                    else ("question" if not title else "answer")
                )
                errors.append(f"Row {row_num}: missing {missing}")
                continue

            language = _pick_field(record, _LANG_HEADERS) or "ru"
            category = _pick_field(record, _CATEGORY_HEADERS) or "general"
            raw_tags = _pick_field(record, _TAGS_HEADERS)

            docs.append(
                DocumentInput(
                    title=title,
                    body=body,
                    category=category,
                    tags=_merge_tags(raw_tags, language),
                )
            )
    finally:
        workbook.close()

    return sheet_name, docs, total_rows, skipped_empty, errors


def import_xlsx_to_db(
    xlsx_path: Path,
    db_path: Path,
    overwrite: bool = False,
) -> ImportReport:
    """Import scripts from an .xlsx file into SQLite FTS5 database."""
    if overwrite:
        _reset_db_files(db_path)
    init_knowledge_db(db_path)

    sheet_name, docs, total_rows, skipped_empty, errors = parse_xlsx(xlsx_path)
    with get_connection(db_path) as conn:
        inserted, updated = upsert_documents_by_title(conn, docs, lemmatize_text)

    return ImportReport(
        source=str(xlsx_path),
        sheet_name=sheet_name,
        total_rows=total_rows,
        inserted=inserted,
        updated=updated,
        skipped_empty=skipped_empty,
        errors=errors,
    )


def import_legacy_qa_sqlite(
    legacy_db_path: Path,
    db_path: Path,
    overwrite: bool = False,
) -> ImportReport:
    """Import qa_pairs from legacy assist-craft-qna SQLite database into FTS5 database."""
    if overwrite:
        _reset_db_files(db_path)
    init_knowledge_db(db_path)

    docs: list[DocumentInput] = []
    skipped_empty = 0
    errors: list[str] = []

    legacy_conn = sqlite3.connect(legacy_db_path)
    legacy_conn.row_factory = sqlite3.Row
    try:
        rows = legacy_conn.execute(
            "SELECT id, question, answer, language, updated_at FROM qa_pairs ORDER BY rowid ASC"
        ).fetchall()
    finally:
        legacy_conn.close()

    for idx, row in enumerate(rows, start=1):
        title = _to_cell_str(row["question"])
        body = _to_cell_str(row["answer"])
        if not title and not body:
            skipped_empty += 1
            continue
        if not title or not body:
            errors.append(f"Row {idx} (id={row['id']}): missing question or answer")
            continue
        language = _to_cell_str(row["language"]) or "ru"
        updated_at = _to_cell_str(row["updated_at"])
        docs.append(
            DocumentInput(
                title=title,
                body=body,
                category="general",
                tags=_merge_tags(None, language),
                updated_at=updated_at,
            )
        )

    with get_connection(db_path) as conn:
        inserted, updated = upsert_documents_by_title(conn, docs, lemmatize_text)

    return ImportReport(
        source=str(legacy_db_path),
        sheet_name="qa_pairs",
        total_rows=len(rows),
        inserted=inserted,
        updated=updated,
        skipped_empty=skipped_empty,
        errors=errors,
    )
