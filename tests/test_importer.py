"""Tests for .xlsx and legacy assist-craft-qna SQLite importers."""

import sqlite3
from pathlib import Path

from openpyxl import Workbook

from app.db import get_connection
from app.importer import import_legacy_qa_sqlite, import_xlsx_to_db
from app.search import get_documents, search_fts5


def _create_sample_xlsx(path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Scripts"
    # Use the exact typo-tolerant headers supported by assist-craft-qna
    ws.append(["qestion", "ans", "lang"])
    ws.append(["Как оформить возврат заказа?", "Старый текст ответа.", "ru"])
    ws.append([None, None, None])  # Empty row -> skipped_empty
    ws.append(["Вопрос без ответа", None, "ru"])  # Broken row -> errors
    ws.append(["как оформить возврат заказа?", "Возврат возможен в течение 14 дней.", "ru"])
    ws.append(["Сброс двухфакторной аутентификации", "Используйте резервные коды 2FA.", "ru"])
    wb.save(path)


def test_import_xlsx_with_dedup_and_search(tmp_path: Path) -> None:
    xlsx_path = tmp_path / "scripts.xlsx"
    db_path = tmp_path / "support.db"
    _create_sample_xlsx(xlsx_path)

    report = import_xlsx_to_db(xlsx_path, db_path, overwrite=True)
    assert report.sheet_name == "Scripts"
    assert report.total_rows == 5
    assert report.inserted == 2
    assert report.updated == 1
    assert report.skipped_empty == 1
    assert report.errors == ["Row 4: missing answer"]

    with get_connection(db_path) as conn:
        count = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
        assert count == 2

        hits = search_fts5(conn, ["возврата заказов"])
        assert len(hits) >= 1
        assert hits[0].category == "general"
        docs = get_documents(conn, [hits[0].id])
        assert docs[0].body == "Возврат возможен в течение 14 дней."
        assert "lang:ru" in docs[0].tags

        typo_hits = search_fts5(conn, ["двухфактарной"])
        assert len(typo_hits) >= 1
        assert typo_hits[0].match_source == "trigram"

    # Re-importing without overwrite updates existing records rather than duplicating them
    second = import_xlsx_to_db(xlsx_path, db_path, overwrite=False)
    assert second.inserted == 0
    assert second.updated == 3
    with get_connection(db_path) as conn:
        assert int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]) == 2


def test_import_legacy_qa_sqlite(tmp_path: Path) -> None:
    legacy_db = tmp_path / "legacy_app.db"
    target_db = tmp_path / "target.db"

    conn = sqlite3.connect(legacy_db)
    conn.execute(
        """
        CREATE TABLE qa_pairs (
            id TEXT PRIMARY KEY,
            question TEXT NOT NULL,
            answer TEXT NOT NULL,
            language TEXT DEFAULT 'ru',
            updated_at TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO qa_pairs (id, question, answer, language, updated_at) VALUES (?, ?, ?, ?, ?)",
        ("1", "Сроки зачисления средств", "От 3 до 10 рабочих дней.", "ru", "2026-01-10T10:00:00Z"),
    )
    conn.execute(
        "INSERT INTO qa_pairs (id, question, answer, language, updated_at) VALUES (?, ?, ?, ?, ?)",
        ("2", "Поддержка для юрлиц", "Счёт действителен 5 банковских дней.", "ru", None),
    )
    conn.commit()
    conn.close()

    report = import_legacy_qa_sqlite(legacy_db, target_db, overwrite=True)
    assert report.total_rows == 2
    assert report.inserted == 2
    assert report.errors == []

    with get_connection(target_db) as target_conn:
        hits = search_fts5(target_conn, ["зачисления"])
        assert len(hits) == 1
        assert hits[0].title == "Сроки зачисления средств"
