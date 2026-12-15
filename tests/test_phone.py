"""Phone calls into PAL over Asterisk's WebSocket media channel."""
import asyncio
import io
import json
import wave

import numpy as np
import pytest

from server.app import phone
from server.app.phone import (
    Endpointer, PhoneCall, is_goodbye, media_chunks, phone_label, phone_origin,
    wav_to_pcm, VAD_CHUNK,
)

CHUNK = VAD_CHUNK * 2  # bytes per VAD window


def loud(n_chunks):   # "speech": non-zero samples
    return b"\x10\x27" * VAD_CHUNK * n_chunks


def quiet(n_chunks):
    return b"\x00\x00" * VAD_CHUNK * n_chunks


def energy_prob(chunk: bytes) -> float:
    return 1.0 if any(chunk) else 0.0


def make_wav(seconds=0.5, rate=22050):
    out = io.BytesIO()
    with wave.open(out, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        t = np.arange(int(seconds * rate)) / rate
        wf.writeframes((np.sin(2 * np.pi * 440 * t) * 8000).astype("<i2").tobytes())
    return out.getvalue()


# ---- pure helpers ---------------------------------------------------------------

def test_phone_origin_and_label():
    assert phone_origin("101") == "phone:101"
    assert phone_origin('"HT801" <101>; rm -rf') == "phone:HT801101rmrf"
    assert phone_origin("") == "phone:unknown"
    assert phone_label("phone:101") == "Phone 101"


@pytest.mark.parametrize("text", ["Goodbye.", "bye bye", "OK, bye", "Hang up",
                                  "that's all, thanks", "goodbye PAL"])
def test_goodbye_phrases(text):
    assert is_goodbye(text)


@pytest.mark.parametrize("text", ["say goodbye to the lights", "what's the weather",
                                  "bye-laws of the city", ""])
def test_not_goodbye(text):
    assert not is_goodbye(text)


def test_media_chunks_are_whole_frames_under_the_limit():
    pcm = b"\x01\x00" * 50_001             # odd length in frames
    chunks = media_chunks(pcm, 640)
    assert all(len(c) % 640 == 0 for c in chunks)
    assert all(len(c) <= 64000 for c in chunks)
    assert b"".join(chunks).startswith(pcm)
    assert sum(len(c) for c in chunks) - len(pcm) < 640


def test_wav_to_pcm_resamples_to_16k():
    pcm = wav_to_pcm(make_wav(0.5, 22050))
    assert abs(len(pcm) / 2 / 16000 - 0.5) < 0.01
    assert wav_to_pcm(b"not a wav") == b""


# ---- endpointing ----------------------------------------------------------------

def test_endpointer_cuts_one_utterance_after_silence():
    ep = Endpointer(energy_prob, end_s=0.2)
    assert ep.feed(quiet(5)) == []
    assert ep.feed(loud(20)) == [] and ep.speaking
    out = ep.feed(quiet(10))
    assert len(out) == 1 and not ep.speaking
    assert len(out[0]) >= 20 * CHUNK           # speech + preroll + tail


def test_endpointer_ignores_clicks():
    ep = Endpointer(energy_prob, end_s=0.2)
    assert ep.feed(loud(1) + quiet(20)) == []  # one chunk never starts speech
    assert ep.feed(loud(4) + quiet(20)) == []  # too short to count (min 0.3 s)


def test_endpointer_caps_long_utterances():
    ep = Endpointer(energy_prob, max_s=1.0)
    out = ep.feed(loud(100))
    assert len(out) >= 2


def test_endpointer_handles_odd_sized_frames():
    ep = Endpointer(energy_prob, end_s=0.2)
    data = loud(20) + quiet(10)
    out = []
    for i in range(0, len(data), 640):        # Asterisk's 20 ms slin16 frames
        out += ep.feed(data[i:i + 640])
    assert len(out) == 1


# ---- the call -------------------------------------------------------------------

class FakeLine:
    def __init__(self):
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.texts: list[dict] = []
        self.audio: list[bytes] = []

    async def send_text(self, s):
        self.texts.append(json.loads(s))

    async def send_bytes(self, b):
        self.audio.append(b)

    async def receive(self):
        return await self.inbox.get()

    def commands(self):
        return [t["command"] for t in self.texts]


def make_call(line, replies=None, heard=None, **kw):
    heard = heard if heard is not None else ["what time is it"]
    turns = []

    async def transcribe(pcm):
        return heard.pop(0) if heard else ""

    async def run_turn(origin, text):
        turns.append((origin, text))
        return (replies or {}).get(text, "It is noon."), make_wav(0.3)

    async def synthesize(text, origin):
        await asyncio.sleep(0.25)                      # real TTS takes a moment
        return make_wav(0.2)

    call = PhoneCall(send_text=line.send_text, send_bytes=line.send_bytes,
                     receive=line.receive, transcribe=transcribe, run_turn=run_turn,
                     synthesize=synthesize, speech_prob=energy_prob, caller="101", **kw)
    call.endpointer = Endpointer(energy_prob, end_s=0.2)
    return call, turns


async def _settle(call, until, timeout=3.0):
    t0 = asyncio.get_running_loop().time()
    while not until():
        if asyncio.get_running_loop().time() - t0 > timeout:
            raise AssertionError("timed out")
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_call_greets_answers_and_hangs_up_on_goodbye():
    line = FakeLine()
    call, turns = make_call(line, heard=["what time is it", "goodbye"])
    task = asyncio.create_task(call.run())
    await line.inbox.put(("text", json.dumps({
        "event": "MEDIA_START", "channel_id": "c1", "format": "slin16",
        "optimal_frame_size": 640, "ptime": 20})))
    await _settle(call, lambda: line.audio)            # greeting played
    assert "START_MEDIA_BUFFERING" in line.commands()
    assert all(len(a) % 640 == 0 for a in line.audio)
    await line.inbox.put(("bytes", loud(20) + quiet(10)))
    await _settle(call, lambda: turns)
    assert turns == [("phone:101", "what time is it")]
    await _settle(call, lambda: call._turn_task.done() and call._play_task
                  and call._play_task.done() and not call.playing())  # reply over
    sent_before_bye = len(line.audio)
    await line.inbox.put(("bytes", loud(20) + quiet(10)))
    await asyncio.wait_for(task, 5)
    assert line.commands()[-1] == "HANGUP"
    assert len(line.audio) > sent_before_bye           # "Goodbye." was played first
    assert call.turns == 1                             # goodbye isn't a PAL turn


@pytest.mark.asyncio
async def test_barge_in_flushes_playback():
    line = FakeLine()
    call, _ = make_call(line, greeting="")
    task = asyncio.create_task(call.run())
    await line.inbox.put(("text", json.dumps({"event": "MEDIA_START", "optimal_frame_size": 640})))
    await call.say("a long answer")
    await _settle(call, lambda: call.playing())
    call._play_started -= 1.0                          # past the echo guard
    await line.inbox.put(("bytes", loud(4)))
    await _settle(call, lambda: "FLUSH_MEDIA" in line.commands())
    assert not call.playing()
    await line.inbox.put(("close", None))
    await asyncio.wait_for(task, 5)


@pytest.mark.asyncio
async def test_no_barge_in_when_disabled_or_inside_echo_guard():
    line = FakeLine()
    call, _ = make_call(line, greeting="", barge_in=False)
    task = asyncio.create_task(call.run())
    await call.say("answer")
    call._play_started -= 1.0
    await line.inbox.put(("bytes", loud(4)))
    await asyncio.sleep(0.2)
    assert "FLUSH_MEDIA" not in line.commands()
    await line.inbox.put(("close", None))
    await asyncio.wait_for(task, 5)


@pytest.mark.asyncio
async def test_xoff_pauses_sending():
    line = FakeLine()
    call, _ = make_call(line, greeting="")
    await call._on_event({"event": "MEDIA_XOFF"})
    play = asyncio.create_task(call.play(b"\x01\x00" * 16000))
    await asyncio.sleep(0.1)
    assert line.audio == []
    await call._on_event({"event": "MEDIA_XON"})
    await asyncio.wait_for(play, 2)
    assert line.audio


@pytest.mark.asyncio
async def test_plain_text_media_start_is_understood():
    line = FakeLine()
    call, _ = make_call(line, greeting="")
    task = asyncio.create_task(call.run())
    await line.inbox.put(("text", "MEDIA_START connection_id:x channel:WebSocket/pal "
                                  "channel_id:c9 format:slin16 optimal_frame_size:320 ptime:20"))
    await _settle(call, lambda: call.channel_id == "c9")
    assert call.frame_size == 320
    await line.inbox.put(("close", None))
    await asyncio.wait_for(task, 5)


@pytest.mark.asyncio
async def test_idle_call_hangs_up():
    line = FakeLine()
    call, _ = make_call(line, greeting="", idle_timeout_s=0.3)
    await asyncio.wait_for(call.run(), 5)
    assert line.commands() == ["HANGUP"]


# ---- the private turn -----------------------------------------------------------

class FakeConversation:
    def __init__(self, state):
        self.state = state
        self.history = [{"role": "assistant", "content": "old answer"}]
        self._command_buffer = []
        self._pending_origin = None
        self._wake_detected = False
        self.seen = None

    async def run_private(self, origin, text):      # like ConversationManager.run_private
        self._pending_origin, self._command_buffer, self._wake_detected = origin, [text], True
        await self.on_silence()

    async def on_silence(self):
        self.seen = (self._pending_origin, " ".join(self._command_buffer), self._wake_detected)
        self.history.append({"role": "assistant", "content": "It is noon."})
        prev = self.state.satellite_tts.get(self._pending_origin, {}).get("seq", 0)
        self.state.satellite_tts[self._pending_origin] = {"audio": b"WAV", "seq": prev + 1}


class FakeState:
    def __init__(self):
        self.satellite_tts = {}
        self.conversation = FakeConversation(self)


@pytest.mark.asyncio
async def test_run_private_turn_routes_to_the_phone_origin(monkeypatch):
    monkeypatch.delenv("PAL_PHONE_VOICE", raising=False)
    state = FakeState()
    reply, audio = await (phone.run_private_turn(state, "phone:101", "what time is it"))
    assert state.conversation.seen == ("phone:101", "what time is it", True)
    assert (reply, audio) == ("It is noon.", b"WAV")


@pytest.mark.asyncio
async def test_run_private_turn_ignores_stale_audio(monkeypatch):
    monkeypatch.delenv("PAL_PHONE_VOICE", raising=False)
    state = FakeState()

    async def no_audio():
        state.conversation.history.append({"role": "assistant", "content": "hi"})
    state.satellite_tts["phone:101"] = {"audio": b"OLD", "seq": 3}
    state.conversation.on_silence = no_audio
    reply, audio = await (phone.run_private_turn(state, "phone:101", "hello"))
    assert (reply, audio) == ("hi", None)


# ---- route auth -----------------------------------------------------------------

def test_phone_route_auth(monkeypatch):
    import base64
    from server.app.routes_phone import phone_allowed
    monkeypatch.delenv("PAL_PHONE_KEY", raising=False)
    monkeypatch.delenv("HAL_REQUIRE_TOKEN", raising=False)
    assert phone_allowed({}, {})                               # LAN trust
    monkeypatch.setenv("HAL_REQUIRE_TOKEN", "1")
    assert not phone_allowed({}, {})                           # locked-down PAL, no key
    monkeypatch.setenv("PAL_PHONE_KEY", "s3cret")
    basic = "Basic " + base64.b64encode(b"asterisk:s3cret").decode()
    assert phone_allowed({"authorization": basic}, {})
    assert phone_allowed({}, {"key": "s3cret"})
    assert not phone_allowed({"authorization": "Basic " + base64.b64encode(b"a:no").decode()}, {})
    assert not phone_allowed({}, {})


def test_gateway_does_not_proxy_the_phone_socket():
    import pathlib
    src = pathlib.Path(__file__).resolve().parents[1].joinpath("gateway", "gateway.py").read_text()
    assert "/ws/phone" not in src


@pytest.mark.asyncio
async def test_utterance_ends_when_the_caller_sends_no_audio_in_silence():
    """Some callers (Asterisk Local channels, ATAs with silence suppression)
    send nothing while quiet: the turn must still start once audio stops."""
    line = FakeLine()
    call, turns = make_call(line, greeting="")
    call.endpointer_gap_s = 0.2
    task = asyncio.create_task(call.run())
    await line.inbox.put(("bytes", loud(20)))          # speech, then nothing at all
    await _settle(call, lambda: turns)
    assert turns == [("phone:101", "what time is it")]
    await line.inbox.put(("close", None))
    await asyncio.wait_for(task, 5)


def test_endpointer_flush():
    ep = Endpointer(energy_prob)
    assert ep.flush() is None
    ep.feed(loud(20))
    assert ep.speaking and ep.flush() and not ep.speaking
    ep.feed(loud(4))
    assert ep.flush() is None                          # too short


def test_default_greeting_asks_how_to_help(monkeypatch):
    monkeypatch.delenv("PAL_PHONE_GREETING", raising=False)
    assert phone.phone_settings()["greeting"] == "How can I help you?"
    monkeypatch.setenv("PAL_PHONE_GREETING", "")
    assert phone.phone_settings()["greeting"] == ""     # empty = no greeting


@pytest.mark.asyncio
async def test_greeting_is_spoken_before_the_caller_says_anything():
    line = FakeLine()
    spoken = []
    call, turns = make_call(line, greeting="How can I help you?")
    real = call._synthesize

    async def synth(text, origin):
        spoken.append(text)
        return await real(text, origin)
    call._synthesize = synth
    task = asyncio.create_task(call.run())
    await line.inbox.put(("text", json.dumps({
        "event": "MEDIA_START", "channel_id": "c1", "format": "slin16",
        "optimal_frame_size": 640})))
    await _settle(call, lambda: line.audio)
    assert spoken == ["How can I help you?"]
    assert turns == []                                  # nobody spoke yet
    await call.hangup()
    await asyncio.wait_for(task, 3)
