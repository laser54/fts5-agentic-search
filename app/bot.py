"""Thin aiogram 3.x Telegram client communicating with FastAPI over HTTP/SSE.

Uses Telegram Bot API 9.5 capabilities (aiogram >= 3.26):
- Native streaming drafts via ``send_message_draft`` with seamless edit-based fallback
- Continuous ``typing`` chat action via ``ChatActionSender``
- Styled reply & inline buttons (``ButtonStyle``) and safe HTML formatting
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ButtonStyle, ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    LinkPreviewOptions,
    Message,
    ReplyKeyboardMarkup,
)
from aiogram.utils.chat_action import ChatActionSender

from app.config import Settings, get_settings
from app.schemas import ChatResponse, DocumentRecord, LLMStatusResponse, ProfileInfo, TgSession

logger = logging.getLogger(__name__)

BTN_NEW_QUESTION = "🔄 Новый вопрос"
BTN_SWITCH_PROFILE = "📚 Сменить базу"
BTN_STATUS = "ℹ️ Статус"
_TELEGRAM_MAX_LEN = 3900
_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

_FENCED_CODE_RE = re.compile(r"```(?:[^\n]*)\n([\s\S]*?)```")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_BOLD_RE = re.compile(r"\*\*([^*\n]+?)\*\*")
_CITATION_RE = re.compile(r"\[#(\d+)\]")
_BULLET_LINE_RE = re.compile(r"(?m)^[-*]\s+")


def is_public_allowlist(raw: str) -> bool:
    """Return True when TELEGRAM_ALLOWLIST explicitly enables public bot access."""
    return raw.strip().lower() in {"*", "all", "public"}


def parse_allowlist(raw: str) -> set[int]:
    """Parse comma/semicolon/whitespace-separated Telegram user IDs; empty means deny all."""
    if is_public_allowlist(raw):
        return set()
    result: set[int] = set()
    for token in re.split(r"[\s,;]+", raw.strip()):
        if not token:
            continue
        try:
            result.add(int(token))
        except ValueError:
            logger.warning("Ignoring non-integer TELEGRAM_ALLOWLIST entry: %r", token)
    return result


def markdown_to_telegram_html(text: str) -> str:
    """Safely convert lightweight Markdown answer text to Telegram-compatible HTML."""
    cleaned = text.replace("\x00", "")
    placeholders: list[tuple[str, str]] = []

    def _stash_fenced(match: re.Match[str]) -> str:
        token = f"\x00CB{len(placeholders)}\x00"
        code = html.escape(match.group(1).strip("\n"), quote=False)
        placeholders.append((token, f"<pre><code>{code}</code></pre>"))
        return token

    def _stash_inline(match: re.Match[str]) -> str:
        token = f"\x00CS{len(placeholders)}\x00"
        code = html.escape(match.group(1), quote=False)
        placeholders.append((token, f"<code>{code}</code>"))
        return token

    staged = _FENCED_CODE_RE.sub(_stash_fenced, cleaned)
    staged = _INLINE_CODE_RE.sub(_stash_inline, staged)

    escaped = html.escape(staged, quote=False)
    escaped = _BOLD_RE.sub(r"<b>\1</b>", escaped)
    escaped = _CITATION_RE.sub(r"<code>[#\1]</code>", escaped)
    escaped = _BULLET_LINE_RE.sub("• ", escaped)

    for token, snippet in placeholders:
        escaped = escaped.replace(token, snippet)
    return escaped.strip()


def format_status_text(event: str, payload: dict[str, Any]) -> str:
    """Format a compact status step description from an SSE trace event."""
    node = str(payload.get("node") or "")
    step = int(payload.get("step") or 0)
    data = payload.get("data") or {}

    if event == "search":
        queries = data.get("queries") or []
        q_preview = ", ".join(f"«{q}»" for q in queries[:3]) if queries else "каталог"
        return f"🔎 Шаг {step}/3: ищу {q_preview}..."
    if event == "read_docs":
        doc_ids = data.get("doc_ids") or []
        ids_str = ", ".join(f"#{i}" for i in doc_ids)
        return f"📄 Читаю документы {ids_str} и проверяю условия..."
    if node == "route_and_rewrite":
        if data.get("from_cache"):
            return "⚡ Нашёл ответ в кэше текущего диалога..."
        return "🧭 Формулирую поисковые запросы..."
    detail = str(payload.get("detail") or "Обрабатываю запрос...")
    return f"🔍 {detail}"


def format_draft_html(profile: str, steps: list[str]) -> str:
    """Format live streaming progress bubble for ``send_message_draft``."""
    header = f"🔍 <b>Поиск в базе</b> <code>{html.escape(profile, quote=False)}</code>"
    visible_steps = steps[-6:] if steps else ["Обрабатываю запрос..."]
    body = "\n".join(f"• {html.escape(item, quote=False)}" for item in visible_steps)
    return f"{header}\n\n{body}"


def format_final_message(resp: ChatResponse) -> str:
    """Format final ChatResponse as Telegram HTML respecting message limits."""
    lines: list[str] = []

    if resp.status == "NOT_FOUND":
        lines.append("❌ <b>В базе знаний не найдено подтверждённого ответа.</b>")
        lines.append("")
        lines.append(markdown_to_telegram_html(resp.answer))
        if resp.tried_queries:
            tried = "\n".join(
                f"• <code>{html.escape(q, quote=False)}</code>" for q in resp.tried_queries
            )
            lines.append(
                f"\n<blockquote expandable>🔎 <b>Проверенные запросы:</b>\n{tried}</blockquote>"
            )
    else:
        if resp.conflict_note:
            note_html = markdown_to_telegram_html(resp.conflict_note)
            lines.append(
                f"<blockquote>⚠️ <b>Обнаружено расхождение в документах:</b>\n"
                f"{note_html}</blockquote>\n"
            )
        lines.append(markdown_to_telegram_html(resp.answer))
        if resp.citations:
            cites = ", ".join(f"<code>#{doc_id}</code>" for doc_id in resp.citations)
            lines.append(f"\n📚 <b>Источники:</b> {cites}")
        if resp.trace and not resp.from_cache:
            trace_lines: list[str] = []
            for item in resp.trace[:6]:
                if not isinstance(item, dict):
                    continue
                detail = str(item.get("detail") or item.get("node") or "").strip()
                if detail:
                    trace_lines.append(f"• {html.escape(detail, quote=False)}")
            if trace_lines:
                trace_body = "\n".join(trace_lines)
                lines.append(
                    f"\n<blockquote expandable>🧭 <b>Трассировка поиска:</b>\n"
                    f"{trace_body}</blockquote>"
                )

    meta_parts = [f"база: <code>{html.escape(resp.profile, quote=False)}</code>"]
    if resp.from_cache:
        meta_parts.append("из кэша диалога")
    else:
        meta_parts.append(f"шаги: {resp.step_count}/3")
    if resp.latency_ms:
        meta_parts.append(f"{int(round(resp.latency_ms))} мс")
    lines.append(f"\n<i>— {' · '.join(meta_parts)}</i>")

    return "\n".join(lines).strip()


def split_telegram_html(text: str, max_len: int = _TELEGRAM_MAX_LEN) -> list[str]:
    """Split long HTML messages cleanly while respecting Bot API length limits."""
    cleaned = text.strip()
    if len(cleaned) <= max_len:
        return [cleaned]

    if "<blockquote" in cleaned or "<pre>" in cleaned:
        cutoff = max(200, max_len - 40)
        return [cleaned[:cutoff].rstrip() + "…"]

    chunks: list[str] = []
    remaining = cleaned
    while len(remaining) > max_len:
        split_at = remaining.rfind("\n\n", 0, max_len)
        if split_at < max_len // 3:
            split_at = remaining.rfind("\n", 0, max_len)
        if split_at < max_len // 3:
            split_at = max_len
        chunks.append(remaining[:split_at].strip())
        remaining = remaining[split_at:].strip()
    if remaining:
        chunks.append(remaining)
    return chunks


def format_document_html(profile: str, doc: DocumentRecord) -> str:
    """Format a full KB document card safely for Telegram HTML."""
    meta = f"база: <code>{html.escape(profile, quote=False)}</code>"
    if doc.category:
        meta += f" · категория: <code>{html.escape(doc.category, quote=False)}</code>"
    lines = [
        f"📄 <b>Документ #{doc.id}</b> ({meta})",
        f"<b>{html.escape(doc.title, quote=False)}</b>",
    ]
    if doc.tags:
        lines.append(f"<i>Теги: {html.escape(doc.tags, quote=False)}</i>")

    raw_body = doc.body.strip()
    max_body_chars = 2800
    if len(raw_body) > max_body_chars:
        raw_body = raw_body[:max_body_chars].rstrip() + "\n… [текст обрезан]"
    lines.append(
        f"\n<blockquote expandable>{html.escape(raw_body, quote=False)}</blockquote>"
    )
    if doc.updated_at:
        lines.append(f"<i>Обновлено: {html.escape(doc.updated_at, quote=False)}</i>")
    return "\n".join(lines)


def _main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text=BTN_NEW_QUESTION, style=ButtonStyle.PRIMARY),
                KeyboardButton(text=BTN_SWITCH_PROFILE),
            ],
            [KeyboardButton(text=BTN_STATUS)],
        ],
        resize_keyboard=True,
        input_field_placeholder="Задайте вопрос по базе знаний...",
    )


def _answer_inline_keyboard(resp: ChatResponse) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if resp.citations:
        doc_buttons = [
            InlineKeyboardButton(
                text=f"📄 #{doc_id}",
                callback_data=f"doc:{resp.profile}:{doc_id}",
            )
            for doc_id in resp.citations[:4]
        ]
        for idx in range(0, len(doc_buttons), 2):
            rows.append(doc_buttons[idx : idx + 2])

    rows.append(
        [
            InlineKeyboardButton(
                text="🔄 Новая тема",
                callback_data="action:new",
                style=ButtonStyle.PRIMARY,
            ),
            InlineKeyboardButton(
                text=f"📚 {resp.profile}",
                callback_data="action:profiles",
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _profiles_inline_keyboard(
    profiles: list[ProfileInfo],
    active_profile: str,
) -> InlineKeyboardMarkup:
    buttons = []
    for p in profiles:
        is_active = p.id == active_profile
        label = f"{'✅ ' if is_active else '📚 '}{p.id} ({p.doc_count} док.)"
        buttons.append(
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=f"profile:{p.id}",
                    style=ButtonStyle.SUCCESS if is_active else None,
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=buttons)


class ApiClient:
    """Async HTTP/SSE client delegating all KB & LangGraph operations to FastAPI."""

    def __init__(self, base_url: str, access_code: str = "") -> None:
        headers: dict[str, str] = {}
        if access_code.strip():
            headers["X-Access-Code"] = access_code.strip()
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers=headers,
            timeout=httpx.Timeout(connect=10.0, read=120.0, write=10.0, pool=10.0),
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def get_profiles(self) -> list[ProfileInfo]:
        resp = await self._client.get("/api/profiles")
        resp.raise_for_status()
        return [ProfileInfo.model_validate(item) for item in resp.json()]

    async def get_document(self, profile: str, doc_id: int) -> DocumentRecord | None:
        resp = await self._client.get(f"/api/documents/{profile}/{doc_id}")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return DocumentRecord.model_validate(resp.json())

    async def get_llm_status(self, refresh: bool = False) -> LLMStatusResponse:
        resp = await self._client.get(
            "/api/llm/status",
            params={"refresh": "true"} if refresh else None,
        )
        resp.raise_for_status()
        return LLMStatusResponse.model_validate(resp.json())

    async def get_session(self, user_id: int) -> TgSession | None:
        resp = await self._client.get(f"/api/tg/session/{user_id}")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return TgSession.model_validate(resp.json())

    async def upsert_session(
        self,
        user_id: int,
        active_thread_id: str,
        profile: str,
    ) -> TgSession:
        resp = await self._client.put(
            f"/api/tg/session/{user_id}",
            json={"active_thread_id": active_thread_id, "profile": profile},
        )
        resp.raise_for_status()
        return TgSession.model_validate(resp.json())

    async def stream_chat(
        self,
        message: str,
        thread_id: str,
        profile: str,
        client_user: str | None = None,
    ) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        headers = {"X-Client-Channel": "telegram"}
        if client_user:
            headers["X-Client-User"] = client_user
        async with self._client.stream(
            "POST",
            "/api/chat/stream",
            json={"message": message, "thread_id": thread_id, "profile": profile},
            headers=headers,
        ) as resp:
            resp.raise_for_status()
            event_name = "message"
            data_lines: list[str] = []
            async for line in resp.aiter_lines():
                if not line:
                    if data_lines:
                        yield event_name, json.loads("\n".join(data_lines))
                        event_name = "message"
                        data_lines = []
                    continue
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].strip())
            if data_lines:
                yield event_name, json.loads("\n".join(data_lines))


@asynccontextmanager
async def _typing_guard(bot: Bot | None, chat_id: int) -> AsyncIterator[None]:
    if bot is None:
        yield
        return
    async with ChatActionSender.typing(bot=bot, chat_id=chat_id, interval=4.5):
        yield


def build_router(settings: Settings, api: ApiClient) -> Router:
    """Create aiogram Router enforcing allowlist, streaming drafts, and styled controls."""
    router = Router()
    public_mode = is_public_allowlist(settings.telegram_allowlist)
    allowlist = parse_allowlist(settings.telegram_allowlist)
    in_flight_users: set[int] = set()

    def _is_allowed(user_id: int | None) -> bool:
        return user_id is not None and (public_mode or user_id in allowlist)

    async def _reject_message(message: Message, user_id: int | None) -> None:
        uid_hint = f"\nВаш Telegram ID: <code>{user_id}</code>" if user_id is not None else ""
        await message.answer(
            f"🔒 <b>Доступ к приватному боту ограничен.</b>{uid_hint}",
            parse_mode=ParseMode.HTML,
        )

    async def _ensure_session(user_id: int) -> TgSession:
        existing = await api.get_session(user_id)
        if existing is not None:
            return existing
        return await api.upsert_session(
            user_id=user_id,
            active_thread_id=str(uuid.uuid4()),
            profile=settings.default_profile,
        )

    async def _start_new_thread(user_id: int) -> TgSession:
        current = await _ensure_session(user_id)
        return await api.upsert_session(
            user_id=user_id,
            active_thread_id=str(uuid.uuid4()),
            profile=current.profile,
        )

    @router.message(Command("start"))
    async def cmd_start(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else None
        if not _is_allowed(user_id):
            await _reject_message(message, user_id)
            return
        assert user_id is not None
        session = await _ensure_session(user_id)
        await message.answer(
            f"👋 <b>FTS5 Agentic — база знаний</b>\n\n"
            f"Активный профиль: <code>{html.escape(session.profile, quote=False)}</code>\n"
            "Принцип работы: <b>1 диалог = 1 тема</b>. Уточнения используйте прямо в этом треде, "
            "а для нового вопроса нажмите <b>«🔄 Новый вопрос»</b>.\n\n"
            "Команды: /new · /profile · /status · /help",
            parse_mode=ParseMode.HTML,
            reply_markup=_main_keyboard(),
        )

    @router.message(Command("help"))
    async def cmd_help(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else None
        if not _is_allowed(user_id):
            await _reject_message(message, user_id)
            return
        await message.answer(
            "<b>Как пользоваться ботом</b>\n\n"
            "• Отправьте любой вопрос — агент выполнит до 3 шагов поиска по SQLite FTS5, "
            "откроет полные тексты и даст ответ со ссылками <code>[#id]</code>.\n"
            "• Нажмите на кнопку документа под ответом, чтобы прочитать первоисточник.\n"
            "• <code>/new</code> или «🔄 Новый вопрос» — очищает контекст перед новой темой.\n"
            "• <code>/profile</code> или «📚 Сменить базу» — переключает базу знаний и скилл.\n"
            "• <code>/status</code> или «ℹ️ Статус» — показывает активную базу и статус LLM.",
            parse_mode=ParseMode.HTML,
            reply_markup=_main_keyboard(),
        )

    @router.message(Command("new"))
    @router.message(F.text == BTN_NEW_QUESTION)
    async def cmd_new_question(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else None
        if not _is_allowed(user_id):
            await _reject_message(message, user_id)
            return
        assert user_id is not None
        updated = await _start_new_thread(user_id)
        await message.answer(
            f"🔄 Начат новый диалог (профиль: "
            f"<code>{html.escape(updated.profile, quote=False)}</code>). Задайте ваш вопрос.",
            parse_mode=ParseMode.HTML,
            reply_markup=_main_keyboard(),
        )

    @router.message(Command("profile"))
    @router.message(F.text == BTN_SWITCH_PROFILE)
    async def cmd_switch_profile(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else None
        if not _is_allowed(user_id):
            await _reject_message(message, user_id)
            return
        assert user_id is not None
        session = await _ensure_session(user_id)
        profiles = await api.get_profiles()
        if not profiles:
            await message.answer("В каталоге данных пока нет доступных баз знаний.")
            return
        await message.answer(
            "📚 <b>Выберите базу знаний</b>\n<i>Контекст текущего диалога будет обновлён:</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=_profiles_inline_keyboard(profiles, session.profile),
        )

    @router.message(Command("status"))
    @router.message(F.text == BTN_STATUS)
    async def cmd_status(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else None
        if not _is_allowed(user_id):
            await _reject_message(message, user_id)
            return
        assert user_id is not None
        session = await _ensure_session(user_id)
        profiles = await api.get_profiles()
        doc_count = next((p.doc_count for p in profiles if p.id == session.profile), 0)
        try:
            llm = await api.get_llm_status()
            llm_line = (
                f"LLM: <code>{html.escape(llm.model, quote=False)}</code> "
                f"({html.escape(llm.status, quote=False)})"
            )
            if llm.latency_ms is not None:
                llm_line += f" · {int(round(llm.latency_ms))} мс"
        except Exception as exc:
            llm_line = f"LLM: ошибка проверки ({html.escape(str(exc), quote=False)})"

        await message.answer(
            f"ℹ️ <b>Состояние сессии</b>\n\n"
            f"Профиль: <code>{html.escape(session.profile, quote=False)}</code> "
            f"({doc_count} док.)\n"
            f"Тред: <code>{html.escape(session.active_thread_id[:8], quote=False)}…</code>\n"
            f"{llm_line}",
            parse_mode=ParseMode.HTML,
            reply_markup=_main_keyboard(),
        )

    @router.callback_query(F.data == "action:new")
    async def on_inline_new_topic(callback: CallbackQuery) -> None:
        user_id = callback.from_user.id if callback.from_user else None
        if not _is_allowed(user_id):
            await callback.answer("Нет доступа", show_alert=True)
            return
        assert user_id is not None
        updated = await _start_new_thread(user_id)
        await callback.answer("Новый диалог начат")
        if callback.message:
            await callback.message.answer(
                f"🔄 Начат новый диалог (профиль: "
                f"<code>{html.escape(updated.profile, quote=False)}</code>). Задайте ваш вопрос.",
                parse_mode=ParseMode.HTML,
                reply_markup=_main_keyboard(),
            )

    @router.callback_query(F.data == "action:profiles")
    async def on_inline_profiles(callback: CallbackQuery) -> None:
        user_id = callback.from_user.id if callback.from_user else None
        if not _is_allowed(user_id):
            await callback.answer("Нет доступа", show_alert=True)
            return
        assert user_id is not None
        session = await _ensure_session(user_id)
        profiles = await api.get_profiles()
        await callback.answer()
        if callback.message and profiles:
            await callback.message.answer(
                "📚 <b>Выберите базу знаний:</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=_profiles_inline_keyboard(profiles, session.profile),
            )

    @router.callback_query(F.data == "action:close")
    async def on_inline_close(callback: CallbackQuery) -> None:
        await callback.answer()
        if callback.message and isinstance(callback.message, Message):
            try:
                await callback.message.delete()
            except TelegramBadRequest:
                pass

    @router.callback_query(F.data.startswith("profile:"))
    async def on_profile_selected(callback: CallbackQuery) -> None:
        user_id = callback.from_user.id if callback.from_user else None
        if not _is_allowed(user_id):
            await callback.answer("Нет доступа", show_alert=True)
            return
        assert user_id is not None
        chosen = (callback.data or "").split(":", 1)[1]
        updated = await api.upsert_session(
            user_id=user_id,
            active_thread_id=str(uuid.uuid4()),
            profile=chosen,
        )
        await callback.answer(f"Выбрана база: {updated.profile}")
        if callback.message:
            await callback.message.answer(
                f"📚 Активная база переключена на "
                f"<code>{html.escape(updated.profile, quote=False)}</code>. Начат новый диалог.",
                parse_mode=ParseMode.HTML,
                reply_markup=_main_keyboard(),
            )

    @router.callback_query(F.data.startswith("doc:"))
    async def on_document_requested(callback: CallbackQuery) -> None:
        user_id = callback.from_user.id if callback.from_user else None
        if not _is_allowed(user_id):
            await callback.answer("Нет доступа", show_alert=True)
            return
        parts = (callback.data or "").split(":", 2)
        if len(parts) != 3:
            await callback.answer("Некорректная ссылка", show_alert=True)
            return
        profile, raw_id = parts[1], parts[2]
        try:
            doc_id = int(raw_id)
        except ValueError:
            await callback.answer("Некорректный ID документа", show_alert=True)
            return

        doc = await api.get_document(profile, doc_id)
        if doc is None:
            await callback.answer(f"Документ #{doc_id} не найден", show_alert=True)
            return

        await callback.answer(f"Документ #{doc_id}")
        if callback.message:
            close_kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="✖️ Скрыть", callback_data="action:close")]
                ]
            )
            await callback.message.answer(
                format_document_html(profile, doc),
                parse_mode=ParseMode.HTML,
                link_preview_options=_NO_PREVIEW,
                reply_markup=close_kb,
            )

    @router.message(F.text)
    async def handle_question(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else None
        if not _is_allowed(user_id):
            await _reject_message(message, user_id)
            return
        assert user_id is not None
        query_text = (message.text or "").strip()
        if not query_text:
            return
        if user_id in in_flight_users:
            await message.answer(
                "⏳ Предыдущий запрос ещё обрабатывается, дождитесь ответа.",
                parse_mode=ParseMode.HTML,
            )
            return

        in_flight_users.add(user_id)
        session = await _ensure_session(user_id)
        username = getattr(message.from_user, "username", None) if message.from_user else None
        client_user = f"tg:{user_id}" + (f" (@{username})" if username else "")
        bot = message.bot
        use_draft = bot is not None and hasattr(bot, "send_message_draft")
        draft_id = (message.message_id & 0x7FFFFFFF) or 1
        status_msg: Message | None = None
        progress_steps: list[str] = []
        last_update_ts = 0.0
        final_response: ChatResponse | None = None

        async def _ensure_fallback_status(initial_text: str) -> Message:
            nonlocal status_msg, last_update_ts
            if status_msg is None:
                status_msg = await message.answer(
                    html.escape(initial_text, quote=False),
                    parse_mode=ParseMode.HTML,
                )
                last_update_ts = time.monotonic()
            return status_msg

        if not use_draft:
            await _ensure_fallback_status("🔍 Принял вопрос, запускаю поиск...")

        try:
            async with _typing_guard(bot, message.chat.id):
                async for event_name, payload in api.stream_chat(
                    message=query_text,
                    thread_id=session.active_thread_id,
                    profile=session.profile,
                    client_user=client_user,
                ):
                    if event_name == "done":
                        final_response = ChatResponse.model_validate(payload)
                        break
                    if event_name == "error":
                        detail = str(payload.get("detail") or "Внутренняя ошибка API.")
                        err_html = f"⚠️ <b>Ошибка поиска:</b> {html.escape(detail, quote=False)}"
                        if status_msg is not None:
                            await status_msg.edit_text(err_html, parse_mode=ParseMode.HTML)
                        else:
                            await message.answer(err_html, parse_mode=ParseMode.HTML)
                        return

                    step_text = format_status_text(event_name, payload)
                    if not progress_steps or progress_steps[-1] != step_text:
                        progress_steps.append(step_text)

                    now = time.monotonic()
                    if use_draft and bot is not None:
                        if (now - last_update_ts) >= 0.35 or len(progress_steps) == 1:
                            try:
                                await bot.send_message_draft(
                                    chat_id=message.chat.id,
                                    draft_id=draft_id,
                                    text=format_draft_html(session.profile, progress_steps),
                                    parse_mode=ParseMode.HTML,
                                )
                                last_update_ts = now
                            except TelegramAPIError:
                                use_draft = False
                        if use_draft:
                            continue

                    msg = await _ensure_fallback_status(step_text)
                    if (now - last_update_ts) >= 0.8:
                        try:
                            await msg.edit_text(
                                format_draft_html(session.profile, progress_steps),
                                parse_mode=ParseMode.HTML,
                            )
                            last_update_ts = now
                        except TelegramBadRequest:
                            pass

            if final_response is None:
                warn = "⚠️ API завершил поток без финального ответа."
                if status_msg is not None:
                    await status_msg.edit_text(warn, parse_mode=ParseMode.HTML)
                else:
                    await message.answer(warn, parse_mode=ParseMode.HTML)
                return

            chunks = split_telegram_html(format_final_message(final_response))
            reply_kb = _answer_inline_keyboard(final_response)

            if status_msg is not None:
                await status_msg.edit_text(
                    chunks[0],
                    parse_mode=ParseMode.HTML,
                    link_preview_options=_NO_PREVIEW,
                    reply_markup=reply_kb if len(chunks) == 1 else None,
                )
                for idx, chunk in enumerate(chunks[1:], start=1):
                    await message.answer(
                        chunk,
                        parse_mode=ParseMode.HTML,
                        link_preview_options=_NO_PREVIEW,
                        reply_markup=reply_kb if idx == len(chunks) - 1 else None,
                    )
            else:
                for idx, chunk in enumerate(chunks):
                    await message.answer(
                        chunk,
                        parse_mode=ParseMode.HTML,
                        link_preview_options=_NO_PREVIEW,
                        reply_markup=reply_kb if idx == len(chunks) - 1 else None,
                    )
        except Exception as exc:
            logger.exception("Telegram question handling failed")
            err_msg = (
                f"⚠️ <b>Не удалось получить ответ от API:</b> "
                f"{html.escape(str(exc), quote=False)}"
            )
            try:
                if status_msg is not None:
                    await status_msg.edit_text(err_msg, parse_mode=ParseMode.HTML)
                else:
                    await message.answer(err_msg, parse_mode=ParseMode.HTML)
            except TelegramBadRequest:
                pass
        finally:
            in_flight_users.discard(user_id)

    return router


async def run_bot() -> None:
    """Start aiogram long polling if TELEGRAM_BOT_TOKEN is configured."""
    logging.basicConfig(level=logging.INFO)
    settings = get_settings()
    token = settings.telegram_bot_token.strip()
    if not token:
        logger.warning("TELEGRAM_BOT_TOKEN is not set; Telegram bot service exiting cleanly.")
        return

    api = ApiClient(
        base_url=settings.api_base_url,
        access_code=settings.web_access_code,
    )
    bot = Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(build_router(settings, api))
    try:
        try:
            await bot.set_my_commands(
                [
                    BotCommand(command="new", description="Начать новый диалог"),
                    BotCommand(command="profile", description="Сменить базу знаний"),
                    BotCommand(command="status", description="Статус базы и модели LLM"),
                    BotCommand(command="help", description="Справка по использованию"),
                ]
            )
        except Exception as exc:
            logger.warning("Failed to set Telegram bot commands: %s", exc)

        logger.info("Starting Telegram bot long polling against %s", settings.api_base_url)
        await dp.start_polling(bot)
    finally:
        await api.close()
        await bot.session.close()


def main() -> None:
    asyncio.run(run_bot())


if __name__ == "__main__":
    main()
