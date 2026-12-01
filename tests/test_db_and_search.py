"""Tests for SQLite FTS5 layer, pymorphy3 normalization, sanitization, and 3 search tools."""

from pathlib import Path

from app.config import Settings
from app.db import (
    delete_document,
    get_connection,
    get_tg_session,
    init_checkpoints_db,
    init_knowledge_db,
    insert_document,
    insert_documents_bulk,
    update_document,
    upsert_tg_session,
)
from app.schemas import DocumentInput
from app.search import (
    get_documents,
    lemmatize_text,
    list_catalog,
    sanitize_fts5_tokens,
    search_fts5,
)


def test_sqlite_pragmas_and_triggers_sync(tmp_path: Path) -> None:
    db_path = tmp_path / "knowledge.db"
    init_knowledge_db(db_path)

    with get_connection(db_path) as conn:
        journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        foreign_keys = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
        assert str(journal_mode).lower() == "wal"
        assert int(foreign_keys) == 1

        doc_id = insert_document(
            conn,
            DocumentInput(
                title="Возврат товара надлежащего качества",
                tags="возврат, 14 дней",
                body="Клиент может вернуть товар в течение 14 дней.",
                category="returns_refunds",
            ),
            lemmatize_text,
        )
        assert len(search_fts5(conn, ["товаров"])) == 1
        assert len(search_fts5(conn, ["качеством"])) == 1

        updated = update_document(
            conn,
            doc_id,
            DocumentInput(
                title="Обмен электронного сертификата",
                tags="сертификат",
                body="Сертификат обменивается в течение 30 дней.",
                category="returns_refunds",
            ),
            lemmatize_text,
        )
        assert updated is True
        assert search_fts5(conn, ["товар"]) == []
        hits = search_fts5(conn, ["сертификата"])
        assert len(hits) == 1
        assert hits[0].id == doc_id

        assert delete_document(conn, doc_id) is True
        assert search_fts5(conn, ["сертификат"]) == []


def test_lemmatization_yo_normalization_and_sanitization() -> None:
    assert lemmatize_text("Платёжных шлюзов и возвратов") == "платежный шлюз и возврат"

    dangerous = 'Возврат "товара"* :(14) - OR AND NOT NEAR + {чек}^'
    tokens = sanitize_fts5_tokens(dangerous)
    assert "возврат" in tokens
    assert "товар" in tokens
    assert "14" in tokens
    assert "чек" in tokens
    for op in ("and", "or", "not", "near"):
        assert op not in tokens


def test_dangerous_queries_do_not_raise_operational_error(tmp_path: Path) -> None:
    db_path = tmp_path / "safe.db"
    init_knowledge_db(db_path)
    with get_connection(db_path) as conn:
        insert_document(
            conn,
            DocumentInput(
                title="Оплата по счёту",
                tags="счёт",
                body="Оплата выполняется в течение 5 банковских дней.",
                category="b2b_legal",
            ),
            lemmatize_text,
        )
        for bad_query in [
            '"""*():^-+{}',
            "AND OR NOT NEAR",
            "title:оплата AND (счет OR ^банковских*)",
            "   ",
            "1",
        ]:
            hits = search_fts5(conn, [bad_query])
            assert isinstance(hits, list)


def test_bm25_weights_prioritize_title_over_tags_and_body(tmp_path: Path) -> None:
    db_path = tmp_path / "weights.db"
    init_knowledge_db(db_path)
    with get_connection(db_path) as conn:
        body_id = insert_document(
            conn,
            DocumentInput(
                title="Общие правила обслуживания",
                tags="правила",
                body="Процедура рассрочки описана в дополнительном разделе.",
                category="billing_payments",
            ),
            lemmatize_text,
        )
        tags_id = insert_document(
            conn,
            DocumentInput(
                title="Условия оплаты заказа",
                tags="рассрочка, кредит",
                body="Доступны разные варианты оплаты при оформлении.",
                category="billing_payments",
            ),
            lemmatize_text,
        )
        title_id = insert_document(
            conn,
            DocumentInput(
                title="Оформление рассрочки на заказ",
                tags="оплата",
                body="Стандартная услуга для покупателей.",
                category="billing_payments",
            ),
            lemmatize_text,
        )

        hits = search_fts5(conn, ["рассрочка"], limit=3)
        assert [h.id for h in hits] == [title_id, tags_id, body_id]


def test_bm25_four_tier_weights_and_explicit_id(tmp_path: Path) -> None:
    db_path = tmp_path / "weights_4col.db"
    init_knowledge_db(db_path)
    with get_connection(db_path) as conn:
        body_id = insert_document(
            conn,
            DocumentInput(
                id=40,
                title="Общий регламент",
                tags="правила",
                category="Прочее",
                body="Оформление описи выполняется после визирования документа.",
            ),
            lemmatize_text,
        )
        cat_id = insert_document(
            conn,
            DocumentInput(
                id=30,
                title="Передача дел",
                tags="дела",
                category="Визирование",
                body="Документы готовятся согласно инструкции подразделения.",
            ),
            lemmatize_text,
        )
        tags_id = insert_document(
            conn,
            DocumentInput(
                id=20,
                title="Сроки хранения",
                tags="визирование, номенклатура",
                category="Работа с РК",
                body="Стандартная процедура хранения документов.",
            ),
            lemmatize_text,
        )
        title_id = insert_document(
            conn,
            DocumentInput(
                id=10,
                title="Порядок визирования проектов",
                tags="модуль",
                category="Права",
                body="Для доступа создаётся заявка в СУЗ.",
            ),
            lemmatize_text,
        )

        hits = search_fts5(conn, ["визирование"], limit=4)
        assert [h.id for h in hits] == [title_id, tags_id, cat_id, body_id]
        assert [h.id for h in hits] == [10, 20, 30, 40]


def test_trigram_fallback_handles_typos(tmp_path: Path) -> None:
    db_path = tmp_path / "trigram.db"
    init_knowledge_db(db_path)
    with get_connection(db_path) as conn:
        doc_id = insert_document(
            conn,
            DocumentInput(
                title="Возврат подарочного сертификата",
                tags="сертификат, цифровой товар",
                body="Неактивированный сертификат можно вернуть в течение 30 дней.",
                category="returns_refunds",
            ),
            lemmatize_text,
        )
        hits = search_fts5(conn, ["сертефиката"], limit=3)
        assert len(hits) >= 1
        assert hits[0].id == doc_id
        assert hits[0].match_source == "trigram"


def test_list_catalog_and_get_documents(tmp_path: Path) -> None:
    db_path = tmp_path / "catalog.db"
    init_knowledge_db(db_path)
    with get_connection(db_path) as conn:
        insert_documents_bulk(
            conn,
            [
                DocumentInput(title="Док A", tags="a", body="Текст A", category="billing_payments"),
                DocumentInput(title="Док B", tags="b", body="Текст B", category="returns_refunds"),
                DocumentInput(title="Док C", tags="c", body="Текст C", category="returns_refunds"),
            ],
            lemmatize_text,
        )

        overview = list_catalog(conn)
        assert overview.mode == "categories"
        counts = {c.category: c.doc_count for c in overview.categories}
        assert counts == {"billing_payments": 1, "returns_refunds": 2}

        cat_docs = list_catalog(conn, category="returns_refunds")
        assert cat_docs.mode == "documents"
        assert [d.title for d in cat_docs.documents] == ["Док B", "Док C"]

        fetched = get_documents(conn, [3, 1, 3, 2, 999], max_docs=2)
        assert [d.id for d in fetched] == [3, 1]
        assert fetched[0].body == "Текст C"


def test_rrf_prevents_noisy_long_query_from_crowding_out_exact_query(tmp_path: Path) -> None:
    db_path = tmp_path / "rrf.db"
    init_knowledge_db(db_path)
    with get_connection(db_path) as conn:
        insert_documents_bulk(
            conn,
            [
                DocumentInput(
                    id=1,
                    title="Удаление РКПД",
                    tags="ркпд, удаление",
                    body="Ошибочно созданный проект удаляется через кнопку Удалить.",
                    category="Работа с РКПД",
                ),
                DocumentInput(
                    id=2,
                    title="Восстановление личной папки в корзине",
                    tags="корзина, папка, восстановление",
                    body="Восстановить удалённую личную папку из корзины РКПД нельзя.",
                    category="Консультация",
                ),
                DocumentInput(
                    id=3,
                    title="Корзина и восстановление данных",
                    tags="корзина, восстановление",
                    body="Описание корзины и восстановления объектов.",
                    category="Консультация",
                ),
            ],
            lemmatize_text,
        )

        hits = search_fts5(
            conn,
            ["удаление РКПД", "РКПД корзина восстановление"],
            limit=3,
        )
        assert hits[0].id in {1, 2}
        assert {h.id for h in hits[:2]} == {1, 2}


def test_tg_sessions_and_settings_without_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    settings = Settings(_env_file=None)
    assert settings.default_profile == "support"
    assert settings.telegram_bot_token == ""

    cp_db = tmp_path / "checkpoints.db"
    init_checkpoints_db(cp_db)
    with get_connection(cp_db) as conn:
        assert get_tg_session(conn, 1001) is None
        created = upsert_tg_session(conn, 1001, "thread-1", "support")
        assert created.active_thread_id == "thread-1"
        updated = upsert_tg_session(conn, 1001, "thread-2", "domain2")
        assert updated.active_thread_id == "thread-2"
        assert updated.profile == "domain2"
