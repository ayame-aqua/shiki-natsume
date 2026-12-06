"""拼 prompt、调 LLM、解析尾块、中文气泡译成日语备 TTS。"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Final

from src.core.living_notes import (
    LivingNotesStore,
    absorb_correction,
    looks_like_correction,
)
from src.core.llm import LLMClient, LLMError
from src.core.lore import CONSTANT_FACTS, SCENARIO, trailing_system
from src.core.persona import load_persona
from src.core.protocol import parse
from src.core.session import SessionStore, Turn
from src.core.text_style import soften_chinese_punctuation
from src.core.translate import chinese_to_japanese
from src.core.types import InboundMessage, OutboundMessage
from src.memory.constants import DEFAULT_EXTRACT_EVERY_N, RECENT_TURNS_FOR_RETRIEVE
from src.memory.extract import extract_pending
from src.memory.store import MemoryStore

logger = logging.getLogger(__name__)

WEB_CHANNEL_RULES: Final[str] = (
    "现在是网页私聊，必须回复。[[natsume]] 里 silent 必须是 false。用户说中文；你只输出中文台词。"
)


class Agent:
    def __init__(
        self,
        *,
        persona_path: str,
        llm: LLMClient,
        sessions: SessionStore,
        memory: MemoryStore | None = None,
        living_notes: LivingNotesStore | None = None,
        extract_every_n: int = DEFAULT_EXTRACT_EVERY_N,
    ) -> None:
        self._persona_path = persona_path
        self._llm = llm
        self._sessions = sessions
        self._memory = memory or MemoryStore()
        self._living_notes = living_notes
        self._extract_every_n = max(0, int(extract_every_n))
        self._background_tasks: set[asyncio.Task[None]] = set()

    async def run(
        self,
        inbound: InboundMessage,
        *,
        translate: bool = True,
        run_extract: bool = True,
    ) -> OutboundMessage:
        is_system = inbound.chat_type == "system"
        if not is_system and self._living_notes is not None and looks_like_correction(inbound.text):
            await absorb_correction(
                self._llm,
                self._living_notes,
                user_text=inbound.text,
                last_reply=self._last_assistant(inbound.chat_id),
            )
        if not is_system:
            self._memory.apply_user_text(inbound.text)
            self._memory.apply_mood_from_text(inbound.text)
        persona = load_persona(self._persona_path)
        profile = self._memory.profile_block()
        impression = self._memory.impression_block()
        mood = self._memory.mood_prompt_block()
        style = self._memory.style_block()
        diaries = self._memory.diary_block()
        recent = self._sessions.history(inbound.chat_id)
        recent_text = " ".join(turn.text for turn in recent[-RECENT_TURNS_FOR_RETRIEVE:])
        episodes = self._memory.episodes_block(inbound.text, extra=recent_text)
        system_parts = [persona]
        if profile:
            system_parts.append("核心事实：\n" + profile)
        if impression:
            system_parts.append(impression)
        if mood:
            system_parts.append(mood)
        if style:
            system_parts.append(style)
        if diaries:
            system_parts.append(diaries)
        if episodes:
            system_parts.append(episodes)
        system_parts.extend([WEB_CHANNEL_RULES, SCENARIO, CONSTANT_FACTS])
        notes_block = self._living_notes.as_block() if self._living_notes else ""
        if notes_block:
            system_parts.append(notes_block)
        messages: list[dict[str, str]] = [
            {"role": "system", "content": "\n\n".join(system_parts)},
        ]
        for turn in self._sessions.history(inbound.chat_id):
            messages.append({"role": turn.role, "content": turn.text})
        if is_system:
            messages.append({"role": "system", "content": inbound.text})
        else:
            messages.append({"role": "user", "content": inbound.text})
        messages.append({"role": "system", "content": trailing_system(inbound.text)})

        try:
            raw = await self._llm.chat(messages)
        except LLMError:
            logger.exception("agent llm failed message_id=%s", inbound.message_id)
            raise

        parsed = parse(raw)
        if parsed.log_level == "error":
            logger.error("natsume block parse failed message_id=%s", inbound.message_id)
        elif parsed.log_level == "warning":
            logger.warning("natsume block degraded message_id=%s", inbound.message_id)
        self._memory.ingest_candidates(parsed.memory_candidates, parse_ok=parsed.parse_ok)

        zh = soften_chinese_punctuation(parsed.visible_text)
        if not zh:
            raise LLMError("empty speech after parse")

        speech_ja = await chinese_to_japanese(self._llm, zh) if translate else ""
        outbound = OutboundMessage(
            message_id=str(uuid.uuid4()),
            reply_to_id=inbound.message_id,
            chat_id=inbound.chat_id,
            texts=[zh],
            speech_ja=speech_ja or None,
            emotion=parsed.emotion,
            silent=False,
        )
        if not is_system:
            self._sessions.append(
                inbound.chat_id,
                Turn(role="user", text=inbound.text),
            )
        self._sessions.append(
            inbound.chat_id,
            Turn(
                role="assistant",
                text=zh,
                emotion=parsed.emotion,
                speech_ja=speech_ja or None,
            ),
        )
        if not is_system and run_extract:
            await self._maybe_extract(inbound.chat_id)
        return outbound

    async def ensure_speech_ja(self, outbound: OutboundMessage) -> str | None:
        """热路径先发中文气泡后，再按需补译日语供 TTS。"""
        if outbound.speech_ja:
            return outbound.speech_ja
        zh = "\n".join(outbound.texts).strip()
        if not zh:
            return None
        speech_ja = await chinese_to_japanese(self._llm, zh)
        if speech_ja:
            outbound.speech_ja = speech_ja
            return speech_ja
        return None

    def schedule_extract(self, chat_id: str) -> asyncio.Task[None] | None:
        """到期时把记忆抽取丢到后台任务，不卡住本轮对话返回。"""
        if not self._is_extract_due(chat_id):
            return None
        task = asyncio.create_task(self._maybe_extract(chat_id))
        self._background_tasks.add(task)
        task.add_done_callback(self._on_background_done)
        return task

    async def aclose(self) -> None:
        tasks = list(self._background_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _on_background_done(self, task: asyncio.Task[None]) -> None:
        self._background_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error("agent background task failed name=%s", task.get_name(), exc_info=exc)

    def _is_extract_due(self, chat_id: str) -> bool:
        if self._extract_every_n <= 0:
            return False
        history = self._sessions.history(chat_id)
        user_n = sum(1 for turn in history if turn.role == "user")
        return user_n > 0 and user_n % self._extract_every_n == 0

    async def _maybe_extract(self, chat_id: str) -> None:
        if not self._is_extract_due(chat_id):
            return
        history = self._sessions.history(chat_id)
        window = history[-self._extract_every_n * 2 :]
        try:
            await extract_pending(self._llm, self._memory, window, chat_id=chat_id)
        except Exception:
            logger.exception("memory extract failed chat_id=%s", chat_id)

    def _last_assistant(self, chat_id: str) -> str:
        for turn in reversed(self._sessions.history(chat_id)):
            if turn.role == "assistant":
                return turn.text
        return ""
