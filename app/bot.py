"""Thin aiogram 3.x Telegram client communicating with FastAPI over HTTP/SSE."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

from app.config import Settings, get_settings
from app.schemas import ChatResponse, ProfileInfo, TgSession

logger = logging.getLogger(__name__)

BTN_NEW_QUESTION = "🔄 Новый вопрос"
BTN_SWITCH_PROFILE = "📚 Сменить базу"
_TELEGRAM_MAX_LEN = 4000


def parse_allowlist(raw: str) -> set[int]:
    """Parse comma/semicolon/whitespace-separated Telegram user IDs; empty means deny all."""
    result: set[int] = set()
    for token in re.split(r"[\s,;]+", raw.strip()):
        if not token:
            continue
        try:
            result.add(int(token))
        except ValueError:
            logger.warning("Ignoring non-integer TELEGRAM_ALLOWLIST entry: %r", token)
    return result


def format_status_text(event: str, payload: dict[str, Any]) -> str:
    """Format a compact single-message status update from an SSE trace event."""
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


def format_final_message(resp: ChatResponse) -> str:
    """Format final ChatResponse for Telegram message constraints."""
    lines: list[str] = []

    if resp.status == "NOT_FOUND":
        lines.append("❌ В базе знаний не найдено подтверждённого ответа.")
        lines.append("")
        lines.append(resp.answer)
        if resp.tried_queries:
            tried = ", ".join(f"«{q}»" for q in resp.tried_queries)
            lines.append(f"\nПроверенные запросы: {tried}")
    else:
        if resp.conflict_note:
            lines.append(f"⚠️ Обнаружено расхождение в документах:\n{resp.conflict_note}\n")
        lines.append(resp.answer)
        if resp.citations:
            cites = ", ".join(f"#{doc_id}" for doc_id in resp.citations)
            lines.append(f"\nИсточники: {cites}")

    meta_parts = [f"база: {resp.profile}"]
    if resp.from_cache:
        meta_parts.append("из кэша диалога")
    else:
        meta_parts.append(f"шаги: {resp.step_count}/3")
    if resp.latency_ms:
        meta_parts.append(f"{int(round(resp.latency_ms))} мс")
    lines.append(f"\n— {' · '.join(meta_parts)}")

    text = "\n".join(lines).strip()
    if len(text) > _TELEGRAM_MAX_LEN:
        return text[: _TELEGRAM_MAX_LEN - 3].rstrip() + "..."
    return text


def _main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_NEW_QUESTION), KeyboardButton(text=BTN_SWITCH_PROFILE)],
        ],
        resize_keyboard=True,
    )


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
    ) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        async with self._client.stream(
            "POST",
            "/api/chat/stream",
            json={"message": message, "thread_id": thread_id, "profile": profile},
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


def build_router(settings: Settings, api: ApiClient) -> Router:
    """Create aiogram Router enforcing allowlist and multi-turn session state."""
    router = Router()
    allowlist = parse_allowlist(settings.telegram_allowlist)

    def _is_allowed(user_id: int | None) -> bool:
        return user_id is not None and user_id in allowlist

    async def _ensure_session(user_id: int) -> TgSession:
        existing = await api.get_session(user_id)
        if existing is not None:
            return existing
        return await api.upsert_session(
            user_id=user_id,
            active_thread_id=str(uuid.uuid4()),
            profile=settings.default_profile,
        )

    @router.message(Command("start"))
    async def cmd_start(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else None
        if not _is_allowed(user_id):
            await message.answer("Доступ к приватному боту ограничен.")
            return
        assert user_id is not None
        session = await _ensure_session(user_id)
        await message.answer(
            f"Готов к поиску по базе знаний (профиль: {session.profile}).\n"
            "Задайте вопрос или уточнение. Для новой темы нажмите «🔄 Новый вопрос».",
            reply_markup=_main_keyboard(),
        )

    @router.message(Command("new"))
    @router.message(F.text == BTN_NEW_QUESTION)
    async def cmd_new_question(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else None
        if not _is_allowed(user_id):
            await message.answer("Доступ к приватному боту ограничен.")
            return
        assert user_id is not None
        current = await _ensure_session(user_id)
        updated = await api.upsert_session(
            user_id=user_id,
            active_thread_id=str(uuid.uuid4()),
            profile=current.profile,
        )
        await message.answer(
            f"🔄 Начат новый диалог (профиль: {updated.profile}). Задайте ваш вопрос.",
            reply_markup=_main_keyboard(),
        )

    @router.message(Command("profile"))
    @router.message(F.text == BTN_SWITCH_PROFILE)
    async def cmd_switch_profile(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else None
        if not _is_allowed(user_id):
            await message.answer("Доступ к приватному боту ограничен.")
            return
        profiles = await api.get_profiles()
        if not profiles:
            await message.answer("В каталоге данных пока нет доступных баз знаний.")
            return
        buttons = [
            [
                InlineKeyboardButton(
                    text=f"{p.id} ({p.doc_count} док.)",
                    callback_data=f"profile:{p.id}",
                )
            ]
            for p in profiles
        ]
        await message.answer(
            "📚 Выберите базу знаний (контекст диалога будет обновлён):",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )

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
                f"📚 Активная база переключена на «{updated.profile}». Начат новый диалог.",
                reply_markup=_main_keyboard(),
            )

    @router.message(F.text)
    async def handle_question(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else None
        if not _is_allowed(user_id):
            await message.answer("Доступ к приватному боту ограничен.")
            return
        assert user_id is not None
        query_text = (message.text or "").strip()
        if not query_text:
            return

        session = await _ensure_session(user_id)
        status_msg = await message.answer("🔍 Принял вопрос, запускаю поиск...")
        last_edit_ts = time.monotonic()
        last_status_text = status_msg.text or ""
        final_response: ChatResponse | None = None

        try:
            async for event_name, payload in api.stream_chat(
                message=query_text,
                thread_id=session.active_thread_id,
                profile=session.profile,
            ):
                if event_name == "done":
                    final_response = ChatResponse.model_validate(payload)
                    break
                if event_name == "error":
                    detail = str(payload.get("detail") or "Внутренняя ошибка API.")
                    await status_msg.edit_text(f"⚠️ Ошибка поиска: {detail}")
                    return

                next_text = format_status_text(event_name, payload)
                now = time.monotonic()
                if next_text != last_status_text and (now - last_edit_ts) >= 0.8:
                    try:
                        await status_msg.edit_text(next_text)
                        last_status_text = next_text
                        last_edit_ts = now
                    except TelegramBadRequest:
                        pass

            if final_response is None:
                await status_msg.edit_text("⚠️ API завершил поток без финального ответа.")
                return

            await status_msg.edit_text(format_final_message(final_response))
        except Exception as exc:
            logger.exception("Telegram question handling failed")
            try:
                await status_msg.edit_text(f"⚠️ Не удалось получить ответ от API: {exc}")
            except TelegramBadRequest:
                pass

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
    bot = Bot(token=token)
    dp = Dispatcher()
    dp.include_router(build_router(settings, api))
    try:
        logger.info("Starting Telegram bot long polling against %s", settings.api_base_url)
        await dp.start_polling(bot)
    finally:
        await api.close()
        await bot.session.close()


def main() -> None:
    asyncio.run(run_bot())


if __name__ == "__main__":
    main()
