"""WebSocket 聊天、语音帧分发与 TTS 音频下发。"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from src.channels.chat_hub import ChatHub
from src.channels.voice import VoiceChannel, inbound_from_transcript, parse_user_audio_frame
from src.channels.web import (
    assistant_audio_frame,
    assistant_text_frame,
    parse_user_text_frame,
    user_transcript_frame,
)
from src.core.agent import Agent
from src.core.errors import BAD_REQUEST, human_message
from src.core.types import InboundMessage, OutboundMessage
from src.gateway import Gateway
from src.speech.constants import (
    STATUS_UNCLEAR,
    UNCLEAR_REPLY,
    USER_AUDIO_TYPE,
    VAD_LEVEL_TYPE,
)
from src.speech.debug_log import speech_debug
from src.speech.tts import SoVitsTts, TtsError

logger = logging.getLogger(__name__)


def build_ws_router() -> APIRouter:
    router = APIRouter()

    @router.websocket("/ws/chat")
    async def chat_socket(websocket: WebSocket) -> None:
        await websocket.accept()
        hub: ChatHub = websocket.app.state.chat_hub
        hub.add(websocket)
        gateway: Gateway = websocket.app.state.gateway
        try:
            while True:
                raw = await websocket.receive_text()
                await handle_socket_text(websocket, gateway, raw)
        except WebSocketDisconnect:
            logger.info("websocket disconnected")
        finally:
            hub.discard(websocket)

    return router


def log_socket_task(task: asyncio.Task[None]) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("background task failed name=%s", task.get_name(), exc_info=exc)


async def handle_socket_text(websocket: WebSocket, gateway: Gateway, raw: str) -> None:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        await _send_error(websocket, None, BAD_REQUEST)
        return
    if not isinstance(payload, dict):
        await _send_error(websocket, None, BAD_REQUEST)
        return

    if payload.get("type") == VAD_LEVEL_TYPE:
        _log_vad_level(payload)
        return
    if payload.get("type") == USER_AUDIO_TYPE:
        task = asyncio.create_task(handle_user_audio(websocket, gateway, payload))
        task.add_done_callback(log_socket_task)
        return

    inbound = parse_user_text_frame(payload)
    if isinstance(inbound, str):
        await _send_error(websocket, payload.get("message_id"), inbound)
        return
    await _run_inbound(websocket, gateway, inbound)


async def handle_user_audio(
    websocket: WebSocket,
    gateway: Gateway,
    payload: dict[str, Any],
) -> None:
    parsed = parse_user_audio_frame(payload)
    if isinstance(parsed, str):
        await _send_error(websocket, payload.get("message_id"), parsed)
        return
    speech_debug(
        "slice",
        message_id=parsed.message_id,
        bytes=len(parsed.audio),
        mime=parsed.mime,
    )
    voice = getattr(websocket.app.state, "voice", None)
    if not isinstance(voice, VoiceChannel):
        logger.error("voice channel missing message_id=%s", parsed.message_id)
        await _send_unclear(websocket, parsed.message_id, "")
        return
    result = await voice.transcribe(parsed)
    await websocket.send_json(
        user_transcript_frame(parsed.message_id, result.text, unclear=result.unclear)
    )
    if result.unclear:
        await _send_unclear(websocket, parsed.message_id, result.text)
        return
    await _run_inbound(websocket, gateway, inbound_from_transcript(parsed.message_id, result.text))


async def send_assistant_audio(websocket: WebSocket, outbound: OutboundMessage) -> None:
    speech_ja = outbound.speech_ja
    if not speech_ja:
        return
    tts = getattr(websocket.app.state, "tts", None)
    if not isinstance(tts, SoVitsTts):
        return
    try:
        clip = await tts.synthesize_to_cache(speech_ja, outbound.emotion)
    except TtsError:
        logger.warning("tts failed message_id=%s", outbound.message_id)
        await _send_tts_failed(websocket, outbound.message_id)
        return
    outbound.audio_url = f"/media/tts/{clip.audio_id}"
    await websocket.send_json(
        assistant_audio_frame(
            outbound,
            url=outbound.audio_url,
            duration_ms=clip.duration_ms,
        )
    )


async def _run_inbound(
    websocket: WebSocket,
    gateway: Gateway,
    inbound: InboundMessage,
) -> None:
    await websocket.send_json(
        {"type": "status", "message_id": inbound.message_id, "state": "thinking"}
    )
    if isinstance(gateway, Gateway):
        result = await gateway.handle(inbound, translate=False, run_extract=False)
    else:
        result = await gateway.handle(inbound)
    if result.error_code or result.outbound is None:
        await _send_error(
            websocket,
            inbound.message_id,
            result.error_code or "INTERNAL",
        )
        await websocket.send_json(
            {"type": "status", "message_id": inbound.message_id, "state": "idle"}
        )
        return

    outbound = result.outbound
    if result.replay:
        await websocket.send_json({"type": "duplicate", "message_id": inbound.message_id})
    await websocket.send_json(assistant_text_frame(outbound))

    agent = gateway.agent if isinstance(gateway, Gateway) else None
    if not result.replay and isinstance(agent, Agent):
        agent.schedule_extract(inbound.chat_id)

    tts = getattr(websocket.app.state, "tts", None)
    if isinstance(tts, SoVitsTts) and not outbound.speech_ja and isinstance(agent, Agent):
        if tts.is_available():
            await agent.ensure_speech_ja(outbound)
        else:
            await _send_tts_failed(websocket, outbound.message_id)
            await websocket.send_json(
                {"type": "status", "message_id": inbound.message_id, "state": "idle"}
            )
            return

    await send_assistant_audio(websocket, outbound)
    await websocket.send_json({"type": "status", "message_id": inbound.message_id, "state": "idle"})


async def _send_tts_failed(websocket: WebSocket, message_id: str) -> None:
    await websocket.send_json(
        {
            "type": "status",
            "message_id": message_id,
            "state": "tts_failed",
        }
    )


async def _send_unclear(websocket: WebSocket, message_id: str, text: str) -> None:
    del text
    await websocket.send_json(
        {
            "type": "status",
            "message_id": message_id,
            "state": STATUS_UNCLEAR,
            "message": UNCLEAR_REPLY,
        }
    )
    await websocket.send_json({"type": "status", "message_id": message_id, "state": "idle"})


async def _send_error(websocket: WebSocket, message_id: object, code: str) -> None:
    frame: dict[str, Any] = {
        "type": "error",
        "code": code,
        "message": human_message(code),
    }
    if isinstance(message_id, str) and message_id:
        frame["message_id"] = message_id
    await websocket.send_json(frame)


def _log_vad_level(payload: dict[str, Any]) -> None:
    speech_debug(
        "vad",
        band=f"{_as_float(payload.get('band')):.3f}",
        floor=f"{_as_float(payload.get('floor')):.3f}",
        peak=f"{_as_float(payload.get('peak')):.3f}",
        rec=1 if payload.get("recording") else 0,
        voice=1 if payload.get("voice") else 0,
    )


def _as_float(value: object) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    return 0.0
