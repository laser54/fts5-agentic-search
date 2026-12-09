"""Pydantic v2 contracts shared across db, search, graph, API, and evals."""

from typing import Any, Literal

from pydantic import BaseModel, Field


class DocumentInput(BaseModel):
    """Input payload for inserting or updating a knowledge base document."""

    id: int | None = Field(default=None, ge=1)
    title: str = Field(min_length=1)
    body: str = Field(min_length=1)
    category: str = Field(default="general", min_length=1)
    categories: list[str] = Field(default_factory=list)
    tags: str = Field(default="")
    source_file: str = Field(default="")
    updated_at: str | None = Field(default=None)


class DocumentRecord(BaseModel):
    """Full stored document returned by get_documents."""

    id: int
    title: str
    tags: str
    body: str
    category: str
    source_file: str = ""
    updated_at: str


class SearchHit(BaseModel):
    """Compact search candidate returned by search_fts5 without full body."""

    id: int
    title: str
    category: str
    score: float
    snippet: str
    match_source: Literal["fts5", "trigram"]


class CategorySummary(BaseModel):
    """Overview of a single category returned by list_catalog(category=None)."""

    category: str
    doc_count: int
    sample_titles: list[str] = Field(default_factory=list)


class CatalogItem(BaseModel):
    """Document header item returned by list_catalog(category=...)."""

    id: int
    title: str
    tags: str
    category: str


class CatalogResult(BaseModel):
    """Response of list_catalog tool in category-overview or document-list mode."""

    mode: Literal["categories", "documents"]
    category: str | None = None
    categories: list[CategorySummary] = Field(default_factory=list)
    documents: list[CatalogItem] = Field(default_factory=list)


class TgSession(BaseModel):
    """Active Telegram user session mapped to a LangGraph thread_id and KB profile."""

    user_id: int
    active_thread_id: str
    profile: str
    updated_at: str


class ImportReport(BaseModel):
    """Summary of importing a single .xlsx, .jsonl, or legacy SQLite QA source."""

    source: str
    sheet_name: str | None = None
    total_rows: int
    inserted: int
    updated: int
    skipped_empty: int
    errors: list[str] = Field(default_factory=list)


class TokenUsage(BaseModel):
    """Accumulated LLM token counters for a single user turn."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class TraceEvent(BaseModel):
    """Structured execution trace item emitted during graph run and SSE streaming."""

    event: Literal["step", "search", "read_docs", "done", "error"]
    node: str
    detail: str
    step: int = 0
    data: dict[str, Any] = Field(default_factory=dict)


class RouteDecision(BaseModel):
    """LLM routing decision: answer from loaded_docs cache or formulate search queries."""

    can_answer_from_cache: bool = False
    standalone_query: str = ""
    planned_queries: list[str] = Field(default_factory=list)
    target_category: str | None = None
    use_catalog: bool = False
    reason: str = ""


class CandidateDecision(BaseModel):
    """LLM selection of candidate doc_ids to read or next search step."""

    action: Literal["read_docs", "refine_search", "not_found"]
    selected_doc_ids: list[int] = Field(default_factory=list)
    next_queries: list[str] = Field(default_factory=list)
    use_catalog: bool = False
    target_category: str | None = None
    reason: str = ""


class VerifyDecision(BaseModel):
    """LLM verification of numeric thresholds, negations, and conflicts in loaded_docs."""

    sufficient: bool
    status: Literal["ANSWER", "NOT_FOUND"] = "ANSWER"
    answer: str = ""
    citations: list[int] = Field(default_factory=list)
    conflict_note: str | None = None
    next_queries: list[str] = Field(default_factory=list)
    use_catalog: bool = False
    target_category: str | None = None
    reason: str = ""


class AnswerPayload(BaseModel):
    """Grounded answer produced strictly from loaded_docs."""

    answer: str
    citations: list[int] = Field(default_factory=list)
    conflict_note: str | None = None


class ChatRequest(BaseModel):
    """Incoming chat turn contract shared by Web UI, Telegram bot, and evals."""

    message: str = Field(min_length=1)
    thread_id: str | None = None
    profile: str | None = None


class ChatResponse(BaseModel):
    """Final structured result of running the LangGraph agent on a user turn."""

    thread_id: str
    profile: str
    status: Literal["ANSWER", "NOT_FOUND"]
    answer: str
    citations: list[int] = Field(default_factory=list)
    conflict_note: str | None = None
    tried_queries: list[str] = Field(default_factory=list)
    loaded_doc_ids: list[int] = Field(default_factory=list)
    from_cache: bool = False
    step_count: int = 0
    latency_ms: float = 0.0
    usage: TokenUsage = Field(default_factory=TokenUsage)
    trace: list[TraceEvent] = Field(default_factory=list)


class ProfileInfo(BaseModel):
    """Metadata describing an available SQLite KB profile and its SKILL.md."""

    id: str
    title: str
    doc_count: int
    has_skill: bool
    categories: list[str] = Field(default_factory=list)


class TgSessionUpdate(BaseModel):
    """Payload for creating or updating a Telegram user's active thread and profile."""

    active_thread_id: str = Field(min_length=1)
    profile: str = Field(min_length=1)


class SourceFileInfo(BaseModel):
    """Summary of documents imported from a single source file."""

    source_file: str
    doc_count: int
    categories: list[str] = Field(default_factory=list)
    updated_at: str


class BatchImportResponse(BaseModel):
    """Result of uploading one or multiple KB files into a profile."""

    profile: str
    total_in_db: int
    files: list[ImportReport] = Field(default_factory=list)


class SkillDocumentResponse(BaseModel):
    """Current SKILL.md content and metadata for a profile."""

    profile: str
    exists: bool
    path: str
    content: str


class SkillUpdateRequest(BaseModel):
    """Payload to save updated SKILL.md markdown for a profile."""

    content: str = Field(min_length=1)


class SkillGenerateRequest(BaseModel):
    """Optional user instructions for LLM-assisted SKILL.md generation."""

    user_notes: str = Field(default="", max_length=2000)


class SkillGenerateResponse(BaseModel):
    """Generated SKILL.md draft and token accounting."""

    profile: str
    content: str
    sampled_docs: int
    usage: TokenUsage = Field(default_factory=TokenUsage)


class LLMStatusResponse(BaseModel):
    """Live connectivity and configuration status for the configured LLM endpoint."""

    status: Literal["active", "unconfigured", "auth_error", "unreachable"]
    model: str
    provider: str
    latency_ms: float | None = None
    detail: str
    checked_at: str


class AdminDocumentItem(BaseModel):
    """Editable knowledge base document record exposed in the admin DB editor."""

    id: int
    title: str
    body: str
    category: str
    categories: list[str] = Field(default_factory=list)
    tags: str = ""
    source_file: str = ""
    updated_at: str = ""


class AdminDocumentListResponse(BaseModel):
    """Paginated list of documents and categories for the admin DB editor."""

    profile: str
    total: int
    limit: int
    offset: int
    categories: list[str] = Field(default_factory=list)
    items: list[AdminDocumentItem] = Field(default_factory=list)


class AdminDocumentWriteRequest(BaseModel):
    """Payload for creating or updating a document through the admin DB editor."""

    title: str = Field(min_length=1, max_length=1000)
    body: str = Field(min_length=1)
    categories: list[str] = Field(default_factory=list)
    category: str = ""
    tags: str = ""
    source_file: str = "manual"


class AdminChatLogItem(BaseModel):
    """Single logged user query and assistant answer inside a thread."""

    id: int
    created_at: str
    thread_id: str
    profile: str
    channel: str
    client_id: str = ""
    user_message: str
    status: Literal["ANSWER", "NOT_FOUND"]
    answer: str
    citations: list[int] = Field(default_factory=list)
    tried_queries: list[str] = Field(default_factory=list)
    loaded_doc_ids: list[int] = Field(default_factory=list)
    from_cache: bool = False
    step_count: int = 0
    latency_ms: float = 0.0
    total_tokens: int = 0


class AdminSessionSummary(BaseModel):
    """Aggregated user session summary for the admin session logs viewer."""

    thread_id: str
    profile: str
    channel: str
    client_id: str = ""
    turn_count: int
    not_found_count: int = 0
    first_query: str
    last_query: str
    last_status: Literal["ANSWER", "NOT_FOUND"]
    total_tokens: int = 0
    started_at: str
    last_activity_at: str


class AdminSessionListResponse(BaseModel):
    """Paginated list of logged user sessions and aggregate counters."""

    total: int
    total_turns: int = 0
    not_found_turns: int = 0
    limit: int
    offset: int
    profiles: list[str] = Field(default_factory=list)
    items: list[AdminSessionSummary] = Field(default_factory=list)


class AdminSessionDetailResponse(BaseModel):
    """Full chronological turn log for a single thread_id."""

    thread_id: str
    profile: str
    channel: str
    client_id: str = ""
    turns: list[AdminChatLogItem] = Field(default_factory=list)

