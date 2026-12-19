"""Extra kiosks: more Raspberry Pi hubs on one PAL server.

The main kiosk (the hub) keeps its own path in routes_ws (`state.audio_websocket`,
`state.pipeline`, the hub's HA device). Every EXTRA kiosk connects to
`/ws/audio?kiosk=<id>&name=<Name>` and is handled here:

  * its own AudioPipeline (own VAD; the STT client and speaker filter are the
    main pipeline's), its own wake word / follow-up state;
  * its turns run as private turns with origin "kiosk:<id>" (like phone calls):
    the reply, state and turn-specific views go to that kiosk only
    (`main.send_to_device` routes "kiosk:" tokens here);
  * household-wide messages reach it through the satellite fan-out
    (`main.send_to_satellites` / `speak_to_satellites` also call `broadcast` /
    `speak_all`);
  * its own Home Assistant device (mqtt_bridge kiosk_* methods).

Known kiosks (name + per-kiosk settings) persist in `runtime/kiosks.json`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("hal.kiosks")

PREFIX = "kiosk:"
MAIN_IDS = ("", "main")
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
DEFAULT_PATH = Path(os.environ.get(
    "PAL_KIOSKS_PATH",
    str(Path(__file__).resolve().parent.parent / "runtime" / "kiosks.json")))
PING_S = 15.0
PONG_TIMEOUT_S = 45.0
TURN_TIMEOUT_S = 90.0
# Messages a kiosk can't use (live WebRTC streams and intercom are main-kiosk
# only for now; phones fetch tts_play audio over HTTP, a kiosk gets the bytes).
NOT_FOR_KIOSKS = {"tts_play", "stream_start", "stream_stop", "webrtc_signal"}
SETTINGS = ("orientation", "orb_side", "start_muted", "tts_volume")
ORIENTATIONS = ("landscape", "portrait")
ORB_SIDES = ("left", "right")


def clean_id(raw) -> str | None:
    """The kiosk id from `?kiosk=`, or None for the main kiosk."""
    kid = str(raw or "").strip().lower()
    if kid in MAIN_IDS:
        return None
    return kid if _ID_RE.match(kid) else ""      # "" = invalid → refuse


def clean_name(raw, kid: str) -> str:
    name = " ".join(str(raw or "").split())[:40]
    return name or kid.replace("-", " ").title()


def origin_of(kid: str) -> str:
    return PREFIX + kid


def id_of(origin) -> str | None:
    o = str(origin or "")
    return o[len(PREFIX):] if o.startswith(PREFIX) else None


def is_kiosk_origin(origin) -> bool:
    return id_of(origin) is not None


@dataclass
class Kiosk:
    id: str
    name: str
    orientation: str = "landscape"
    orb_side: str = "right"
    start_muted: bool = False
    tts_volume: float = 0.7
    # live (not persisted)
    ws: object = None
    pipeline: object = None
    mic_muted: bool = False
    display_state: str = "on"
    display_available: bool = True
    last_snapshot: bytes | None = None
    connected_at: float = 0.0
    wake: bool = False
    awaiting_followup: bool = False
    followup_since: float = 0.0
    buffer: list = field(default_factory=list)
    turn_task: object = None

    @property
    def origin(self) -> str:
        return origin_of(self.id)

    @property
    def connected(self) -> bool:
        return self.ws is not None

    def to_json(self) -> dict:
        return {"id": self.id, "name": self.name, **{k: getattr(self, k) for k in SETTINGS}}

    def summary(self) -> dict:
        return {"id": self.id, "name": self.name, "connected": self.connected,
                "orientation": self.orientation, "orb_side": self.orb_side}


class KioskRegistry:
    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path else DEFAULT_PATH
        self.kiosks: dict[str, Kiosk] = {}
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            return
        except Exception as e:
            log.warning(f"[kiosks] unreadable, starting empty: {e}")
            return
        for raw in data.get("kiosks", []):
            kid = clean_id(raw.get("id"))
            if not kid:
                continue
            k = Kiosk(id=kid, name=clean_name(raw.get("name"), kid))
            self._apply(k, raw)
            self.kiosks[kid] = k

    @staticmethod
    def _apply(k: Kiosk, raw: dict) -> None:
        if raw.get("orientation") in ORIENTATIONS:
            k.orientation = raw["orientation"]
        if raw.get("orb_side") in ORB_SIDES:
            k.orb_side = raw["orb_side"]
        if "start_muted" in raw:
            k.start_muted = bool(raw["start_muted"])
        try:
            if "tts_volume" in raw:
                k.tts_volume = max(0.0, min(1.0, float(raw["tts_volume"])))
        except (TypeError, ValueError):
            pass

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"kiosks": [k.to_json() for k in self.kiosks.values()]}, indent=2))
        os.replace(tmp, self.path)

    def get(self, kid: str | None) -> Kiosk | None:
        return self.kiosks.get(kid or "")

    def ensure(self, kid: str, name: str | None = None) -> tuple[Kiosk, bool]:
        """(kiosk, new?) — a known kiosk keeps its settings; a new name renames it."""
        k = self.kiosks.get(kid)
        if k is None:
            k = Kiosk(id=kid, name=clean_name(name, kid))
            self.kiosks[kid] = k
            self.save()
            return k, True
        if name and clean_name(name, kid) != k.name:
            k.name = clean_name(name, kid)
            self.save()
        return k, False

    def update(self, kid: str, **settings) -> Kiosk | None:
        k = self.kiosks.get(kid)
        if k is None:
            return None
        self._apply(k, settings)
        self.save()
        return k

    def forget(self, kid: str) -> Kiosk | None:
        k = self.kiosks.pop(kid, None)
        if k is not None:
            self.save()
        return k

    def connected(self) -> list[Kiosk]:
        return [k for k in self.kiosks.values() if k.connected]

    def summary(self) -> list[dict]:
        return [k.summary() for k in sorted(self.kiosks.values(), key=lambda k: k.name.lower())]


def registry(state) -> KioskRegistry | None:
    return getattr(state, "kiosks", None)


# ---- sending --------------------------------------------------------------------

async def send(state, kid: str, msg: dict) -> bool:
    reg = registry(state)
    k = reg.get(kid) if reg is not None else None
    if k is None or k.ws is None:
        return False
    try:
        await k.ws.send_json(msg)
        return True
    except Exception as e:
        log.debug(f"[kiosks] send {msg.get('type')} to {kid} failed: {e}")
        return False


async def broadcast(state, msg: dict) -> int:
    """Household-wide message to every connected extra kiosk."""
    reg = registry(state)
    if reg is None or msg.get("type") in NOT_FOR_KIOSKS:
        return 0
    n = 0
    for k in reg.connected():
        if await send(state, k.id, msg):
            n += 1
    return n


async def play(state, kid: str, wav: bytes | None) -> bool:
    """Play TTS audio on one kiosk (its mic is muted for the echo until the
    kiosk reports tts_finished)."""
    reg = registry(state)
    k = reg.get(kid) if reg is not None else None
    if k is None or k.ws is None or not wav:
        return False
    try:
        await k.ws.send_json({"type": "tts_start", "size": len(wav)})
        if k.pipeline is not None:
            k.pipeline.set_ai_speaking(True)
        for i in range(0, len(wav), 8192):
            await k.ws.send_bytes(wav[i:i + 8192])
        await k.ws.send_json({"type": "tts_end"})
        return True
    except Exception as e:
        log.warning(f"[kiosks] audio to {kid} failed: {e}")
        if k.pipeline is not None:
            k.pipeline.set_ai_speaking(False)
        return False


async def speak_all(state, text: str, wav: bytes | None, only: set | None = None) -> int:
    """A household announcement on every extra kiosk (text + audio); `only`
    (kiosk ids) limits it to those."""
    reg = registry(state)
    if reg is None:
        return 0
    n = 0
    for k in reg.connected():
        if only is not None and k.id not in only:
            continue
        if not await send(state, k.id, {"type": "response", "text": text}):
            continue
        if wav:
            await play(state, k.id, wav)
        n += 1
    return n


# ---- one extra kiosk's socket -----------------------------------------------------

async def make_pipeline(state, sample_rate: int):
    """An AudioPipeline with its own VAD, sharing the main pipeline's STT client
    and speaker filter (no second model load / warm-up)."""
    from .audio_pipeline import AudioPipeline
    main = getattr(state, "pipeline", None)
    p = AudioPipeline(sample_rate=sample_rate)
    from silero_vad import load_silero_vad
    p._vad_model = await asyncio.to_thread(load_silero_vad, onnx=True)
    p.transcriber = getattr(main, "transcriber", None)
    p.speaker_filter = getattr(main, "speaker_filter", None)
    if main is not None:
        p.silence_threshold = main.silence_threshold
    now = time.monotonic()
    p._last_successful_transcription = now
    p._last_vad_reset = now
    return p


async def replay(state, k: Kiosk) -> None:
    """What a (re)connecting kiosk needs: its own device settings, then the
    household's current look (theme, orb, weather, photo-frame style)."""
    msgs = [
        {"type": "mute_set", "muted": bool(k.start_muted)},
        {"type": "volume", "level": k.tts_volume},
        {"type": "set_orientation", "orientation": k.orientation, "orb_side": k.orb_side},
    ]
    try:
        msgs.append({"type": "set_photo_frame_clock", "show": bool(state.photo_frame_show_clock)})
        from .photo_frame import _style
        msgs.append({"type": "set_photo_frame_style", **_style(state)})
    except Exception:
        pass
    if getattr(state, "current_theme", None):
        msgs.append({"type": "set_theme", "name": state.current_theme})
    try:
        from .orbs import orb_message
        if getattr(state, "orbs", None) is not None:
            msgs.append(orb_message(state.orbs, state.current_orb))
    except Exception:
        pass
    if getattr(state, "runtime_config", None) is not None:
        from .settings import kiosk_message
        msgs.append(kiosk_message(state.runtime_config))
    if getattr(state, "current_weather", None):
        msgs.append(state.current_weather)
    msgs.append({"type": "hide_photo_frame", "reason": "server_reconnect"})
    for m in msgs:
        if not await send(state, k.id, m):
            return


def hear(k: Kiosk, conv, text: str) -> str:
    """Feed one final transcription into the kiosk's own wake/follow-up state
    (mirrors ConversationManager.process_text). Returns "wake" when the wake
    word just started a conversation, "listening" when text was kept, "" when
    it was ignored."""
    lower = text.lower().strip()
    if getattr(conv, "always_on", False):
        k.buffer.append(text)
        return "listening"
    window = float(getattr(conv, "followup_window", 0) or 0)
    if k.awaiting_followup and not k.wake and time.monotonic() - k.followup_since > window:
        k.awaiting_followup = False
    if k.wake or k.awaiting_followup:
        k.buffer.append(text)
        return "listening"
    wake_word = getattr(conv, "wake_word", "") or ""
    if wake_word and wake_word in lower:
        k.wake = True
        idx = lower.index(wake_word)
        rest = f"{text[:idx].strip()} {text[idx + len(wake_word):].strip()}".strip()
        if rest:
            k.buffer.append(rest)
        return "wake"
    return ""


def claim(k: Kiosk) -> str:
    """The utterance to run once the kiosk heard silence ("" = nothing)."""
    if not (k.wake or k.awaiting_followup) or not k.buffer:
        return ""
    text = " ".join(k.buffer).strip()
    k.buffer.clear()
    k.wake = False
    k.awaiting_followup = False
    return text


async def run_turn(state, k: Kiosk, text: str) -> None:
    """One PAL turn for this kiosk; the reply audio plays only here."""
    conv = state.conversation
    origin = k.origin
    before = (state.satellite_tts.get(origin) or {}).get("seq", 0)
    log.info(f"[kiosks] {k.name}: {text[:120]!r}")
    try:
        await asyncio.wait_for(conv.run_private(origin, text), timeout=TURN_TIMEOUT_S)
    except asyncio.TimeoutError:
        log.warning(f"[kiosks] {k.name}: the turn took too long")
        return
    entry = state.satellite_tts.get(origin) or {}
    if entry.get("seq", 0) > before and entry.get("audio"):
        await play(state, k.id, entry["audio"])
    reply = ""
    for m in reversed(conv.history):
        if m.get("role") == "assistant":
            reply = (m.get("content") or "").strip()
            break
    if reply.endswith("?") and float(getattr(conv, "followup_window", 0) or 0) > 0:
        k.awaiting_followup = True
        k.followup_since = time.monotonic()


async def _on_text(state, k: Kiosk, msg: dict, pong) -> None:
    t = msg.get("type")
    bridge = getattr(state, "mqtt_bridge", None)
    if t == "tts_finished":
        if k.pipeline is not None:
            k.pipeline.set_ai_speaking(False)
    elif t == "pong":
        pong()
    elif t == "mute_sync":
        k.mic_muted = bool(msg.get("muted", False))
        if bridge is not None:
            await bridge.publish_kiosk_value(k.id, "mute", "ON" if k.mic_muted else "OFF")
    elif t == "volume_sync":
        try:
            k.tts_volume = max(0.0, min(1.0, float(msg.get("level", 0.7))))
        except (TypeError, ValueError):
            return
        if bridge is not None:
            await bridge.publish_kiosk_value(k.id, "volume", round(k.tts_volume * 100))
    elif t == "display_state":
        reported = str(msg.get("state") or "").lower()
        k.display_available = bool(msg.get("available", True))
        if reported in ("on", "off"):
            k.display_state = reported
            if bridge is not None:
                await bridge.publish_kiosk_value(k.id, "display", reported.upper())
    elif t == "alarm_stop":
        from .main import handle_alarm_stop
        await handle_alarm_stop(state, msg)
    elif t == "photo_frame_dismissed":
        from .photo_frame import stop_photo_frame_for_device
        await stop_photo_frame_for_device(state, k.origin, reason=str(msg.get("reason") or "kiosk"))
    elif t == "ma_volume_adjust":
        try:
            step = float(msg.get("step", 0.0))
        except (TypeError, ValueError):
            step = 0.0
        if step:
            from .main import _ma_volume_step
            asyncio.create_task(_ma_volume_step(state, step))
    # webrtc_signal / intercom_*: main kiosk only for now (ignored here)


async def serve(state, websocket, kid: str, name: str | None, sample_rate: int) -> None:
    """Run one extra kiosk's /ws/audio connection until it closes."""
    reg = registry(state)
    k, new = reg.ensure(kid, name)
    old = k.ws
    k.ws = websocket
    k.connected_at = time.monotonic()
    if old is not None and old is not websocket:
        try:
            await old.close(code=1000, reason="replaced")
        except Exception:
            pass
    log.info(f"[kiosks] {k.name} ({kid}) connected{' (new)' if new else ''}")
    if k.pipeline is None or getattr(k.pipeline, "sample_rate", None) != sample_rate:
        k.pipeline = await make_pipeline(state, sample_rate)
    bridge = getattr(state, "mqtt_bridge", None)
    if bridge is not None:
        try:
            await bridge.publish_kiosk(k, online=True)
        except Exception as e:
            log.warning(f"[kiosks] HA discovery for {kid} failed: {e}")
    await replay(state, k)

    last_pong = time.monotonic()

    def pong():
        nonlocal last_pong
        last_pong = time.monotonic()

    async def keepalive():
        while True:
            await asyncio.sleep(PING_S)
            try:
                await websocket.send_json({"type": "ping"})
            except Exception:
                return
            if time.monotonic() - last_pong > PONG_TIMEOUT_S:
                log.error(f"[kiosks] no pong from {kid}: closing")
                try:
                    await websocket.close(code=1011, reason="pong-timeout")
                except Exception:
                    pass
                return

    ka = asyncio.create_task(keepalive())
    conv = state.conversation
    try:
        while True:
            data = await websocket.receive()
            if data.get("type") == "websocket.disconnect":
                break
            if data.get("bytes") is not None:
                try:
                    result = await asyncio.wait_for(k.pipeline.process_chunk(data["bytes"]), timeout=10.0)
                except asyncio.TimeoutError:
                    log.error(f"[kiosks] {kid}: process_chunk timed out")
                    continue
                if not result:
                    continue
                await send(state, kid, {"type": "transcription", "text": result["text"],
                                        "is_partial": result.get("is_partial", False),
                                        "speaker": result.get("speaker", "unknown")})
                if (conv is not None and not result.get("is_partial", False)
                        and result.get("speaker") != "ai"):
                    heard = hear(k, conv, result["text"])
                    if heard == "wake":
                        await _wake_cue(state, k)
                    if heard:
                        await send(state, kid, {"type": "state", "state": "listening"})
                if result.get("silence_after", False) and conv is not None:
                    busy = k.turn_task is not None and not k.turn_task.done()
                    text = "" if busy else claim(k)
                    if text:
                        k.turn_task = asyncio.create_task(run_turn(state, k, text))
            elif data.get("text") is not None:
                try:
                    msg = json.loads(data["text"])
                except ValueError:
                    continue
                if isinstance(msg, dict):
                    await _on_text(state, k, msg, pong)
    except Exception as e:
        if type(e).__name__ not in ("WebSocketDisconnect",):
            log.warning(f"[kiosks] {kid} socket error: {e}")
    finally:
        ka.cancel()
        if k.ws is websocket:
            k.ws = None
            k.wake = k.awaiting_followup = False
            k.buffer.clear()
            try:
                from .photo_frame import stop_photo_frame_for_device
                await stop_photo_frame_for_device(state, k.origin, reason="kiosk_gone")
            except Exception:
                pass
            if bridge is not None:
                try:
                    await bridge.publish_kiosk_availability(kid, False)
                except Exception:
                    pass
        log.info(f"[kiosks] {k.name} ({kid}) disconnected")


async def _wake_cue(state, k: Kiosk) -> None:
    """The wake chime + flash, on this kiosk only."""
    await send(state, k.id, {"type": "wake"})
    chime = getattr(state, "wake_chime", None)
    if chime and k.ws is not None:
        try:
            await k.ws.send_json({"type": "chime_start", "size": len(chime)})
            await k.ws.send_bytes(chime)
            await k.ws.send_json({"type": "chime_end"})
        except Exception:
            pass


# ---- device controls (HA / settings page) ------------------------------------------

async def control(state, kid: str, key: str, value) -> bool:
    """Apply one device control to an extra kiosk: the same messages the main
    kiosk's HA controls send. Returns False for an unknown kiosk/key/value."""
    reg = registry(state)
    k = reg.get(kid) if reg is not None else None
    if k is None:
        return False
    bridge = getattr(state, "mqtt_bridge", None)
    on = str(value).strip().upper() in ("ON", "TRUE", "1")
    if key == "volume":
        try:
            level = max(0.0, min(1.0, float(value) / 100.0))
        except (TypeError, ValueError):
            return False
        reg.update(kid, tts_volume=level)
        await send(state, kid, {"type": "volume", "level": level})
        if bridge is not None:
            await bridge.publish_kiosk_value(kid, "volume", round(level * 100))
        return True
    if key == "mute":
        await send(state, kid, {"type": "mute_set", "muted": on})
        return True
    if key == "display":
        await send(state, kid, {"type": "display_set", "state": "on" if on else "off"})
        return True
    if key == "start_muted":
        reg.update(kid, start_muted=on)
        if bridge is not None:
            await bridge.publish_kiosk_value(kid, "start_muted", "ON" if on else "OFF")
        return True
    if key in ("orientation", "orb_side"):
        allowed = ORIENTATIONS if key == "orientation" else ORB_SIDES
        v = str(value).strip().lower()
        if v not in allowed:
            return False
        reg.update(kid, **{key: v})
        await send(state, kid, {"type": "set_orientation", "orientation": k.orientation,
                                "orb_side": k.orb_side})
        if bridge is not None:
            await bridge.publish_kiosk_value(kid, key, v)
        return True
    if key == "reload":
        await send(state, kid, {"type": "kiosk_reload"})
        return True
    if key == "photo_frame":
        from .photo_frame import start_photo_frame_for_device, stop_photo_frame_for_device
        if str(value).lower() == "show":
            await start_photo_frame_for_device(state, k.origin)
        else:
            await stop_photo_frame_for_device(state, k.origin, reason="ha")
        return True
    return False


async def forget(state, kid: str) -> bool:
    reg = registry(state)
    k = reg.get(kid) if reg is not None else None
    if k is None:
        return False
    if k.ws is not None:
        try:
            await k.ws.close(code=1000, reason="forgotten")
        except Exception:
            pass
    reg.forget(kid)
    bridge = getattr(state, "mqtt_bridge", None)
    if bridge is not None:
        try:
            await bridge.remove_kiosk(kid)
        except Exception as e:
            log.warning(f"[kiosks] removing {kid} from HA failed: {e}")
    return True


def snapshot_rotation(state, kid: str | None) -> str:
    """The orientation a snapshot from this kiosk is rotated by."""
    reg = registry(state)
    k = reg.get(kid) if (reg is not None and kid) else None
    return k.orientation if k is not None else getattr(state, "display_orientation", "landscape")
