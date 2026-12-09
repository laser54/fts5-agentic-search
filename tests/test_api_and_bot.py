"""Tests for FastAPI REST/SSE endpoints, static Web UI serving, and Telegram bot helpers."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TypeVar

from aiogram.enums import ButtonStyle
from aiogram.exceptions import TelegramBadRequest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.api import create_app
from app.bot import (
    _answer_inline_keyboard,
    _main_keyboard,
    build_router,
    format_document_html,
    format_draft_html,
    format_final_message,
    format_status_text,
    is_public_allowlist,
    markdown_to_telegram_html,
    parse_allowlist,
    split_telegram_html,
)
from app.config import Settings
from app.db import get_connection, init_knowledge_db, insert_documents_bulk
from app.graph import AgentRunner
from app.schemas import (
    AnswerPayload,
    CandidateDecision,
    ChatResponse,
    DocumentInput,
    DocumentRecord,
    LLMStatusResponse,
    ProfileInfo,
    RouteDecision,
    TgSession,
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
            assert "agenticSearchApp" in index_res.text
            assert "/docs/" in index_res.text
            assert "https://github.com/laser54/fts5-agentic-search" in index_res.text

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
    assert is_public_allowlist("*") is True
    assert is_public_allowlist("public") is True
    assert is_public_allowlist("") is False
    assert is_public_allowlist("123") is False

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
    assert "Источники:" in answer_msg
    assert "#1" in answer_msg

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

    # HTML escaping and Markdown conversion
    html_out = markdown_to_telegram_html("Срок **14 дней** <script>alert(1)</script> [#1]\n- пункт")
    assert "<b>14 дней</b>" in html_out
    assert "&lt;script&gt;" in html_out
    assert "<code>[#1]</code>" in html_out
    assert "• пункт" in html_out

    # Streaming draft and document card formatting
    draft_html = format_draft_html("sadd", ["Шаг 1/3: ищу «РКПД»"])
    assert "<code>sadd</code>" in draft_html
    assert "Шаг 1/3" in draft_html

    doc_html = format_document_html(
        "support",
        DocumentRecord(
            id=1,
            title="Возврат <товара>",
            category="returns",
            tags="возврат",
            body="Текст регламента & детали",
            updated_at="2026-12-01",
        ),
    )
    assert "Документ #1" in doc_html
    assert "&lt;товара&gt;" in doc_html
    assert "&amp;" in doc_html
    assert "<blockquote expandable>" in doc_html

    # Styled keyboards (Bot API 9.5 ButtonStyle)
    reply_kb = _main_keyboard()
    assert reply_kb.keyboard[0][0].style == ButtonStyle.PRIMARY

    inline_kb = _answer_inline_keyboard(
        ChatResponse(
            thread_id="t3",
            profile="support",
            status="ANSWER",
            answer="OK [#1]",
            citations=[1, 2],
        )
    )
    assert inline_kb.inline_keyboard[0][0].callback_data == "doc:support:1"
    assert inline_kb.inline_keyboard[-1][0].style == ButtonStyle.PRIMARY

    chunks = split_telegram_html("Первая строка\n\nВторая строка", max_len=16)
    assert len(chunks) == 2


def test_bot_router_streaming_drafts_typing_and_doc_callback(tmp_path: Path) -> None:
    settings, _ = _prepare_api_test_env(tmp_path)
    settings.telegram_allowlist = "777"

    class _FakeBot:
        def __init__(self, *, fail_draft: bool = False) -> None:
            self.id = 123456
            self.fail_draft = fail_draft
            self.actions: list[str] = []
            self.drafts: list[dict[str, Any]] = []

        async def send_chat_action(self, chat_id: int, action: str, **_kw: Any) -> bool:
            self.actions.append(f"{chat_id}:{action}")
            return True

        async def send_message_draft(
            self,
            chat_id: int,
            draft_id: int,
            text: str,
            parse_mode: str | None = None,
            **_kw: Any,
        ) -> bool:
            if self.fail_draft:
                raise TelegramBadRequest(method=None, message="draft unsupported")  # type: ignore[arg-type]
            self.drafts.append(
                {
                    "chat_id": chat_id,
                    "draft_id": draft_id,
                    "text": text,
                    "parse_mode": parse_mode,
                }
            )
            return True

    class _FakeStatusMessage:
        def __init__(self, text: str) -> None:
            self.text = text
            self.edits: list[dict[str, Any]] = []

        async def edit_text(self, text: str, **kwargs: Any) -> None:
            self.text = text
            self.edits.append({"text": text, **kwargs})

    class _FakeMessage:
        def __init__(self, uid: int, text: str, bot: _FakeBot) -> None:
            self.from_user = SimpleNamespace(id=uid)
            self.chat = SimpleNamespace(id=uid)
            self.message_id = 42
            self.text = text
            self.bot = bot
            self.replies: list[dict[str, Any]] = []

        async def answer(self, text: str, **kwargs: Any) -> _FakeStatusMessage:
            msg = _FakeStatusMessage(text)
            self.replies.append({"text": text, "msg": msg, **kwargs})
            return msg

    class _FakeCallback:
        def __init__(self, uid: int, data: str, bot: _FakeBot) -> None:
            self.from_user = SimpleNamespace(id=uid)
            self.data = data
            self.message = _FakeMessage(uid, "", bot)
            self.answers: list[tuple[str | None, bool]] = []

        async def answer(self, text: str | None = None, show_alert: bool = False) -> None:
            self.answers.append((text, show_alert))

    class _FakeApi:
        async def get_session(self, _uid: int) -> TgSession:
            return TgSession(
                user_id=777,
                active_thread_id="tg-thread-1",
                profile="support",
                updated_at="2026-12-07T00:00:00Z",
            )

        async def upsert_session(
            self,
            user_id: int,
            active_thread_id: str,
            profile: str,
        ) -> TgSession:
            return TgSession(
                user_id=user_id,
                active_thread_id=active_thread_id,
                profile=profile,
                updated_at="2026-12-07T00:00:00Z",
            )

        async def get_profiles(self) -> list[ProfileInfo]:
            return [ProfileInfo(id="support", title="Support QA", doc_count=1, has_skill=True)]

        async def get_document(self, _profile: str, doc_id: int) -> DocumentRecord | None:
            if doc_id != 1:
                return None
            return DocumentRecord(
                id=1,
                title="Возврат товара",
                category="returns_refunds",
                tags="возврат",
                body="Товар можно вернуть в течение 14 дней.",
                updated_at="2026-12-07",
            )

        async def stream_chat(self, **_kw: Any):
            await asyncio.sleep(0.02)
            yield (
                "search",
                {"node": "execute_search", "step": 1, "data": {"queries": ["возврат"]}},
            )
            yield ("read_docs", {"node": "read_and_verify", "step": 1, "data": {"doc_ids": [1]}})
            yield (
                "done",
                ChatResponse(
                    thread_id="tg-thread-1",
                    profile="support",
                    status="ANSWER",
                    answer="Возврат возможен в течение 14 дней [#1].",
                    citations=[1],
                    step_count=1,
                    latency_ms=120.0,
                ).model_dump(),
            )

    router = build_router(settings, _FakeApi())  # type: ignore[arg-type]
    msg_handler = next(
        h.callback
        for h in router.message.handlers
        if h.callback.__name__ == "handle_question"
    )
    doc_handler = next(
        h.callback
        for h in router.callback_query.handlers
        if h.callback.__name__ == "on_document_requested"
    )

    async def _scenario() -> None:
        # 1. Unauthorized user receives their numeric ID
        bot_ok = _FakeBot()
        denied_msg = _FakeMessage(999, "привет", bot_ok)
        await msg_handler(denied_msg)
        assert "999" in denied_msg.replies[0]["text"]

        # 2. Authorized user gets typing + send_message_draft streaming + final HTML answer
        ok_msg = _FakeMessage(777, "Сколько дней на возврат?", bot_ok)
        await msg_handler(ok_msg)
        assert any("typing" in act for act in bot_ok.actions)
        assert len(bot_ok.drafts) >= 1
        final_reply = ok_msg.replies[-1]
        assert "14 дней" in final_reply["text"]
        assert final_reply["reply_markup"].inline_keyboard[0][0].callback_data == "doc:support:1"

        # 3. Document callback fetches and sends source card
        cb = _FakeCallback(777, "doc:support:1", bot_ok)
        await doc_handler(cb)
        assert "Товар можно вернуть в течение 14 дней" in cb.message.replies[0]["text"]

        # 4. Graceful fallback to edit_text when send_message_draft is rejected
        bot_fb = _FakeBot(fail_draft=True)
        fb_msg = _FakeMessage(777, "Сколько дней на возврат?", bot_fb)
        await msg_handler(fb_msg)
        assert len(fb_msg.replies) == 1
        status_obj = fb_msg.replies[0]["msg"]
        assert any("14 дней" in edit["text"] for edit in status_obj.edits)

        # 5. Public allowlist ('*') grants access to arbitrary user IDs
        pub_settings = settings.model_copy(update={"telegram_allowlist": "*"})
        pub_router = build_router(pub_settings, _FakeApi())  # type: ignore[arg-type]
        pub_handler = next(
            h.callback
            for h in pub_router.message.handlers
            if h.callback.__name__ == "handle_question"
        )
        pub_bot = _FakeBot()
        pub_msg = _FakeMessage(999, "Сколько дней на возврат?", pub_bot)
        await pub_handler(pub_msg)
        assert "14 дней" in pub_msg.replies[-1]["text"]

    asyncio.run(_scenario())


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
    settings, evals_path = _prepare_api_test_env(tmp_path)
    runner = AgentRunner(settings=settings, llm_client=FakeLLMClient())
    docs_site = tmp_path / "docs_site"
    docs_site.mkdir(parents=True, exist_ok=True)
    (docs_site / "index.html").write_text(
        "<!doctype html><html><body><h1>Docs Portal</h1></body></html>",
        encoding="utf-8",
    )
    app = create_app(
        settings=settings,
        runner=runner,
        static_dir=Path("static"),
        evals_latest_path=evals_path,
        docs_site_dir=docs_site,
    )
    try:
        with TestClient(app) as client:
            ui = client.get("/", headers={"Accept-Encoding": "gzip"})
            assert ui.status_code == 200
            assert ui.headers.get("content-encoding") == "gzip"
            assert "/static/vendor/alpine.min.js" in ui.text
            assert "/static/vendor/tailwindcss.js" in ui.text
            assert "/docs/" in ui.text
            assert "https://github.com/laser54/fts5-agentic-search" in ui.text

            css = client.get(
                "/static/styles.css",
                headers={"Accept-Encoding": "gzip"},
            )
            assert css.status_code == 200
            assert css.headers.get("content-encoding") == "gzip"

            docs_page = client.get("/docs/")
            assert docs_page.status_code == 200
            assert "Docs Portal" in docs_page.text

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


def test_docs_fallback_503_when_site_not_built(tmp_path: Path) -> None:
    settings, evals_path = _prepare_api_test_env(tmp_path)
    runner = AgentRunner(settings=settings, llm_client=FakeLLMClient())
    app = create_app(
        settings=settings,
        runner=runner,
        static_dir=Path("static"),
        evals_latest_path=evals_path,
        docs_site_dir=tmp_path / "missing_docs_site",
    )
    try:
        with TestClient(app) as client:
            docs_page = client.get("/docs/")
            assert docs_page.status_code == 503
            assert "/api/docs" in docs_page.text
            swagger = client.get("/api/docs")
            assert swagger.status_code == 200
    finally:
        runner.close()


def test_favicon_and_admin_session_logs(tmp_path: Path) -> None:
    settings, evals_path = _prepare_api_test_env(tmp_path)
    settings.admin_access_code = "secret-admin"
    runner = AgentRunner(settings=settings, llm_client=FakeLLMClient())
    app = create_app(
        settings=settings,
        runner=runner,
        static_dir=Path("static"),
        evals_latest_path=evals_path,
    )
    try:
        with TestClient(app) as client:
            fav = client.get("/favicon.ico")
            assert fav.status_code == 200
            assert "<svg" in fav.text

            fav_static = client.get("/static/favicon.svg")
            assert fav_static.status_code == 200
            assert "<svg" in fav_static.text

            # Chat via REST (web) and SSE (telegram) should both be logged
            web_resp = client.post(
                "/api/chat",
                json={
                    "message": "Сколько дней на возврат товара?",
                    "thread_id": "web-thread-1",
                    "profile": "support",
                },
            )
            assert web_resp.status_code == 200

            tg_resp = client.post(
                "/api/chat/stream",
                json={
                    "message": "Уточнение по возврату",
                    "thread_id": "tg-999-1",
                    "profile": "support",
                },
                headers={
                    "X-Client-Channel": "telegram",
                    "X-Client-User": "tg:999 (@tester)",
                },
            )
            assert tg_resp.status_code == 200
            assert "event: done" in tg_resp.text

            # Admin endpoints require X-Admin-Code
            unauth = client.get("/api/admin/sessions")
            assert unauth.status_code == 401

            headers = {"X-Admin-Code": "secret-admin"}
            listed = client.get("/api/admin/sessions", headers=headers)
            assert listed.status_code == 200
            data = listed.json()
            assert data["total"] == 2
            assert data["total_turns"] == 2
            assert data["profiles"] == ["support"]
            assert [item["thread_id"] for item in data["items"]] == [
                "tg-999-1",
                "web-thread-1",
            ]

            tg_only = client.get("/api/admin/sessions?channel=telegram", headers=headers)
            assert tg_only.status_code == 200
            assert tg_only.json()["total"] == 1
            assert tg_only.json()["items"][0]["client_id"] == "tg:999 (@tester)"

            search_q = client.get("/api/admin/sessions?q=Сколько", headers=headers)
            assert search_q.status_code == 200
            assert search_q.json()["total"] == 1
            assert search_q.json()["items"][0]["thread_id"] == "web-thread-1"

            detail = client.get("/api/admin/sessions/web-thread-1", headers=headers)
            assert detail.status_code == 200
            detail_json = detail.json()
            assert detail_json["channel"] == "web"
            assert len(detail_json["turns"]) == 1
            assert detail_json["turns"][0]["user_message"] == "Сколько дней на возврат товара?"
            assert detail_json["turns"][0]["citations"] == [1]

            missing = client.get("/api/admin/sessions/nonexistent", headers=headers)
            assert missing.status_code == 404
    finally:
        runner.close()
