"""Extra kiosks: registry, turns, routing, HA device, and one-turn-at-a-time."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from server.app import kiosks
from server.app.kiosks import Kiosk, KioskRegistry, claim, clean_id, hear


# ---- identity + registry -----------------------------------------------------------

@pytest.mark.parametrize("raw,want", [
    (None, None), ("", None), ("main", None), ("MAIN", None),
    ("bedroom", "bedroom"), ("Kitchen-2", "kitchen-2"),
    ("../x", ""), ("a b", ""), ("x" * 40, ""),
])
def test_clean_id(raw, want):
    assert clean_id(raw) == want


def test_registry_persists_names_and_settings(tmp_path):
    reg = KioskRegistry(tmp_path / "k.json")
    k, new = reg.ensure("bedroom", "Bedroom")
    assert new and k.name == "Bedroom" and k.origin == "kiosk:bedroom"
    reg.update("bedroom", orientation="portrait", orb_side="left", start_muted=True, tts_volume=0.4)
    reg.update("bedroom", orientation="sideways")              # ignored
    again = KioskRegistry(tmp_path / "k.json").get("bedroom")
    assert (again.name, again.orientation, again.orb_side, again.start_muted, again.tts_volume) == \
        ("Bedroom", "portrait", "left", True, 0.4)
    _, new = reg.ensure("bedroom")
    assert not new
    reg.ensure("bedroom", "Guest room")                         # a new name renames it
    assert KioskRegistry(tmp_path / "k.json").get("bedroom").name == "Guest room"
    reg.forget("bedroom")
    assert KioskRegistry(tmp_path / "k.json").kiosks == {}


# ---- the kiosk's own wake word / follow-up --------------------------------------------

def conv(**kw):
    return SimpleNamespace(wake_word="hey pal", always_on=False, followup_window=8.0, **kw)


def test_wake_word_then_command():
    k = Kiosk(id="b", name="B")
    assert hear(k, conv(), "the weather is nice") == ""
    assert claim(k) == ""
    assert hear(k, conv(), "hey pal") == "wake"
    assert hear(k, conv(), "what time is it") == "listening"
    assert claim(k) == "what time is it"
    assert not k.wake and claim(k) == ""


def test_wake_word_with_the_question_in_one_breath():
    k = Kiosk(id="b", name="B")
    assert hear(k, conv(), "Hey PAL what time is it") == "wake"
    assert claim(k) == "what time is it"


def test_follow_up_window(monkeypatch):
    k = Kiosk(id="b", name="B", awaiting_followup=True, followup_since=100.0)
    monkeypatch.setattr(kiosks.time, "monotonic", lambda: 105.0)
    assert hear(k, conv(), "yes please") == "listening"
    assert claim(k) == "yes please"
    k.awaiting_followup, k.followup_since = True, 100.0
    monkeypatch.setattr(kiosks.time, "monotonic", lambda: 120.0)   # window over
    assert hear(k, conv(), "yes please") == ""


# ---- sending ------------------------------------------------------------------------

class FakeWS:
    def __init__(self, incoming=()):
        self.json, self.bytes = [], []
        self.incoming = asyncio.Queue()
        for m in incoming:
            self.incoming.put_nowait(m)
        self.closed = False

    async def send_json(self, m):
        self.json.append(m)

    async def send_bytes(self, b):
        self.bytes.append(b)

    async def receive(self):
        return await self.incoming.get()

    async def close(self, code=1000, reason=""):
        self.closed = True

    def types(self):
        return [m.get("type") for m in self.json]


class FakePipeline:
    def __init__(self, results=()):
        self.results = list(results)
        self.speaking = []
        self.sample_rate = 16000
        self.silence_threshold = 1.0

    async def process_chunk(self, chunk):
        return self.results.pop(0) if self.results else None

    def set_ai_speaking(self, on):
        self.speaking.append(on)


def make_state(tmp_path):
    return SimpleNamespace(kiosks=KioskRegistry(tmp_path / "k.json"), satellite_ws={},
                           satellite_ws_tokens={}, ui_clients=set(), satellite_tts={},
                           satellite_photo_sessions={}, mqtt_bridge=None, audio_websocket=None,
                           wake_chime=b"", pipeline=None)


def connect(state, kid="bedroom", name="Bedroom"):
    k, _ = state.kiosks.ensure(kid, name)
    k.ws = FakeWS()
    k.pipeline = FakePipeline()
    return k


@pytest.mark.asyncio
async def test_send_to_device_routes_kiosk_origins(tmp_path):
    from server.app.main import send_to_device, send_to_satellites
    state = make_state(tmp_path)
    k = connect(state)
    assert await send_to_device(state, "kiosk:bedroom", {"type": "state", "state": "thinking"})
    assert not await send_to_device(state, "kiosk:bedroom", {"type": "tts_play", "url": "x"})
    assert not await send_to_device(state, "kiosk:nowhere", {"type": "state"})
    assert k.ws.types() == ["state"]
    # Household force actions reach extra kiosks too (not live streams).
    assert await send_to_satellites(state, {"type": "set_theme", "name": "dark"}) == 1
    assert await send_to_satellites(state, {"type": "stream_start"}) == 0
    assert k.ws.types() == ["state", "set_theme"]


@pytest.mark.asyncio
async def test_speak_all_plays_on_every_connected_kiosk(tmp_path):
    state = make_state(tmp_path)
    a, b = connect(state, "a", "A"), connect(state, "b", "B")
    state.kiosks.ensure("c", "C")                                # known, not connected
    wav = b"W" * 20000
    assert await kiosks.speak_all(state, "Timer done", wav) == 2
    for k in (a, b):
        assert k.ws.types() == ["response", "tts_start", "tts_end"]
        assert b"".join(k.ws.bytes) == wav
        assert k.pipeline.speaking == [True]                    # echo guard until tts_finished


# ---- a turn on an extra kiosk -----------------------------------------------------------

@pytest.mark.asyncio
async def test_serve_runs_the_turn_for_that_kiosk_only(tmp_path, monkeypatch):
    state = make_state(tmp_path)
    hub = FakeWS()
    state.audio_websocket = hub
    turns = []

    class Conv:
        wake_word, always_on, followup_window = "hey pal", False, 8.0
        history = []

        async def run_private(self, origin, text):
            turns.append((origin, text))
            self.history.append({"role": "assistant", "content": "It's noon. Anything else?"})
            state.satellite_tts[origin] = {"audio": b"REPLY", "seq": 1}

    state.conversation = Conv()
    results = [
        {"text": "hey pal", "is_partial": False, "speaker": "human"},
        {"text": "what time is it", "is_partial": False, "speaker": "human", "silence_after": True},
    ]

    async def fake_pipeline(st, rate):
        return FakePipeline(results)

    monkeypatch.setattr(kiosks, "make_pipeline", fake_pipeline)
    ws = FakeWS([{"type": "websocket.receive", "bytes": b"\0" * 640},
                 {"type": "websocket.receive", "bytes": b"\0" * 640}])
    task = asyncio.create_task(kiosks.serve(state, ws, "bedroom", "Bedroom", 16000))
    for _ in range(100):
        k = state.kiosks.get("bedroom")
        if k is not None and k.turn_task is not None and k.turn_task.done():
            break
        await asyncio.sleep(0.01)
    assert turns == [("kiosk:bedroom", "what time is it")]
    assert "wake" in ws.types() and "tts_start" in ws.types()
    assert b"".join(ws.bytes).endswith(b"REPLY")
    assert k.awaiting_followup                                  # it asked a question
    assert hub.json == [] and hub.bytes == []                   # the main hub heard nothing
    await ws.incoming.put({"type": "websocket.disconnect"})
    await asyncio.wait_for(task, 2)
    assert not k.connected


@pytest.mark.asyncio
async def test_serve_updates_device_state_from_the_kiosk(tmp_path, monkeypatch):
    state = make_state(tmp_path)
    state.conversation = SimpleNamespace(wake_word="hey pal", always_on=False, followup_window=0)
    published = []

    class Bridge:
        async def publish_kiosk(self, k, online=True):
            published.append(("kiosk", k.id, online))

        async def publish_kiosk_value(self, kid, key, value):
            published.append((key, value))

        async def publish_kiosk_availability(self, kid, online):
            published.append(("availability", online))

    state.mqtt_bridge = Bridge()

    async def fake_pipeline(st, rate):
        return FakePipeline()

    monkeypatch.setattr(kiosks, "make_pipeline", fake_pipeline)
    ws = FakeWS([{"type": "websocket.receive", "text": json.dumps({"type": "mute_sync", "muted": True})},
                 {"type": "websocket.receive", "text": json.dumps({"type": "volume_sync", "level": 0.3})},
                 {"type": "websocket.receive", "text": json.dumps({"type": "display_state", "state": "off"})},
                 {"type": "websocket.disconnect"}])
    await asyncio.wait_for(kiosks.serve(state, ws, "bedroom", None, 16000), 2)
    k = state.kiosks.get("bedroom")
    assert (k.mic_muted, k.tts_volume, k.display_state) == (True, 0.3, "off")
    assert ("kiosk", "bedroom", True) in published
    assert ("mute", "ON") in published and ("volume", 30) in published and ("display", "OFF") in published
    assert published[-1] == ("availability", False)
    # The replay told it its own settings first.
    assert ws.types()[:3] == ["mute_set", "volume", "set_orientation"]


@pytest.mark.asyncio
async def test_controls(tmp_path):
    state = make_state(tmp_path)
    k = connect(state)
    assert await kiosks.control(state, "bedroom", "volume", "40")
    assert await kiosks.control(state, "bedroom", "orientation", "portrait")
    assert not await kiosks.control(state, "bedroom", "orientation", "upside-down")
    assert await kiosks.control(state, "bedroom", "display", "OFF")
    assert await kiosks.control(state, "bedroom", "reload", "PRESS")
    assert not await kiosks.control(state, "nowhere", "volume", "40")
    assert not await kiosks.control(state, "bedroom", "selfdestruct", "1")
    assert k.ws.json == [{"type": "volume", "level": 0.4},
                         {"type": "set_orientation", "orientation": "portrait", "orb_side": "right"},
                         {"type": "display_set", "state": "off"},
                         {"type": "kiosk_reload"}]
    assert KioskRegistry(state.kiosks.path).get("bedroom").orientation == "portrait"


# ---- Home Assistant device ----------------------------------------------------------------

def bridge():
    from server.app.mqtt_bridge import MQTTBridge
    b = MQTTBridge(host="x", port=1883, device_id="hal-test", device_name="PAL")
    sent = []

    async def pub(topic, payload, retain=True):
        sent.append((topic, payload))
    b._safe_publish = pub
    return b, sent


@pytest.mark.asyncio
async def test_each_kiosk_is_its_own_ha_device():
    b, sent = bridge()
    k = Kiosk(id="bedroom", name="Bedroom")
    await b.publish_kiosk(k, online=True)
    configs = {t: json.loads(p) for t, p in sent if t.startswith("homeassistant/")}
    assert len(configs) == 10
    dev = next(iter(configs.values()))["device"]
    assert dev["identifiers"] == ["hal-test_kiosk_bedroom"] and dev["name"] == "PAL Bedroom"
    assert dev["via_device"] == "hal-test"
    assert all(c["unique_id"].startswith("hal-test_kiosk_bedroom_") for c in configs.values())
    assert ("hal/hal-test/kiosk/bedroom/availability", "online") in sent
    assert ("hal/hal-test/kiosk/bedroom/orientation/state", "landscape") in sent


@pytest.mark.asyncio
async def test_kiosk_commands_and_removal():
    b, sent = bridge()
    got = []

    async def on_set(kid, key, payload):
        got.append((kid, key, payload))
    b.on_kiosk_set = on_set
    await b._handle_message("hal/hal-test/kiosk/bedroom/volume/set", b"55")
    await b._handle_message("hal/hal-test/kiosk/bedroom/photo_frame/set", b"show")
    assert got == [("bedroom", "volume", "55"), ("bedroom", "photo_frame", "show")]
    await b.remove_kiosk("bedroom")
    configs = [(t, p) for t, p in sent if t.startswith("homeassistant/")]
    assert len(configs) == 10 and all(p == "" for _, p in configs)


# ---- one turn at a time (conversation.run_private) ------------------------------------------

@pytest.fixture
def cm(mock_mcp_client, mock_tts):
    from server.app.conversation import ConversationManager
    c = ConversationManager(wake_word="hey homie", ollama_host="http://x:1",
                            ollama_model="m", mcp_client=mock_mcp_client, tts_engine=mock_tts)
    c.seen = []

    async def fake_turn(text, mode_reply=None):
        c.seen.append((c._turn_origin, text, list(c._command_buffer), c._wake_detected))
        await asyncio.sleep(0.05)
        c.seen.append(("done", c._turn_origin))
        c._turn_origin = None

    c._process_turn = fake_turn
    return c


@pytest.mark.asyncio
async def test_private_turn_leaves_the_hub_listening(cm):
    await cm.process_text("hey homie turn on")                 # the hub is mid-sentence
    cm._awaiting_followup, cm._followup_since = False, 0.0
    await cm.run_private("kiosk:bedroom", "what time is it")
    origin, text, buffer_during, wake_during = cm.seen[0]
    assert (origin, text) == ("kiosk:bedroom", "what time is it")
    assert buffer_during == ["turn on"] and wake_during      # hub state back during the turn
    assert cm._command_buffer == ["turn on"] and cm._wake_detected


@pytest.mark.asyncio
async def test_turns_never_overlap(cm):
    await asyncio.gather(cm.run_private("kiosk:a", "one"), cm.run_private("phone:101", "two"))
    order = [s[0] for s in cm.seen]
    assert order in (["kiosk:a", "done", "phone:101", "done"],
                     ["phone:101", "done", "kiosk:a", "done"])
    assert cm.seen[1] == ("done", "kiosk:a") or cm.seen[1] == ("done", "phone:101")
    assert cm.seen[1][1] == cm.seen[0][0]                     # each turn kept its own origin


# ---- snapshots -----------------------------------------------------------------------------

def test_snapshot_rotation_follows_the_kiosk(tmp_path):
    state = make_state(tmp_path)
    state.display_orientation = "landscape"
    state.kiosks.ensure("bedroom", "Bedroom")
    state.kiosks.update("bedroom", orientation="portrait")
    assert kiosks.snapshot_rotation(state, "bedroom") == "portrait"
    assert kiosks.snapshot_rotation(state, None) == "landscape"


def test_pi_sends_its_kiosk_id(monkeypatch):
    import importlib.util
    import pathlib
    import sys
    path = pathlib.Path(__file__).resolve().parents[1] / "rpi" / "audio_streamer" / "main.py"
    src = path.read_text()
    ns = {}
    start = src.index("def kiosk_query(")
    end = src.index("\ndef main():")
    exec("import os\n" + src[start:end], ns)
    monkeypatch.delenv("KIOSK_ID", raising=False)
    assert ns["kiosk_query"](48000) == ""
    monkeypatch.setenv("KIOSK_ID", "main")
    assert ns["kiosk_query"](48000) == ""
    monkeypatch.setenv("KIOSK_ID", "Bedroom")
    monkeypatch.setenv("KIOSK_NAME", "Guest room")
    assert ns["kiosk_query"](48000) == "?kiosk=bedroom&name=Guest+room&rate=48000"
    assert ns["kiosk_query"]() == "?kiosk=bedroom&name=Guest+room"


def test_pi_builds_its_url_from_a_real_attribute():
    """Regression: the ws URL used self.sample_rate, which AudioManager doesn't
    have — the hub's audio service crashed at start."""
    import ast
    import pathlib
    path = pathlib.Path(__file__).resolve().parents[1] / "rpi" / "audio_streamer" / "main.py"
    tree = ast.parse(path.read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "AudioManager")
    init = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "__init__")
    assigned = {t.attr for n in ast.walk(init) if isinstance(n, (ast.Assign, ast.AnnAssign))
                for t in (n.targets if isinstance(n, ast.Assign) else [n.target])
                if isinstance(t, ast.Attribute)}
    used = {n.args[0].attr for n in ast.walk(cls) if isinstance(n, ast.Call)
            and getattr(n.func, "id", "") == "kiosk_query" and n.args
            and isinstance(n.args[0], ast.Attribute)}
    assert used and used <= assigned
