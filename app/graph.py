"""Multi-turn LangGraph orchestration with SqliteSaver, loaded_docs cache, and SKILL.md."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated, Any, Literal, Protocol, TypedDict, TypeVar

from langchain_core.messages import AIMessage, AnyMessage, BaseMessage, HumanMessage
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from openai import BadRequestError, OpenAI
from pydantic import BaseModel

from app.config import Settings, build_llm_extra_headers, get_settings
from app.db import get_connection
from app.schemas import (
    AnswerPayload,
    CandidateDecision,
    CatalogResult,
    ChatResponse,
    RouteDecision,
    SearchHit,
    TokenUsage,
    TraceEvent,
    VerifyDecision,
)
from app.search import get_documents, list_catalog, search_fts5

MAX_SEARCH_STEPS = 3

TModel = TypeVar("TModel", bound=BaseModel)

_SKILL_CACHE: dict[tuple[str, int], str] = {}


class LLMClient(Protocol):
    """Protocol for structured JSON generation used by graph nodes."""

    def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema: type[TModel],
    ) -> tuple[TModel, TokenUsage]:
        """Execute prompt and validate JSON response against Pydantic schema."""


def _strip_json_fences(raw_text: str) -> str:
    text = raw_text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


class OpenAILLMClient:
    """OpenAI-compatible client enforcing JSON schema outputs and token accounting."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client: OpenAI | None = None

    def _get_client(self) -> OpenAI:
        if self._client is None:
            api_key = self._settings.llm_api_key.strip() or "ollama"
            self._client = OpenAI(
                api_key=api_key,
                base_url=self._settings.llm_base_url,
            )
        return self._client

    def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema: type[TModel],
        session_id: str | None = None,
    ) -> tuple[TModel, TokenUsage]:
        client = self._get_client()
        schema_json = json.dumps(schema.model_json_schema(), ensure_ascii=False)
        full_system = (
            f"{system_prompt}\n\n"
            "Верни строго валидный JSON-объект без markdown-оформления, "
            f"соответствующий JSON Schema:\n{schema_json}"
        )
        messages = [
            {"role": "system", "content": full_system},
            {"role": "user", "content": user_prompt},
        ]
        extra_headers = build_llm_extra_headers(
            self._settings.llm_base_url,
            session_id,
        )
        try:
            completion = client.chat.completions.create(
                model=self._settings.llm_model,
                messages=messages,  # type: ignore[arg-type]
                temperature=0.0,
                response_format={"type": "json_object"},
                extra_headers=extra_headers or None,
            )
        except BadRequestError:
            # Some OpenAI-compatible gateways reject response_format=json_object.
            completion = client.chat.completions.create(
                model=self._settings.llm_model,
                messages=messages,  # type: ignore[arg-type]
                temperature=0.0,
                extra_headers=extra_headers or None,
            )

        content = completion.choices[0].message.content or "{}"
        parsed = schema.model_validate_json(_strip_json_fences(content))
        raw_usage = completion.usage
        usage = TokenUsage(
            prompt_tokens=int(getattr(raw_usage, "prompt_tokens", 0) or 0),
            completion_tokens=int(getattr(raw_usage, "completion_tokens", 0) or 0),
            total_tokens=int(getattr(raw_usage, "total_tokens", 0) or 0),
        )
        return parsed, usage


def _complete_json[TResp: BaseModel](
    llm_client: LLMClient,
    system_prompt: str,
    user_prompt: str,
    schema: type[TResp],
    session_id: str | None = None,
) -> tuple[TResp, TokenUsage]:
    if isinstance(llm_client, OpenAILLMClient):
        return llm_client.complete_json(
            system_prompt,
            user_prompt,
            schema,
            session_id=session_id,
        )
    return llm_client.complete_json(system_prompt, user_prompt, schema)


def _compact_skill_for_selection(skill_text: str, max_chars: int = 1800) -> str:
    """Keep header and category/routing overview for lightweight candidate selection."""
    if len(skill_text) <= max_chars:
        return skill_text
    cut = skill_text.rfind("\n", 0, max_chars)
    return skill_text[: cut if cut > max_chars // 2 else max_chars].rstrip()


def _merge_cat_and_global_hits(
    cat_hits: list[SearchHit],
    global_hits: list[SearchHit],
    limit: int = 10,
) -> list[SearchHit]:
    merged_by_id = {hit.id: hit for hit in global_hits}
    for hit in cat_hits:
        merged_by_id[hit.id] = hit.model_copy(update={"score": round(hit.score - 0.015, 6)})
    return sorted(
        merged_by_id.values(),
        key=lambda h: (0 if h.match_source == "fts5" else 1, h.score, h.id),
    )[:limit]


def _search_with_soft_category(
    conn: sqlite3.Connection,
    queries: list[str],
    target_category: str | None,
) -> list[SearchHit]:
    if target_category is None:
        return search_fts5(conn, queries, category=None, limit=10)
    cat_hits = search_fts5(conn, queries, category=target_category, limit=6)
    global_hits = search_fts5(conn, queries, category=None, limit=8)
    return _merge_cat_and_global_hits(cat_hits, global_hits, limit=10)


def load_skill_text(skills_dir: Path, profile: str) -> str:
    """Load SKILL.md for profile (<profile>-qa/SKILL.md or <profile>/SKILL.md) with mtime cache."""
    candidates = [
        skills_dir / f"{profile}-qa" / "SKILL.md",
        skills_dir / profile / "SKILL.md",
    ]
    for path in candidates:
        if path.exists():
            mtime_ns = path.stat().st_mtime_ns
            cache_key = (str(path.resolve()), mtime_ns)
            cached = _SKILL_CACHE.get(cache_key)
            if cached is not None:
                return cached
            content = path.read_text(encoding="utf-8")
            _SKILL_CACHE[cache_key] = content
            return content
    return ""


def _normalize_loaded_docs(raw: dict[Any, Any] | None) -> dict[int, dict[str, Any]]:
    """Convert checkpoint-deserialized dict keys back to int doc_ids."""
    if not raw:
        return {}
    return {int(k): dict(v) for k, v in raw.items()}


def _normalize_query_key(query: str) -> str:
    return " ".join(query.strip().casefold().split())


def _latest_user_message(messages: list[BaseMessage]) -> str:
    for msg in reversed(messages):
        if isinstance(msg, HumanMessage):
            return str(msg.content)
    return str(messages[-1].content) if messages else ""


def _format_history(messages: list[BaseMessage], limit: int = 8) -> str:
    recent = messages[-limit:]
    lines: list[str] = []
    for msg in recent:
        role = "Пользователь" if isinstance(msg, HumanMessage) else "Ассистент"
        lines.append(f"{role}: {msg.content}")
    return "\n".join(lines)


def _format_loaded_docs(loaded_docs: dict[int, dict[str, Any]]) -> str:
    if not loaded_docs:
        return "(пусто)"
    blocks: list[str] = []
    for doc_id in sorted(loaded_docs):
        doc = loaded_docs[doc_id]
        blocks.append(
            f"[#{doc_id}] ({doc.get('category', 'general')}) {doc.get('title', '')}\n"
            f"Теги: {doc.get('tags', '')}\n"
            f"Текст:\n{doc.get('body', '')}"
        )
    return "\n\n---\n\n".join(blocks)


def _format_catalog(catalog: CatalogResult) -> str:
    if catalog.mode == "categories":
        lines = [
            f"- {c.category}: {c.doc_count} док. (примеры: {', '.join(c.sample_titles[:3])})"
            for c in catalog.categories
        ]
        return "Категории базы знаний:\n" + ("\n".join(lines) if lines else "(пусто)")

    lines = [
        f"- [#{d.id}] {d.title} (tags: {d.tags})"
        for d in catalog.documents[:100]
    ]
    header = f"Документы категории '{catalog.category}' (показано {len(lines)}):"
    return header + "\n" + ("\n".join(lines) if lines else "(пусто)")


def _merge_usage(current: dict[str, int] | None, delta: TokenUsage) -> dict[str, int]:
    base = current or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    return {
        "prompt_tokens": int(base.get("prompt_tokens", 0)) + delta.prompt_tokens,
        "completion_tokens": int(base.get("completion_tokens", 0)) + delta.completion_tokens,
        "total_tokens": int(base.get("total_tokens", 0)) + delta.total_tokens,
    }


def _append_trace(
    trace: list[dict[str, Any]] | None,
    event: Literal["step", "search", "read_docs", "done", "error"],
    node: str,
    detail: str,
    step: int = 0,
    data: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    items = list(trace or [])
    items.append(
        TraceEvent(
            event=event,
            node=node,
            detail=detail,
            step=step,
            data=data or {},
        ).model_dump()
    )
    return items


class AgentState(TypedDict, total=False):
    """Persistent multi-turn LangGraph state saved in SqliteSaver."""

    messages: Annotated[list[AnyMessage], add_messages]
    thread_id: str
    profile: str
    skill_instructions: str
    loaded_docs: dict[int, dict[str, Any]]
    tried_queries: list[str]
    step_count: int
    from_cache: bool
    standalone_query: str
    planned_queries: list[str]
    target_category: str | None
    use_catalog: bool
    catalog_snapshot: str
    candidates: list[dict[str, Any]]
    latest_candidate_ids: list[int]
    selected_doc_ids: list[int]
    status: Literal["SEARCHING", "ANSWER", "NOT_FOUND"]
    answer: str
    citations: list[int]
    conflict_note: str | None
    trace: list[dict[str, Any]]
    usage: dict[str, int]


def _build_graph(
    settings: Settings,
    llm_client: LLMClient,
    checkpointer: SqliteSaver,
):
    """Compile the multi-turn agentic search StateGraph."""

    def node_load_skill(state: AgentState) -> dict[str, Any]:
        profile = state.get("profile") or settings.default_profile
        skill_text = load_skill_text(settings.skills_dir, profile)
        loaded_docs = _normalize_loaded_docs(state.get("loaded_docs"))
        trace = _append_trace(
            [],
            "step",
            "load_skill",
            f"Загружен профиль '{profile}' (кэш: {len(loaded_docs)} док.)",
            step=0,
            data={"profile": profile, "cached_docs": len(loaded_docs)},
        )
        return {
            "profile": profile,
            "skill_instructions": skill_text,
            "loaded_docs": loaded_docs,
            "tried_queries": [],
            "step_count": 0,
            "from_cache": False,
            "standalone_query": "",
            "planned_queries": [],
            "target_category": None,
            "use_catalog": False,
            "catalog_snapshot": "",
            "candidates": [],
            "latest_candidate_ids": [],
            "selected_doc_ids": [],
            "status": "SEARCHING",
            "answer": "",
            "citations": [],
            "conflict_note": None,
            "trace": trace,
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }

    def node_route_and_rewrite(state: AgentState) -> dict[str, Any]:
        messages = list(state.get("messages") or [])
        loaded_docs = _normalize_loaded_docs(state.get("loaded_docs"))
        tried_queries = list(state.get("tried_queries") or [])
        skill_text = state.get("skill_instructions") or ""
        user_query = _latest_user_message(messages)

        system_prompt = (
            "Ты маршрутизатор агентного поиска по базе знаний.\n"
            "1) Если в уже открытых документах (loaded_docs) есть ПОЛНЫЙ и точный ответ "
            "на текущий вопрос пользователя (включая все числа, сроки и исключения), "
            "поставь can_answer_from_cache=true.\n"
            "2) Иначе сформулируй самостоятельный запрос standalone_query с учётом истории "
            "диалога и разбей его на 2–3 коротких точечных запроса planned_queries на языке "
            "базы знаний, используя доменные правила.\n\n"
            f"Инструкция профиля (SKILL.md):\n{skill_text}"
        )
        user_prompt = (
            f"История диалога:\n{_format_history(messages)}\n\n"
            f"Текущее сообщение: {user_query}\n\n"
            f"Уже выполненные ранее запросы: {tried_queries}\n\n"
            f"Уже загруженные документы (loaded_docs):\n{_format_loaded_docs(loaded_docs)}"
        )
        decision, token_usage = _complete_json(
            llm_client,
            system_prompt,
            user_prompt,
            RouteDecision,
            session_id=state.get("thread_id"),
        )
        usage = _merge_usage(state.get("usage"), token_usage)

        if decision.can_answer_from_cache and loaded_docs:
            trace = _append_trace(
                state.get("trace"),
                "step",
                "route_and_rewrite",
                "Достаточно данных в кэше loaded_docs — пропускаю новый поиск",
                step=0,
                data={"from_cache": True},
            )
            return {
                "from_cache": True,
                "standalone_query": decision.standalone_query or user_query,
                "trace": trace,
                "usage": usage,
            }

        planned = [q.strip() for q in decision.planned_queries if q.strip()][:3]
        if not planned and not decision.use_catalog:
            planned = [decision.standalone_query.strip() or user_query]

        trace = _append_trace(
            state.get("trace"),
            "step",
            "route_and_rewrite",
            f"Спланировано {len(planned)} запросов для поиска",
            step=0,
            data={"queries": planned, "use_catalog": decision.use_catalog},
        )
        return {
            "from_cache": False,
            "standalone_query": decision.standalone_query or user_query,
            "planned_queries": planned,
            "target_category": decision.target_category,
            "use_catalog": decision.use_catalog,
            "trace": trace,
            "usage": usage,
        }

    def node_execute_search(state: AgentState) -> dict[str, Any]:
        profile = state.get("profile") or settings.default_profile
        db_path = settings.profile_db_path(profile)
        step_count = int(state.get("step_count") or 0) + 1
        tried_queries = list(state.get("tried_queries") or [])
        tried_keys = {_normalize_query_key(q) for q in tried_queries}

        planned = list(state.get("planned_queries") or [])
        new_queries: list[str] = []
        for q in planned:
            key = _normalize_query_key(q)
            if key and key not in tried_keys:
                tried_keys.add(key)
                tried_queries.append(q.strip())
                new_queries.append(q.strip())
            if len(new_queries) >= 3:
                break

        use_catalog = bool(state.get("use_catalog"))
        target_category = state.get("target_category")
        catalog_snapshot = state.get("catalog_snapshot") or ""
        candidates_by_id: dict[int, dict[str, Any]] = {
            int(c["id"]): dict(c) for c in (state.get("candidates") or [])
        }
        hits_count = 0
        latest_ids: list[int] = []

        raw_user_query = _latest_user_message(list(state.get("messages") or [])).strip()
        raw_key = _normalize_query_key(raw_user_query)

        with get_connection(db_path) as conn:
            if new_queries and not use_catalog:
                hits = _search_with_soft_category(conn, new_queries, target_category)
                if (
                    hits
                    and step_count == 1
                    and raw_key
                    and raw_key not in {_normalize_query_key(q) for q in new_queries}
                ):
                    hits = _search_with_soft_category(
                        conn,
                        [*new_queries, raw_user_query],
                        target_category,
                    )

                hits_count = len(hits)
                latest_ids = [hit.id for hit in hits]
                for hit in hits:
                    candidates_by_id[hit.id] = hit.model_dump()

            if use_catalog or (hits_count == 0 and not catalog_snapshot):
                catalog = list_catalog(conn, category=target_category)
                if catalog.mode == "documents" and not catalog.documents:
                    catalog = list_catalog(conn, category=None)
                catalog_snapshot = _format_catalog(catalog)

        merged_candidates = list(candidates_by_id.values())
        detail = (
            f"Шаг {step_count}/{MAX_SEARCH_STEPS}: "
            f"запросы={new_queries or ['list_catalog']}, найдено={hits_count}"
        )
        trace = _append_trace(
            state.get("trace"),
            "search",
            "execute_search",
            detail,
            step=step_count,
            data={
                "queries": new_queries,
                "hits": hits_count,
                "used_catalog": bool(catalog_snapshot),
            },
        )
        return {
            "step_count": step_count,
            "tried_queries": tried_queries,
            "candidates": merged_candidates,
            "latest_candidate_ids": latest_ids,
            "catalog_snapshot": catalog_snapshot,
            "use_catalog": False,
            "trace": trace,
        }

    def node_evaluate_candidates(state: AgentState) -> dict[str, Any]:
        step_count = int(state.get("step_count") or 0)
        candidates = list(state.get("candidates") or [])
        latest_ids = list(state.get("latest_candidate_ids") or [])
        catalog_snapshot = state.get("catalog_snapshot") or ""
        tried_queries = list(state.get("tried_queries") or [])
        loaded_docs = _normalize_loaded_docs(state.get("loaded_docs"))
        standalone = state.get("standalone_query") or _latest_user_message(
            list(state.get("messages") or [])
        )
        skill_text = _compact_skill_for_selection(state.get("skill_instructions") or "")

        if not candidates and not catalog_snapshot:
            if step_count >= MAX_SEARCH_STEPS:
                return {"selected_doc_ids": [], "status": "NOT_FOUND"}
            return {
                "selected_doc_ids": [],
                "planned_queries": [],
                "use_catalog": True,
                "status": "SEARCHING",
            }

        cand_by_id = {int(c["id"]): c for c in candidates}
        ordered_candidates: list[dict[str, Any]] = []
        seen_cand_ids: set[int] = set()
        for doc_id in latest_ids:
            cand = cand_by_id.get(doc_id)
            if cand is not None and doc_id not in loaded_docs and doc_id not in seen_cand_ids:
                seen_cand_ids.add(doc_id)
                ordered_candidates.append(cand)
        for cand in sorted(candidates, key=lambda item: float(item.get("score", 0.0))):
            doc_id = int(cand["id"])
            if doc_id not in loaded_docs and doc_id not in seen_cand_ids:
                seen_cand_ids.add(doc_id)
                ordered_candidates.append(cand)
        if not ordered_candidates:
            ordered_candidates = candidates

        cand_lines = [
            f"- [#{c['id']}] ({c.get('category', '')}, {c.get('match_source', '')}) "
            f"{c.get('title', '')}: {c.get('snippet', '')}"
            for c in ordered_candidates[:15]
        ]
        system_prompt = (
            "Ты выбираешь наиболее релевантные документы по сниппетам или каталогу.\n"
            "- Выбери action='read_docs' и 1–3 doc_id в selected_doc_ids, если среди кандидатов "
            "или каталога есть потенциально подходящие документы.\n"
            "- Выбери action='refine_search' и предложи 2–3 новых запроса next_queries "
            "(не повторяя tried_queries) или use_catalog=true, если кандидаты нерелевантны.\n"
            "- Выбери action='not_found', если очевидно, что темы нет в базе знаний.\n\n"
            f"Инструкция профиля:\n{skill_text}"
        )
        user_prompt = (
            f"Запрос пользователя: {standalone}\n"
            f"Текущий шаг: {step_count}/{MAX_SEARCH_STEPS}\n"
            f"Уже проверенные запросы: {tried_queries}\n"
            f"Уже загружены в кэш: {sorted(loaded_docs)}\n\n"
            "Кандидаты:\n"
            + ("\n".join(cand_lines) if cand_lines else "(кандидатов нет)")
            + (f"\n\n{catalog_snapshot}" if catalog_snapshot else "")
        )
        decision, token_usage = _complete_json(
            llm_client,
            system_prompt,
            user_prompt,
            CandidateDecision,
            session_id=state.get("thread_id"),
        )
        usage = _merge_usage(state.get("usage"), token_usage)

        if decision.action == "read_docs":
            selected = [int(doc_id) for doc_id in decision.selected_doc_ids][:3]
            if not selected and candidates:
                selected = [int(candidates[0]["id"])]
            if selected:
                return {
                    "selected_doc_ids": selected,
                    "usage": usage,
                }

        if decision.action == "refine_search" and step_count < MAX_SEARCH_STEPS:
            next_q = [q.strip() for q in decision.next_queries if q.strip()][:3]
            trace = _append_trace(
                state.get("trace"),
                "step",
                "evaluate_candidates",
                f"Кандидаты не подошли, уточняю поиск ({len(next_q)} запросов)",
                step=step_count,
                data={"next_queries": next_q, "use_catalog": decision.use_catalog},
            )
            return {
                "selected_doc_ids": [],
                "planned_queries": next_q,
                "use_catalog": decision.use_catalog,
                "target_category": decision.target_category,
                "status": "SEARCHING",
                "trace": trace,
                "usage": usage,
            }

        return {
            "selected_doc_ids": [],
            "status": "NOT_FOUND",
            "usage": usage,
        }

    def node_read_and_verify(state: AgentState) -> dict[str, Any]:
        profile = state.get("profile") or settings.default_profile
        db_path = settings.profile_db_path(profile)
        step_count = int(state.get("step_count") or 0)
        selected_ids = [int(i) for i in (state.get("selected_doc_ids") or [])][:3]
        loaded_docs = _normalize_loaded_docs(state.get("loaded_docs"))
        tried_queries = list(state.get("tried_queries") or [])
        skill_text = state.get("skill_instructions") or ""
        standalone = state.get("standalone_query") or _latest_user_message(
            list(state.get("messages") or [])
        )

        missing_ids = [doc_id for doc_id in selected_ids if doc_id not in loaded_docs]
        newly_loaded: list[int] = []
        if missing_ids:
            with get_connection(db_path) as conn:
                records = get_documents(conn, missing_ids, max_docs=3)
            for rec in records:
                loaded_docs[rec.id] = rec.model_dump()
                newly_loaded.append(rec.id)

        trace = _append_trace(
            state.get("trace"),
            "read_docs",
            "read_and_verify",
            f"Прочитано полных документов: {newly_loaded or selected_ids}",
            step=step_count,
            data={"doc_ids": selected_ids, "newly_loaded": newly_loaded},
        )

        if not loaded_docs:
            return {
                "loaded_docs": loaded_docs,
                "selected_doc_ids": [],
                "status": "NOT_FOUND",
                "trace": trace,
            }

        system_prompt = (
            "Ты верификатор полноты и непротиворечивости ответа по базе знаний.\n"
            "Проверь числовые пороги, сроки, исключения, отрицания и конфликты "
            "между документами.\n"
            "- Если данных достаточно для точного ответа: поставь sufficient=true, "
            "status='ANSWER', укажи citations=[doc_ids], conflict_note (если есть) "
            "и СРАЗУ сформируй готовый точный ответ пользователю в поле answer, "
            "опираясь ИСКЛЮЧИТЕЛЬНО на тексты из loaded_docs со ссылками [#doc_id].\n"
            "- Если данных недостаточно: поставь sufficient=false, answer='', при возможности "
            "уточнить поиск укажи next_queries или use_catalog=true; иначе status='NOT_FOUND'.\n\n"
            f"Инструкция профиля:\n{skill_text}"
        )
        user_prompt = (
            f"Запрос пользователя: {standalone}\n"
            f"Текущий шаг: {step_count}/{MAX_SEARCH_STEPS}\n"
            f"Проверенные запросы: {tried_queries}\n\n"
            f"Доступные полные документы (loaded_docs):\n{_format_loaded_docs(loaded_docs)}"
        )
        decision, token_usage = _complete_json(
            llm_client,
            system_prompt,
            user_prompt,
            VerifyDecision,
            session_id=state.get("thread_id"),
        )
        usage = _merge_usage(state.get("usage"), token_usage)

        seen_cites: set[int] = set()
        valid_citations: list[int] = []
        for raw_id in decision.citations:
            doc_id = int(raw_id)
            if doc_id in loaded_docs and doc_id not in seen_cites:
                seen_cites.add(doc_id)
                valid_citations.append(doc_id)

        if decision.sufficient and decision.status == "ANSWER":
            answer_text = decision.answer.strip()
            if answer_text:
                if not valid_citations:
                    valid_citations = sorted(loaded_docs)
                done_trace = _append_trace(
                    trace,
                    "done",
                    "read_and_verify",
                    f"Сформирован ответ со ссылками {valid_citations}",
                    step=step_count,
                    data={"status": "ANSWER", "citations": valid_citations},
                )
                return {
                    "loaded_docs": loaded_docs,
                    "selected_doc_ids": [],
                    "status": "ANSWER",
                    "answer": answer_text,
                    "citations": valid_citations,
                    "conflict_note": decision.conflict_note,
                    "messages": [AIMessage(content=answer_text)],
                    "trace": done_trace,
                    "usage": usage,
                }
            return {
                "loaded_docs": loaded_docs,
                "selected_doc_ids": [],
                "status": "ANSWER",
                "citations": valid_citations,
                "conflict_note": decision.conflict_note,
                "trace": trace,
                "usage": usage,
            }

        if step_count < MAX_SEARCH_STEPS:
            next_q = [q.strip() for q in decision.next_queries if q.strip()][:3]
            return {
                "loaded_docs": loaded_docs,
                "selected_doc_ids": [],
                "planned_queries": next_q,
                "use_catalog": decision.use_catalog or not next_q,
                "target_category": decision.target_category,
                "status": "SEARCHING",
                "trace": trace,
                "usage": usage,
            }

        return {
            "loaded_docs": loaded_docs,
            "selected_doc_ids": [],
            "status": "NOT_FOUND",
            "trace": trace,
            "usage": usage,
        }

    def node_generate_answer(state: AgentState) -> dict[str, Any]:
        messages = list(state.get("messages") or [])
        loaded_docs = _normalize_loaded_docs(state.get("loaded_docs"))
        skill_text = state.get("skill_instructions") or ""
        conflict_note = state.get("conflict_note")
        step_count = int(state.get("step_count") or 0)
        standalone = state.get("standalone_query") or _latest_user_message(messages)

        system_prompt = (
            "Ты отвечаешь пользователю ИСКЛЮЧИТЕЛЬНО на основании текстов документов "
            "из loaded_docs. Запрещено додумывать правила, числа, сроки или исключения.\n"
            "Обязательно указывай ссылки на использованные документы в формате [#doc_id] "
            "и верни их целочисленные ID в citations.\n"
            "Если задан conflict_note или документы противоречат друг другу — явно отрази "
            "оба условия в ответе и заполни conflict_note.\n\n"
            f"Инструкция профиля:\n{skill_text}"
        )
        user_prompt = (
            f"История диалога:\n{_format_history(messages)}\n\n"
            f"Вопрос пользователя: {standalone}\n"
            f"Предварительная заметка о конфликте: {conflict_note or 'нет'}\n\n"
            f"Полные тексты loaded_docs:\n{_format_loaded_docs(loaded_docs)}"
        )
        payload, token_usage = _complete_json(
            llm_client,
            system_prompt,
            user_prompt,
            AnswerPayload,
            session_id=state.get("thread_id"),
        )
        usage = _merge_usage(state.get("usage"), token_usage)

        # Strip hallucinated doc_ids that were never loaded into loaded_docs.
        seen_cites: set[int] = set()
        valid_citations: list[int] = []
        for raw_id in payload.citations:
            doc_id = int(raw_id)
            if doc_id in loaded_docs and doc_id not in seen_cites:
                seen_cites.add(doc_id)
                valid_citations.append(doc_id)
        if not valid_citations:
            for raw_id in state.get("citations") or []:
                doc_id = int(raw_id)
                if doc_id in loaded_docs and doc_id not in seen_cites:
                    seen_cites.add(doc_id)
                    valid_citations.append(doc_id)

        final_conflict = payload.conflict_note or conflict_note
        trace = _append_trace(
            state.get("trace"),
            "done",
            "generate_answer",
            f"Сформирован ответ со ссылками {valid_citations}",
            step=step_count,
            data={"status": "ANSWER", "citations": valid_citations},
        )
        return {
            "status": "ANSWER",
            "answer": payload.answer,
            "citations": valid_citations,
            "conflict_note": final_conflict,
            "messages": [AIMessage(content=payload.answer)],
            "trace": trace,
            "usage": usage,
        }

    def node_not_found(state: AgentState) -> dict[str, Any]:
        tried_queries = list(state.get("tried_queries") or [])
        step_count = int(state.get("step_count") or 0)
        profile = state.get("profile") or settings.default_profile
        queries_text = ", ".join(f'"{q}"' for q in tried_queries) if tried_queries else "—"
        answer = (
            f"В базе знаний профиля '{profile}' не найдено подтверждённого ответа на этот запрос.\n"
            f"Проверенные поисковые запросы: {queries_text}."
        )
        trace = _append_trace(
            state.get("trace"),
            "done",
            "not_found",
            "Ответ не найден в базе знаний (NOT_FOUND)",
            step=step_count,
            data={"status": "NOT_FOUND", "tried_queries": tried_queries},
        )
        return {
            "status": "NOT_FOUND",
            "answer": answer,
            "citations": [],
            "conflict_note": None,
            "messages": [AIMessage(content=answer)],
            "trace": trace,
        }

    def route_after_rewrite(state: AgentState) -> Literal["generate_answer", "execute_search"]:
        if state.get("from_cache"):
            return "generate_answer"
        return "execute_search"

    def route_after_candidates(
        state: AgentState,
    ) -> Literal["read_and_verify", "execute_search", "not_found"]:
        if state.get("selected_doc_ids"):
            return "read_and_verify"
        if (
            state.get("status") != "NOT_FOUND"
            and int(state.get("step_count") or 0) < MAX_SEARCH_STEPS
        ):
            return "execute_search"
        return "not_found"

    def route_after_verify(
        state: AgentState,
    ) -> Literal["done", "generate_answer", "execute_search", "not_found"]:
        if state.get("status") == "ANSWER":
            if str(state.get("answer") or "").strip():
                return "done"
            return "generate_answer"
        if int(state.get("step_count") or 0) < MAX_SEARCH_STEPS:
            return "execute_search"
        return "not_found"

    builder = StateGraph(AgentState)
    builder.add_node("load_skill", node_load_skill)
    builder.add_node("route_and_rewrite", node_route_and_rewrite)
    builder.add_node("execute_search", node_execute_search)
    builder.add_node("evaluate_candidates", node_evaluate_candidates)
    builder.add_node("read_and_verify", node_read_and_verify)
    builder.add_node("generate_answer", node_generate_answer)
    builder.add_node("not_found", node_not_found)

    builder.add_edge(START, "load_skill")
    builder.add_edge("load_skill", "route_and_rewrite")
    builder.add_conditional_edges(
        "route_and_rewrite",
        route_after_rewrite,
        {
            "generate_answer": "generate_answer",
            "execute_search": "execute_search",
        },
    )
    builder.add_edge("execute_search", "evaluate_candidates")
    builder.add_conditional_edges(
        "evaluate_candidates",
        route_after_candidates,
        {
            "read_and_verify": "read_and_verify",
            "execute_search": "execute_search",
            "not_found": "not_found",
        },
    )
    builder.add_conditional_edges(
        "read_and_verify",
        route_after_verify,
        {
            "done": END,
            "generate_answer": "generate_answer",
            "execute_search": "execute_search",
            "not_found": "not_found",
        },
    )
    builder.add_edge("generate_answer", END)
    builder.add_edge("not_found", END)

    return builder.compile(checkpointer=checkpointer)


class AgentRunner:
    """Lifecycle wrapper around compiled LangGraph StateGraph and SqliteSaver."""

    def __init__(
        self,
        settings: Settings | None = None,
        llm_client: LLMClient | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.llm_client: LLMClient = llm_client or OpenAILLMClient(self.settings)

        cp_path = self.settings.checkpoints_db_path
        cp_path.parent.mkdir(parents=True, exist_ok=True)
        self._cp_conn = sqlite3.connect(cp_path, check_same_thread=False)
        self._cp_conn.execute("PRAGMA journal_mode = WAL;")
        self._cp_conn.execute("PRAGMA busy_timeout = 5000;")

        self._checkpointer = SqliteSaver(self._cp_conn)
        self._checkpointer.setup()
        self._graph = _build_graph(self.settings, self.llm_client, self._checkpointer)

    def close(self) -> None:
        """Close the underlying SqliteSaver SQLite connection."""
        self._cp_conn.close()

    def __enter__(self) -> AgentRunner:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _build_response(
        self,
        state: dict[str, Any],
        thread_id: str,
        profile: str,
        latency_ms: float,
    ) -> ChatResponse:
        loaded_docs = _normalize_loaded_docs(state.get("loaded_docs"))
        raw_usage = state.get("usage") or {}
        raw_trace = state.get("trace") or []
        raw_status = state.get("status")
        final_status: Literal["ANSWER", "NOT_FOUND"] = (
            "ANSWER" if raw_status == "ANSWER" else "NOT_FOUND"
        )
        return ChatResponse(
            thread_id=thread_id,
            profile=profile,
            status=final_status,
            answer=str(state.get("answer") or ""),
            citations=[int(i) for i in (state.get("citations") or [])],
            conflict_note=state.get("conflict_note"),
            tried_queries=list(state.get("tried_queries") or []),
            loaded_doc_ids=sorted(loaded_docs),
            from_cache=bool(state.get("from_cache")),
            step_count=int(state.get("step_count") or 0),
            latency_ms=round(latency_ms, 2),
            usage=TokenUsage(
                prompt_tokens=int(raw_usage.get("prompt_tokens", 0)),
                completion_tokens=int(raw_usage.get("completion_tokens", 0)),
                total_tokens=int(raw_usage.get("total_tokens", 0)),
            ),
            trace=[TraceEvent.model_validate(item) for item in raw_trace],
        )

    def invoke(
        self,
        message: str,
        thread_id: str | None = None,
        profile: str | None = None,
    ) -> ChatResponse:
        """Run one conversational turn synchronously and return ChatResponse."""
        active_thread = thread_id or str(uuid.uuid4())
        active_profile = profile or self.settings.default_profile
        config = {"configurable": {"thread_id": active_thread}}

        t0 = time.perf_counter()
        final_state = self._graph.invoke(
            {
                "messages": [HumanMessage(content=message)],
                "profile": active_profile,
                "thread_id": active_thread,
            },
            config=config,  # type: ignore[arg-type]
        )
        latency_ms = (time.perf_counter() - t0) * 1000.0
        return self._build_response(dict(final_state), active_thread, active_profile, latency_ms)

    def stream(
        self,
        message: str,
        thread_id: str | None = None,
        profile: str | None = None,
    ) -> Iterator[TraceEvent | ChatResponse]:
        """Yield live TraceEvent items per graph node update, ending with ChatResponse."""
        active_thread = thread_id or str(uuid.uuid4())
        active_profile = profile or self.settings.default_profile
        config = {"configurable": {"thread_id": active_thread}}

        t0 = time.perf_counter()
        emitted = 0
        for chunk in self._graph.stream(
            {
                "messages": [HumanMessage(content=message)],
                "profile": active_profile,
                "thread_id": active_thread,
            },
            config=config,  # type: ignore[arg-type]
            stream_mode="updates",
        ):
            for node_update in chunk.values():
                if isinstance(node_update, dict) and "trace" in node_update:
                    node_trace = node_update["trace"]
                    if len(node_trace) > emitted:
                        for item in node_trace[emitted:]:
                            yield TraceEvent.model_validate(item)
                        emitted = len(node_trace)
                    elif node_trace and emitted == 0:
                        for item in node_trace:
                            yield TraceEvent.model_validate(item)
                        emitted = len(node_trace)

        snapshot = self._graph.get_state(config)  # type: ignore[arg-type]
        latency_ms = (time.perf_counter() - t0) * 1000.0
        yield self._build_response(
            dict(snapshot.values),
            active_thread,
            active_profile,
            latency_ms,
        )
