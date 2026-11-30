"""Pydantic v2 contracts shared across db, search, graph, API, and evals."""

from typing import Literal

from pydantic import BaseModel, Field


class DocumentInput(BaseModel):
    """Input payload for inserting or updating a knowledge base document."""

    title: str = Field(min_length=1)
    body: str = Field(min_length=1)
    category: str = Field(default="general", min_length=1)
    tags: str = Field(default="")
    updated_at: str | None = Field(default=None)


class DocumentRecord(BaseModel):
    """Full stored document returned by get_documents."""

    id: int
    title: str
    tags: str
    body: str
    category: str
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
