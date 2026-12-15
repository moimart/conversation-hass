"""Phone calls into PAL through Asterisk.

Asterisk's WebSocket media channel (chan_websocket, Asterisk 22.6+) dials
`ws://<ai-server>/ws/phone` for each call to the PAL extension and streams the
caller's audio as raw 16 kHz 16-bit mono PCM (slin16). This module turns that
into PAL turns:

  caller audio → Silero VAD endpointing → STT (the hub's transcriber)
  → a private PAL turn (origin "phone:<caller>") → TTS → back down the line

A phone turn is private, like a watch turn: the hub doesn't show or speak it,
and the reply goes only to the caller. Saying "goodbye" ends the call. Talking
over PAL interrupts it (barge-in).

Asterisk config (outside this repo, on the PBX):
  websocket_client.conf  [pal] type=websocket_client
                         uri=ws://127.0.0.1:8765/ws/phone protocols=media
                         connection_type=per_call_config
  extensions.conf        exten => 725,1,Dial(WebSocket/pal/c(slin16)f(json)
                                    v(caller=${URIENCODE(${CALLERID(num)})}),60)
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import time
import uuid
import wave
from collections import deque
from typing import Awaitable, Callable

log = logging.getLogger("hal.phone")

RATE = 16000                 # slin16
BYTES_PER_SAMPLE = 2
VAD_CHUNK = 512              # Silero's window at 16 kHz (32 ms)
MAX_MESSAGE = 64000          # chan_websocket closes the call above 65500 bytes
QUEUE_AHEAD_S = 8.0          # Asterisk queues ~20 s; stay well under it
PHONE_PREFIX = "phone:"

_GOODBYE = re.compile(
    r"^\W*(ok(ay)?\W+)?(good\s*bye|bye(\W+bye)?|hang\s+up|that'?s\s+all|"
    r"end\s+(the\s+)?call)(\W+(pal|thanks?|thank\s+you))*\W*$", re.I)


def phone_origin(caller: str | None) -> str:
    """The turn origin for a call: "phone:<caller id>" (digits/letters only)."""
    cid = re.sub(r"[^0-9A-Za-z+]", "", caller or "")[:32]
    return PHONE_PREFIX + (cid or "unknown")


def is_phone_origin(origin: str | None) -> bool:
    return bool(origin) and str(origin).startswith(PHONE_PREFIX)


def phone_label(origin: str) -> str:
    """How a phone origin reads in the conversation log: "Phone 101"."""
    return "Phone " + origin[len(PHONE_PREFIX):]


def is_goodbye(text: str) -> bool:
    return bool(_GOODBYE.match(text or ""))


def wav_to_pcm(wav_bytes: bytes, rate: int = RATE) -> bytes:
    """A TTS WAV as raw 16-bit mono PCM at `rate` (b"" if unreadable)."""
    from .device_api import resample_wav
    data = resample_wav(wav_bytes, rate)
    try:
        with wave.open(io.BytesIO(data), "rb") as wf:
            if wf.getframerate() != rate or wf.getsampwidth() != 2 or wf.getnchannels() != 1:
                return b""
            return wf.readframes(wf.getnframes())
    except (wave.Error, EOFError):
        return b""


def media_chunks(pcm: bytes, frame_size: int, max_bytes: int = MAX_MESSAGE) -> list[bytes]:
    """Split PCM into messages that are whole multiples of the channel's frame
    size and under chan_websocket's message limit. The tail is padded with
    silence (Asterisk drops a partial frame)."""
    frame_size = max(2, int(frame_size) or 640)
    if len(pcm) % frame_size:
        pcm = pcm + b"\x00" * (frame_size - len(pcm) % frame_size)
    step = max(frame_size, (max_bytes // frame_size) * frame_size)
    return [pcm[i:i + step] for i in range(0, len(pcm), step)]


def pcm_seconds(pcm: bytes, rate: int = RATE) -> float:
    return len(pcm) / (rate * BYTES_PER_SAMPLE)


class Endpointer:
    """Cuts a stream of 16 kHz PCM into utterances using a per-chunk speech
    probability (Silero in production, anything in tests).

    feed() returns the finished utterances (raw PCM). `speaking` is True while
    the caller is mid-utterance, which drives barge-in."""

    def __init__(self, speech_prob: Callable[[bytes], float], *,
                 threshold: float = 0.5, start_s: float = 0.096,
                 end_s: float = 0.7, preroll_s: float = 0.3,
                 min_s: float = 0.3, max_s: float = 25.0):
        self._prob = speech_prob
        self.threshold = threshold
        chunk_s = VAD_CHUNK / RATE
        self._start_n = max(1, round(start_s / chunk_s))
        self._end_n = max(1, round(end_s / chunk_s))
        self._min_n = max(1, round(min_s / chunk_s))
        self._max_n = max(1, round(max_s / chunk_s))
        self._preroll: deque[bytes] = deque(maxlen=max(1, round(preroll_s / chunk_s)))
        self._buf = b""
        self._utt: list[bytes] = []
        self._voiced = 0          # consecutive speech chunks (before start)
        self._quiet = 0           # consecutive silent chunks (inside an utterance)
        self._speech_n = 0        # speech chunks in this utterance
        self.speaking = False
        self.peak = 0.0           # highest speech probability seen (diagnostics)

    def reset(self) -> None:
        self._buf = b""
        self._utt = []
        self._preroll.clear()
        self._voiced = self._quiet = self._speech_n = 0
        self.speaking = False

    def feed(self, pcm: bytes) -> list[bytes]:
        out: list[bytes] = []
        self._buf += pcm
        size = VAD_CHUNK * BYTES_PER_SAMPLE
        while len(self._buf) >= size:
            chunk, self._buf = self._buf[:size], self._buf[size:]
            done = self._step(chunk)
            if done is not None:
                out.append(done)
        return out

    def _step(self, chunk: bytes) -> bytes | None:
        try:
            p = self._prob(chunk)
        except Exception:
            log.debug("[phone] VAD failed on a chunk", exc_info=True)
            p = 0.0
        self.peak = max(self.peak, p)
        voiced = p >= self.threshold
        if not self.speaking:
            self._preroll.append(chunk)
            self._voiced = self._voiced + 1 if voiced else 0
            if self._voiced >= self._start_n:
                self.speaking = True
                self._utt = list(self._preroll)
                self._preroll.clear()
                self._speech_n = self._voiced
                self._quiet = 0
            return None
        self._utt.append(chunk)
        if voiced:
            self._speech_n += 1
            self._quiet = 0
        else:
            self._quiet += 1
        if self._quiet >= self._end_n or len(self._utt) >= self._max_n:
            return self.flush()
        return None

    def flush(self) -> bytes | None:
        """End the current utterance now (the line went quiet: some callers
        send no audio at all during silence). None if it was too short."""
        if not self.speaking:
            return None
        utt, enough = b"".join(self._utt), self._speech_n >= self._min_n
        self._utt, self._voiced, self._quiet, self._speech_n = [], 0, 0, 0
        self.speaking = False
        return utt if enough else None


def silero_prob() -> Callable[[bytes], float]:
    """A per-call Silero VAD: PCM chunk (512 samples) → speech probability."""
    import numpy as np
    import torch
    from silero_vad import load_silero_vad
    model = load_silero_vad(onnx=True)

    def prob(chunk: bytes) -> float:
        x = np.frombuffer(chunk, dtype="<i2").astype(np.float32) / 32768.0
        return float(model(torch.from_numpy(x), RATE).item())
    return prob


class PhoneCall:
    """One call on the Asterisk WebSocket media channel.

    The transport is injected so tests can drive it: `send_text(str)`,
    `send_bytes(bytes)`, and `receive()` returning ("text", str) /
    ("bytes", bytes) / ("close", None)."""

    def __init__(self, *, send_text, send_bytes, receive,
                 transcribe: Callable[[bytes], Awaitable[str]],
                 run_turn: Callable[[str, str], Awaitable[tuple[str, bytes | None]]],
                 synthesize: Callable[[str, str], Awaitable[bytes | None]],
                 speech_prob: Callable[[bytes], float],
                 caller: str | None = None,
                 call_id: str = "",
                 missed: str = "",
                 put_through: Callable[[str, str], str] | None = None,
                 greeting: str = "How can I help you?",
                 barge_in: bool = True, idle_timeout_s: float = 120.0,
                 max_call_s: float = 1800.0):
        self._send_text = send_text
        self._send_bytes = send_bytes
        self._receive = receive
        self._transcribe = transcribe
        self._run_turn = run_turn
        self._synthesize = synthesize
        self.endpointer = Endpointer(speech_prob)
        self.origin = phone_origin(caller)
        self.call_id = re.sub(r"[^0-9A-Za-z._-]", "", call_id or "")[:64]
        self.forward_to = ""         # set by forward_call: hang up, the PBX rings it
        # The phone nobody answered on the last forward ("try again" rings it).
        self.missed = re.sub(r"[^0-9]", "", missed or "")[:6]
        # (origin, target) -> line to say; arms forward_to. The backstop for a
        # reply that says "putting you through" without calling forward_call.
        self._put_through = put_through
        self.greeting = greeting
        self.barge_in = barge_in
        self.idle_timeout_s = idle_timeout_s
        self.max_call_s = max_call_s
        self.frame_size = 640
        self.channel_id = ""
        self._xoff = asyncio.Event()
        self._xoff.set()          # set = sending allowed
        self._play_task: asyncio.Task | None = None
        self._turn_task: asyncio.Task | None = None
        self._playing_until = 0.0
        self._play_started = 0.0
        self._last_activity = time.monotonic()
        self._hangup_after_play = False
        self.closed = False
        self.turns = 0
        self.rx_bytes = 0
        self._last_audio = time.monotonic()
        self.endpointer_gap_s = 0.7      # no audio this long = the caller stopped

    # ---- control ------------------------------------------------------------
    async def _command(self, command: str, **fields) -> None:
        await self._send_text(json.dumps({"command": command, **fields}))

    def playing(self) -> bool:
        return time.monotonic() < self._playing_until

    async def hangup(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            await self._command("HANGUP")
        except Exception:
            pass

    # ---- playback -----------------------------------------------------------
    async def play(self, pcm: bytes) -> None:
        """Queue PCM on the channel; Asterisk re-times it (media buffering).
        Never more than QUEUE_AHEAD_S of audio waits in Asterisk's queue."""
        if not pcm or self.closed:
            return
        now = time.monotonic()
        if self._playing_until < now:
            self._playing_until = now
            self._play_started = now
        corr = uuid.uuid4().hex[:12]
        await self._command("START_MEDIA_BUFFERING")
        try:
            for chunk in media_chunks(pcm, self.frame_size):
                ahead = self._playing_until - time.monotonic()
                if ahead > QUEUE_AHEAD_S:
                    await asyncio.sleep(ahead - QUEUE_AHEAD_S)
                await self._xoff.wait()
                if self.closed:
                    return
                await self._send_bytes(chunk)
                self._playing_until = max(self._playing_until, time.monotonic()) + pcm_seconds(chunk)
        finally:
            if not self.closed:
                await self._command("STOP_MEDIA_BUFFERING", correlation_id=corr)

    async def stop_playback(self) -> None:
        task, self._play_task = self._play_task, None
        if task is not None and not task.done():
            task.cancel()
        if self.playing() and not self.closed:
            try:
                await self._command("FLUSH_MEDIA")
            except Exception:
                pass
        self._playing_until = 0.0

    def _start_play(self, pcm: bytes) -> None:
        self._play_task = asyncio.create_task(self.play(pcm))

    async def say(self, text: str) -> None:
        wav = await self._synthesize(text, self.origin)
        pcm = await asyncio.to_thread(wav_to_pcm, wav) if wav else b""
        if pcm:
            await self.stop_playback()
            self._start_play(pcm)

    # ---- turns --------------------------------------------------------------
    async def handle_utterance(self, pcm: bytes) -> None:
        text = (await self._transcribe(pcm) or "").strip()
        if not text:
            return
        self._last_activity = time.monotonic()
        log.info(f"[phone] {self.origin} said: {text[:120]!r}")
        if is_goodbye(text):
            await self.say("Goodbye.")       # starts playing; hang up once it's done
            self._hangup_after_play = True
            return
        self.turns += 1
        if self.missed and _RETRY_RE.search(text):
            # "try again" after nobody answered: say which phone, so the
            # forward hint (and its guard) fire.
            text = f"Put me through to {self.missed} again."
        reply, wav = await self._run_turn(self.origin, text)
        if self.closed:
            return
        target = claimed_forward(reply)
        if target and not self.forward_to and self._put_through is not None:
            # The model said it but never called forward_call: do it now.
            line = self._put_through(self.origin, target)
            log.info(f"[phone] {self.origin}: reply claimed a forward to {target!r} "
                     f"without the tool → {line!r}")
            if not self.forward_to and line != reply:
                reply, wav = line, None
        if not wav and reply:
            wav = await self._synthesize(reply, self.origin)
        pcm = await asyncio.to_thread(wav_to_pcm, wav) if wav else b""
        log.info(f"[phone] {self.origin} reply: {reply[:120]!r} ({pcm_seconds(pcm):.1f}s audio)")
        if pcm:
            await self.stop_playback()
            self._start_play(pcm)
        if self.forward_to:
            log.info(f"[phone] {self.origin}: putting the call through to {self.forward_to}")
            self._hangup_after_play = True
        self._last_activity = time.monotonic()

    def _on_utterance(self, pcm: bytes) -> None:
        if self._turn_task is not None and not self._turn_task.done():
            log.info(f"[phone] {self.origin}: still answering, ignoring a new utterance")
            return
        self._turn_task = asyncio.create_task(self.handle_utterance(pcm))

    async def _on_audio(self, data: bytes) -> None:
        self.rx_bytes += len(data)
        self._last_audio = time.monotonic()
        was = self.endpointer.speaking
        utterances = self.endpointer.feed(data)
        if self.endpointer.speaking and not was:
            self._last_activity = time.monotonic()
            # Barge-in: the caller talks over PAL → stop PAL. The first 0.4 s
            # of playback is ignored so the line's own echo can't cut it off.
            if (self.barge_in and self.playing()
                    and time.monotonic() - self._play_started > 0.4):
                log.info(f"[phone] {self.origin}: barge-in")
                await self.stop_playback()
        for utt in utterances:
            self._on_utterance(utt)

    async def _on_event(self, msg: dict) -> None:
        event = msg.get("event") or msg.get("type") or ""
        if event == "MEDIA_START":
            self.channel_id = str(msg.get("channel_id") or "")
            try:
                self.frame_size = int(msg.get("optimal_frame_size") or 640)
            except (TypeError, ValueError):
                self.frame_size = 640
            fmt = msg.get("format")
            if fmt and fmt != "slin16":
                log.warning(f"[phone] {self.origin}: format {fmt}, expected slin16")
            log.info(f"[phone] call from {self.origin} ({self.channel_id}, "
                     f"{fmt}, frame {self.frame_size})")
            if self.greeting:
                log.info(f"[phone] {self.origin} greeting: {self.greeting!r}")
                await self.say(self.greeting)
        elif event == "MEDIA_XOFF":
            self._xoff.clear()
        elif event == "MEDIA_XON":
            self._xoff.set()
        elif event == "MEDIA_BUFFERING_COMPLETED":
            if self._hangup_after_play and not self.playing():
                await self.hangup()

    # ---- main loop ----------------------------------------------------------
    async def run(self) -> None:
        started = time.monotonic()
        recv: asyncio.Future | None = None
        try:
            while not self.closed:
                now = time.monotonic()
                if now - started > self.max_call_s:
                    log.info(f"[phone] {self.origin}: call too long, hanging up")
                    break
                busy = (self.playing() or self.endpointer.speaking
                        or (self._turn_task is not None and not self._turn_task.done()))
                if busy:
                    self._last_activity = now
                elif now - self._last_activity > self.idle_timeout_s:
                    log.info(f"[phone] {self.origin}: idle, hanging up")
                    break
                if self._hangup_after_play and not self.playing() and (
                        self._play_task is None or self._play_task.done()):
                    break
                if (self.endpointer.speaking
                        and now - self._last_audio > self.endpointer_gap_s):
                    utt = self.endpointer.flush()
                    if utt:
                        self._on_utterance(utt)
                if recv is None:
                    recv = asyncio.ensure_future(self._receive())
                done, _ = await asyncio.wait({recv}, timeout=0.1)
                if not done:
                    continue
                kind, data = recv.result()
                recv = None
                if kind == "close":
                    self.closed = True
                    break
                if kind == "bytes" and data:
                    await self._on_audio(data)
                elif kind == "text" and data:
                    try:
                        msg = json.loads(data)
                    except ValueError:
                        # Plain-text control format ("MEDIA_START k:v k:v")
                        parts = data.split()
                        msg = {"event": parts[0] if parts else ""}
                        for p in parts[1:]:
                            if ":" in p:
                                k, v = p.split(":", 1)
                                msg[k] = v
                    if isinstance(msg, dict):
                        await self._on_event(msg)
        finally:
            for task in (self._turn_task, self._play_task, recv):
                if task is not None and not task.done():
                    task.cancel()
            await self.hangup()
            log.info(f"[phone] {self.origin}: call ended after {self.turns} turn(s) "
                     f"({self.rx_bytes / (RATE * BYTES_PER_SAMPLE):.1f}s of caller audio, "
                     f"peak speech {self.endpointer.peak:.2f})")


# ---- forwarding ----------------------------------------------------------------
# The call to PAL is one leg of a Dial() in the PBX's dialplan. To put a caller
# through, PAL remembers the target for that call and hangs up its leg; the
# dialplan then asks POST /api/phone/forward {call} and dials what it returns
# (see README "House phones"). Memory only: a forward is good for a minute.

FORWARD_TTL_S = 60.0
_active: dict[str, "PhoneCall"] = {}
_forwards: dict[str, tuple[str, float]] = {}


def register_call(call: "PhoneCall") -> None:
    _active[call.origin] = call


def unregister_call(call: "PhoneCall") -> None:
    if _active.get(call.origin) is call:
        del _active[call.origin]


def active_call(origin: str | None) -> "PhoneCall | None":
    call = _active.get(origin or "")
    return call if call is not None and not call.closed else None


_RETRY_RE = re.compile(
    r"\b(?:try|call|ring|dial|put)\b[^.?!]{0,25}\bagain\b|\bretry\b|\bone more time\b", re.I)
_CLAIM_RE = re.compile(
    r"\b(?:putting|connecting|transferring)\s+you\s+(?:through\s+to|through|to)\s+"
    r"(?:extension\s+)?(?P<t>[^.!?,;]+?)(?:\s+now)?\s*(?:[.!?,;]|$)", re.I)


def claimed_forward(reply: str) -> str:
    """The target of a reply like "Putting you through to 102 now.", else ""."""
    m = _CLAIM_RE.search(reply or "")
    return m.group("t").strip() if m else ""


def request_forward(call: "PhoneCall", number: str) -> None:
    now = time.monotonic()
    for cid in [c for c, (_, exp) in _forwards.items() if exp < now]:
        del _forwards[cid]
    call.forward_to = number
    _forwards[call.call_id] = (number, now + FORWARD_TTL_S)


def take_forward(call_id: str) -> str:
    """The number to dial for this call, once ("" = nothing: hang up)."""
    number, exp = _forwards.pop(call_id or "", ("", 0.0))
    return number if exp >= time.monotonic() else ""


# ---- PAL glue ------------------------------------------------------------------

def phone_settings(cfg=None) -> dict:
    """PhoneCall keyword arguments: the live settings (settings page) when a
    runtime config is given, else the PAL_PHONE_* environment."""
    if cfg is not None:
        return {
            "greeting": str(cfg.get("phone_greeting", "How can I help you?") or ""),
            "barge_in": bool(cfg.get("phone_barge_in", True)),
            "idle_timeout_s": float(cfg.get("phone_idle_s", 120) or 120),
        }
    env = os.environ
    return {
        "greeting": env.get("PAL_PHONE_GREETING", "How can I help you?"),
        "barge_in": env.get("PAL_PHONE_BARGE_IN", "1").strip().lower() not in ("0", "false", "no", "off"),
        "idle_timeout_s": float(env.get("PAL_PHONE_IDLE_S", "120") or 120),
    }


def phone_voice(state) -> str:
    cfg = getattr(state, "runtime_config", None)
    if cfg is not None:
        return str(cfg.get("phone_voice", "") or "")
    return os.environ.get("PAL_PHONE_VOICE", "")


async def run_private_turn(state, origin: str, text: str,
                           timeout: float = 90.0) -> tuple[str, bytes | None]:
    """Run one PAL turn for `origin` the way a watch turn runs: private (no hub
    echo), reply text from history, audio from the satellite TTS cache."""
    conversation = state.conversation
    if conversation is None:
        return "", None
    before = (state.satellite_tts.get(origin) or {}).get("seq", 0)
    try:
        await asyncio.wait_for(conversation.run_private(origin, text), timeout=timeout)
    except asyncio.TimeoutError:
        return "Sorry, that took too long.", None
    reply = ""
    for m in reversed(conversation.history):
        if m.get("role") == "assistant":
            reply = (m.get("content") or "").strip()
            break
    entry = state.satellite_tts.get(origin) or {}
    audio = entry.get("audio") if entry.get("seq", 0) > before else None
    if audio is not None and phone_voice(state):
        audio = None             # re-synthesized in the phone voice by the caller
    return reply, audio
