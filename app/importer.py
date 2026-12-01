"""Importers for Excel (.xlsx/.xlsm), CSV (.csv), and legacy assist-craft-qna SQLite databases."""

import csv
import datetime as dt
import json
import re
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path

from docx import Document as DocxDocument
from docx.oxml.table import CT_Tbl
from docx.oxml.text.paragraph import CT_P
from docx.table import Table
from docx.text.paragraph import Paragraph
from openpyxl import load_workbook
from pypdf import PdfReader

from app.db import (
    get_connection,
    init_knowledge_db,
    replace_documents_for_source,
    upsert_documents_by_id,
    upsert_documents_by_title,
)
from app.schemas import DocumentInput, ImportReport
from app.search import lemmatize_text

SUPPORTED_IMPORT_EXTENSIONS = frozenset(
    {".xlsx", ".xlsm", ".csv", ".jsonl", ".md", ".txt", ".docx", ".pdf"}
)

_ID_HEADERS = ("№", "no", "num", "номер", "номер скрипта", "script_id", "id")
_CATEGORY_HEADERS = ("category", "категория")
_SUBCATEGORY_HEADERS = ("subcategory", "подкатегория")
_SUMMARY_HEADERS = (
    "краткое содержание проблемы",
    "краткое содержание",
    "тема",
    "title",
)
_QUESTION_HEADERS = ("вопрос", "question", "qestion")
_TAGS_HEADERS = ("ключевые слова", "keywords", "tags", "теги")
_BODY_HEADERS = ("решение", "ответ", "скрипт", "answer", "ans", "body")
_LANG_HEADERS = ("language", "lang", "язык")

_RECOGNIZED_HEADERS = frozenset(
    _ID_HEADERS
    + _CATEGORY_HEADERS
    + _SUBCATEGORY_HEADERS
    + _SUMMARY_HEADERS
    + _QUESTION_HEADERS
    + _TAGS_HEADERS
    + _BODY_HEADERS
    + _LANG_HEADERS
)

_CATEGORY_TYPOS: dict[str, str] = {
    "консультация по функциям садд": "Консультация по функциям САДД",
    "консультация по садд": "Консультация по САДД",
    "консультаия": "Консультация",
    "консультация": "Консультация",
}

_WHITESPACE_RE = re.compile(r"\s+")
_MANY_NEWLINES_RE = re.compile(r"\n{3,}")
_TAG_SPLIT_RE = re.compile(r"[\r\n;,]+")


def _to_cell_str(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime | dt.date):
        return value.isoformat()
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return str(value)
    text = str(value).strip()
    return text if text else None


def _normalize_inline(text: str | None) -> str | None:
    if not text:
        return None
    cleaned = _WHITESPACE_RE.sub(" ", text).strip()
    return cleaned or None


def _normalize_category(raw: str | None) -> str:
    cleaned = _normalize_inline(raw)
    if not cleaned:
        return "general"
    return _CATEGORY_TYPOS.get(cleaned.casefold(), cleaned)


def _parse_multiline_labels(raw: str | None, normalize_category: bool = False) -> list[str]:
    """Split a cell with newline/semicolon-separated labels while keeping wrapped phrases intact."""
    if not raw:
        return []
    raw_lines = [line.strip() for line in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    merged_lines: list[str] = []
    for line in raw_lines:
        if not line:
            continue
        # Join wrapped phrase if previous line ended with comma and next starts lowercase.
        if (
            merged_lines
            and merged_lines[-1].endswith(",")
            and line[0].islower()
        ):
            merged_lines[-1] = f"{merged_lines[-1]} {line}"
        else:
            merged_lines.append(line)

    result: list[str] = []
    seen: set[str] = set()
    for block in merged_lines:
        for part in block.split(";"):
            cleaned = _normalize_inline(part)
            if not cleaned:
                continue
            if normalize_category:
                cleaned = _CATEGORY_TYPOS.get(cleaned.casefold(), cleaned)
            key = cleaned.casefold()
            if key not in seen:
                seen.add(key)
                result.append(cleaned)
    return result


def _normalize_body(raw: str | None) -> str | None:
    if not raw:
        return None
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return None
    return _MANY_NEWLINES_RE.sub("\n\n", normalized)


def _pick_field(record: dict[str, str], candidates: tuple[str, ...]) -> str | None:
    for key in candidates:
        value = record.get(key)
        if value:
            return value
    return None


def _parse_script_id(raw: str | None) -> int | None:
    if not raw:
        return None
    cleaned = raw.strip()
    if cleaned.isdigit():
        num = int(cleaned)
        return num if num >= 1 else None
    return None


def _merge_tags(
    raw_tags: str | None,
    language: str,
    subcategories: list[str] | None = None,
    categories: list[str] | None = None,
) -> str:
    parts: list[str] = []
    seen: set[str] = set()
    cat_keys = {c.casefold() for c in (categories or [])}

    def _add_tag(tag: str) -> None:
        cleaned = _WHITESPACE_RE.sub(" ", tag).strip()
        if not cleaned:
            return
        key = cleaned.casefold()
        if key not in seen:
            seen.add(key)
            parts.append(cleaned)

    for subcat in subcategories or []:
        if subcat.casefold() not in cat_keys:
            _add_tag(subcat)

    if raw_tags:
        for item in _TAG_SPLIT_RE.split(raw_tags):
            _add_tag(item)

    lang_tag = f"lang:{language.lower()}"
    _add_tag(lang_tag)
    return ", ".join(parts)


def _is_stub_zero_row(raw_id: str | None, categories: list[str], body: str | None) -> bool:
    if raw_id is None or raw_id.strip() != "0":
        return False
    cat_cfs = {c.casefold() for c in categories}
    body_cf = (body or "").casefold()
    return "нет категории" in cat_cfs or body_cf in {"", "нет скрипта"}


def _reset_db_files(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{db_path}{suffix}")
        if candidate.exists():
            candidate.unlink()


def _find_header_row(
    rows_iter: Iterable[Sequence[object]],
) -> tuple[list[str], int, int]:
    """Scan up to 10 leading rows to locate the header row (skipping blank spacer rows)."""
    fallback_headers: list[str] | None = None
    fallback_row_num = 1
    scanned_empty = 0

    for row_num, row_values in enumerate(rows_iter, start=1):
        headers = [(_normalize_inline(_to_cell_str(val)) or "").lower() for val in row_values]
        non_empty = [h for h in headers if h]
        if not non_empty:
            scanned_empty += 1
            if row_num >= 10:
                break
            continue

        if fallback_headers is None:
            fallback_headers = headers
            fallback_row_num = row_num

        matched = sum(1 for h in non_empty if h in _RECOGNIZED_HEADERS)
        if matched >= 2 or row_num >= 10:
            return headers, row_num, scanned_empty

    if fallback_headers is not None:
        return fallback_headers, fallback_row_num, scanned_empty
    return [], 0, scanned_empty


def _parse_table_rows(
    rows: Iterable[Sequence[object]],
) -> tuple[list[DocumentInput], bool, int, int, list[str]]:
    """Parse tabular rows into DocumentInput items.

    Returns (docs, is_numbered, total_rows, skipped_empty, errors).
    """
    rows_iter = iter(rows)
    headers, header_row_num, _ = _find_header_row(rows_iter)
    if not headers:
        return [], False, 0, 0, []

    is_numbered = any(h in _ID_HEADERS for h in headers)
    docs: list[DocumentInput] = []
    used_ids: set[int] = set()
    total_rows = 0
    skipped_empty = 0
    errors: list[str] = []

    for row_num, row_values in enumerate(rows_iter, start=header_row_num + 1):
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

        raw_id = _pick_field(record, _ID_HEADERS)
        categories = _parse_multiline_labels(
            _pick_field(record, _CATEGORY_HEADERS),
            normalize_category=True,
        ) or ["general"]
        subcategories = _parse_multiline_labels(
            _pick_field(record, _SUBCATEGORY_HEADERS),
            normalize_category=False,
        )
        summary = _normalize_inline(_pick_field(record, _SUMMARY_HEADERS))
        question = _normalize_inline(_pick_field(record, _QUESTION_HEADERS))
        raw_body = _normalize_body(_pick_field(record, _BODY_HEADERS))

        if _is_stub_zero_row(raw_id, categories, raw_body):
            skipped_empty += 1
            continue

        if summary and question:
            if summary.casefold() == question.casefold():
                title = summary
                body = raw_body
            elif len(summary) + len(question) <= 140:
                title = f"{summary} — {question}"
                body = raw_body
            else:
                title = summary
                body = f"Вопрос: {question}\n\n{raw_body}" if raw_body else None
        else:
            title = summary or question
            body = raw_body

        if not title or not body:
            missing = (
                "question and answer"
                if not title and not body
                else ("question" if not title else "answer")
            )
            errors.append(f"Row {row_num}: missing {missing}")
            continue

        language = _pick_field(record, _LANG_HEADERS) or "ru"
        raw_tags = _pick_field(record, _TAGS_HEADERS)

        parsed_id: int | None = None
        if is_numbered:
            candidate_id = _parse_script_id(raw_id)
            if candidate_id is not None and candidate_id not in used_ids:
                parsed_id = candidate_id
                used_ids.add(candidate_id)

        docs.append(
            DocumentInput(
                id=parsed_id,
                title=title,
                body=body,
                category=", ".join(categories),
                categories=categories,
                tags=_merge_tags(
                    raw_tags,
                    language,
                    subcategories=subcategories,
                    categories=categories,
                ),
            )
        )

    if is_numbered:
        next_id = max(used_ids, default=0) + 1
        for doc in docs:
            if doc.id is None:
                while next_id in used_ids:
                    next_id += 1
                doc.id = next_id
                used_ids.add(next_id)
                next_id += 1

    return docs, is_numbered, total_rows, skipped_empty, errors


def parse_xlsx(path: Path) -> tuple[str, list[DocumentInput], int, int, list[str], bool]:
    """Parse first worksheet of an .xlsx file into DocumentInput items."""
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        if not workbook.sheetnames:
            raise ValueError(f"XLSX file '{path}' contains no sheets.")
        sheet_name = workbook.sheetnames[0]
        sheet = workbook[sheet_name]
        docs, is_numbered, total_rows, skipped_empty, errors = _parse_table_rows(
            sheet.iter_rows(values_only=True)
        )
        if total_rows == 0 and not docs and not errors and not skipped_empty:
            # Verify empty sheet case explicitly
            first_row = next(sheet.iter_rows(values_only=True), None)
            if first_row is None:
                raise ValueError(f"XLSX file '{path}' is empty.")
    finally:
        workbook.close()

    return sheet_name, docs, total_rows, skipped_empty, errors, is_numbered


def _decode_text_bytes(raw_bytes: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1251"):
        try:
            return raw_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def _chunk_text_blocks(
    text: str,
    max_chars: int = 1800,
    overlap: int = 180,
) -> list[str]:
    """Split long text along paragraph or sentence boundaries without breaking words."""
    cleaned = _normalize_body(text)
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]

    paragraphs = [p.strip() for p in cleaned.split("\n\n") if p.strip()]
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0

    def _flush() -> None:
        nonlocal current, current_len
        if current:
            chunks.append("\n\n".join(current))
            if overlap > 0 and chunks[-1]:
                tail = chunks[-1][-overlap:]
                space_idx = tail.find(" ")
                tail_clean = tail[space_idx + 1 :].strip() if space_idx != -1 else tail.strip()
                current = [tail_clean] if tail_clean else []
                current_len = len(tail_clean)
            else:
                current = []
                current_len = 0

    for para in paragraphs:
        if len(para) > max_chars:
            if current:
                _flush()
                current = []
                current_len = 0
            start = 0
            while start < len(para):
                end = min(len(para), start + max_chars)
                if end < len(para):
                    cut = para.rfind(". ", start + max_chars // 2, end)
                    if cut == -1:
                        cut = para.rfind(" ", start + max_chars // 2, end)
                    if cut != -1:
                        end = cut + 1
                piece = para[start:end].strip()
                if piece:
                    chunks.append(piece)
                if end >= len(para):
                    break
                next_start = max(end - overlap, start + 1)
                if next_start > 0 and next_start < len(para):
                    sp = para.find(" ", next_start)
                    if sp != -1 and sp < end:
                        next_start = sp + 1
                start = next_start
            continue

        added_len = len(para) + (2 if current else 0)
        if current and current_len + added_len > max_chars:
            _flush()
        current.append(para)
        current_len += len(para) + (2 if len(current) > 1 else 0)

    if current:
        final_chunk = "\n\n".join(current).strip()
        if final_chunk and (not chunks or final_chunk != chunks[-1]):
            chunks.append(final_chunk)
    return chunks


def _default_doc_category(path: Path, default_category: str | None, source_name: str | None) -> str:
    if default_category and default_category.strip():
        return _normalize_category(default_category)
    stem = Path(source_name).stem if source_name else path.stem
    cleaned = stem.replace("_", " ").replace("-", " ").strip()
    return _normalize_inline(cleaned) or "general"


def parse_csv(path: Path) -> tuple[list[DocumentInput], int, int, list[str], bool]:
    """Parse a UTF-8 (with BOM) or CP1251 CSV file into DocumentInput items."""
    text = _decode_text_bytes(path.read_bytes())
    lines = text.splitlines()
    if not lines:
        raise ValueError(f"CSV file '{path}' is empty.")

    sample = "\n".join(lines[:10])
    delimiter = ";" if sample.count(";") > sample.count(",") else ","
    reader = csv.reader(lines, delimiter=delimiter)
    docs, is_numbered, total_rows, skipped_empty, errors = _parse_table_rows(reader)
    return docs, total_rows, skipped_empty, errors, is_numbered


def parse_markdown_or_text(
    path: Path,
    default_category: str | None = None,
    source_name: str | None = None,
) -> tuple[list[DocumentInput], int, int, list[str]]:
    """Parse Markdown (.md) by heading hierarchy or plain text (.txt) by paragraph chunks."""
    text = _decode_text_bytes(path.read_bytes())
    normalized = _normalize_body(text)
    if not normalized:
        return [], 0, 1, [f"{source_name or path.name}: empty text document"]

    category = _default_doc_category(path, default_category, source_name)
    base_name = Path(source_name).stem if source_name else path.stem
    heading_re = re.compile(r"^(#{1,3})\s+(.+?)\s*$")

    sections: list[tuple[str, str]] = []
    heading_stack: dict[int, str] = {}
    current_title = base_name
    buffer: list[str] = []

    if path.suffix.lower() == ".md":
        for line in normalized.splitlines():
            match = heading_re.match(line)
            if match:
                body_part = _normalize_body("\n".join(buffer))
                if body_part:
                    sections.append((current_title, body_part))
                buffer = []
                level = len(match.group(1))
                heading_text = _normalize_inline(match.group(2)) or base_name
                heading_stack[level] = heading_text
                for lvl in list(heading_stack):
                    if lvl > level:
                        del heading_stack[lvl]
                trail = [heading_stack[k] for k in sorted(heading_stack)]
                current_title = " — ".join(trail)
            else:
                buffer.append(line)
        tail_body = _normalize_body("\n".join(buffer))
        if tail_body:
            sections.append((current_title, tail_body))

    if not sections:
        sections = [(base_name, normalized)]

    docs: list[DocumentInput] = []
    src_label = source_name or path.name
    for sec_title, sec_body in sections:
        chunks = _chunk_text_blocks(sec_body, max_chars=2000, overlap=180)
        for idx, chunk in enumerate(chunks, start=1):
            chunk_title = (
                sec_title if len(chunks) == 1 else f"{sec_title} (ч. {idx}/{len(chunks)})"
            )
            docs.append(
                DocumentInput(
                    title=chunk_title,
                    body=chunk,
                    category=category,
                    categories=[category],
                    tags=_merge_tags(None, "ru", categories=[category]),
                    source_file=src_label,
                )
            )
    return docs, len(sections), 0, []


def _iter_docx_blocks(doc: DocxDocument) -> Iterator[Paragraph | Table]:
    parent_elm = doc.element.body
    for child in parent_elm.iterchildren():
        if isinstance(child, CT_P):
            yield Paragraph(child, doc)
        elif isinstance(child, CT_Tbl):
            yield Table(child, doc)


def parse_docx(
    path: Path,
    default_category: str | None = None,
    source_name: str | None = None,
) -> tuple[list[DocumentInput], int, int, list[str]]:
    """Parse .docx document by Heading styles and tables into structured FTS5 documents."""
    docx_obj = DocxDocument(str(path))
    category = _default_doc_category(path, default_category, source_name)
    base_name = Path(source_name).stem if source_name else path.stem
    src_label = source_name or path.name

    sections: list[tuple[str, str]] = []
    heading_stack: dict[int, str] = {}
    current_title = base_name
    buffer: list[str] = []

    for block in _iter_docx_blocks(docx_obj):
        if isinstance(block, Paragraph):
            text = _normalize_inline(block.text)
            if not text:
                continue
            style_name = (block.style.name if block.style else "") or ""
            heading_match = re.search(r"(?:heading|заголовок)\s*(\d)", style_name, re.IGNORECASE)
            if heading_match:
                body_part = _normalize_body("\n\n".join(buffer))
                if body_part:
                    sections.append((current_title, body_part))
                buffer = []
                level = int(heading_match.group(1))
                heading_stack[level] = text
                for lvl in list(heading_stack):
                    if lvl > level:
                        del heading_stack[lvl]
                current_title = " — ".join(heading_stack[k] for k in sorted(heading_stack))
            else:
                buffer.append(text)
        else:
            table_lines: list[str] = []
            for row in block.rows:
                cells = [_normalize_inline(cell.text) or "" for cell in row.cells]
                if any(cells):
                    table_lines.append(" | ".join(cells))
            if table_lines:
                buffer.append("\n".join(table_lines))

    tail_body = _normalize_body("\n\n".join(buffer))
    if tail_body:
        sections.append((current_title, tail_body))

    if not sections:
        return [], 0, 1, [f"{src_label}: DOCX содержит пустой текст."]

    docs: list[DocumentInput] = []
    for sec_title, sec_body in sections:
        chunks = _chunk_text_blocks(sec_body, max_chars=2000, overlap=180)
        for idx, chunk in enumerate(chunks, start=1):
            chunk_title = (
                sec_title if len(chunks) == 1 else f"{sec_title} (ч. {idx}/{len(chunks)})"
            )
            docs.append(
                DocumentInput(
                    title=chunk_title,
                    body=chunk,
                    category=category,
                    categories=[category],
                    tags=_merge_tags(None, "ru", categories=[category]),
                    source_file=src_label,
                )
            )
    return docs, len(sections), 0, []


def parse_pdf(
    path: Path,
    default_category: str | None = None,
    source_name: str | None = None,
) -> tuple[list[DocumentInput], int, int, list[str]]:
    """Extract text layer from PDF pages using pypdf and group into searchable chunks."""
    reader = PdfReader(str(path))
    category = _default_doc_category(path, default_category, source_name)
    base_name = Path(source_name).stem if source_name else path.stem
    src_label = source_name or path.name

    page_texts: list[tuple[int, str]] = []
    for page_num, page in enumerate(reader.pages, start=1):
        extracted = _normalize_body(page.extract_text() or "")
        if extracted:
            page_texts.append((page_num, extracted))

    if not page_texts:
        return (
            [],
            len(reader.pages),
            len(reader.pages),
            [
                f"{src_label}: PDF не содержит извлекаемого текстового слоя "
                "(возможно, скан без OCR)."
            ],
        )

    docs: list[DocumentInput] = []
    # Group short consecutive pages up to ~1800 chars, or split dense pages into chunks.
    acc_pages: list[int] = []
    acc_text: list[str] = []
    acc_len = 0

    def _flush_pages() -> None:
        nonlocal acc_pages, acc_text, acc_len
        if not acc_pages:
            return
        label = (
            f"стр. {acc_pages[0]}"
            if len(acc_pages) == 1
            else f"стр. {acc_pages[0]}–{acc_pages[-1]}"
        )
        combined = "\n\n".join(acc_text)
        chunks = _chunk_text_blocks(combined, max_chars=2000, overlap=180)
        for idx, chunk in enumerate(chunks, start=1):
            suffix = "" if len(chunks) == 1 else f", ч. {idx}/{len(chunks)}"
            docs.append(
                DocumentInput(
                    title=f"{base_name} ({label}{suffix})",
                    body=chunk,
                    category=category,
                    categories=[category],
                    tags=_merge_tags(None, "ru", categories=[category]),
                    source_file=src_label,
                )
            )
        acc_pages = []
        acc_text = []
        acc_len = 0

    for page_num, page_body in page_texts:
        if acc_pages and acc_len + len(page_body) > 1800:
            _flush_pages()
        acc_pages.append(page_num)
        acc_text.append(page_body)
        acc_len += len(page_body) + 2

    _flush_pages()
    return docs, len(reader.pages), max(0, len(reader.pages) - len(page_texts)), []


def parse_jsonl(
    path: Path,
    default_category: str | None = None,
    source_name: str | None = None,
) -> tuple[list[DocumentInput], int, int, list[str]]:
    """Read DocumentInput entries from a UTF-8 JSONL file."""
    docs: list[DocumentInput] = []
    skipped_empty = 0
    errors: list[str] = []
    src_label = source_name or path.name
    with path.open("r", encoding="utf-8-sig") as fh:
        total_rows = 0
        for line_no, raw_line in enumerate(fh, start=1):
            stripped = raw_line.strip()
            if not stripped:
                skipped_empty += 1
                continue
            total_rows += 1
            try:
                payload = json.loads(stripped)
                if not isinstance(payload, dict):
                    raise ValueError("JSON line is not an object")
                item = DocumentInput.model_validate(payload)
                if default_category and item.category == "general" and not item.categories:
                    cat = _normalize_category(default_category)
                    item.category = cat
                    item.categories = [cat]
                if not item.source_file:
                    item.source_file = src_label
                docs.append(item)
            except Exception as exc:
                errors.append(f"Line {line_no}: {exc}")
    return docs, total_rows, skipped_empty, errors


def _apply_source_and_category(
    docs: list[DocumentInput],
    source_label: str,
    default_category: str | None,
) -> None:
    norm_default = _normalize_category(default_category) if default_category else None
    for doc in docs:
        if not doc.source_file:
            doc.source_file = source_label
        if norm_default and doc.category == "general" and (
            not doc.categories or doc.categories == ["general"]
        ):
            doc.category = norm_default
            doc.categories = [norm_default]


def _save_imported_docs(
    db_path: Path,
    docs: list[DocumentInput],
    *,
    is_numbered: bool = False,
    replace_source: str | None = None,
) -> tuple[int, int]:
    with get_connection(db_path) as conn:
        if is_numbered:
            return upsert_documents_by_id(conn, docs, lemmatize_text)
        if replace_source:
            inserted, _replaced = replace_documents_for_source(
                conn,
                replace_source,
                docs,
                lemmatize_text,
            )
            return inserted, 0
        return upsert_documents_by_title(conn, docs, lemmatize_text)


def import_file_to_db(
    file_path: Path,
    db_path: Path,
    overwrite: bool = False,
    default_category: str | None = None,
    source_name: str | None = None,
) -> ImportReport:
    """Import any supported KB file (.xlsx, .csv, .pdf, .docx, .md, .txt, .jsonl) into SQLite."""
    suffix = file_path.suffix.lower()
    if suffix not in SUPPORTED_IMPORT_EXTENSIONS:
        supported = ", ".join(sorted(SUPPORTED_IMPORT_EXTENSIONS))
        raise ValueError(f"Unsupported format '{suffix}'. Supported: {supported}")

    src_label = source_name or file_path.name
    if overwrite:
        _reset_db_files(db_path)
    init_knowledge_db(db_path)

    sheet_name: str | None = None
    is_numbered = False
    replace_source: str | None = None

    if suffix in {".xlsx", ".xlsm"}:
        sheet_name, docs, total_rows, skipped_empty, errors, is_numbered = parse_xlsx(file_path)
        _apply_source_and_category(docs, src_label, default_category)
    elif suffix == ".csv":
        sheet_name = "csv"
        docs, total_rows, skipped_empty, errors, is_numbered = parse_csv(file_path)
        _apply_source_and_category(docs, src_label, default_category)
    elif suffix in {".md", ".txt"}:
        sheet_name = suffix.lstrip(".")
        docs, total_rows, skipped_empty, errors = parse_markdown_or_text(
            file_path, default_category=default_category, source_name=src_label
        )
        replace_source = None if overwrite else src_label
    elif suffix == ".docx":
        sheet_name = "docx"
        docs, total_rows, skipped_empty, errors = parse_docx(
            file_path, default_category=default_category, source_name=src_label
        )
        replace_source = None if overwrite else src_label
    elif suffix == ".pdf":
        sheet_name = "pdf"
        docs, total_rows, skipped_empty, errors = parse_pdf(
            file_path, default_category=default_category, source_name=src_label
        )
        replace_source = None if overwrite else src_label
    else:
        sheet_name = "jsonl"
        docs, total_rows, skipped_empty, errors = parse_jsonl(
            file_path, default_category=default_category, source_name=src_label
        )
        replace_source = None if overwrite else src_label

    inserted, updated = _save_imported_docs(
        db_path,
        docs,
        is_numbered=is_numbered,
        replace_source=replace_source,
    )
    return ImportReport(
        source=src_label,
        sheet_name=sheet_name,
        total_rows=total_rows,
        inserted=inserted,
        updated=updated,
        skipped_empty=skipped_empty,
        errors=errors,
    )


def import_xlsx_to_db(
    xlsx_path: Path,
    db_path: Path,
    overwrite: bool = False,
    default_category: str | None = None,
    source_name: str | None = None,
) -> ImportReport:
    """Import scripts from an .xlsx file into SQLite FTS5 database."""
    if overwrite:
        _reset_db_files(db_path)
    init_knowledge_db(db_path)

    src_label = source_name or str(xlsx_path)
    doc_source = source_name or xlsx_path.name
    sheet_name, docs, total_rows, skipped_empty, errors, is_numbered = parse_xlsx(xlsx_path)
    _apply_source_and_category(docs, doc_source, default_category)
    inserted, updated = _save_imported_docs(db_path, docs, is_numbered=is_numbered)

    return ImportReport(
        source=src_label,
        sheet_name=sheet_name,
        total_rows=total_rows,
        inserted=inserted,
        updated=updated,
        skipped_empty=skipped_empty,
        errors=errors,
    )


def import_csv_to_db(
    csv_path: Path,
    db_path: Path,
    overwrite: bool = False,
    default_category: str | None = None,
    source_name: str | None = None,
) -> ImportReport:
    """Import scripts from a .csv file into SQLite FTS5 database."""
    if overwrite:
        _reset_db_files(db_path)
    init_knowledge_db(db_path)

    src_label = source_name or str(csv_path)
    doc_source = source_name or csv_path.name
    docs, total_rows, skipped_empty, errors, is_numbered = parse_csv(csv_path)
    _apply_source_and_category(docs, doc_source, default_category)
    inserted, updated = _save_imported_docs(db_path, docs, is_numbered=is_numbered)

    return ImportReport(
        source=src_label,
        sheet_name="csv",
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
