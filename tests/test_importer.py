"""Tests for .xlsx and legacy assist-craft-qna SQLite importers."""

import sqlite3
from pathlib import Path

from docx import Document as DocxDocument
from openpyxl import Workbook
from pypdf import PdfWriter

from app.db import get_connection, list_sources
from app.importer import (
    import_csv_to_db,
    import_file_to_db,
    import_legacy_qa_sqlite,
    import_xlsx_to_db,
)
from app.search import get_documents, list_catalog, search_fts5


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


def test_import_sadd_numbered_xlsx_and_csv(tmp_path: Path) -> None:
    xlsx_path = tmp_path / "sadd_scripts.xlsx"
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Скрипты"
    # Leading blank spacer row, just like exported tables
    ws.append([None, None, None, None, None, None, None])
    ws.append(
        [
            "№",
            "Категория",
            "Подкатегория",
            "Краткое содержание проблемы",
            "Вопрос",
            "Ключевые слова",
            "Решение",
        ]
    )
    ws.append(
        [
            0,
            "Нет категории",
            "Нет категории",
            "Нет категории",
            "Нет категории",
            "Нет",
            "Нет скрипта",
        ]
    )
    ws.append(
        [
            1,
            "Работа с РК",
            "Недоступна РК",
            "Не открывается РК",
            "Не открывается РК",
            "доступ\nнет доступа\nне открывается",
            "Очистить кэш или переадресовать на СОУ ИТС.",
        ]
    )
    ws.append(
        [
            2,
            "Работа с РКПД",
            "Не доступна РКПД",
            "Не открывается РКПД",
            "Не открывается РКПД",
            "доступ\nнет доступа",
            "Проверить права на проект документа.",
        ]
    )
    # Duplicate script number (347) and empty number row
    ws.append(
        [
            347,
            "консультация по функциям САДД",
            "Списание",
            "Дата списания",
            "Какой датой?",
            "списание",
            "Датой регистрации.",
        ]
    )
    ws.append(
        [
            347,
            "Работа в разных базах",
            "Хабы",
            "Личные списки ГУ",
            "Как добавить?",
            "хаб\nвиза",
            "Стандартная схема СЭВ.",
        ]
    )
    ws.append(
        [
            None,
            "Консультаия",
            "Функции",
            "Функционал САДД",
            "Что можно делать?",
            "САДД",
            "Регистрация и поиск.",
        ]
    )
    # Empty body row -> reported in errors without crashing
    ws.append(
        [200, "Прочее", "Случайный звонок", "Случайный звонок", "Ошиблись номером", "звонок", ""]
    )
    wb.save(xlsx_path)

    db_path = tmp_path / "sadd.db"
    report = import_xlsx_to_db(xlsx_path, db_path, overwrite=True)
    assert report.inserted == 5
    assert report.updated == 0
    # 1 stub row (№ 0) skipped; spacer row is before header
    assert report.skipped_empty == 1
    assert len(report.errors) == 1
    assert "missing answer" in report.errors[0]

    with get_connection(db_path) as conn:
        docs = get_documents(conn, [1, 2, 347, 348, 349], max_docs=10)
        assert [d.id for d in docs] == [1, 2, 347, 348, 349]
        assert docs[2].category == "Консультация по функциям САДД"
        assert docs[4].category == "Консультация"
        assert "Недоступна РК" in docs[0].tags
        assert "нет доступа" in docs[0].tags

        # Category weight lets category queries find matching scripts
        cat_hits = search_fts5(conn, ["РКПД"], limit=5)
        assert any(h.id == 2 for h in cat_hits)

    # Re-importing without overwrite updates existing scripts by ID
    second = import_xlsx_to_db(xlsx_path, db_path, overwrite=False)
    assert second.inserted == 0
    assert second.updated == 5

    # CSV import with leading empty row and multiline quoted fields
    csv_path = tmp_path / "sadd_scripts.csv"
    csv_path.write_text(
        ",,,,,,\n"
        "№,Категория,Подкатегория,Краткое содержание проблемы,Вопрос,Ключевые слова,Решение\n"
        "0,Нет категории,Нет категории,Нет категории,Нет категории,Нет категории,Нет скрипта\n"
        '10,Работа с РК,МЭДО,Таблица МЭДО,Можно ли отправить?,"МЭДО\n'
        'организация","Проверить таблицу МЭДО."\n',
        encoding="utf-8",
    )
    csv_db = tmp_path / "sadd_csv.db"
    csv_report = import_csv_to_db(csv_path, csv_db, overwrite=True)
    assert csv_report.inserted == 1
    assert csv_report.skipped_empty == 1
    with get_connection(csv_db) as conn:
        fetched = get_documents(conn, [10])
        assert len(fetched) == 1
        assert fetched[0].id == 10
        assert "Таблица МЭДО" in fetched[0].title


def test_import_multiline_categories_and_wrapped_subcategories(tmp_path: Path) -> None:
    xlsx_path = tmp_path / "multi_cat.xlsx"
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(
        [
            "№",
            "Категория",
            "Подкатегория",
            "Краткое содержание проблемы",
            "Вопрос",
            "Ключевые слова",
            "Решение",
        ]
    )
    # Multiple categories in one cell separated by newline
    ws.append(
        [
            5,
            "Работа с РК\nРабота с РКПД",
            "Работа с файлами\nВизуализация",
            "Общая проблема с файлом",
            "Не отображается файл",
            "файл\nпредпросмотр",
            "Проверить конвертацию файла.",
        ]
    )
    # Wrapped phrase across newline after comma should stay as one subcategory tag
    ws.append(
        [
            6,
            "Архивное дело",
            "Перечень документов,\nобразующихся в деятельности ЦБ РФ",
            "Подбор статьи хранения",
            "Как подобрать срок хранения?",
            "перечень",
            "Подать заявку в архив.",
        ]
    )
    wb.save(xlsx_path)

    db_path = tmp_path / "multi_cat.db"
    report = import_xlsx_to_db(xlsx_path, db_path, overwrite=True)
    assert report.inserted == 2

    with get_connection(db_path) as conn:
        overview = list_catalog(conn)
        cat_names = {c.category for c in overview.categories}
        assert cat_names == {"Работа с РК", "Работа с РКПД", "Архивное дело"}

        rk_docs = list_catalog(conn, category="Работа с РК")
        rkpd_docs = list_catalog(conn, category="Работа с РКПД")
        assert [d.id for d in rk_docs.documents] == [5]
        assert [d.id for d in rkpd_docs.documents] == [5]

        hits_rk = search_fts5(conn, ["файл"], category="Работа с РК")
        hits_rkpd = search_fts5(conn, ["файл"], category="Работа с РКПД")
        assert [h.id for h in hits_rk] == [5]
        assert [h.id for h in hits_rkpd] == [5]

        doc6 = get_documents(conn, [6])[0]
        assert "Перечень документов, образующихся в деятельности ЦБ РФ" in doc6.tags


def _create_minimal_text_pdf(path: Path, text: str) -> None:
    """Create a valid single-page PDF with Helvetica text stream using pypdf."""
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=595, height=842)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font)
    resources = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
    )
    page[NameObject("/Resources")] = resources

    safe_text = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 12 Tf 72 720 Td ({safe_text}) Tj ET".encode("latin1"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    with path.open("wb") as fh:
        writer.write(fh)


def test_import_multifile_docx_pdf_md_txt_and_replace_source(tmp_path: Path) -> None:
    db_path = tmp_path / "domain2.db"

    md_path = tmp_path / "onboarding.md"
    md_path.write_text(
        "# Онбординг\n\nНовый сотрудник получает доступ в течение 1 дня.\n\n"
        "## Пропуск\n\nЗаявка на разовый пропуск оформляется за сутки.\n",
        encoding="utf-8",
    )

    txt_path = tmp_path / "office_rules.txt"
    txt_path.write_text(
        "График работы офиса с 09:00 до 18:00 по будням.",
        encoding="utf-8",
    )

    docx_path = tmp_path / "vacation.docx"
    docx_obj = DocxDocument()
    docx_obj.add_heading("Отпуск", level=1)
    docx_obj.add_paragraph("Ежегодный оплачиваемый отпуск составляет 28 календарных дней.")
    tbl = docx_obj.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "Тип"
    tbl.cell(0, 1).text = "Срок"
    tbl.cell(1, 0).text = "Учебный"
    tbl.cell(1, 1).text = "14 дней"
    docx_obj.save(str(docx_path))

    pdf_path = tmp_path / "security_policy.pdf"
    _create_minimal_text_pdf(pdf_path, "Password rotation is required every 90 days.")

    for path, cat in (
        (md_path, "HR"),
        (txt_path, "Офис"),
        (docx_path, "HR"),
        (pdf_path, "Security"),
    ):
        report = import_file_to_db(path, db_path, overwrite=False, default_category=cat)
        assert report.inserted >= 1
        assert report.errors == []

    with get_connection(db_path) as conn:
        sources = list_sources(conn)
        assert {s.source_file for s in sources} == {
            "onboarding.md",
            "office_rules.txt",
            "vacation.docx",
            "security_policy.pdf",
        }
        assert len(search_fts5(conn, ["оплачиваемый отпуск"])) >= 1
        assert len(search_fts5(conn, ["rotation 90 days"])) >= 1

    # Re-importing only office_rules.txt replaces its records without touching the other 3 files
    txt_path.write_text("Обновлённый режим: удалённая работа по пятницам.", encoding="utf-8")
    upd_report = import_file_to_db(txt_path, db_path, overwrite=False, default_category="Офис")
    assert upd_report.inserted == 1

    with get_connection(db_path) as conn:
        assert len(list_sources(conn)) == 4
        assert search_fts5(conn, ["будням"], category="Офис") == []
        assert len(search_fts5(conn, ["пятницам"], category="Офис")) == 1
        assert len(search_fts5(conn, ["разовый пропуск"])) >= 1
