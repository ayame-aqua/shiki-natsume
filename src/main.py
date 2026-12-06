"""四季夏目应用入口：装配运行时并挂载 HTTP / WebSocket 路由。"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from src.api.memory import build_memory_router
from src.api.proactive import build_proactive_router
from src.api.vision import build_vision_router
from src.api.ws import (
    build_ws_router,
    log_socket_task,
)
from src.api.ws import (
    handle_user_audio as _handle_user_audio,
)
from src.api.ws import (
    send_assistant_audio as _send_assistant_audio,
)
from src.channels.chat_hub import ChatHub
from src.channels.voice import VoiceChannel
from src.config import REPO_ROOT, load_config
from src.core.agent import Agent
from src.core.living_notes import LivingNotesStore
from src.core.llm import LLMClient, LLMError
from src.core.persona import split_persona
from src.core.session import SessionStore
from src.gateway import Gateway
from src.memory.constants import (
    DEFAULT_CYCLE_ENABLED,
    DEFAULT_DIARY_KEEP,
    DEFAULT_EPISODE_MIN_SCORE,
    DEFAULT_EXTRACT_EVERY_N,
    DEFAULT_MOOD_DECAY_PER_HOUR,
    DEFAULT_RETRIEVE_K,
    DEFAULT_STYLE_MAX,
    VECTOR_BACKEND_LANCEDB,
)
from src.memory.store import MemoryStore
from src.speech.asr import build_asr
from src.speech.constants import (
    DEFAULT_ASR_MODEL,
    DEFAULT_CACHE_DIR,
    DEFAULT_GPT_WEIGHTS,
    DEFAULT_REF_DIR,
    DEFAULT_SOVITS_WEIGHTS,
    DEFAULT_TTS_API_BASE,
    DEFAULT_TTS_TIMEOUT_S,
    TTS_TEXT_LANG,
)
from src.speech.tts import SoVitsTts

__all__ = ["_handle_user_audio", "_send_assistant_audio", "app", "create_app", "main"]

logger = logging.getLogger(__name__)
WEB_DIR = REPO_ROOT / "web"


def _attach_runtime(
    app: FastAPI,
    settings: dict[str, Any],
    *,
    persona_path: str,
    max_turns: int,
    dedup_ttl_s: float,
) -> None:
    try:
        llm = _build_llm(settings)
    except LLMError:
        logger.exception("llm client init failed")
        llm = None
    sessions = SessionStore(max_turns=max_turns * 2)
    memory_cfg = settings.get("memory") or {}
    sqlite_path = _resolve_path(memory_cfg.get("sqlite_path"), "data/memory.sqlite")
    vector_path = _resolve_path(memory_cfg.get("vector_path"), "data/vectors")
    backend = str(memory_cfg.get("vector_backend", VECTOR_BACKEND_LANCEDB))
    if backend != VECTOR_BACKEND_LANCEDB:
        logger.warning("memory vector_backend=%s unsupported, using lancedb", backend)
    retrieve_k = int(memory_cfg.get("retrieve_k", DEFAULT_RETRIEVE_K))
    style_max = int(memory_cfg.get("style_max", DEFAULT_STYLE_MAX))
    min_score = float(memory_cfg.get("episode_min_score", DEFAULT_EPISODE_MIN_SCORE))
    extract_every_n = int(memory_cfg.get("extract_every_n", DEFAULT_EXTRACT_EVERY_N))
    diary_keep = int(memory_cfg.get("diary_keep", DEFAULT_DIARY_KEEP))
    mood_cfg = memory_cfg.get("mood") or {}
    memory = MemoryStore(
        sqlite_path,
        seed=True,
        vector_path=vector_path,
        retrieve_k=retrieve_k,
        style_max=style_max,
        min_score=min_score,
        mood_enabled=bool(mood_cfg.get("enabled", True)),
        mood_decay_per_hour=float(mood_cfg.get("decay_per_hour", DEFAULT_MOOD_DECAY_PER_HOUR)),
        cycle_enabled=bool(mood_cfg.get("cycle_enabled", DEFAULT_CYCLE_ENABLED)),
        diary_keep=diary_keep,
    )
    living_notes = LivingNotesStore(REPO_ROOT / "data" / "living_notes.json")
    agent = (
        Agent(
            persona_path=persona_path,
            llm=llm,
            sessions=sessions,
            memory=memory,
            living_notes=living_notes,
            extract_every_n=extract_every_n,
        )
        if llm is not None
        else None
    )
    proactive_cfg = settings.get("proactive") or {}
    app.state.gateway = Gateway(dedup_ttl_s=dedup_ttl_s, agent=agent)
    app.state.memory = memory
    app.state.sessions = sessions
    app.state.llm = llm
    app.state.persona_path = persona_path
    app.state.llm_ready = llm is not None
    app.state.chat_hub = ChatHub()
    app.state.started_at = time.time()
    app.state.last_proactive_time = 0.0
    app.state.do_not_disturb = bool(proactive_cfg.get("do_not_disturb", False))
    app.state.last_seen_foreground_signature = None
    app.state.last_commented_foreground_signature = None
    app.state.last_title_comment_at = 0.0
    app.state.vision_paused = False

    speech_cfg = settings.get("speech") or {}
    app.state.tts = SoVitsTts(
        api_base=str(speech_cfg.get("tts_api_base", DEFAULT_TTS_API_BASE)),
        ref_dir=_resolve_path(speech_cfg.get("tts_ref_dir"), DEFAULT_REF_DIR),
        cache_dir=_resolve_path(speech_cfg.get("tts_cache_dir"), DEFAULT_CACHE_DIR),
        timeout_s=float(speech_cfg.get("tts_timeout_s", DEFAULT_TTS_TIMEOUT_S)),
        text_lang=str(speech_cfg.get("tts_text_lang", TTS_TEXT_LANG)),
        gpt_weights=_resolve_path(speech_cfg.get("tts_gpt_weights"), DEFAULT_GPT_WEIGHTS),
        sovits_weights=_resolve_path(speech_cfg.get("tts_sovits_weights"), DEFAULT_SOVITS_WEIGHTS),
    )
    asr_model = str(speech_cfg.get("asr_model", DEFAULT_ASR_MODEL))
    channels_cfg = settings.get("channels") or {}
    voice_on = bool((channels_cfg.get("voice") or {}).get("enabled", True))
    if voice_on:
        asr = build_asr(asr_model)
        app.state.asr = asr
        app.state.voice = VoiceChannel(asr)
    else:
        app.state.asr = None
        app.state.voice = None


def _resolve_path(value: object, default: str) -> Path:
    raw = str(value) if value else default
    return Path(raw) if os.path.isabs(raw) else REPO_ROOT / raw


def _start_asr_warmup(app: FastAPI) -> asyncio.Task[None] | None:
    asr = getattr(app.state, "asr", None)
    if asr is None:
        return None
    task = asyncio.create_task(asr.warmup())
    task.add_done_callback(log_socket_task)
    return task


def _build_llm(config: dict[str, Any]) -> LLMClient:
    llm_cfg = config.get("llm") or {}
    timeout_s = float(llm_cfg.get("timeout_s", 60))
    disable_thinking = bool(llm_cfg.get("disable_thinking", True))
    api_key = os.environ.get("LLM_API_KEY", "")
    base_url = os.environ.get("LLM_BASE_URL", "https://api.deepseek.com")
    model = os.environ.get("LLM_MODEL", "deepseek-flash")
    return LLMClient(
        api_key=api_key,
        base_url=base_url,
        model=model,
        timeout_s=timeout_s,
        disable_thinking=disable_thinking,
    )


def create_app(config: dict[str, Any] | None = None) -> FastAPI:
    settings = config if config is not None else load_config()
    persona_rel = str(settings.get("character", "characters/natsume.md"))
    persona_path = persona_rel if os.path.isabs(persona_rel) else str(REPO_ROOT / persona_rel)
    session_cfg = settings.get("session") or {}
    max_turns = int(session_cfg.get("max_turns", 20))
    gateway_cfg = settings.get("gateway") or {}
    dedup_ttl_s = float(gateway_cfg.get("dedup_ttl_s", 600))
    server_cfg = settings.get("server") or {}

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
        logger.info(
            "natsume web listening host=%s port=%s llm_ready=%s",
            server_cfg.get("host", "127.0.0.1"),
            server_cfg.get("port", 8787),
            app.state.llm_ready,
        )
        warmup = _start_asr_warmup(app)
        try:
            yield
        finally:
            if warmup is not None:
                warmup.cancel()
            gateway: Gateway | None = getattr(app.state, "gateway", None)
            if gateway is not None and isinstance(gateway.agent, Agent):
                await gateway.agent.aclose()
            llm: LLMClient | None = getattr(app.state, "llm", None)
            if llm is not None:
                await llm.aclose()

    app = FastAPI(title="shiki-natsume", lifespan=lifespan)
    _attach_runtime(
        app,
        settings,
        persona_path=persona_path,
        max_turns=max_turns,
        dedup_ttl_s=dedup_ttl_s,
    )

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {"ok": True, "llm_ready": bool(getattr(app.state, "llm_ready", False))}

    @app.get("/api/character")
    async def character() -> dict[str, Any]:
        meta, _body = split_persona(persona_path)
        name = meta.get("name") if isinstance(meta.get("name"), str) else "四季夏目"
        return {"name": name}

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(WEB_DIR / "index.html")

    @app.get("/media/tts/{audio_id}")
    async def tts_media(audio_id: str) -> FileResponse:
        tts: SoVitsTts | None = getattr(app.state, "tts", None)
        if tts is None:
            raise HTTPException(status_code=404, detail="tts not ready")
        path = tts.clip_path(audio_id)
        if path is None:
            raise HTTPException(status_code=404, detail="clip not found")
        return FileResponse(path, media_type="audio/wav")

    app.include_router(build_memory_router(WEB_DIR))
    app.include_router(build_vision_router(settings))
    app.include_router(build_proactive_router(settings))
    app.include_router(build_ws_router())

    if WEB_DIR.is_dir():
        app.mount("/assets", StaticFiles(directory=WEB_DIR), name="assets")
    live2d_dir = WEB_DIR / "live2d"
    if live2d_dir.is_dir():
        app.mount("/live2d", StaticFiles(directory=live2d_dir), name="live2d")
    return app


app = create_app()


def main() -> None:
    import uvicorn

    settings = load_config()
    server = settings.get("server") or {}
    host = str(server.get("host", "127.0.0.1"))
    port = int(server.get("port", 8787))
    uvicorn.run("src.main:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    main()
