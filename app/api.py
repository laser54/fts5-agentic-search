"""FastAPI application serving REST endpoints, SSE search trace, and static Web UI."""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request, status
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from app.config import Settings, get_settings
from app.db import (
    get_connection,
    get_tg_session,
    init_checkpoints_db,
    upsert_tg_session,
)
from app.graph import AgentRunner
from app.schemas import (
    ChatRequest,
    ChatResponse,
    DocumentRecord,
    ProfileInfo,
    TgSession,
    TgSessionUpdate,
    TraceEvent,
)
from app.search import get_documents

_PROFILE_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]+$")


def _validate_profile_name(profile: str) -> str:
    if not _PROFILE_NAME_RE.match(profile):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid profile name.",
        )
    return profile


def _extract_skill_title(skills_dir: Path, profile: str) -> tuple[bool, str]:
    for path in (
        skills_dir / f"{profile}-qa" / "SKILL.md",
        skills_dir / profile / "SKILL.md",
    ):
        if path.exists():
            text = path.read_text(encoding="utf-8")
            for line in text.splitlines():
                stripped = line.strip()
                if stripped.startswith("# "):
                    return True, stripped[2:].strip()
            return True, profile
    return False, profile


def _discover_profiles(settings: Settings) -> list[ProfileInfo]:
    if not settings.data_dir.exists():
        return []
    profiles: list[ProfileInfo] = []
    for db_file in sorted(settings.data_dir.glob("*.db")):
        if db_file.name == "checkpoints.db":
            continue
        profile_id = db_file.stem
        has_skill, title = _extract_skill_title(settings.skills_dir, profile_id)
        doc_count = 0
        categories: list[str] = []
        try:
            with get_connection(db_file) as conn:
                has_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='documents'"
                ).fetchone()
                if has_table is None:
                    continue
                doc_count = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
                cat_rows = conn.execute(
                    "SELECT DISTINCT category FROM documents ORDER BY category ASC"
                ).fetchall()
                categories = [str(r["category"]) for r in cat_rows]
        except Exception:
            continue
        profiles.append(
            ProfileInfo(
                id=profile_id,
                title=title,
                doc_count=doc_count,
                has_skill=has_skill,
                categories=categories,
            )
        )
    return profiles


def _format_sse(event: str, payload: dict[str, Any]) -> str:
    data = json.dumps(payload, ensure_ascii=False)
    return f"event: {event}\ndata: {data}\n\n"


def _check_access_code(settings: Settings, provided: str | None) -> None:
    expected = settings.web_access_code.strip()
    if not expected:
        return
    if not provided or not secrets.compare_digest(provided.strip(), expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-Access-Code.",
        )


def create_app(
    settings: Settings | None = None,
    runner: AgentRunner | None = None,
    static_dir: Path | None = None,
    evals_latest_path: Path | None = None,
) -> FastAPI:
    """Create configured FastAPI instance with REST/SSE routes and static Web UI."""
    app_settings = settings or get_settings()
    resolved_static = static_dir or Path("static")
    resolved_evals = evals_latest_path or Path("evals/results/latest.json")
    owns_runner = runner is None

    @asynccontextmanager
    async def lifespan(fastapi_app: FastAPI) -> AsyncIterator[None]:
        init_checkpoints_db(app_settings.checkpoints_db_path)
        active_runner = runner or AgentRunner(settings=app_settings)
        fastapi_app.state.runner = active_runner
        try:
            yield
        finally:
            if owns_runner:
                active_runner.close()

    fastapi_app = FastAPI(
        title="fts5-agentic-search",
        version="0.1.0",
        description="Zero-Infra Agentic Knowledge Base on SQLite FTS5 & LangGraph",
        lifespan=lifespan,
    )

    if resolved_static.exists():
        fastapi_app.mount(
            "/static",
            StaticFiles(directory=resolved_static),
            name="static",
        )

    @fastapi_app.get("/", include_in_schema=False)
    def serve_index() -> FileResponse:
        index_path = resolved_static / "index.html"
        if not index_path.exists():
            raise HTTPException(status_code=404, detail="Web UI index.html not found.")
        return FileResponse(index_path)

    @fastapi_app.get("/health")
    def health() -> dict[str, Any]:
        profiles = _discover_profiles(app_settings)
        return {
            "status": "ok",
            "default_profile": app_settings.default_profile,
            "profiles": [p.id for p in profiles],
            "auth_required": bool(app_settings.web_access_code.strip()),
        }

    @fastapi_app.get("/api/profiles", response_model=list[ProfileInfo])
    def list_profiles() -> list[ProfileInfo]:
        return _discover_profiles(app_settings)

    def _resolve_target_profile(requested: str | None) -> str:
        profile = _validate_profile_name(requested or app_settings.default_profile)
        db_path = app_settings.profile_db_path(profile)
        if not db_path.exists():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Knowledge base profile '{profile}' not found.",
            )
        return profile

    @fastapi_app.post("/api/chat", response_model=ChatResponse)
    async def chat_sync(
        payload: ChatRequest,
        request: Request,
        x_access_code: str | None = Header(default=None),
    ) -> ChatResponse:
        _check_access_code(app_settings, x_access_code)
        profile = _resolve_target_profile(payload.profile)
        active_runner: AgentRunner = request.app.state.runner
        return await run_in_threadpool(
            active_runner.invoke,
            payload.message,
            payload.thread_id,
            profile,
        )

    @fastapi_app.post("/api/chat/stream")
    def chat_stream(
        payload: ChatRequest,
        request: Request,
        x_access_code: str | None = Header(default=None),
    ) -> StreamingResponse:
        _check_access_code(app_settings, x_access_code)
        profile = _resolve_target_profile(payload.profile)
        active_runner: AgentRunner = request.app.state.runner

        def event_generator() -> Iterator[str]:
            try:
                for item in active_runner.stream(
                    payload.message,
                    thread_id=payload.thread_id,
                    profile=profile,
                ):
                    if isinstance(item, TraceEvent):
                        if item.event != "done":
                            yield _format_sse(item.event, item.model_dump())
                    elif isinstance(item, ChatResponse):
                        yield _format_sse("done", item.model_dump())
            except Exception as exc:  # pragma: no cover - defensive SSE error boundary
                yield _format_sse("error", {"detail": str(exc)})

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @fastapi_app.get("/api/documents/{profile}/{doc_id}", response_model=DocumentRecord)
    def get_document_by_id(profile: str, doc_id: int) -> DocumentRecord:
        safe_profile = _validate_profile_name(profile)
        db_path = app_settings.profile_db_path(safe_profile)
        if not db_path.exists():
            raise HTTPException(status_code=404, detail=f"Profile '{safe_profile}' not found.")
        with get_connection(db_path) as conn:
            records = get_documents(conn, [doc_id], max_docs=1)
        if not records:
            raise HTTPException(
                status_code=404,
                detail=f"Document #{doc_id} not found in '{safe_profile}'.",
            )
        return records[0]

    @fastapi_app.get("/api/evals/latest")
    def get_latest_eval() -> JSONResponse:
        if not resolved_evals.exists():
            return JSONResponse(
                {
                    "available": False,
                    "message": (
                        "Отчёт Golden Eval ещё не сформирован. "
                        "Запустите `uv run python -m evals.run`."
                    ),
                }
            )
        data = json.loads(resolved_evals.read_text(encoding="utf-8"))
        if isinstance(data, dict) and "available" not in data:
            data = {"available": True, **data}
        return JSONResponse(data)

    @fastapi_app.get("/api/tg/session/{user_id}", response_model=TgSession)
    def read_tg_session(user_id: int) -> TgSession:
        init_checkpoints_db(app_settings.checkpoints_db_path)
        with get_connection(app_settings.checkpoints_db_path) as conn:
            session = get_tg_session(conn, user_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Telegram session not found.")
        return session

    @fastapi_app.put("/api/tg/session/{user_id}", response_model=TgSession)
    def write_tg_session(user_id: int, payload: TgSessionUpdate) -> TgSession:
        safe_profile = _validate_profile_name(payload.profile)
        init_checkpoints_db(app_settings.checkpoints_db_path)
        with get_connection(app_settings.checkpoints_db_path) as conn:
            return upsert_tg_session(
                conn,
                user_id=user_id,
                active_thread_id=payload.active_thread_id,
                profile=safe_profile,
            )

    return fastapi_app


app = create_app()
