"""Tests for FastAPI REST/SSE endpoints, static Web UI serving, and Telegram bot helpers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TypeVar

from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.api import create_app
from app.bot import format_final_message, format_status_text, parse_allowlist
from app.config import Settings
from app.db import get_connection, init_knowledge_db, insert_documents_bulk
from app.graph import AgentRunner
from app.schemas import (
    AnswerPayload,
    CandidateDecision,
    ChatResponse,
    DocumentInput,
    LLMStatusResponse,
    RouteDecision,
    TokenUsage,
    VerifyDecision,
)
from app.search import lemmatize_text

TModel = TypeVar("TModel", bound=BaseModel)


class FakeLLMClient:
    """Minimal scripted LLM client for API and SSE integration tests."""

    def complete_json(
        self,
        _system_prompt: str,
        user_prompt: str,
        schema: type[TModel],
    ) -> tuple[TModel, TokenUsage]:
        if schema is RouteDecision:
            has_cache = "loaded_docs" in user_prompt and "[#1]" in user_prompt
            result: BaseModel = RouteDecision(
                can_answer_from_cache=has_cache,
                standalone_query="Срок возврата товара",
                planned_queries=["возврат товара"],
            )
        elif schema is CandidateDecision:
            result = CandidateDecision(action="read_docs", selected_doc_ids=[1])
        elif schema is VerifyDecision:
            result = VerifyDecision(sufficient=True, status="ANSWER", citations=[1])
        else:
            result = AnswerPayload(
                answer="Возврат товара возможен в течение 14 дней [#1].",
                citations=[1],
            )
        return result, TokenUsage(prompt_tokens=12, completion_tokens=8, total_tokens=20)  # type: ignore[return-value]


def _prepare_api_test_env(tmp_path: Path, access_code: str = "") -> tuple[Settings, Path]:
    data_dir = tmp_path / "data"
    skills_dir = tmp_path / "skills"
    (skills_dir / "support-qa").mkdir(parents=True, exist_ok=True)
    (skills_dir / "support-qa" / "SKILL.md").write_text(
        "# Support QA\nПравила поиска.\n",
        encoding="utf-8",
    )

    db_path = data_dir / "support.db"
    init_knowledge_db(db_path)
    with get_connection(db_path) as conn:
        insert_documents_bulk(
            conn,
            [
                DocumentInput(
                    title="Возврат товара надлежащего качества",
                    tags="возврат, 14 дней",
                    body="Товар можно вернуть в течение 14 дней с момента получения.",
                    category="returns_refunds",
                )
            ],
            lemmatize_text,
        )

    settings = Settings(
        _env_file=None,
        data_dir=data_dir,
        skills_dir=skills_dir,
        default_profile="support",
        web_access_code=access_code,
    )
    evals_path = tmp_path / "evals" / "results" / "latest.json"
    return settings, evals_path


def test_api_rest_sse_documents_and_sessions(tmp_path: Path) -> None:
    settings, evals_path = _prepare_api_test_env(tmp_path)
    runner = AgentRunner(settings=settings, llm_client=FakeLLMClient())
    app = create_app(
        settings=settings,
        runner=runner,
        static_dir=Path("static"),
        evals_latest_path=evals_path,
    )

    try:
        with TestClient(app) as client:
            health = client.get("/health")
            assert health.status_code == 200
            assert health.json()["profiles"] == ["support"]
            assert health.json()["auth_required"] is False

            index_res = client.get("/")
            assert index_res.status_code == 200
            assert "/static/app.js" in index_res.text
            assert "FTS5 Agentic" in index_res.text

            profiles = client.get("/api/profiles")
            assert profiles.status_code == 200
            assert profiles.json()[0]["id"] == "support"
            assert profiles.json()[0]["title"] == "Support QA"
            assert profiles.json()[0]["doc_count"] == 1

            doc = client.get("/api/documents/support/1")
            assert doc.status_code == 200
            assert doc.json()["id"] == 1

            missing_doc = client.get("/api/documents/support/999")
            assert missing_doc.status_code == 404

            chat = client.post(
                "/api/chat",
                json={
                    "message": "Как вернуть товар?",
                    "thread_id": "t-api-1",
                    "profile": "support",
                },
            )
            assert chat.status_code == 200
            assert chat.json()["status"] == "ANSWER"
            assert chat.json()["citations"] == [1]

            missing_prof = client.post(
                "/api/chat",
                json={"message": "Тест", "profile": "unknown"},
            )
            assert missing_prof.status_code == 404

            with client.stream(
                "POST",
                "/api/chat/stream",
                json={"message": "А без чека?", "thread_id": "t-api-1", "profile": "support"},
            ) as stream_res:
                assert stream_res.status_code == 200
                raw_sse = "".join(stream_res.iter_text())
            assert "event: step" in raw_sse
            assert "event: done" in raw_sse
            assert '"from_cache": true' in raw_sse

            eval_missing = client.get("/api/evals/latest")
            assert eval_missing.status_code == 200
            assert eval_missing.json()["available"] is False

            evals_path.parent.mkdir(parents=True, exist_ok=True)
            evals_path.write_text(
                json.dumps({"agentic": {"recall_at_3": 0.95}}),
                encoding="utf-8",
            )
            eval_ready = client.get("/api/evals/latest")
            assert eval_ready.status_code == 200
            assert eval_ready.json()["available"] is True
            assert eval_ready.json()["agentic"]["recall_at_3"] == 0.95

            assert client.get("/api/tg/session/42").status_code == 404
            saved = client.put(
                "/api/tg/session/42",
                json={"active_thread_id": "tg-thread-1", "profile": "support"},
            )
            assert saved.status_code == 200
            assert saved.json()["active_thread_id"] == "tg-thread-1"
            assert client.get("/api/tg/session/42").json()["profile"] == "support"
    finally:
        runner.close()


def test_api_web_access_code_protection(tmp_path: Path) -> None:
    settings, evals_path = _prepare_api_test_env(tmp_path, access_code="secret-42")
    runner = AgentRunner(settings=settings, llm_client=FakeLLMClient())
    app = create_app(
        settings=settings,
        runner=runner,
        static_dir=Path("static"),
        evals_latest_path=evals_path,
    )

    try:
        with TestClient(app) as client:
            assert client.get("/api/profiles").status_code == 200
            denied = client.post("/api/chat", json={"message": "Возврат"})
            assert denied.status_code == 401

            allowed = client.post(
                "/api/chat",
                headers={"X-Access-Code": "secret-42"},
                json={"message": "Возврат"},
            )
            assert allowed.status_code == 200
    finally:
        runner.close()


def test_bot_helpers_allowlist_and_formatting() -> None:
    assert parse_allowlist("") == set()
    assert parse_allowlist(" 111, 222; bad 333 ") == {111, 222, 333}

    search_status = format_status_text(
        "search",
        {"step": 1, "data": {"queries": ["возврат", "14 дней"]}},
    )
    assert "Шаг 1/3" in search_status
    assert "возврат" in search_status

    read_status = format_status_text("read_docs", {"step": 1, "data": {"doc_ids": [1, 2]}})
    assert "#1, #2" in read_status

    answer_msg = format_final_message(
        ChatResponse(
            thread_id="t1",
            profile="support",
            status="ANSWER",
            answer="Возврат за 14 дней [#1].",
            citations=[1],
            conflict_note="Для юрлиц правило не действует [#2].",
            step_count=1,
            latency_ms=420.0,
        )
    )
    assert "Обнаружено расхождение" in answer_msg
    assert "Источники: #1" in answer_msg

    nf_msg = format_final_message(
        ChatResponse(
            thread_id="t2",
            profile="support",
            status="NOT_FOUND",
            answer="Не найдено.",
            tried_queries=["дроны"],
            step_count=3,
        )
    )
    assert "NOT_FOUND" not in nf_msg or "Проверенные запросы" in nf_msg
    assert "дроны" in nf_msg


def test_admin_kb_upload_sources_and_skill_generation(tmp_path: Path) -> None:
    settings, evals_path = _prepare_api_test_env(tmp_path, access_code="")
    settings.admin_access_code = "adm-secret"
    runner = AgentRunner(settings=settings, llm_client=FakeLLMClient())

    def fake_skill_gen(
        _cfg: Settings,
        profile: str,
        _db_path: Path,
        user_notes: str,
    ) -> tuple[str, int, TokenUsage]:
        content = (
            f"---\nname: {profile}-qa\ndb_profile: {profile}\n---\n\n"
            f"# Профиль {profile}\nПримечания: {user_notes}\n"
        )
        return content, 2, TokenUsage(prompt_tokens=30, completion_tokens=40, total_tokens=70)

    app = create_app(
        settings=settings,
        runner=runner,
        static_dir=Path("static"),
        evals_latest_path=evals_path,
        skill_generator_fn=fake_skill_gen,
    )

    try:
        with TestClient(app) as client:
            health = client.get("/health").json()
            assert health["admin_auth_required"] is True
            assert health["web_upload_enabled"] is True

            # Unauthenticated admin requests must fail with 401
            assert client.post("/api/admin/verify").status_code == 401
            assert (
                client.post(
                    "/api/profiles/hr/import",
                    files=[("files", ("doc1.md", b"# HR\n\nPolicy text", "text/markdown"))],
                ).status_code
                == 401
            )
            assert client.get("/api/profiles/hr/skill").status_code == 401

            headers = {"X-Admin-Code": "adm-secret"}
            assert client.post("/api/admin/verify", headers=headers).status_code == 200

            # Multi-file upload into a brand-new profile
            upload_res = client.post(
                "/api/profiles/hr/import",
                headers=headers,
                data={"overwrite": "false", "default_category": "HR"},
                files=[
                    (
                        "files",
                        ("doc1.md", "# Приём\n\nЗаявление за 3 дня.".encode(), "text/markdown"),
                    ),
                    ("files", ("doc2.txt", "Отпуск 28 календарных дней.".encode(), "text/plain")),
                ],
            )
            assert upload_res.status_code == 200
            body = upload_res.json()
            assert body["profile"] == "hr"
            assert body["total_in_db"] == 2
            assert len(body["files"]) == 2

            # Sources listing and single-file deletion
            sources = client.get("/api/profiles/hr/sources", headers=headers)
            assert sources.status_code == 200
            assert {s["source_file"] for s in sources.json()} == {"doc1.md", "doc2.txt"}

            del_res = client.delete(
                "/api/profiles/hr/sources",
                params={"source_file": "doc1.md"},
                headers=headers,
            )
            assert del_res.status_code == 200
            assert del_res.json() == {"deleted": 1, "total_in_db": 1}

            # AI skill generation & manual save
            gen_res = client.post(
                "/api/profiles/hr/skill/generate",
                headers=headers,
                json={"user_notes": "Учитывать ТК РФ"},
            )
            assert gen_res.status_code == 200
            gen_data = gen_res.json()
            assert gen_data["sampled_docs"] == 2
            assert "Учитывать ТК РФ" in gen_data["content"]

            save_res = client.put(
                "/api/profiles/hr/skill",
                headers=headers,
                json={"content": gen_data["content"]},
            )
            assert save_res.status_code == 200
            assert save_res.json()["exists"] is True

            read_skill = client.get("/api/profiles/hr/skill", headers=headers)
            assert read_skill.status_code == 200
            assert "Профиль hr" in read_skill.json()["content"]
    finally:
        runner.close()


def test_admin_endpoints_disabled_when_web_upload_false(tmp_path: Path) -> None:
    settings, evals_path = _prepare_api_test_env(tmp_path)
    settings.enable_web_upload = False
    runner = AgentRunner(settings=settings, llm_client=FakeLLMClient())
    app = create_app(
        settings=settings,
        runner=runner,
        static_dir=Path("static"),
        evals_latest_path=evals_path,
    )
    try:
        with TestClient(app) as client:
            assert client.post("/api/admin/verify").status_code == 403
            assert client.get("/api/profiles/support/sources").status_code == 403
    finally:
        runner.close()


def test_llm_status_endpoint_and_admin_rate_limit(tmp_path: Path) -> None:
    settings, evals_path = _prepare_api_test_env(tmp_path)
    settings.admin_access_code = "top-secret"
    settings.llm_api_key = "sk-test"
    settings.llm_model = "deepseek-v4.1-flash"
    runner = AgentRunner(settings=settings, llm_client=FakeLLMClient())

    calls = {"count": 0}

    def fake_probe(cfg: Settings) -> LLMStatusResponse:
        calls["count"] += 1
        return LLMStatusResponse(
            status="active" if calls["count"] == 1 else "auth_error",
            model=cfg.llm_model,
            provider="opencode.ai",
            latency_ms=42.5,
            detail="OK" if calls["count"] == 1 else "HTTP 401",
            checked_at="2026-12-01T00:00:00Z",
        )

    app = create_app(
        settings=settings,
        runner=runner,
        static_dir=Path("static"),
        evals_latest_path=evals_path,
        llm_health_fn=fake_probe,
    )
    try:
        with TestClient(app) as client:
            health = client.get("/health").json()
            assert health["llm_model"] == "deepseek-v4.1-flash"
            assert health["llm_provider"] == "opencode.ai"
            assert health["llm_configured"] is True

            first = client.get("/api/llm/status")
            assert first.status_code == 200
            assert first.json()["status"] == "active"

            # Cached within TTL
            second = client.get("/api/llm/status")
            assert second.status_code == 200
            assert calls["count"] == 1

            # Explicit refresh bypasses TTL cache
            refreshed = client.get("/api/llm/status?refresh=true")
            assert refreshed.status_code == 200
            assert refreshed.json()["status"] == "auth_error"
            assert calls["count"] == 2

            # Brute-force protection locks out after 8 wrong attempts
            for _ in range(8):
                r = client.post("/api/admin/verify", headers={"X-Admin-Code": "wrong"})
                assert r.status_code == 401
            blocked = client.post("/api/admin/verify", headers={"X-Admin-Code": "top-secret"})
            assert blocked.status_code == 429
    finally:
        runner.close()


def test_admin_document_crud_and_fts5_reindex(tmp_path: Path) -> None:
    settings, evals_path = _prepare_api_test_env(tmp_path)
    settings.admin_access_code = "db-editor-secret"
    runner = AgentRunner(settings=settings, llm_client=FakeLLMClient())
    app = create_app(
        settings=settings,
        runner=runner,
        static_dir=Path("static"),
        evals_latest_path=evals_path,
    )
    headers = {"X-Admin-Code": "db-editor-secret"}
    try:
        with TestClient(app) as client:
            # Unauthorized requests must fail
            assert client.get("/api/profiles/support/documents").status_code == 401
            assert (
                client.post(
                    "/api/profiles/support/documents",
                    json={"title": "Нет прав", "body": "Текст"},
                ).status_code
                == 401
            )

            # Create new record with multi-categories
            created = client.post(
                "/api/profiles/support/documents",
                headers=headers,
                json={
                    "title": "Как отозвать доверенность в кабинете",
                    "body": "Нажмите Действия -> Отозвать доверенность и подпишите заявку.",
                    "categories": ["Права и доступ", "Работа с УКЭП"],
                    "tags": "доверенность, отзыв",
                    "source_file": "manual",
                },
            )
            assert created.status_code == 201
            created_doc = created.json()
            doc_id = created_doc["id"]
            assert created_doc["categories"] == ["Права и доступ", "Работа с УКЭП"]

            # Immediate searchability via FTS5 after creation
            from app.search import search_fts5

            with get_connection(settings.profile_db_path("support")) as conn:
                hits = search_fts5(conn, ["отозвать доверенность"], category="Работа с УКЭП")
                assert any(h.id == doc_id for h in hits)

            # Filter by q and category
            listed = client.get(
                "/api/profiles/support/documents",
                headers=headers,
                params={"q": "доверенность", "category": "Работа с УКЭП"},
            )
            assert listed.status_code == 200
            payload = listed.json()
            assert payload["total"] == 1
            assert payload["items"][0]["id"] == doc_id
            assert "Права и доступ" in payload["categories"]

            # Update title/body/categories and verify FTS5 + document_categories reindex
            updated = client.put(
                f"/api/profiles/support/documents/{doc_id}",
                headers=headers,
                json={
                    "title": "Обновлённый регламент замены сертификата",
                    "body": "Для замены сертификата сформируйте заявку в СУЗ.",
                    "categories": ["Криптография"],
                    "tags": "сертификат, СУЗ",
                    "source_file": "manual",
                },
            )
            assert updated.status_code == 200
            assert updated.json()["categories"] == ["Криптография"]

            with get_connection(settings.profile_db_path("support")) as conn:
                new_hits = search_fts5(conn, ["замена сертификата"], category="Криптография")
                assert any(h.id == doc_id for h in new_hits)
                old_hits = search_fts5(conn, ["отозвать доверенность"], category="Работа с УКЭП")
                assert not any(h.id == doc_id for h in old_hits)

            # Delete record and confirm 404 on missing doc
            deleted = client.delete(
                f"/api/profiles/support/documents/{doc_id}",
                headers=headers,
            )
            assert deleted.status_code == 200
            assert deleted.json()["deleted"] is True

            assert (
                client.delete(
                    f"/api/profiles/support/documents/{doc_id}",
                    headers=headers,
                ).status_code
                == 404
            )
    finally:
        runner.close()


def test_gzip_static_ui_and_sse_bypass(tmp_path: Path) -> None:
    import gzip

    settings, evals_path = _prepare_api_test_env(tmp_path)
    runner = AgentRunner(settings=settings, llm_client=FakeLLMClient())
    app = create_app(
        settings=settings,
        runner=runner,
        static_dir=Path("static"),
        evals_latest_path=evals_path,
    )
    try:
        with TestClient(app) as client:
            ui = client.get("/", headers={"Accept-Encoding": "gzip"})
            assert ui.status_code == 200
            assert ui.headers.get("content-encoding") == "gzip"
            assert "/static/styles.css" in ui.text
            assert "/static/app.js" in ui.text
            assert "alpine" not in ui.text.lower()
            assert "tailwind" not in ui.text.lower()
            assert "vendor/fonts" not in ui.text

            for asset_path in ["/static/styles.css", "/static/app.js", "/static/admin.js"]:
                asset = client.get(asset_path, headers={"Accept-Encoding": "gzip"})
                assert asset.status_code == 200
                assert asset.headers.get("content-encoding") == "gzip"

            # Mobile DPI safety check: keep every static file <= 12 KB gzipped.
            for p in Path("static").rglob("*"):
                if p.is_file():
                    gz_len = len(gzip.compress(p.read_bytes()))
                    assert gz_len <= 12288, f"{p.as_posix()} gzip size {gz_len} B exceeds 12288 B"

            sse = client.post(
                "/api/chat/stream",
                json={"message": "Сколько дней на возврат?", "profile": "support"},
                headers={"Accept-Encoding": "gzip"},
            )
            assert sse.status_code == 200
            assert sse.headers.get("content-encoding") is None
            assert "event: done" in sse.text
    finally:
        runner.close()


def test_lite_ui_and_diag_routes(tmp_path: Path) -> None:
    import gzip

    settings, evals_path = _prepare_api_test_env(tmp_path)
    runner = AgentRunner(settings=settings, llm_client=FakeLLMClient())
    app = create_app(
        settings=settings,
        runner=runner,
        static_dir=Path("static"),
        evals_latest_path=evals_path,
    )
    try:
        with TestClient(app) as client:
            lite_get = client.get("/lite", headers={"Accept-Encoding": "gzip"})
            assert lite_get.status_code == 200
            assert lite_get.headers.get("content-encoding") == "gzip"
            assert len(gzip.compress(lite_get.text.encode("utf-8"))) < 5000
            assert "<script src=" not in lite_get.text
            assert 'rel="stylesheet"' not in lite_get.text
            assert "FTS5 Agentic · Lite" in lite_get.text

            lite_post = client.post(
                "/lite",
                data={
                    "message": "Сколько дней на возврат?",
                    "profile": "support",
                    "thread_id": "lite-thread-1",
                },
            )
            assert lite_post.status_code == 200
            assert "14 дней" in lite_post.text
            assert 'href="/lite/doc/support/1"' in lite_post.text
            assert 'value="lite-thread-1"' in lite_post.text

            lite_doc = client.get("/lite/doc/support/1")
            assert lite_doc.status_code == 200
            assert "Товар можно вернуть в течение 14 дней" in lite_doc.text

            diag_page = client.get("/lite/diag", headers={"Accept-Encoding": "gzip"})
            assert diag_page.status_code == 200
            assert len(gzip.compress(diag_page.text.encode("utf-8"))) < 4000

            chunk = client.get("/api/diag/chunk?kb=16", headers={"Accept-Encoding": "gzip"})
            assert chunk.status_code == 200
            assert chunk.headers.get("content-encoding") is None
            assert len(chunk.content) == 16 * 1024
    finally:
        runner.close()
