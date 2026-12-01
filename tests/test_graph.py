"""Tests for multi-turn LangGraph orchestration, SqliteSaver, loaded_docs cache, and budget."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TypeVar

from pydantic import BaseModel

from app.config import Settings, build_llm_extra_headers
from app.db import get_connection, init_knowledge_db, insert_documents_bulk
from app.graph import AgentRunner, OpenAILLMClient
from app.schemas import (
    AnswerPayload,
    CandidateDecision,
    ChatResponse,
    DocumentInput,
    RouteDecision,
    TokenUsage,
    TraceEvent,
    VerifyDecision,
)
from app.search import lemmatize_text

TModel = TypeVar("TModel", bound=BaseModel)


class FakeLLMClient:
    """Deterministic scripted LLMClient keyed by output Pydantic schema."""

    def __init__(
        self,
        handler: Callable[[str, str, type[BaseModel]], BaseModel],
    ) -> None:
        self._handler = handler
        self.calls: list[str] = []

    def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema: type[TModel],
    ) -> tuple[TModel, TokenUsage]:
        self.calls.append(schema.__name__)
        result = self._handler(system_prompt, user_prompt, schema)
        assert isinstance(result, schema)
        return result, TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15)


def _setup_env(tmp_path: Path) -> Settings:
    data_dir = tmp_path / "data"
    skills_dir = tmp_path / "skills"
    skill_dir = skills_dir / "support-qa"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "# Support QA\nПереводи разговорный сленг в термины регламентов.\n",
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
                    tags="возврат, 14 дней, физлица",
                    body=(
                        "Физическое лицо может вернуть товар в течение 14 дней. "
                        "При сроке более 14 дней стандартный возврат не оформляется."
                    ),
                    category="returns_refunds",
                ),
                DocumentInput(
                    title="Правила возврата для юридических лиц",
                    tags="юридическое лицо, возврат B2B",
                    body=(
                        "Для юридических лиц правило 14 дней не действует. "
                        "Возврат возможен только при браке или по соглашению сторон."
                    ),
                    category="b2b_legal",
                ),
                DocumentInput(
                    title="Особый порядок возврата при потере упаковки",
                    tags="упаковка, компенсация",
                    body="Без оригинальной коробки возможна компенсация 10 процентов.",
                    category="returns_refunds",
                ),
            ],
            lemmatize_text,
        )

    return Settings(
        _env_file=None,
        data_dir=data_dir,
        skills_dir=skills_dir,
        default_profile="support",
    )


def test_single_turn_search_and_answer_with_citations(tmp_path: Path) -> None:
    settings = _setup_env(tmp_path)

    def handler(_sys: str, _usr: str, schema: type[BaseModel]) -> BaseModel:
        if schema is RouteDecision:
            return RouteDecision(
                can_answer_from_cache=False,
                standalone_query="Срок возврата товара для физлиц",
                planned_queries=["возврат товара 14 дней"],
            )
        if schema is CandidateDecision:
            return CandidateDecision(action="read_docs", selected_doc_ids=[1])
        if schema is VerifyDecision:
            return VerifyDecision(sufficient=True, status="ANSWER", citations=[1])
        return AnswerPayload(
            answer="Возврат для физлиц возможен в течение 14 дней [#1].",
            citations=[1],
        )

    with AgentRunner(settings=settings, llm_client=FakeLLMClient(handler)) as runner:
        resp = runner.invoke("Сколько дней есть на возврат товара?", thread_id="t-1")

    assert resp.status == "ANSWER"
    assert resp.citations == [1]
    assert resp.loaded_doc_ids == [1]
    assert resp.step_count == 1
    assert resp.from_cache is False
    assert resp.tried_queries == ["возврат товара 14 дней"]
    assert resp.usage.total_tokens == 60
    assert any(ev.event == "search" for ev in resp.trace)
    assert any(ev.event == "read_docs" for ev in resp.trace)


def test_multi_turn_followup_uses_loaded_docs_cache(tmp_path: Path) -> None:
    settings = _setup_env(tmp_path)
    llm = FakeLLMClient(
        lambda _sys, usr, schema: (
            RouteDecision(
                can_answer_from_cache="loaded_docs" in usr and "[#1]" in usr,
                standalone_query="Что если прошло больше 14 дней?",
                planned_queries=["возврат товара 14 дней"],
            )
            if schema is RouteDecision
            else CandidateDecision(action="read_docs", selected_doc_ids=[1])
            if schema is CandidateDecision
            else VerifyDecision(sufficient=True, status="ANSWER", citations=[1])
            if schema is VerifyDecision
            else AnswerPayload(
                answer="Ответ с учётом текста [#1].",
                citations=[1],
            )
        )
    )

    with AgentRunner(settings=settings, llm_client=llm) as runner:
        first = runner.invoke("Как вернуть товар?", thread_id="multi-1")
        assert first.step_count == 1
        assert first.from_cache is False

        events = list(runner.stream("А если прошло уже 20 дней?", thread_id="multi-1"))

    second = events[-1]
    assert isinstance(second, ChatResponse)
    assert all(isinstance(ev, TraceEvent) for ev in events[:-1])
    assert second.status == "ANSWER"
    assert second.from_cache is True
    assert second.step_count == 0
    assert second.loaded_doc_ids == [1]
    assert second.citations == [1]


def test_new_thread_id_resets_context(tmp_path: Path) -> None:
    settings = _setup_env(tmp_path)
    seen_cached: list[bool] = []

    def handler(_sys: str, usr: str, schema: type[BaseModel]) -> BaseModel:
        if schema is RouteDecision:
            has_cache = "[#1]" in usr
            seen_cached.append(has_cache)
            return RouteDecision(
                can_answer_from_cache=False,
                standalone_query="возврат",
                planned_queries=["возврат товара"],
            )
        if schema is CandidateDecision:
            return CandidateDecision(action="read_docs", selected_doc_ids=[1])
        if schema is VerifyDecision:
            return VerifyDecision(sufficient=True, status="ANSWER", citations=[1])
        return AnswerPayload(answer="Ок [#1].", citations=[1])

    with AgentRunner(settings=settings, llm_client=FakeLLMClient(handler)) as runner:
        runner.invoke("Вопрос 1", thread_id="thread-a")
        runner.invoke("Вопрос 2", thread_id="thread-b")

    assert seen_cached == [False, False]


def test_step_budget_limit_and_honest_not_found(tmp_path: Path) -> None:
    settings = _setup_env(tmp_path)
    step_queries = [
        ["несуществующий запрос 1", "несуществующий запрос 1"],
        ["несуществующий запрос 2"],
        ["несуществующий запрос 3"],
        ["лишний запрос 4"],
    ]
    call_idx = {"route": 0, "cand": 0}

    def handler(_sys: str, _usr: str, schema: type[BaseModel]) -> BaseModel:
        if schema is RouteDecision:
            q = step_queries[call_idx["route"]]
            call_idx["route"] += 1
            return RouteDecision(standalone_query="дроны", planned_queries=q)
        if schema is CandidateDecision:
            call_idx["cand"] += 1
            next_q = step_queries[min(call_idx["cand"], len(step_queries) - 1)]
            return CandidateDecision(action="refine_search", next_queries=next_q)
        raise AssertionError(f"Unexpected schema call: {schema}")

    with AgentRunner(settings=settings, llm_client=FakeLLMClient(handler)) as runner:
        resp = runner.invoke("Страхование дронов?", thread_id="nf-1")

    assert resp.status == "NOT_FOUND"
    assert resp.step_count == 3
    assert resp.citations == []
    assert resp.tried_queries == [
        "несуществующий запрос 1",
        "несуществующий запрос 2",
        "несуществующий запрос 3",
    ]
    assert "NOT_FOUND" in resp.trace[-1].detail


def test_catalog_fallback_when_fts5_misses(tmp_path: Path) -> None:
    settings = _setup_env(tmp_path)
    saw_catalog_in_candidates = {"value": False}

    def handler(_sys: str, usr: str, schema: type[BaseModel]) -> BaseModel:
        if schema is RouteDecision:
            return RouteDecision(
                standalone_query="условия для организаций",
                planned_queries=["qzxwvp123"],
            )
        if schema is CandidateDecision:
            if "Категории базы знаний" in usr and not saw_catalog_in_candidates["value"]:
                saw_catalog_in_candidates["value"] = True
                return CandidateDecision(
                    action="refine_search",
                    use_catalog=True,
                    target_category="b2b_legal",
                )
            if "[#2]" in usr:
                return CandidateDecision(action="read_docs", selected_doc_ids=[2])
            return CandidateDecision(action="not_found")
        if schema is VerifyDecision:
            return VerifyDecision(sufficient=True, status="ANSWER", citations=[2])
        return AnswerPayload(
            answer="Для юридических лиц правило 14 дней не действует [#2].",
            citations=[2],
        )

    with AgentRunner(settings=settings, llm_client=FakeLLMClient(handler)) as runner:
        resp = runner.invoke("А для юриков сколько дней?", thread_id="cat-1")

    assert saw_catalog_in_candidates["value"] is True
    assert resp.status == "ANSWER"
    assert resp.citations == [2]
    assert resp.step_count == 2


def test_conflict_note_and_hallucinated_citation_filtering(tmp_path: Path) -> None:
    settings = _setup_env(tmp_path)

    def handler(_sys: str, _usr: str, schema: type[BaseModel]) -> BaseModel:
        if schema is RouteDecision:
            return RouteDecision(
                standalone_query="Сравнение возврата для физлиц и юрлиц",
                planned_queries=["возврат"],
            )
        if schema is CandidateDecision:
            return CandidateDecision(action="read_docs", selected_doc_ids=[1, 2])
        if schema is VerifyDecision:
            return VerifyDecision(
                sufficient=True,
                status="ANSWER",
                citations=[1, 2, 99999],
                conflict_note="Для физлиц 14 дней [#1], для юрлиц правило не действует [#2].",
            )
        return AnswerPayload(
            answer="Условия различаются для физлиц [#1] и юрлиц [#2].",
            citations=[1, 2, 99999],
            conflict_note="Для физлиц 14 дней [#1], для юрлиц правило не действует [#2].",
        )

    with AgentRunner(settings=settings, llm_client=FakeLLMClient(handler)) as runner:
        resp = runner.invoke("В чём разница возврата?", thread_id="conf-1")

    assert resp.status == "ANSWER"
    assert resp.citations == [1, 2]
    assert 99999 not in resp.citations
    assert resp.conflict_note is not None
    assert "[#1]" in resp.conflict_note


def test_build_llm_extra_headers_for_opencode_and_others() -> None:
    assert build_llm_extra_headers("https://opencode.ai/zen/go/v1", "conv-42") == {
        "x-opencode-session": "conv-42"
    }
    generated = build_llm_extra_headers("https://api.opencode.ai/v1")
    assert generated["x-opencode-session"].startswith("fts5-")
    assert len(generated["x-opencode-session"]) > 10

    assert build_llm_extra_headers("https://api.openai.com/v1", "conv-42") == {}
    assert build_llm_extra_headers("http://localhost:11434/v1", "conv-42") == {}


def test_openai_client_forwards_opencode_session_header() -> None:
    captured: list[dict[str, Any]] = []

    class FakeCompletions:
        def create(self, **kwargs: Any) -> Any:
            captured.append(kwargs)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content='{"standalone_query": "тест", "planned_queries": ["тест"]}'
                        )
                    )
                ],
                usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            )

    opencode_settings = Settings(
        llm_api_key="test-key",
        llm_base_url="https://opencode.ai/zen/go/v1",
        llm_model="deepseek-v4.1-flash",
    )
    client = OpenAILLMClient(opencode_settings)
    client._client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))  # type: ignore[assignment]

    client.complete_json("sys", "usr", RouteDecision, session_id="thread-abc")
    assert captured[-1]["extra_headers"] == {"x-opencode-session": "thread-abc"}

    openai_settings = Settings(
        llm_api_key="test-key",
        llm_base_url="https://api.openai.com/v1",
        llm_model="gpt-4o-mini",
    )
    other_client = OpenAILLMClient(openai_settings)
    other_client._client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))  # type: ignore[assignment]

    other_client.complete_json("sys", "usr", RouteDecision, session_id="thread-abc")
    assert captured[-1]["extra_headers"] is None


def test_agent_runner_passes_thread_id_across_invoke_and_stream(tmp_path: Path) -> None:
    settings = _setup_env(tmp_path)
    opencode_settings = Settings(
        _env_file=None,
        data_dir=settings.data_dir,
        skills_dir=settings.skills_dir,
        default_profile=settings.default_profile,
        llm_api_key="test-key",
        llm_base_url="https://opencode.ai/zen/go/v1",
        llm_model="deepseek-v4.1-flash",
    )
    observed_headers: list[dict[str, str] | None] = []

    class FakeCompletions:
        def create(self, **kwargs: Any) -> Any:
            observed_headers.append(kwargs.get("extra_headers"))
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=(
                                '{"can_answer_from_cache": false, '
                                '"standalone_query": "возврат", "planned_queries": ["возврат"]}'
                            )
                        )
                        if len(observed_headers) % 3 == 1
                        else SimpleNamespace(
                            content='{"action": "read_docs", "selected_doc_ids": [1]}'
                        )
                        if len(observed_headers) % 3 == 2
                        else SimpleNamespace(
                            content=(
                                '{"sufficient": true, "status": "ANSWER", '
                                '"answer": "Срок 14 дней [#1].", "citations": [1]}'
                            )
                        )
                    )
                ],
                usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            )

    llm_client = OpenAILLMClient(opencode_settings)
    llm_client._client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))  # type: ignore[assignment]

    with AgentRunner(settings=opencode_settings, llm_client=llm_client) as runner:
        invoke_resp = runner.invoke("Сколько дней на возврат?", thread_id="sess-invoke-1")
        stream_events = list(runner.stream("Сколько дней на возврат?", thread_id="sess-stream-2"))

    assert invoke_resp.status == "ANSWER"
    assert isinstance(stream_events[-1], ChatResponse)
    assert stream_events[-1].status == "ANSWER"
    assert {"x-opencode-session": "sess-invoke-1"} in observed_headers
    assert {"x-opencode-session": "sess-stream-2"} in observed_headers


def test_verify_fast_path_skips_generate_answer(tmp_path: Path) -> None:
    settings = _setup_env(tmp_path)

    def handler(_sys: str, _usr: str, schema: type[BaseModel]) -> BaseModel:
        if schema is RouteDecision:
            return RouteDecision(standalone_query="возврат", planned_queries=["возврат товара"])
        if schema is CandidateDecision:
            return CandidateDecision(action="read_docs", selected_doc_ids=[1])
        if schema is VerifyDecision:
            return VerifyDecision(
                sufficient=True,
                status="ANSWER",
                answer="Возврат возможен в течение 14 дней [#1].",
                citations=[1, 999],
            )
        raise AssertionError("generate_answer should be skipped when VerifyDecision has answer")

    llm = FakeLLMClient(handler)
    with AgentRunner(settings=settings, llm_client=llm) as runner:
        resp = runner.invoke("Как вернуть товар?", thread_id="fast-1")

    assert resp.status == "ANSWER"
    assert resp.answer == "Возврат возможен в течение 14 дней [#1]."
    assert resp.citations == [1]
    assert llm.calls == ["RouteDecision", "CandidateDecision", "VerifyDecision"]


def test_soft_category_merge_finds_doc_in_other_category(tmp_path: Path) -> None:
    settings = _setup_env(tmp_path)

    def handler(_sys: str, usr: str, schema: type[BaseModel]) -> BaseModel:
        if schema is RouteDecision:
            return RouteDecision(
                standalone_query="возврат для юридических лиц",
                planned_queries=["юридических лиц"],
                target_category="returns_refunds",
            )
        if schema is CandidateDecision:
            assert "[#2]" in usr
            return CandidateDecision(action="read_docs", selected_doc_ids=[2])
        if schema is VerifyDecision:
            return VerifyDecision(
                sufficient=True,
                status="ANSWER",
                answer="Для юрлиц 14 дней не действует [#2].",
                citations=[2],
            )
        raise AssertionError("Unexpected call")

    with AgentRunner(settings=settings, llm_client=FakeLLMClient(handler)) as runner:
        resp = runner.invoke("Возврат для юрлиц?", thread_id="soft-cat-1")

    assert resp.status == "ANSWER"
    assert resp.citations == [2]


def test_step_prioritizes_fresh_candidates_above_limit(tmp_path: Path) -> None:
    settings = _setup_env(tmp_path)
    db_path = settings.profile_db_path("support")
    with get_connection(db_path) as conn:
        extra_docs = [
            DocumentInput(
                id=100 + i,
                title=f"Общий регламент возврата #{i}",
                tags="общий, возврат",
                body=f"Подробный текст общего регламента номер {i}.",
                category="general",
            )
            for i in range(15)
        ] + [
            DocumentInput(
                id=200,
                title="Журнал аудита удалений карточек",
                tags="аудит, журнал, удаление",
                body="Узнать, кто удалил карточку, можно в отчёте аудита.",
                category="audit",
            )
        ]
        insert_documents_bulk(conn, extra_docs, lemmatize_text)

    seen_prompts: list[str] = []

    def handler(_sys: str, usr: str, schema: type[BaseModel]) -> BaseModel:
        if schema is RouteDecision:
            return RouteDecision(
                standalone_query="общий регламент",
                planned_queries=["общий регламент"],
            )
        if schema is CandidateDecision:
            seen_prompts.append(usr)
            if len(seen_prompts) == 1:
                return CandidateDecision(
                    action="refine_search",
                    next_queries=["кто удалил карточку аудит"],
                )
            assert "[#200]" in usr
            return CandidateDecision(action="read_docs", selected_doc_ids=[200])
        if schema is VerifyDecision:
            return VerifyDecision(
                sufficient=True,
                status="ANSWER",
                answer="Смотреть в отчёте аудита [#200].",
                citations=[200],
            )
        raise AssertionError("Unexpected call")

    with AgentRunner(settings=settings, llm_client=FakeLLMClient(handler)) as runner:
        resp = runner.invoke("Покажи регламент", thread_id="fresh-1")

    assert resp.status == "ANSWER"
    assert resp.citations == [200]


