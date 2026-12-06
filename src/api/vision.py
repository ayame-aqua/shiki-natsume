"""本地看屏与前台窗口 HTTP 路由。"""

from __future__ import annotations

import logging
import os
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from src.vision.constants import (
    DEFAULT_JPEG_QUALITY,
    DEFAULT_MAX_SIDE_PX,
    DEFAULT_USE_SCREENSHOT,
    DEFAULT_USE_TITLE,
    DEFAULT_VISION_ENABLED,
)
from src.vision.foreground import ForegroundInfo, read_foreground
from src.vision.see_screen import CHANNEL_LOCAL, see_screen

logger = logging.getLogger(__name__)


def foreground_json(info: ForegroundInfo | None) -> dict[str, Any] | None:
    if info is None:
        return None
    return {
        "title": info.title,
        "process": info.process,
        "scene": info.scene,
        "is_self": info.is_self,
    }


def string_list(value: object) -> list[str] | None:
    if value is None or not isinstance(value, list):
        return None
    return [str(item) for item in value if str(item).strip()]


def build_vision_router(settings: dict[str, Any]) -> APIRouter:
    router = APIRouter()

    @router.get("/api/vision/foreground")
    async def get_foreground() -> dict[str, Any]:
        """本机冒烟：看当前前台标题/场景。不截屏。"""
        info = read_foreground()
        if info is None:
            return {"available": False}
        return {
            "available": True,
            "title": info.title,
            "process": info.process,
            "scene": info.scene,
            "is_self": info.is_self,
            "signature": info.signature,
        }

    @router.get("/api/vision/status")
    async def get_vision_status(request: Request) -> dict[str, Any]:
        vision_cfg = settings.get("vision") or {}
        return {
            "enabled": bool(vision_cfg.get("enabled", DEFAULT_VISION_ENABLED)),
            "use_title": bool(vision_cfg.get("use_title", DEFAULT_USE_TITLE)),
            "use_screenshot": bool(vision_cfg.get("use_screenshot", DEFAULT_USE_SCREENSHOT)),
            "paused": bool(getattr(request.app.state, "vision_paused", False)),
            "max_side_px": int(vision_cfg.get("max_side_px", DEFAULT_MAX_SIDE_PX)),
        }

    @router.post("/api/vision/pause")
    async def set_vision_pause(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        enabled = payload.get("paused")
        if not isinstance(enabled, bool):
            raise HTTPException(status_code=400, detail="paused must be boolean")
        request.app.state.vision_paused = enabled
        logger.info("vision paused=%s", enabled)
        return {"paused": enabled}

    @router.post("/api/vision/see_screen")
    async def api_see_screen(request: Request) -> dict[str, Any]:
        """本机主动看一眼。不写记忆，不给 QQ 用。"""
        vision_cfg = settings.get("vision") or {}
        sight = await see_screen(
            getattr(request.app.state, "llm", None),
            channel=CHANNEL_LOCAL,
            paused=bool(getattr(request.app.state, "vision_paused", False)),
            use_screenshot=bool(vision_cfg.get("use_screenshot", DEFAULT_USE_SCREENSHOT)),
            process_blacklist=string_list(vision_cfg.get("process_blacklist")),
            title_keywords_blacklist=string_list(vision_cfg.get("title_keywords_blacklist")),
            max_side_px=int(vision_cfg.get("max_side_px", DEFAULT_MAX_SIDE_PX)),
            jpeg_quality=int(vision_cfg.get("jpeg_quality", DEFAULT_JPEG_QUALITY)),
            vision_model=os.environ.get("LLM_VISION_MODEL") or None,
        )
        return {
            "description": sight.description,
            "blocked": sight.blocked,
            "paused": sight.paused,
            "reason": sight.reason,
            "foreground": foreground_json(sight.foreground),
        }

    return router
