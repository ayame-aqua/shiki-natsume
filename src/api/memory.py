"""记忆管理 HTTP 路由。"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

from src.config import REPO_ROOT
from src.core.llm import LLMError
from src.core.session import SessionStore
from src.memory.constants import (
    DEFAULT_CHAT_ID,
    STATUS_ACTIVE,
    STATUS_CONFIRMED,
    STATUS_PENDING,
)
from src.memory.store import Diary, Episode, Fact, Impression, MemoryStore, StyleTerm
from src.memory.summarize import summarize_turns

logger = logging.getLogger(__name__)


def build_memory_router(web_dir: Path) -> APIRouter:
    router = APIRouter()

    @router.get("/memory")
    async def memory_page() -> FileResponse:
        return FileResponse(web_dir / "memory.html")

    @router.get("/api/memory/facts")
    async def list_memory_facts(request: Request, status: str = "active") -> dict[str, Any]:
        memory: MemoryStore = request.app.state.memory
        filter_status = None if status in {"", "all"} else status
        return {"facts": [_fact_json(item) for item in memory.list_facts(status=filter_status)]}

    @router.post("/api/memory/facts")
    async def create_memory_fact(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        key = payload.get("key")
        value = payload.get("value")
        if not isinstance(key, str) or not key.strip():
            raise HTTPException(status_code=400, detail="key required")
        if not isinstance(value, str) or not value.strip():
            raise HTTPException(status_code=400, detail="value required")
        category = payload.get("category", "other")
        if not isinstance(category, str):
            category = "other"
        memory: MemoryStore = request.app.state.memory
        fact = memory.add_fact(
            key.strip(),
            value.strip(),
            category=category,
            source="manual",
            overwrite=True,
        )
        return _fact_json(fact)

    @router.patch("/api/memory/facts/{fact_id}")
    async def patch_memory_fact(
        request: Request,
        fact_id: int,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        memory: MemoryStore = request.app.state.memory
        value = payload.get("value") if isinstance(payload.get("value"), str) else None
        status = payload.get("status") if isinstance(payload.get("status"), str) else None
        fact = memory.update_fact(fact_id, value=value, status=status)
        if fact is None:
            raise HTTPException(status_code=404, detail="fact not found")
        return _fact_json(fact)

    @router.delete("/api/memory/facts/{fact_id}")
    async def delete_memory_fact(request: Request, fact_id: int) -> dict[str, Any]:
        memory: MemoryStore = request.app.state.memory
        if not memory.delete_fact(fact_id):
            raise HTTPException(status_code=404, detail="fact not found")
        return {"ok": True}

    @router.post("/api/memory/forget")
    async def forget_memory(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        query = payload.get("query")
        if not isinstance(query, str) or not query.strip():
            raise HTTPException(status_code=400, detail="query required")
        memory: MemoryStore = request.app.state.memory
        hits = memory.forget(query.strip())
        return {"facts": [_fact_json(item) for item in hits]}

    @router.get("/api/memory/episodes")
    async def list_memory_episodes(request: Request, status: str = "") -> dict[str, Any]:
        memory: MemoryStore = request.app.state.memory
        filter_status = None if status in {"", "all"} else status
        return {
            "episodes": [_episode_json(item) for item in memory.list_episodes(status=filter_status)]
        }

    @router.post("/api/memory/episodes/{episode_id}/confirm")
    async def confirm_memory_episode(request: Request, episode_id: int) -> dict[str, Any]:
        memory: MemoryStore = request.app.state.memory
        episode = memory.update_episode(episode_id, status=STATUS_ACTIVE)
        if episode is None:
            raise HTTPException(status_code=404, detail="episode not found")
        return _episode_json(episode)

    @router.get("/api/memory/style")
    async def list_memory_style(request: Request, status: str = "") -> dict[str, Any]:
        memory: MemoryStore = request.app.state.memory
        filter_status = None if status in {"", "all"} else status
        return {"style": [_style_json(item) for item in memory.list_style(status=filter_status)]}

    @router.post("/api/memory/style/{style_id}/confirm")
    async def confirm_memory_style(request: Request, style_id: int) -> dict[str, Any]:
        memory: MemoryStore = request.app.state.memory
        term = memory.confirm_style(style_id)
        if term is None:
            raise HTTPException(status_code=404, detail="style not found")
        if term.status != STATUS_CONFIRMED:
            raise HTTPException(status_code=409, detail="style not confirmed")
        return _style_json(term)

    @router.post("/api/memory/summarize-session")
    async def summarize_memory_session(
        request: Request,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body = payload or {}
        chat_id = body.get("chat_id")
        if not isinstance(chat_id, str) or not chat_id.strip():
            chat_id = DEFAULT_CHAT_ID
        sessions: SessionStore = request.app.state.sessions
        turns = sessions.history(chat_id.strip())
        if not turns:
            raise HTTPException(status_code=400, detail="session empty")
        llm = request.app.state.llm
        if llm is None:
            raise HTTPException(status_code=503, detail="llm not ready")
        try:
            summary = await summarize_turns(llm, turns)
        except (ValueError, TypeError, LLMError):
            logger.exception("summarize failed chat_id=%s", chat_id)
            raise HTTPException(status_code=502, detail="summarize failed") from None
        memory: MemoryStore = request.app.state.memory
        episode = memory.add_episode(summary, source_chat_id=chat_id, status=STATUS_PENDING)
        diary = memory.upsert_diary(summary)
        return {"episode": _episode_json(episode), "diary": _diary_json(diary)}

    @router.get("/api/memory/mood")
    async def get_memory_mood(request: Request) -> dict[str, Any]:
        memory: MemoryStore = request.app.state.memory
        mood = memory.get_mood()
        return {
            "energy": mood.energy,
            "irritation": mood.irritation,
            "affection": mood.affection,
            "cycle_enabled": memory.cycle_enabled,
        }

    @router.post("/api/memory/impressions/{impression_id}/confirm")
    async def confirm_memory_impression(request: Request, impression_id: int) -> dict[str, Any]:
        memory: MemoryStore = request.app.state.memory
        row = memory.update_impression(impression_id, status=STATUS_ACTIVE)
        if row is None:
            raise HTTPException(status_code=404, detail="impression not found")
        return _impression_json(row)

    @router.post("/api/memory/export")
    async def export_memory(request: Request) -> dict[str, Any]:
        memory: MemoryStore = request.app.state.memory
        dest = REPO_ROOT / "data" / "memory" / "export.md"
        path = memory.export_markdown(dest)
        return {"path": str(path)}

    return router


def _fact_json(fact: Fact) -> dict[str, Any]:
    return {
        "id": fact.id,
        "key": fact.key,
        "value": fact.value,
        "category": fact.category,
        "status": fact.status,
        "source": fact.source,
        "evidence": fact.evidence,
    }


def _episode_json(episode: Episode) -> dict[str, Any]:
    return {
        "id": episode.id,
        "summary": episode.summary,
        "happened_at": episode.happened_at,
        "source_chat_id": episode.source_chat_id,
        "status": episode.status,
        "embedding_id": episode.embedding_id,
    }


def _style_json(term: StyleTerm) -> dict[str, Any]:
    return {
        "id": term.id,
        "term": term.term,
        "meaning": term.meaning,
        "usage": term.usage,
        "status": term.status,
        "evidence": term.evidence,
        "count": term.count,
    }


def _diary_json(row: Diary) -> dict[str, Any]:
    return {"id": row.id, "day": row.day, "summary": row.summary}


def _impression_json(row: Impression) -> dict[str, Any]:
    return {
        "id": row.id,
        "text": row.text,
        "status": row.status,
        "source": row.source,
    }
