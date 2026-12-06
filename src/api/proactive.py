"""主动搭话 HTTP 路由与触发逻辑。"""

from __future__ import annotations

import logging
import os
import time
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, FastAPI, HTTPException, Request

from src.api.vision import foreground_json, string_list
from src.channels.chat_hub import ChatHub
from src.channels.web import assistant_audio_frame, assistant_text_frame
from src.core.agent import Agent
from src.core.policy.local import (
    DEFAULT_COOLDOWN_S,
    DEFAULT_IDLE_TIMEOUT_S,
    generate_proactive_prompt,
)
from src.core.proactive import decide_proactive, should_attach_foreground
from src.core.session import SessionStore
from src.core.types import InboundMessage, OutboundMessage
from src.gateway import Gateway
from src.memory.constants import DEFAULT_CHAT_ID
from src.speech.tts import SoVitsTts, TtsError
from src.vision.constants import (
    DEFAULT_FOCUS_IDLE_TIMEOUT_S,
    DEFAULT_JPEG_QUALITY,
    DEFAULT_MAX_SIDE_PX,
    DEFAULT_TITLE_COOLDOWN_S,
    DEFAULT_USE_SCREENSHOT,
    DEFAULT_USE_TITLE,
    DEFAULT_VISION_ENABLED,
)
from src.vision.foreground import read_foreground
from src.vision.see_screen import CHANNEL_LOCAL, see_screen

logger = logging.getLogger(__name__)


def build_proactive_router(settings: dict[str, Any]) -> APIRouter:
    router = APIRouter()

    @router.get("/api/proactive/status")
    async def get_proactive_status(request: Request) -> dict[str, Any]:
        proactive_cfg = settings.get("proactive") or {}
        vision_cfg = settings.get("vision") or {}
        sessions: SessionStore = request.app.state.sessions
        last_activity = sessions.last_activity_time(DEFAULT_CHAT_ID)
        return {
            "enabled": bool(proactive_cfg.get("enabled", False)),
            "do_not_disturb": bool(getattr(request.app.state, "do_not_disturb", False)),
            "idle_timeout_s": int(proactive_cfg.get("idle_timeout_s", DEFAULT_IDLE_TIMEOUT_S)),
            "cooldown_s": int(proactive_cfg.get("cooldown_s", DEFAULT_COOLDOWN_S)),
            "last_activity_ms": int(last_activity * 1000) if last_activity else None,
            "vision_enabled": bool(vision_cfg.get("enabled", DEFAULT_VISION_ENABLED)),
            "use_title": bool(vision_cfg.get("use_title", DEFAULT_USE_TITLE)),
            "use_screenshot": bool(vision_cfg.get("use_screenshot", DEFAULT_USE_SCREENSHOT)),
            "vision_paused": bool(getattr(request.app.state, "vision_paused", False)),
        }

    @router.post("/api/proactive/trigger")
    async def trigger_proactive(request: Request) -> dict[str, Any]:
        return await _trigger_proactive(request.app, settings)

    @router.post("/api/proactive/dnd")
    async def toggle_dnd(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        enabled = payload.get("enabled")
        if not isinstance(enabled, bool):
            raise HTTPException(status_code=400, detail="enabled must be boolean")
        request.app.state.do_not_disturb = enabled
        logger.info("proactive dnd enabled=%s", enabled)
        return {"do_not_disturb": enabled}

    return router


async def _trigger_proactive(app: FastAPI, settings: dict[str, Any]) -> dict[str, Any]:
    proactive_cfg = settings.get("proactive") or {}
    vision_cfg = settings.get("vision") or {}
    sessions: SessionStore = app.state.sessions
    now = time.time()
    vision_on = bool(vision_cfg.get("enabled", DEFAULT_VISION_ENABLED))
    use_title = vision_on and bool(vision_cfg.get("use_title", DEFAULT_USE_TITLE))
    use_screenshot = vision_on and bool(vision_cfg.get("use_screenshot", DEFAULT_USE_SCREENSHOT))
    title_cooldown_s = float(vision_cfg.get("title_cooldown_s", DEFAULT_TITLE_COOLDOWN_S))
    focus_idle_timeout_s = float(
        vision_cfg.get("focus_idle_timeout_s", DEFAULT_FOCUS_IDLE_TIMEOUT_S)
    )
    vision_paused = bool(getattr(app.state, "vision_paused", False))

    foreground = read_foreground() if use_title or use_screenshot else None
    last_seen = getattr(app.state, "last_seen_foreground_signature", None)
    last_commented = getattr(app.state, "last_commented_foreground_signature", None)
    last_title_comment_at = float(getattr(app.state, "last_title_comment_at", 0.0))

    decision = decide_proactive(
        enabled=bool(proactive_cfg.get("enabled", False)),
        do_not_disturb=bool(getattr(app.state, "do_not_disturb", False)),
        now=now,
        last_activity=sessions.last_activity_time(DEFAULT_CHAT_ID),
        started_at=float(getattr(app.state, "started_at", now)),
        last_proactive=float(getattr(app.state, "last_proactive_time", 0.0)),
        idle_timeout_s=float(proactive_cfg.get("idle_timeout_s", DEFAULT_IDLE_TIMEOUT_S)),
        cooldown_s=float(proactive_cfg.get("cooldown_s", DEFAULT_COOLDOWN_S)),
        foreground=foreground,
        last_seen_signature=last_seen,
        last_commented_signature=last_commented,
        last_title_comment_at=last_title_comment_at,
        title_cooldown_s=title_cooldown_s,
        focus_idle_timeout_s=focus_idle_timeout_s,
        use_title=use_title,
    )
    if foreground is not None:
        app.state.last_seen_foreground_signature = foreground.signature
    if not decision.allowed:
        return {
            "triggered": False,
            "reason": decision.reason,
            "foreground": foreground_json(foreground) if foreground else None,
        }

    attach = should_attach_foreground(
        decision_reason=decision.reason,
        foreground=foreground,
        last_commented_signature=last_commented,
        last_title_comment_at=last_title_comment_at,
        now=now,
        title_cooldown_s=title_cooldown_s,
        use_title=use_title,
    )
    prompt_foreground = foreground if attach else None
    screen_description = None
    screen_meta: dict[str, Any] | None = None
    if attach and use_screenshot and not vision_paused:
        sight = await see_screen(
            getattr(app.state, "llm", None),
            channel=CHANNEL_LOCAL,
            paused=False,
            use_screenshot=True,
            foreground=foreground,
            process_blacklist=string_list(vision_cfg.get("process_blacklist")),
            title_keywords_blacklist=string_list(vision_cfg.get("title_keywords_blacklist")),
            max_side_px=int(vision_cfg.get("max_side_px", DEFAULT_MAX_SIDE_PX)),
            jpeg_quality=int(vision_cfg.get("jpeg_quality", DEFAULT_JPEG_QUALITY)),
            vision_model=os.environ.get("LLM_VISION_MODEL") or None,
        )
        screen_description = sight.description
        screen_meta = {
            "blocked": sight.blocked,
            "reason": sight.reason,
            "has_description": bool(sight.description),
        }

    inbound = InboundMessage(
        message_id=str(uuid4()),
        channel="web",
        chat_type="system",
        chat_id=DEFAULT_CHAT_ID,
        sender_id="system",
        sender_name="system",
        text=generate_proactive_prompt(
            reason=decision.reason or "idle",
            foreground=prompt_foreground,
            screen_description=screen_description,
        ),
        created_at=now,
        raw_type="proactive",
        vision=(
            {"description": screen_description, "persist": False} if screen_description else None
        ),
    )
    gateway: Gateway = app.state.gateway
    result = await gateway.handle(inbound, translate=False, run_extract=False)
    if result.error_code or result.outbound is None:
        logger.warning(
            "proactive agent failed reason=%s error=%s",
            "agent_failed",
            result.error_code,
        )
        return {
            "triggered": False,
            "reason": "agent_failed",
            "error": result.error_code,
        }

    outbound = result.outbound
    app.state.last_proactive_time = now
    if attach and foreground is not None and not foreground.is_self:
        app.state.last_commented_foreground_signature = foreground.signature
        app.state.last_title_comment_at = now

    hub: ChatHub = app.state.chat_hub
    await hub.broadcast_json(assistant_text_frame(outbound))
    audio_url = await _prepare_and_synthesize_audio(app, gateway, outbound)
    if audio_url:
        await hub.broadcast_json(assistant_audio_frame(outbound, url=audio_url))
    await hub.broadcast_json({"type": "status", "message_id": outbound.message_id, "state": "idle"})
    logger.info(
        "proactive triggered message_id=%s reason=%s scene=%s screen=%s clients=%s",
        outbound.message_id,
        decision.reason,
        None if prompt_foreground is None else prompt_foreground.scene,
        bool(screen_description),
        hub.client_count(),
    )
    return {
        "triggered": True,
        "message_id": outbound.message_id,
        "reason": decision.reason,
        "texts": outbound.texts,
        "emotion": outbound.emotion,
        "audio_url": audio_url,
        "foreground": foreground_json(prompt_foreground),
        "screen": screen_meta,
    }


async def _prepare_and_synthesize_audio(
    app: FastAPI,
    gateway: Gateway,
    outbound: OutboundMessage,
) -> str | None:
    tts = getattr(app.state, "tts", None)
    if not isinstance(tts, SoVitsTts) or not tts.is_available():
        return None
    if not outbound.speech_ja and isinstance(gateway.agent, Agent):
        await gateway.agent.ensure_speech_ja(outbound)
    speech_ja = outbound.speech_ja
    if not speech_ja:
        return None
    try:
        clip = await tts.synthesize_to_cache(speech_ja, outbound.emotion)
    except TtsError:
        logger.warning("proactive tts failed message_id=%s", outbound.message_id)
        return None
    outbound.audio_url = f"/media/tts/{clip.audio_id}"
    return outbound.audio_url
