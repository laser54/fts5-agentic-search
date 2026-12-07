"""FastAPI application serving REST endpoints, SSE search trace, and static Web UI."""

from __future__ import annotations

import datetime as dt
import json
import re
import secrets
import tempfile
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile, status
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import Settings, build_llm_extra_headers, get_settings
from app.db import (
    delete_document,
    delete_documents_by_source,
    get_connection,
    get_document_admin,
    get_tg_session,
    init_checkpoints_db,
    init_knowledge_db,
    insert_document,
    list_documents_admin,
    list_sources,
    update_document,
    upsert_tg_session,
)
from app.graph import AgentRunner
from app.importer import SUPPORTED_IMPORT_EXTENSIONS, import_file_to_db
from app.lite_ui import render_lite_diag_page, render_lite_doc_page, render_lite_page
from app.schemas import (
    AdminDocumentItem,
    AdminDocumentListResponse,
    AdminDocumentWriteRequest,
    BatchImportResponse,
    ChatRequest,
    ChatResponse,
    DocumentInput,
    DocumentRecord,
    ImportReport,
    LLMStatusResponse,
    ProfileInfo,
    SkillDocumentResponse,
    SkillGenerateRequest,
    SkillGenerateResponse,
    SkillUpdateRequest,
    SourceFileInfo,
    TgSession,
    TgSessionUpdate,
    TokenUsage,
    TraceEvent,
)
from app.search import get_documents, lemmatize_text
from app.skill_generator import generate_skill_markdown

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
                has_doc_cats = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='document_categories'"
                ).fetchone()
                cat_table = "document_categories" if has_doc_cats is not None else "documents"
                cat_rows = conn.execute(
                    f"SELECT DISTINCT category FROM {cat_table} ORDER BY category ASC"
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


_ADMIN_WINDOW_SEC = 300.0
_ADMIN_MAX_FAILURES = 8
_LLM_STATUS_TTL_SEC = 60.0


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").strip()
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _check_admin_access(
    settings: Settings,
    provided: str | None,
    request: Request | None = None,
    failure_log: dict[str, list[float]] | None = None,
) -> None:
    if not settings.enable_web_upload:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Web knowledge base management is disabled.",
        )
    expected = settings.admin_access_code.strip()
    if not expected:
        return

    now = time.monotonic()
    ip = _client_ip(request) if request is not None else "unknown"
    if failure_log is not None:
        recent = [ts for ts in failure_log.get(ip, []) if now - ts < _ADMIN_WINDOW_SEC]
        failure_log[ip] = recent
        if len(recent) >= _ADMIN_MAX_FAILURES:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Слишком много неверных попыток пароля. Повторите через несколько минут.",
            )

    if not provided or not secrets.compare_digest(provided.strip(), expected):
        if failure_log is not None:
            failure_log.setdefault(ip, []).append(now)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Неверный или отсутствующий пароль администратора (X-Admin-Code).",
        )

    if failure_log is not None and ip in failure_log:
        failure_log.pop(ip, None)


def _is_local_llm(settings: Settings) -> bool:
    host = urlparse(settings.llm_base_url).hostname or ""
    return host in {"localhost", "127.0.0.1", "host.docker.internal"}


def _probe_llm_status(settings: Settings) -> LLMStatusResponse:
    provider = urlparse(settings.llm_base_url).netloc or settings.llm_base_url
    checked_at = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    api_key = settings.llm_api_key.strip()
    base_url = settings.llm_base_url.rstrip("/")

    if not api_key and not _is_local_llm(settings):
        return LLMStatusResponse(
            status="unconfigured",
            model=settings.llm_model,
            provider=provider,
            latency_ms=None,
            detail="LLM_API_KEY не задан в переменных окружения.",
            checked_at=checked_at,
        )

    headers = {
        "Authorization": f"Bearer {api_key or 'ollama'}",
        **build_llm_extra_headers(settings.llm_base_url, f"health-{uuid.uuid4().hex[:12]}"),
    }
    started = time.perf_counter()
    try:
        with httpx.Client(timeout=5.0) as client:
            resp = client.get(f"{base_url}/models", headers=headers)
            if resp.status_code in (404, 405):
                resp = client.post(
                    f"{base_url}/chat/completions",
                    headers=headers,
                    json={
                        "model": settings.llm_model,
                        "messages": [{"role": "user", "content": "ok"}],
                        "max_tokens": 1,
                    },
                )
        latency_ms = round((time.perf_counter() - started) * 1000.0, 1)

        if resp.status_code in (401, 403):
            return LLMStatusResponse(
                status="auth_error",
                model=settings.llm_model,
                provider=provider,
                latency_ms=latency_ms,
                detail=f"Ключ LLM отклонён провайдером (HTTP {resp.status_code}).",
                checked_at=checked_at,
            )

        if 200 <= resp.status_code < 300:
            detail = "Модель активна и готова к работе."
            try:
                payload = resp.json()
                data = payload.get("data") if isinstance(payload, dict) else None
                if isinstance(data, list) and data:
                    model_ids = {
                        str(item.get("id"))
                        for item in data
                        if isinstance(item, dict) and item.get("id")
                    }
                    if model_ids and settings.llm_model not in model_ids:
                        detail = "Шлюз доступен (модель не указана в /models)."
            except Exception:
                pass
            return LLMStatusResponse(
                status="active",
                model=settings.llm_model,
                provider=provider,
                latency_ms=latency_ms,
                detail=detail,
                checked_at=checked_at,
            )

        return LLMStatusResponse(
            status="unreachable",
            model=settings.llm_model,
            provider=provider,
            latency_ms=latency_ms,
            detail=f"Шлюз ответил HTTP {resp.status_code}.",
            checked_at=checked_at,
        )
    except httpx.TimeoutException:
        return LLMStatusResponse(
            status="unreachable",
            model=settings.llm_model,
            provider=provider,
            latency_ms=None,
            detail="Таймаут подключения к LLM-шлюзу (> 5 с).",
            checked_at=checked_at,
        )
    except Exception as exc:
        return LLMStatusResponse(
            status="unreachable",
            model=settings.llm_model,
            provider=provider,
            latency_ms=None,
            detail=f"Ошибка сети: {type(exc).__name__}.",
            checked_at=checked_at,
        )


def _resolve_skill_file_path(settings: Settings, profile: str) -> Path:
    qa_path = settings.skills_dir / f"{profile}-qa" / "SKILL.md"
    plain_path = settings.skills_dir / profile / "SKILL.md"
    if qa_path.exists():
        return qa_path
    if plain_path.exists():
        return plain_path
    return qa_path


SkillGeneratorFn = Callable[[Settings, str, Path, str], tuple[str, int, TokenUsage]]
LLMHealthFn = Callable[[Settings], LLMStatusResponse]


class _SkipSSEGZipMiddleware:
    """Compress responses with gzip except Server-Sent Events streams."""

    def __init__(self, app: ASGIApp, minimum_size: int = 500) -> None:
        self._app = app
        self._gzip = GZipMiddleware(app, minimum_size=minimum_size)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("path") in {
            "/api/chat/stream",
            "/api/diag/chunk",
        }:
            await self._app(scope, receive, send)
            return
        await self._gzip(scope, receive, send)


def create_app(
    settings: Settings | None = None,
    runner: AgentRunner | None = None,
    static_dir: Path | None = None,
    evals_latest_path: Path | None = None,
    skill_generator_fn: SkillGeneratorFn | None = None,
    llm_health_fn: LLMHealthFn | None = None,
) -> FastAPI:
    """Create configured FastAPI instance with REST/SSE routes and static Web UI."""
    app_settings = settings or get_settings()
    resolved_static = static_dir or Path("static")
    resolved_evals = evals_latest_path or Path("evals/results/latest.json")
    owns_runner = runner is None
    admin_failures: dict[str, list[float]] = {}
    llm_cache: dict[str, Any] = {"ts": 0.0, "value": None}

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
    fastapi_app.add_middleware(_SkipSSEGZipMiddleware, minimum_size=500)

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

    @fastapi_app.get("/lite", include_in_schema=False)
    def serve_lite_get(
        profile: str | None = None,
        thread_id: str | None = None,
    ) -> HTMLResponse:
        profiles = _discover_profiles(app_settings)
        active_profile = _validate_profile_name(profile or app_settings.default_profile)
        active_thread = (thread_id or "").strip() or str(uuid.uuid4())
        html_body = render_lite_page(
            profiles=profiles,
            active_profile=active_profile,
            thread_id=active_thread,
            auth_required=bool(app_settings.web_access_code.strip()),
        )
        return HTMLResponse(content=html_body, headers={"Cache-Control": "no-store"})

    @fastapi_app.post("/lite", include_in_schema=False)
    async def serve_lite_post(
        request: Request,
        message: Annotated[str, Form()] = "",
        profile: Annotated[str, Form()] = "",
        thread_id: Annotated[str, Form()] = "",
        access_code: Annotated[str, Form()] = "",
    ) -> HTMLResponse:
        profiles = _discover_profiles(app_settings)
        active_profile = _validate_profile_name(profile or app_settings.default_profile)
        active_thread = thread_id.strip() or str(uuid.uuid4())
        auth_required = bool(app_settings.web_access_code.strip())
        cleaned_msg = message.strip()

        error_text = ""
        response = None
        status_code = 200
        try:
            _check_access_code(app_settings, access_code)
            resolved_prof = _resolve_target_profile(active_profile)
            if not cleaned_msg:
                error_text = "Введите текст вопроса."
            else:
                active_runner: AgentRunner = request.app.state.runner
                response = await run_in_threadpool(
                    active_runner.invoke,
                    cleaned_msg,
                    active_thread,
                    resolved_prof,
                )
        except HTTPException as exc:
            status_code = exc.status_code
            error_text = str(exc.detail)

        html_body = render_lite_page(
            profiles=profiles,
            active_profile=active_profile,
            thread_id=active_thread,
            auth_required=auth_required,
            access_code=access_code,
            query=cleaned_msg,
            response=response,
            error_text=error_text,
        )
        return HTMLResponse(
            content=html_body,
            status_code=status_code,
            headers={"Cache-Control": "no-store"},
        )

    @fastapi_app.get("/lite/doc/{profile}/{doc_id}", include_in_schema=False)
    def serve_lite_doc(profile: str, doc_id: int) -> HTMLResponse:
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
        return HTMLResponse(content=render_lite_doc_page(safe_profile, records[0]))

    @fastapi_app.get("/lite/diag", include_in_schema=False)
    def serve_lite_diag() -> HTMLResponse:
        return HTMLResponse(content=render_lite_diag_page(), headers={"Cache-Control": "no-store"})

    @fastapi_app.get("/api/diag/chunk", include_in_schema=False)
    def serve_diag_chunk(kb: int = 8) -> PlainTextResponse:
        clamped_kb = max(1, min(kb, 64))
        return PlainTextResponse(
            content="A" * (clamped_kb * 1024),
            headers={"Cache-Control": "no-store"},
        )

    @fastapi_app.get("/health")
    def health() -> dict[str, Any]:
        profiles = _discover_profiles(app_settings)
        return {
            "status": "ok",
            "default_profile": app_settings.default_profile,
            "profiles": [p.id for p in profiles],
            "auth_required": bool(app_settings.web_access_code.strip()),
            "admin_auth_required": bool(app_settings.admin_access_code.strip()),
            "web_upload_enabled": bool(app_settings.enable_web_upload),
            "max_upload_mb": app_settings.max_upload_mb,
            "llm_model": app_settings.llm_model,
            "llm_provider": urlparse(app_settings.llm_base_url).netloc or app_settings.llm_base_url,
            "llm_configured": bool(
                app_settings.llm_api_key.strip() or _is_local_llm(app_settings)
            ),
        }

    @fastapi_app.get("/api/llm/status", response_model=LLMStatusResponse)
    async def get_llm_status(refresh: bool = False) -> LLMStatusResponse:
        now = time.monotonic()
        cached_val = llm_cache.get("value")
        if (
            not refresh
            and isinstance(cached_val, LLMStatusResponse)
            and (now - float(llm_cache.get("ts", 0.0))) < _LLM_STATUS_TTL_SEC
        ):
            return cached_val
        probe = llm_health_fn or _probe_llm_status
        result = await run_in_threadpool(probe, app_settings)
        llm_cache["ts"] = time.monotonic()
        llm_cache["value"] = result
        return result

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

    @fastapi_app.post("/api/admin/verify")
    def admin_verify(
        request: Request,
        x_admin_code: str | None = Header(default=None),
    ) -> dict[str, bool]:
        _check_admin_access(app_settings, x_admin_code, request=request, failure_log=admin_failures)
        return {"ok": True}

    @fastapi_app.post("/api/profiles/{profile}/import", response_model=BatchImportResponse)
    async def import_profile_files(
        profile: str,
        request: Request,
        files: Annotated[list[UploadFile], File(...)],
        overwrite: Annotated[bool, Form()] = False,
        default_category: Annotated[str, Form()] = "",
        x_admin_code: str | None = Header(default=None),
    ) -> BatchImportResponse:
        _check_admin_access(app_settings, x_admin_code, request=request, failure_log=admin_failures)
        safe_profile = _validate_profile_name(profile)
        if not files:
            raise HTTPException(status_code=400, detail="No files provided for upload.")

        max_bytes = app_settings.max_upload_mb * 1024 * 1024
        db_path = app_settings.profile_db_path(safe_profile)
        reports: list[ImportReport] = []
        cat_arg = default_category.strip() or None

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)
            for idx, upload in enumerate(files):
                original_name = Path(upload.filename or f"upload_{idx}.txt").name
                suffix = Path(original_name).suffix.lower()
                if suffix not in SUPPORTED_IMPORT_EXTENSIONS:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=(
                            f"Unsupported file format '{original_name}'. "
                            f"Supported: {', '.join(sorted(SUPPORTED_IMPORT_EXTENSIONS))}"
                        ),
                    )
                content = await upload.read()
                if len(content) > max_bytes:
                    raise HTTPException(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail=(
                            f"File '{original_name}' exceeds {app_settings.max_upload_mb} MB limit."
                        ),
                    )
                temp_path = tmp_root / f"{idx:03d}{suffix}"
                temp_path.write_bytes(content)

                # Reset profile database only once on the first file if overwrite=True.
                file_overwrite = bool(overwrite and idx == 0)
                report = await run_in_threadpool(
                    import_file_to_db,
                    temp_path,
                    db_path,
                    overwrite=file_overwrite,
                    default_category=cat_arg,
                    source_name=original_name,
                )
                reports.append(report)

        with get_connection(db_path) as conn:
            total_in_db = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])

        return BatchImportResponse(
            profile=safe_profile,
            total_in_db=total_in_db,
            files=reports,
        )

    @fastapi_app.get("/api/profiles/{profile}/sources", response_model=list[SourceFileInfo])
    def get_profile_sources(
        profile: str,
        request: Request,
        x_admin_code: str | None = Header(default=None),
    ) -> list[SourceFileInfo]:
        _check_admin_access(app_settings, x_admin_code, request=request, failure_log=admin_failures)
        safe_profile = _validate_profile_name(profile)
        db_path = app_settings.profile_db_path(safe_profile)
        if not db_path.exists():
            return []
        with get_connection(db_path) as conn:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='documents'"
            ).fetchone()
            if has_table is None:
                return []
            cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(documents)").fetchall()
            }
            if "source_file" not in cols:
                return []
            return list_sources(conn)

    @fastapi_app.delete("/api/profiles/{profile}/sources")
    def remove_profile_source(
        profile: str,
        source_file: str,
        request: Request,
        x_admin_code: str | None = Header(default=None),
    ) -> dict[str, int]:
        _check_admin_access(app_settings, x_admin_code, request=request, failure_log=admin_failures)
        safe_profile = _validate_profile_name(profile)
        db_path = app_settings.profile_db_path(safe_profile)
        if not db_path.exists():
            raise HTTPException(status_code=404, detail=f"Profile '{safe_profile}' not found.")
        with get_connection(db_path) as conn:
            deleted = delete_documents_by_source(conn, source_file)
            total_in_db = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
        return {"deleted": deleted, "total_in_db": total_in_db}

    @fastapi_app.get("/api/profiles/{profile}/skill", response_model=SkillDocumentResponse)
    def read_profile_skill(
        profile: str,
        request: Request,
        x_admin_code: str | None = Header(default=None),
    ) -> SkillDocumentResponse:
        _check_admin_access(app_settings, x_admin_code, request=request, failure_log=admin_failures)
        safe_profile = _validate_profile_name(profile)
        skill_file = _resolve_skill_file_path(app_settings, safe_profile)
        exists = skill_file.exists()
        content = skill_file.read_text(encoding="utf-8") if exists else ""
        return SkillDocumentResponse(
            profile=safe_profile,
            exists=exists,
            path=str(skill_file.as_posix()),
            content=content,
        )

    @fastapi_app.put("/api/profiles/{profile}/skill", response_model=SkillDocumentResponse)
    def save_profile_skill(
        profile: str,
        payload: SkillUpdateRequest,
        request: Request,
        x_admin_code: str | None = Header(default=None),
    ) -> SkillDocumentResponse:
        _check_admin_access(app_settings, x_admin_code, request=request, failure_log=admin_failures)
        safe_profile = _validate_profile_name(profile)
        skill_file = _resolve_skill_file_path(app_settings, safe_profile)
        resolved_root = app_settings.skills_dir.resolve()
        resolved_target = skill_file.resolve()
        if resolved_root not in resolved_target.parents:
            raise HTTPException(status_code=400, detail="Invalid skill path.")
        skill_file.parent.mkdir(parents=True, exist_ok=True)
        normalized_content = payload.content.rstrip() + "\n"
        skill_file.write_text(normalized_content, encoding="utf-8")
        return SkillDocumentResponse(
            profile=safe_profile,
            exists=True,
            path=str(skill_file.as_posix()),
            content=normalized_content,
        )

    @fastapi_app.post(
        "/api/profiles/{profile}/skill/generate",
        response_model=SkillGenerateResponse,
    )
    async def generate_profile_skill(
        profile: str,
        payload: SkillGenerateRequest,
        request: Request,
        x_admin_code: str | None = Header(default=None),
    ) -> SkillGenerateResponse:
        _check_admin_access(app_settings, x_admin_code, request=request, failure_log=admin_failures)
        safe_profile = _validate_profile_name(profile)
        db_path = app_settings.profile_db_path(safe_profile)
        if not db_path.exists():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Сначала загрузите файлы в профиль '{safe_profile}'.",
            )
        generator = skill_generator_fn or generate_skill_markdown
        try:
            content, sampled_docs, usage = await run_in_threadpool(
                generator,
                app_settings,
                safe_profile,
                db_path,
                payload.user_notes,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return SkillGenerateResponse(
            profile=safe_profile,
            content=content,
            sampled_docs=sampled_docs,
            usage=usage,
        )

    def _to_doc_input(payload: AdminDocumentWriteRequest) -> DocumentInput:
        cleaned_cats = [c.strip() for c in payload.categories if c.strip()]
        cat_str = payload.category.strip() or ", ".join(cleaned_cats) or "general"
        return DocumentInput(
            title=payload.title.strip(),
            body=payload.body.strip(),
            category=cat_str,
            categories=cleaned_cats,
            tags=payload.tags.strip(),
            source_file=payload.source_file.strip() or "manual",
        )

    @fastapi_app.get(
        "/api/profiles/{profile}/documents",
        response_model=AdminDocumentListResponse,
    )
    def list_profile_documents_admin(
        profile: str,
        request: Request,
        q: str = "",
        category: str = "",
        source_file: str = "",
        limit: int = 25,
        offset: int = 0,
        x_admin_code: str | None = Header(default=None),
    ) -> AdminDocumentListResponse:
        _check_admin_access(app_settings, x_admin_code, request=request, failure_log=admin_failures)
        safe_profile = _validate_profile_name(profile)
        clamped_limit = max(1, min(limit, 100))
        clamped_offset = max(0, offset)
        db_path = app_settings.profile_db_path(safe_profile)
        if not db_path.exists():
            return AdminDocumentListResponse(
                profile=safe_profile,
                total=0,
                limit=clamped_limit,
                offset=clamped_offset,
                categories=[],
                items=[],
            )
        init_knowledge_db(db_path)
        with get_connection(db_path) as conn:
            items, total, categories = list_documents_admin(
                conn,
                q=q,
                category=category,
                source_file=source_file,
                limit=clamped_limit,
                offset=clamped_offset,
            )
        return AdminDocumentListResponse(
            profile=safe_profile,
            total=total,
            limit=clamped_limit,
            offset=clamped_offset,
            categories=categories,
            items=items,
        )

    @fastapi_app.post(
        "/api/profiles/{profile}/documents",
        response_model=AdminDocumentItem,
        status_code=status.HTTP_201_CREATED,
    )
    def create_profile_document_admin(
        profile: str,
        payload: AdminDocumentWriteRequest,
        request: Request,
        x_admin_code: str | None = Header(default=None),
    ) -> AdminDocumentItem:
        _check_admin_access(app_settings, x_admin_code, request=request, failure_log=admin_failures)
        safe_profile = _validate_profile_name(profile)
        db_path = app_settings.profile_db_path(safe_profile)
        init_knowledge_db(db_path)
        doc_input = _to_doc_input(payload)
        with get_connection(db_path) as conn:
            doc_id = insert_document(conn, doc_input, lemmatize_text)
            created = get_document_admin(conn, doc_id)
        assert created is not None
        return created

    @fastapi_app.put(
        "/api/profiles/{profile}/documents/{doc_id}",
        response_model=AdminDocumentItem,
    )
    def update_profile_document_admin(
        profile: str,
        doc_id: int,
        payload: AdminDocumentWriteRequest,
        request: Request,
        x_admin_code: str | None = Header(default=None),
    ) -> AdminDocumentItem:
        _check_admin_access(app_settings, x_admin_code, request=request, failure_log=admin_failures)
        safe_profile = _validate_profile_name(profile)
        db_path = app_settings.profile_db_path(safe_profile)
        if not db_path.exists():
            raise HTTPException(status_code=404, detail=f"Profile '{safe_profile}' not found.")
        init_knowledge_db(db_path)
        doc_input = _to_doc_input(payload)
        with get_connection(db_path) as conn:
            updated_ok = update_document(conn, doc_id, doc_input, lemmatize_text)
            if not updated_ok:
                raise HTTPException(
                    status_code=404,
                    detail=f"Document #{doc_id} not found in '{safe_profile}'.",
                )
            item = get_document_admin(conn, doc_id)
        assert item is not None
        return item

    @fastapi_app.delete("/api/profiles/{profile}/documents/{doc_id}")
    def delete_profile_document_admin(
        profile: str,
        doc_id: int,
        request: Request,
        x_admin_code: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_admin_access(app_settings, x_admin_code, request=request, failure_log=admin_failures)
        safe_profile = _validate_profile_name(profile)
        db_path = app_settings.profile_db_path(safe_profile)
        if not db_path.exists():
            raise HTTPException(status_code=404, detail=f"Profile '{safe_profile}' not found.")
        with get_connection(db_path) as conn:
            removed = delete_document(conn, doc_id)
            if not removed:
                raise HTTPException(
                    status_code=404,
                    detail=f"Document #{doc_id} not found in '{safe_profile}'.",
                )
            total_in_db = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
        return {"deleted": True, "id": doc_id, "total_in_db": total_in_db}

    return fastapi_app


app = create_app()
