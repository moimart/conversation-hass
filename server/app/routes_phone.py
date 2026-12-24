"""/ws/phone — Asterisk's WebSocket media channel dials this for each call to
PAL's extension (see phone.py). LAN-only: the gateway never proxies it."""
from __future__ import annotations

import asyncio
import base64
import hmac
import logging
import os

from urllib.parse import parse_qs

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import PlainTextResponse

log = logging.getLogger("hal.phone")
router = APIRouter()


def phone_allowed(headers, query) -> bool:
    """PAL_PHONE_KEY set → the caller must present it (Basic auth password from
    Asterisk's websocket_client.conf, or ?key=). Unset → LAN trust, unless
    HAL_REQUIRE_TOKEN is on, which then refuses phone calls outright."""
    from .pairing import require_token_enabled
    key = os.environ.get("PAL_PHONE_KEY", "").strip()
    if not key:
        return not require_token_enabled()
    given = query.get("key", "")
    auth = headers.get("authorization", "")
    if auth.lower().startswith("basic "):
        try:
            given = base64.b64decode(auth[6:].strip()).decode().split(":", 1)[-1]
        except Exception:
            given = ""
    return bool(given) and hmac.compare_digest(given.encode(), key.encode())


@router.websocket("/ws/phone")
async def ws_phone(websocket: WebSocket):
    from .main import _get_state
    from .phone import (PhoneCall, phone_settings, phone_voice, register_call,
                        run_private_turn, silero_prob, unregister_call)
    state = _get_state(websocket.app)
    if not phone_allowed(websocket.headers, websocket.query_params):
        await websocket.close(code=1008)
        return
    offered = [p.strip() for p in websocket.headers.get("sec-websocket-protocol", "").split(",") if p.strip()]
    await websocket.accept(subprotocol="media" if "media" in offered else None)

    caller = websocket.query_params.get("caller") or ""
    call_id = websocket.query_params.get("call") or ""
    missed = websocket.query_params.get("missed") or ""
    pipeline = getattr(state, "pipeline", None)
    transcriber = getattr(pipeline, "transcriber", None)
    tts = getattr(state, "tts_engine", None)
    conversation = getattr(state, "conversation", None)
    if transcriber is None or tts is None or conversation is None:
        log.warning("[phone] server not ready, refusing the call")
        await websocket.close(code=1013)
        return

    async def transcribe(pcm: bytes) -> str:
        import numpy as np
        audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        try:
            return await transcriber.transcribe(audio) or ""
        except Exception:
            log.warning("[phone] transcription failed", exc_info=True)
            return ""

    async def synthesize(text: str, origin: str):
        try:
            return await tts.synthesize(text, voice=phone_voice(state) or None)
        except Exception:
            log.warning("[phone] TTS failed", exc_info=True)
            return None

    async def run_turn(origin: str, text: str):
        return await run_private_turn(state, origin, text)

    async def receive():
        try:
            msg = await websocket.receive()
        except WebSocketDisconnect:
            return ("close", None)
        if msg.get("type") == "websocket.disconnect":
            return ("close", None)
        if msg.get("bytes") is not None:
            return ("bytes", msg["bytes"])
        if msg.get("text") is not None:
            return ("text", msg["text"])
        return ("text", "")

    async def send_text(s: str):
        try:
            await websocket.send_text(s)
        except Exception:
            pass

    async def send_bytes(b: bytes):
        await websocket.send_bytes(b)

    try:
        prob = await asyncio.to_thread(silero_prob)
    except Exception:
        log.error("[phone] VAD unavailable, refusing the call", exc_info=True)
        await websocket.close(code=1011)
        return

    settings = phone_settings(getattr(state, "runtime_config", None))
    if missed:
        # Back from a forward nobody answered (the dialplan dials PAL again).
        settings["greeting"] = missed_greeting(state, missed)
    call = PhoneCall(send_text=send_text, send_bytes=send_bytes, receive=receive,
                     transcribe=transcribe, run_turn=run_turn, synthesize=synthesize,
                     speech_prob=prob, caller=caller, call_id=call_id, missed=missed,
                     put_through=lambda o, t: _put_through(state, o, t), **settings)
    register_call(call)
    try:
        await call.run()
    except Exception:
        log.error("[phone] call failed", exc_info=True)
    finally:
        unregister_call(call)
        try:
            await websocket.close()
        except Exception:
            pass


def _put_through(state, o: str, target: str) -> str:
    from .phonebook_tools import put_through
    return put_through(state, o, target)


def missed_greeting(state, number: str) -> str:
    book = getattr(state, "phonebook", None)
    name = book.name_for(number) if book is not None else ""
    from .phonebook import spoken
    where = name or spoken("".join(c for c in number if c.isdigit())[:17])
    return f"Nobody answered at {where}. Anything else?"


@router.post("/api/phone/forward")
async def phone_forward(request: Request):
    """Asked by the dialplan after PAL's leg of a call ends: the extension to
    put the caller through to, or an empty body (hang up). Body is form data
    (Asterisk CURL() POST): call=<the call id PAL got>&key=<PAL_PHONE_KEY>."""
    from .phone import take_forward
    raw = (await request.body())[:2048].decode("utf-8", "replace")
    form = {k: v[0] for k, v in parse_qs(raw).items() if v}
    if not phone_allowed(request.headers, form):
        return PlainTextResponse("", status_code=403)
    number = take_forward(form.get("call", ""))
    if number:
        log.info(f"[phone] dialplan: forward call {form.get('call', '')[:24]} to {number}")
    return PlainTextResponse(number)
