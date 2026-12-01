"""LLM-assisted generator of domain SKILL.md profiles from sampled KB documents."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from pathlib import Path

from openai import OpenAI

from app.config import Settings, build_llm_extra_headers
from app.db import get_connection, list_sources
from app.schemas import TokenUsage
from app.search import list_catalog

SkillCompletionFn = Callable[[str, str], tuple[str, TokenUsage]]


def _strip_markdown_fences(raw_text: str) -> str:
    text = raw_text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def sample_corpus_for_skill(
    db_path: Path,
    max_samples: int = 24,
    max_chars: int = 7000,
) -> tuple[str, int]:
    """Build a compact representative digest of categories, sources, and sample docs."""
    with get_connection(db_path) as conn:
        total_docs = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
        if total_docs == 0:
            return "База знаний пока пуста.", 0

        catalog = list_catalog(conn)
        sources = list_sources(conn)

        picked_ids: list[int] = []
        seen_ids: set[int] = set()
        if catalog.categories:
            per_cat = max(1, max_samples // max(1, len(catalog.categories)))
            for cat_summary in catalog.categories:
                rows = conn.execute(
                    """
                    SELECT d.id
                    FROM documents d
                    JOIN document_categories dc ON dc.document_id = d.id
                    WHERE dc.category = ?
                    ORDER BY d.id ASC
                    LIMIT ?
                    """,
                    (cat_summary.category, per_cat),
                ).fetchall()
                for row in rows:
                    did = int(row["id"])
                    if did not in seen_ids:
                        seen_ids.add(did)
                        picked_ids.append(did)
                        if len(picked_ids) >= max_samples:
                            break
                if len(picked_ids) >= max_samples:
                    break

        if len(picked_ids) < max_samples:
            extra_rows = conn.execute(
                "SELECT id FROM documents ORDER BY id ASC LIMIT ?",
                (max_samples,),
            ).fetchall()
            for row in extra_rows:
                did = int(row["id"])
                if did not in seen_ids:
                    seen_ids.add(did)
                    picked_ids.append(did)
                    if len(picked_ids) >= max_samples:
                        break

        placeholders = ", ".join("?" for _ in picked_ids)
        sample_rows = conn.execute(
            f"""
            SELECT id, title, category, tags, source_file, body
            FROM documents
            WHERE id IN ({placeholders})
            ORDER BY id ASC
            """,
            picked_ids,
        ).fetchall()

    lines: list[str] = [f"Всего документов в базе: {total_docs}"]
    if sources:
        src_desc = ", ".join(f"{s.source_file} ({s.doc_count} док.)" for s in sources[:12])
        lines.append(f"Источники: {src_desc}")

    if catalog.categories:
        cat_desc = ", ".join(f"{c.category} ({c.doc_count})" for c in catalog.categories[:25])
        lines.append(f"Категории: {cat_desc}")

    lines.append("\nПримеры документов:")
    used_chars = sum(len(line) for line in lines)
    sampled_count = 0

    for row in sample_rows:
        body_excerpt = " ".join(str(row["body"]).split())[:240]
        entry = (
            f"- [#{row['id']}] {row['title']} | Категория: {row['category']} | "
            f"Теги: {row['tags'] or '—'} | Файл: {row['source_file'] or '—'}\n"
            f"  Фрагмент: {body_excerpt}"
        )
        if used_chars + len(entry) > max_chars and sampled_count > 0:
            break
        lines.append(entry)
        used_chars += len(entry)
        sampled_count += 1

    return "\n".join(lines), sampled_count


def _call_configured_llm(
    settings: Settings,
    system_prompt: str,
    user_prompt: str,
    session_id: str | None = None,
) -> tuple[str, TokenUsage]:
    if not settings.llm_api_key.strip() and "localhost" not in settings.llm_base_url:
        raise ValueError(
            "LLM_API_KEY не задан — настройте LLM_API_KEY в окружении "
            "или отредактируйте SKILL.md вручную."
        )
    client = OpenAI(
        api_key=settings.llm_api_key.strip() or "ollama",
        base_url=settings.llm_base_url,
    )
    extra_headers = build_llm_extra_headers(
        settings.llm_base_url,
        session_id or f"skill-{uuid.uuid4().hex[:12]}",
    )
    completion = client.chat.completions.create(
        model=settings.llm_model,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.2,
        extra_headers=extra_headers or None,
    )
    content = completion.choices[0].message.content or ""
    raw_usage = completion.usage
    usage = TokenUsage(
        prompt_tokens=int(getattr(raw_usage, "prompt_tokens", 0) or 0),
        completion_tokens=int(getattr(raw_usage, "completion_tokens", 0) or 0),
        total_tokens=int(getattr(raw_usage, "total_tokens", 0) or 0),
    )
    return content, usage


def generate_skill_markdown(
    settings: Settings,
    profile: str,
    db_path: Path,
    user_notes: str = "",
    completion_fn: SkillCompletionFn | None = None,
) -> tuple[str, int, TokenUsage]:
    """Generate a structured SKILL.md draft for profile using sampled documents and LLM."""
    digest, sampled_count = sample_corpus_for_skill(db_path)

    system_prompt = (
        "Ты — архитектор базы знаний на SQLite FTS5 + LangGraph. "
        "Твоя задача — составить точный, практичный доменный профиль SKILL.md на русском языке "
        "для агентного поискового движка.\n\n"
        "Требования к структуре SKILL.md:\n"
        "1. Начни строго с YAML frontmatter:\n"
        "---\n"
        f"name: {profile}-qa\n"
        f"db_profile: {profile}\n"
        "description: <краткое описание предметной области>\n"
        "---\n"
        "2. Раздел 1: Назначение и жёсткие правила (ответы строго по get_documents / loaded_docs, "
        "обязательные ссылки [#doc_id], честный отказ NOT_FOUND при исчерпании 3 шагов).\n"
        "3. Раздел 2: Карта реальных категорий базы (используй ТОЛЬКО категории из сводки, "
        "не придумывай несуществующие).\n"
        "4. Раздел 3: Словарь сленга, синонимов, сокращений и частых перефразирований в виде "
        "Markdown-таблицы (2 колонки: запрос пользователя -> термины для search_fts5).\n"
        "5. Раздел 4: Чеклист верификации условий, порогов, исключений и развилок перед ответом.\n"
        "6. Раздел 5: Правила обработки противоречий и формат ответа.\n\n"
        "Правила безопасности: НЕ включай в SKILL.md реальные ФИО людей, номера телефонов, "
        "внутренние email и внутренние корпоративные URL. "
        "Верни только готовый Markdown без пояснений."
    )

    notes_block = (
        f"\n\nДополнительные пожелания администратора:\n{user_notes.strip()}"
        if user_notes.strip()
        else ""
    )
    user_prompt = (
        f"Профиль базы знаний: {profile}\n\n"
        f"Сводка по загруженным документам:\n{digest}"
        f"{notes_block}"
    )

    session_id = f"skill-{profile}-{uuid.uuid4().hex[:12]}"
    caller = completion_fn or (
        lambda sys_p, usr_p: _call_configured_llm(settings, sys_p, usr_p, session_id=session_id)
    )
    raw_output, usage = caller(system_prompt, user_prompt)
    cleaned = _strip_markdown_fences(raw_output)
    if not cleaned.startswith("---"):
        cleaned = (
            f"---\nname: {profile}-qa\ndb_profile: {profile}\n"
            f"description: Доменный профиль базы знаний {profile}\n---\n\n{cleaned}"
        )
    return cleaned.strip() + "\n", sampled_count, usage
