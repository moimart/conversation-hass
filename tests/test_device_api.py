"""Native-satellite helpers + routes (PAL Round firmware): orb clips as .palm,
HA dashboards as device pages, theme colours, POSIX TZ, TTS resampling."""
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import wave
from types import SimpleNamespace

import numpy as np
import pytest

from server.app import device_api as d
from server.app.device_icons import MDI

HAVE_FFMPEG = shutil.which("ffmpeg") is not None


# --- time zone / theme -----------------------------------------------------------

def test_posix_tz_reads_tzif_footer(tmp_path):
    (tmp_path / "Europe").mkdir()
    (tmp_path / "Europe" / "Berlin").write_bytes(b"TZif2" + b"\0" * 40 + b"\nCET-1CEST,M3.5.0,M10.5.0/3\n")
    assert d.posix_tz("Europe/Berlin", str(tmp_path)) == "CET-1CEST,M3.5.0,M10.5.0/3"


def test_posix_tz_fallbacks(tmp_path):
    assert d.posix_tz("Europe/Madrid", str(tmp_path)) == "CET-1CEST,M3.5.0,M10.5.0/3"
    assert d.posix_tz("Mars/Olympus", str(tmp_path)) == "UTC0"
    assert d.posix_tz("../../etc/passwd", str(tmp_path)) == "UTC0"
    assert d.posix_tz("", str(tmp_path)) == "UTC0"


def test_theme_colors():
    css = "body.theme-x { --bg: #0a0a0c; --text:#E8E8EC; --text-dim: #6b6b78; --accent: #f80; --accent-rgb: 1,2,3; }"
    assert d.theme_colors(css) == {"bg": "#0a0a0c", "text": "#e8e8ec", "text_dim": "#6b6b78", "accent": "#ff8800"}
    assert d.theme_colors("") == {}


# --- .palm -------------------------------------------------------------------------

def test_orb_params_clamp():
    assert d.orb_params("288", "12") == (288, 12)
    assert d.orb_params(300, 99) == (288, 20)       # multiple of 16, fps cap
    assert d.orb_params(5000, 1) == (448, 4)
    assert d.orb_params(448, 12) == (448, 12)      # PAL Round: the orb fills ~96% of the screen
    assert d.orb_params("x", None) == (288, 12)


def test_palm_roundtrip():
    frames = [b"\xff\xd8a\xff\xd9", b"\xff\xd8bb\xff\xd9", b"\xff\xd8ccc\xff\xd9"]
    blob = d.pack_palm(frames, 288, 12)
    assert blob[:4] == b"PALM"
    meta, out = d.unpack_palm(blob)
    assert meta == {"version": 1, "fps": 12, "width": 288, "height": 288, "count": 3}
    assert out == frames
    # header (16) + 4 offsets + data
    assert len(blob) == 16 + 4 * 4 + sum(map(len, frames))
    with pytest.raises(ValueError):
        d.pack_palm([], 288, 12)


def test_encode_frame_is_square_masked_baseline_jpeg():
    from PIL import Image
    img = Image.new("RGB", (400, 300), (255, 255, 255))
    jpg = d.encode_frame(img, 96)
    out = Image.open(io.BytesIO(jpg))
    assert out.format == "JPEG" and out.size == (96, 96)
    assert "progressive" not in out.info and "progression" not in out.info
    px = out.convert("RGB")
    assert sum(px.getpixel((1, 1))) < 30            # corner masked to black
    assert sum(px.getpixel((48, 48))) > 700         # centre keeps the image


@pytest.mark.asyncio
async def test_render_palm_image(tmp_path):
    from PIL import Image
    p = tmp_path / "o.jpg"
    Image.new("RGB", (720, 720), (200, 50, 50)).save(p)
    meta, frames = d.unpack_palm(await d.render_palm(str(p), "image", 128, 12))
    assert meta["count"] == 1 and meta["width"] == 128


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not installed")
@pytest.mark.asyncio
async def test_render_palm_video_samples_fps_and_caps_length(tmp_path):
    src = tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x320:rate=24:duration=3",
                    "-pix_fmt", "yuv420p", str(src)], check=True)
    meta, frames = d.unpack_palm(await d.render_palm(str(src), "video", 96, 10, max_s=2))
    assert meta["fps"] == 10 and meta["width"] == 96
    assert 18 <= meta["count"] <= 21                 # ~2 s at 10 fps
    assert all(f[:2] == b"\xff\xd8" for f in frames)


def test_resolve_orb_sources_fallbacks(tmp_path):
    theme_dir = tmp_path / "t"
    theme_dir.mkdir()
    for f in ("idle.mp4", "listen.mp4"):
        (theme_dir / f).write_bytes(b"x")
    theme = SimpleNamespace(dir_path=str(theme_dir),
                            state_videos=(("idle", "idle.mp4"), ("listening", "listen.mp4")))
    src = d.resolve_orb_sources(theme, None, "")
    assert src["idle"][0].endswith("idle.mp4")
    assert src["processing"][0].endswith("listen.mp4")      # processing → listening
    assert src["speaking"][0].endswith("idle.mp4")          # speaking → idle
    # a custom orb wins over the theme
    root = tmp_path / "orbs"
    (root / "dad-1").mkdir(parents=True)
    (root / "dad-1" / "idle.jpg").write_bytes(b"x")
    orb = {"id": "dad-1", "media": {"idle": {"file": "idle.jpg", "kind": "image"}}}
    src = d.resolve_orb_sources(theme, orb, str(root))
    assert set(src) == set(d.STATES) and all(v == (str(root / "dad-1" / "idle.jpg"), "image") for v in src.values())
    # no media at all → native orb
    assert d.resolve_orb_sources(SimpleNamespace(dir_path="", state_videos=()), None, "") == {}
    assert d.resolve_orb_sources(None, None, "") == {}


# --- pages ---------------------------------------------------------------------------

def test_lovelace_to_pages():
    cfg = {"views": [
        {"title": "Home",
         "cards": [
             {"type": "tile", "entity": "light.kitchen", "name": "Küche"},
             {"type": "entities", "entities": ["switch.fan", {"entity": "sensor.temp", "name": "Temp"},
                                               {"type": "divider"}, "switch.fan"]},
             {"type": "thermostat", "entity": "climate.living"},
             {"type": "vertical-stack", "cards": [{"type": "button", "entity": "scene.movie", "icon": "mdi:movie-open"},
                                                  {"type": "markdown", "content": "hi"}]},
             {"type": "custom:button-card", "entity": "sensor.next_garbage",
              "tap_action": {"action": "call-service", "target": {"entity_id": "light.ignored"}}},
         ],
         "badges": ["person.anna"]},
        {"path": "media", "sections": [{"cards": [{"type": "heading", "heading": "x"},
                                                  {"type": "media-control", "entity": "media_player.tv"}]}]},
    ]}
    states = {"sensor.temp": {"attributes": {"device_class": "temperature"}}}
    pages = d.lovelace_to_pages(cfg, states, {"switch.fan": "mdi:fan"})
    titles = [(p["title"], [w["e"] for w in p["widgets"]]) for p in pages]
    assert titles == [
        ("Home", ["climate.living"]),
        ("Home", ["light.kitchen", "switch.fan", "sensor.temp", "scene.movie"]),
        ("Home", ["sensor.next_garbage", "person.anna"]),
        ("media", ["media_player.tv"]),
    ]
    w = {w["e"]: w for p in pages for w in p["widgets"]}
    assert w["light.kitchen"] == {"e": "light.kitchen", "k": "light", "i": MDI["lightbulb"], "n": "Küche"}
    assert w["switch.fan"]["i"] == MDI["fan"]                 # registry icon
    assert w["sensor.temp"]["i"] == MDI["thermometer"]        # device_class default
    assert w["scene.movie"]["i"] == MDI["movie-open"] and w["scene.movie"]["k"] == "action"
    assert w["climate.living"]["k"] == "climate" and w["media_player.tv"]["k"] == "media"
    assert "light.ignored" not in w                           # actions aren't entities shown


def test_pages_unknown_icon_and_limits():
    cfg = {"views": [{"cards": [{"type": "tile", "entity": "light.x", "icon": "mdi:not-a-real-icon"}]
                      + [{"type": "tile", "entity": f"switch.s{i}"} for i in range(100)]}]}
    pages = d.lovelace_to_pages(cfg)
    assert pages[0]["widgets"][0]["i"] == MDI["lightbulb"]
    assert len(pages) <= d.MAX_PAGES
    assert sum(len(p["widgets"]) for p in pages) <= d.MAX_WIDGETS
    assert d.lovelace_to_pages({}) == [] and d.lovelace_to_pages({"views": ["junk"]}) == []


# --- TTS resample ---------------------------------------------------------------------

def _wav(rate, ch=1, seconds=0.5):
    n = int(rate * seconds)
    t = np.arange(n) / rate
    pcm = (np.sin(2 * np.pi * 440 * t) * 10000).astype("<i2")
    if ch == 2:
        pcm = np.repeat(pcm, 2)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(ch)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


def test_resample_wav():
    out = d.resample_wav(_wav(22050, ch=2), 16000)
    with wave.open(io.BytesIO(out)) as wf:
        assert (wf.getnchannels(), wf.getsampwidth(), wf.getframerate()) == (1, 2, 16000)
        assert abs(wf.getnframes() - 8000) <= 1
    same = _wav(16000)
    assert d.resample_wav(same, 16000) is same
    assert d.resample_wav(b"not a wav", 16000) == b"not a wav"


# --- routes ---------------------------------------------------------------------------

def _req(token=None, query=None, body=None):
    headers = {"authorization": f"Bearer {token}"} if token else {}

    async def json():
        return body
    return SimpleNamespace(app=SimpleNamespace(), headers=headers, query_params=dict(query or {}),
                           url=SimpleNamespace(path="/api/device"), json=json)


class _Bridge:
    def __init__(self, cfg):
        self.cfg = cfg
        self.states = {}

    async def send(self, msg):
        assert msg["type"] == "lovelace/config"
        return self.cfg

    async def bootstrap(self):
        return {"config": {"time_zone": "Europe/Berlin"},
                "registry": {"entities": [{"ei": "switch.fan", "ic": "mdi:fan"}]}}


@pytest.fixture
def dev_state(monkeypatch, tmp_path):
    theme_dir = tmp_path / "themes" / "sunset"
    theme_dir.mkdir(parents=True)
    (theme_dir / "theme.css").write_text("--bg:#2a1a2a;--accent:#ff8050;")
    from PIL import Image
    Image.new("RGB", (64, 64), (10, 200, 10)).save(theme_dir / "idle.jpg")
    theme = SimpleNamespace(dir_path=str(theme_dir), kind="dark", state_videos=(("idle", "idle.jpg"),))
    st = SimpleNamespace(
        pairing=SimpleNamespace(
            is_valid_token=lambda t: t in ("full", "watch"),
            scope_allows=lambda t, p: t == "full",
            device_name=lambda t: "Round",
        ),
        themes=SimpleNamespace(get=lambda n: theme if n == "sunset" else None),
        current_theme="sunset", current_orb="default", orbs=None,
        ha_bridge=_Bridge({"views": [{"title": "Home", "cards": [{"type": "tile", "entity": "switch.fan"}]}]}),
    )
    monkeypatch.setitem(sys.modules, "server.app.main", SimpleNamespace(_get_state=lambda app: st))
    monkeypatch.setenv("DEVICE_ORB_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("DEVICE_FIRMWARE_DIR", str(tmp_path / "fw"))
    monkeypatch.setenv("ROUND_COLLECTIONS_FILE", str(tmp_path / "round_collections.json"))
    return st


def _body(resp):
    return json.loads(resp.body)


@pytest.mark.asyncio
async def test_device_routes_auth(dev_state):
    from server.app import routes_device as r
    for fn in (r.device_info, r.device_orb, r.device_pages):
        assert (await fn(_req())).status_code == 401
        assert (await fn(_req("bogus"))).status_code == 401
        assert (await fn(_req("watch"))).status_code == 403
    assert (await r.device_orb_clip(_req("watch"), "0" * 20)).status_code == 403
    assert (await r.device_firmware(_req("watch"), "pal-round")).status_code == 403


@pytest.mark.asyncio
async def test_device_info(dev_state, tmp_path):
    from server.app import routes_device as r
    info = await r.device_info(_req("full"))
    assert info["tz"] == "Europe/Berlin" and info["tz_posix"].startswith("CET-1CEST")
    assert info["theme"] == {"name": "sunset", "kind": "dark", "colors": {"bg": "#2a1a2a", "accent": "#ff8050"}}
    assert info["firmware"] is None and info["device_name"] == "Round"
    fw = tmp_path / "fw" / "pal-round"
    fw.mkdir(parents=True)
    (fw / "firmware.bin").write_bytes(b"\xe9" * 100)
    (fw / "version").write_text("0.2.0\n")
    info = await r.device_info(_req("full"))
    assert info["firmware"]["version"] == "0.2.0" and info["firmware"]["size"] == 100
    resp = await r.device_firmware(_req("full"), "pal-round")
    assert resp.path.endswith("firmware.bin")
    assert (await r.device_firmware(_req("full"), "../etc")).status_code == 404


@pytest.mark.asyncio
async def test_device_orb_manifest_and_clip(dev_state):
    from server.app import routes_device as r
    m = await r.device_orb(_req("full", {"size": "96", "fps": "8"}))
    assert m["id"] == "default" and m["size"] == 96 and set(m["states"]) == set(d.STATES)
    key = m["states"]["idle"]["key"]
    assert all(s["key"] == key for s in m["states"].values())   # one source → one render
    resp = await r.device_orb_clip(_req("full"), key)
    meta, _ = d.unpack_palm(open(resp.path, "rb").read())
    assert meta["count"] == 1 and meta["width"] == 96
    assert (await r.device_orb_clip(_req("full"), "../../x")).status_code == 404
    assert (await r.device_orb_clip(_req("full"), "f" * 20)).status_code == 404
    # a theme without media → empty states (native orb)
    dev_state.current_theme = "none"
    assert (await r.device_orb(_req("full")))["states"] == {}


@pytest.mark.asyncio
async def test_device_orb_custom(dev_state, tmp_path):
    from server.app import routes_device as r
    from PIL import Image
    root = tmp_path / "orbs"
    (root / "dad-1").mkdir(parents=True)
    Image.new("RGB", (100, 100), (1, 2, 3)).save(root / "dad-1" / "idle.jpg")
    dev_state.orbs = SimpleNamespace(
        root=str(root),
        get=lambda i: {"name": "Papá", "media": {"idle": {"file": "idle.jpg", "kind": "image"}}} if i == "dad-1" else None)
    dev_state.current_orb = "dad-1"
    m = await r.device_orb(_req("full", {"size": "96"}))
    assert (m["id"], m["name"]) == ("dad-1", "Papá")
    m = await r.device_orb(_req("full", {"orb": "default", "size": "96"}))   # device's own pick
    assert m["id"] == "default"


@pytest.mark.asyncio
async def test_device_pages(dev_state):
    from server.app import routes_device as r
    out = await r.device_pages(_req("full", {"dashboard": "pal-round"}))
    assert out["dashboard"] == "pal-round"
    assert out["pages"] == [{"title": "Home", "widgets": [{"e": "switch.fan", "k": "toggle", "i": MDI["fan"]}]}]
    dev_state.ha_bridge = None
    assert (await r.device_pages(_req("full"))).status_code == 503


@pytest.mark.asyncio
async def test_satellite_tts_rate(monkeypatch):
    import time
    from server.app.routes_http import get_satellite_tts
    st = SimpleNamespace(
        pairing=SimpleNamespace(is_valid_token=lambda t: t == "tok"),
        satellite_ws={"tok": object()},
        satellite_tts={"tok": {"audio": _wav(22050), "mime": "audio/wav", "ts": time.monotonic()}},
    )
    monkeypatch.setitem(sys.modules, "server.app.main", SimpleNamespace(_get_state=lambda app: st))
    plain = await get_satellite_tts(_req("tok"))
    assert plain.body == st.satellite_tts["tok"]["audio"]
    resampled = await get_satellite_tts(_req("tok", {"rate": "16000"}))
    with wave.open(io.BytesIO(resampled.body)) as wf:
        assert wf.getframerate() == 16000
    bogus = await get_satellite_tts(_req("tok", {"rate": "999999"}))
    assert bogus.body == plain.body


@pytest.mark.asyncio
async def test_ble_pair_reaches_online_rounds_only(monkeypatch):
    from server.app import routes_device as r

    class WS:
        def __init__(self):
            self.sent = []

        async def send_json(self, m):
            self.sent.append(m)

    names = {"phone": "Pixel", "full": "Pixel", "r1": "PAL Round 0274", "tab": "Tablet"}
    round_ws, tab_ws, me_ws = WS(), WS(), WS()
    st = SimpleNamespace(
        pairing=SimpleNamespace(
            is_valid_token=lambda t: t in names or t == "watch",
            scope_allows=lambda t, p: t != "watch",
            device_name=lambda t: names.get(t),
        ),
        satellite_ws={"r1": round_ws, "tab": tab_ws, "full": me_ws},
    )
    monkeypatch.setitem(sys.modules, "server.app.main", SimpleNamespace(_get_state=lambda app: st))
    out = await r.ble_pair(_req("full"))
    assert out == {"ok": True, "devices": 1}
    assert round_ws.sent == [{"type": "ble_pair", "from": "Pixel"}]
    assert tab_ws.sent == [] and me_ws.sent == []
    # Rounds the phone already relays for are left alone (they'd restart for nothing)
    names["r2"] = "PAL Round 9D74"
    new_ws = WS()
    st.satellite_ws["r2"] = new_ws
    round_ws.sent.clear()
    out = await r.ble_pair(_req("full", body={"skip": ["pal round 0274"]}))
    assert out == {"ok": True, "devices": 1}
    assert round_ws.sent == [] and new_ws.sent == [{"type": "ble_pair", "from": "Pixel"}]
    assert (await r.ble_pair(_req("watch"))).status_code == 403
    assert (await r.ble_pair(_req("nope"))).status_code == 401


# --- device controls -------------------------------------------------------------------

def test_clean_controls():
    assert d.clean_controls([{"entity": "light.desk", "name": " Desk "}, "climate.hall",
                             {"entity": "light.desk"}]) == [
        {"entity": "light.desk", "name": "Desk"}, {"entity": "climate.hall"}]
    for bad in ([{"entity": "switch.fan"}], [{"entity": "light.x"}] * 2 + [{"entity": "cover.a"}, {"entity": "cover.b"}],
                [{"entity": "LIGHT.x"}], "light.x", [{"entity": None}]):
        with pytest.raises(ValueError):
            d.clean_controls(bad)


def test_controls_to_pages_and_entities():
    states = {
        "light.desk": {"state": "on", "attributes": {"friendly_name": "Desk lamp"}},
        "media_player.tv": {"state": "off", "attributes": {"friendly_name": "TV"}},
        "climate.hall": {"state": "heat", "attributes": {"friendly_name": "Hall"}},
        "switch.fan": {"state": "on", "attributes": {"friendly_name": "Fan"}},
        "cover.blind": {"state": "open", "attributes": {"friendly_name": "Blind"}},
    }
    pages = d.controls_to_pages([{"entity": "light.desk"}, {"entity": "media_player.tv", "name": "Telly"},
                                 {"entity": "cover.blind"}, {"entity": "climate.hall"}], states)
    assert [(p["title"], p["widgets"][0]["k"]) for p in pages] == [
        ("Desk lamp", "lightpage"), ("Telly", "media"), ("Blind", "coverpage")]
    assert pages[1]["widgets"][0]["n"] == "Telly"
    ents = d.controllable_entities(states)
    assert [e["id"] for e in ents] == ["light.desk", "climate.hall", "media_player.tv", "cover.blind"]
    assert d.valid_source("@controls") and d.valid_source("dashboard-pal") and d.valid_source("-")
    assert not d.valid_source("../x") and not d.valid_source("") and not d.valid_source(None)


class _Pairing:
    """A small in-memory PairingManager stand-in with per-device settings."""

    def __init__(self, entries):
        self.e = entries

    def is_valid_token(self, t):
        return t in self.e

    def scope_allows(self, t, p):
        return self.e.get(t, {}).get("scope", "full") == "full"

    def device_name(self, t):
        return self.e.get(t, {}).get("device_name")

    def device_setting(self, t, k, default=None):
        return self.e.get(t, {}).get(k, default)

    def set_device_setting(self, t, k, v):
        if v is None:
            self.e[t].pop(k, None)
        else:
            self.e[t][k] = v
        return True

    def tokens(self):
        return list(self.e)

    @staticmethod
    def public_id(t):
        import hashlib
        return hashlib.sha256(t.encode()).hexdigest()[:16]

    def token_for_public_id(self, pid):
        return next((t for t in self.e if self.public_id(t) == pid), None)


class _Req:
    def __init__(self, token, body=None, query=None):
        self.app = SimpleNamespace()
        self.headers = {"authorization": f"Bearer {token}"} if token else {}
        self.query_params = dict(query or {})
        self.url = SimpleNamespace(path="/api/satellite/rounds")
        self._body = body

    async def json(self):
        return self._body


@pytest.fixture
def rounds_state(dev_state):
    dev_state.pairing = _Pairing({
        "phone": {"device_name": "Pixel"},
        "rnd": {"device_name": "PAL Round 0274"},
        "watch": {"device_name": "Watch", "scope": "watch"},
    })
    dev_state.ha_bridge.states = {
        "light.desk": {"state": "on", "attributes": {"friendly_name": "Desk lamp"}},
        "switch.fan": {"state": "on", "attributes": {}},
    }

    async def dashboards():
        return [{"url_path": "", "title": "Overview (default)"}, {"url_path": "pal-round", "title": "Round"}]
    dev_state.ha_bridge.dashboards = dashboards

    class WS:
        sent = []

        async def send_json(self, m):
            self.sent.append(m)
    dev_state.satellite_ws = {"rnd": WS()}
    return dev_state


@pytest.mark.asyncio
async def test_device_pages_v2_source_sync(rounds_state):
    from server.app import routes_device as r
    st = rounds_state
    # first fetch stores the Round's own choice
    out = await r.device_pages(_req("rnd", {"src": "pal-round"}))
    assert out["source"] == "pal-round" and out["pages"][0]["widgets"][0]["e"] == "switch.fan"
    assert st.pairing.device_setting("rnd", "round_controls") is True
    # the app switches it to controls → a later plain fetch gets the controls
    rid = _Pairing.public_id("rnd")
    info = await r.rounds_set(_Req("phone", {"source": "@controls", "controls": [{"entity": "light.desk"}]}), rid)
    assert info["source"] == "@controls" and info["online"] and info["supports_controls"]
    assert st.satellite_ws["rnd"].sent[-1]["source"] == "@controls"
    out = await r.device_pages(_req("rnd", {"src": "pal-round"}))
    assert out["source"] == "@controls"
    assert out["pages"] == [{"title": "Desk lamp", "widgets": [{"e": "light.desk", "k": "lightpage", "i": MDI["lightbulb"]}]}]
    # picked on the Round (set=1) wins again
    out = await r.device_pages(_req("rnd", {"src": "-", "set": "1"}))
    assert out == {"source": "-", "dashboard": "", "pages": []}
    # old firmware: ?dashboard= only, stored choice untouched
    out = await r.device_pages(_req("rnd", {"dashboard": "pal-round"}))
    assert out["source"] == "pal-round"
    assert st.pairing.device_setting("rnd", "round_pages")["source"] == "-"


@pytest.mark.asyncio
async def test_rounds_list_one_per_repaired_round(rounds_state):
    """A Round paired three times shows once: the online token wins, else the
    most recently seen; tokens that never connected aren't listed."""
    from server.app import routes_device as r
    p = rounds_state.pairing
    p.e.update({"old1": {"device_name": "PAL Round 0274", "round": True, "round_seen": 100},
                "old2": {"device_name": "PAL Round 0274"},
                "other": {"device_name": "PAL Round 9999", "round": True, "round_seen": 50}})
    p.e["rnd"].update(round=True, round_seen=10)
    out = await r.rounds_list(_Req("phone"))
    assert [(x["name"], x["online"]) for x in out["rounds"]] == [("PAL Round 0274", True), ("PAL Round 9999", False)]
    rounds_state.satellite_ws = {}
    out = await r.rounds_list(_Req("phone"))
    assert out["rounds"][0]["id"] == p.public_id("old1")   # seen most recently
    # nothing connected since the upgrade: the newest pairing, still only once
    for t in ("rnd", "old1"):
        p.e[t].pop("round"); p.e[t].pop("round_seen")
    p.e["rnd"]["created_at"], p.e["old2"]["created_at"] = 5.0, 9.0
    out = await r.rounds_list(_Req("phone"))
    assert [x["id"] for x in out["rounds"] if x["name"] == "PAL Round 0274"] == [p.public_id("old2")]


@pytest.mark.asyncio
async def test_rounds_list_and_set_validation(rounds_state):
    from server.app import routes_device as r
    out = await r.rounds_list(_Req("phone"))
    assert [x["name"] for x in out["rounds"]] == ["PAL Round 0274"]
    assert out["entities"] == [{"id": "light.desk", "name": "Desk lamp", "domain": "light"}]
    assert out["max_controls"] == 3 and out["dashboards"][1]["url_path"] == "pal-round"
    assert (await r.rounds_list(_Req("watch"))).status_code == 403
    assert (await r.rounds_list(_Req(None))).status_code == 401
    rid = _Pairing.public_id("rnd")
    bad = await r.rounds_set(_Req("phone", {"controls": [{"entity": "switch.fan"}]}), rid)
    assert bad.status_code == 400
    assert (await r.rounds_set(_Req("phone", {"source": "../x"}), rid)).status_code == 400
    assert (await r.rounds_set(_Req("phone", {"source": "-"}), _Pairing.public_id("phone"))).status_code == 404
    assert (await r.rounds_set(_Req("phone", {"source": "-"}), "nothex")).status_code == 404
    assert (await r.rounds_set(_Req("phone", ["x"]), rid)).status_code == 400


def test_collection_store(tmp_path):
    from server.app.round_collections import CollectionStore
    path = str(tmp_path / "rc.json")
    st = CollectionStore(path)
    assert not st.existed and st.list() == []
    gym = st.create("  Gym  ", [{"entity": "light.desk"}])
    assert gym["name"] == "Gym" and len(gym["id"]) == 8
    with pytest.raises(ValueError):
        st.create("gym", [])                      # names are unique, any case
    with pytest.raises(ValueError):
        st.create("", [])
    with pytest.raises(ValueError):
        st.create("Bad", [{"entity": "switch.fan"}])
    home = st.create("Home", [])
    assert st.find("GYM")["id"] == gym["id"] and st.find("ho")["id"] == home["id"]
    assert st.find(home["id"])["name"] == "Home" and st.find("x") is None
    with pytest.raises(ValueError):
        st.update(home["id"], name="gym")
    st.update(home["id"], name="On the go", controls=[{"entity": "climate.hall"}])
    again = CollectionStore(path)                 # persisted
    assert [c["name"] for c in again.list()] == ["Gym", "On the go"]
    assert again.get(home["id"])["controls"] == [{"entity": "climate.hall"}]
    assert again.delete(gym["id"]) and not again.delete(gym["id"])


@pytest.mark.asyncio
async def test_round_collections_flow(rounds_state):
    """Old per-Round controls become 'Home'; the app manages named collections;
    the agent switches a Round between them and the Round's pages follow."""
    from server.app import routes_device as r
    st = rounds_state
    st.pairing.e["rnd"]["round_pages"] = {"source": "@controls", "controls": [{"entity": "light.desk"}]}
    st.ha_bridge.states["climate.hall"] = {"state": "heat", "attributes": {"friendly_name": "Hall"}}
    out = await r.rounds_list(_Req("phone"))
    assert [c["name"] for c in out["collections"]] == ["Home"]
    home = out["collections"][0]["id"]
    assert out["rounds"][0]["collection"] == home
    assert out["rounds"][0]["controls"] == [{"entity": "light.desk"}]

    gym = await r.collection_create(_Req("phone", {"name": "Gym", "controls": [{"entity": "climate.hall"}]}))
    assert gym["name"] == "Gym"
    assert (await r.collection_create(_Req("phone", {"name": "gym", "controls": []}))).status_code == 400
    assert (await r.collection_create(_Req("watch", {"name": "X"}))).status_code == 403

    # the agent: by name, every Round
    msg = await r.show_collection(st, "gym")
    assert "Gym" in msg and "PAL Round 0274" in msg
    assert st.satellite_ws["rnd"].sent[-1]["source"] == "@controls"
    pages = await r.device_pages(_req("rnd", {"src": "@controls"}))
    assert [p["widgets"][0]["e"] for p in pages["pages"]] == ["climate.hall"]
    assert "No collection" in await r.show_collection(st, "beach")
    assert "No PAL Round" in await r.show_collection(st, "home", "kitchen")
    text = r.describe_rounds(st)
    assert "shows collection 'Gym'" in text and "- Home: Desk lamp" in text

    # editing the shown collection reloads the Round
    st.satellite_ws["rnd"].sent.clear()
    await r.collection_update(_Req("phone", {"controls": [{"entity": "light.desk"}]}), gym["id"])
    assert st.satellite_ws["rnd"].sent[0]["type"] == "device_pages" and st.satellite_ws["rnd"].sent[0]["source"] == "@controls"
    assert (await r.collection_update(_Req("phone", {"name": "Home"}), gym["id"])).status_code == 400
    assert (await r.collection_update(_Req("phone", {}), "nothex")).status_code == 404

    # the app picks a collection for the Round
    rid = _Pairing.public_id("rnd")
    info = await r.rounds_set(_Req("phone", {"source": "@controls", "collection": home}), rid)
    assert info["collection"] == home
    assert (await r.rounds_set(_Req("phone", {"collection": "deadbeef"}), rid)).status_code == 400

    # deleting the shown collection moves the Round to the first one left
    out = await r.collection_delete(_Req("phone"), home)
    assert [c["name"] for c in out["collections"]] == ["Gym"]
    assert st.pairing.device_setting("rnd", "round_pages")["collection"] == gym["id"]
    assert (await r.collection_delete(_Req("phone"), home)).status_code == 404


def test_round_collection_tools_registered():
    from server.app.oauth_mcp import TIER_TOOLS
    assert "list_round_collections" in TIER_TOOLS["read"]
    assert "show_round_collection" in TIER_TOOLS["control"]


@pytest.mark.asyncio
async def test_round_cloud_turns_setting(rounds_state):
    from server.app import routes_device as r
    rid = _Pairing.public_id("rnd")
    out = await r.rounds_list(_Req("phone"))
    assert out["rounds"][0]["cloud_turns"] == 5 and out["cloud"]["max_turns"] == 50
    info = await r.rounds_set(_Req("phone", {"cloud_turns": -1}), rid)
    assert info["cloud_turns"] == -1
    assert rounds_state.pairing.device_setting("rnd", "cloud_turns") == -1
    assert rounds_state.satellite_ws["rnd"].sent == [{"type": "device_cloud", "cloud_turns": -1}]
    assert (await r.rounds_set(_Req("phone", {"cloud_turns": "lots"}), rid)).status_code == 400
    assert (await r.rounds_set(_Req("phone", {"cloud_turns": 0}), rid))["cloud_turns"] == 0


@pytest.mark.asyncio
async def test_round_sets_its_own_cloud_turns(rounds_state):
    from server.app import routes_device as r
    assert (await r.device_cloud(_req("rnd", body={"cloud_turns": 3})))["cloud_turns"] == 3
    assert rounds_state.pairing.device_setting("rnd", "cloud_turns") == 3
    assert (await r.device_cloud(_req("rnd", body={"cloud_turns": 99}))).status_code == 400
    assert (await r.device_cloud(_req("rnd", body=None))).status_code == 400
    assert (await r.device_cloud(_req(None, body={"cloud_turns": 1}))).status_code == 401


@pytest.mark.asyncio
async def test_round_picks_its_own_collection(rounds_state):
    """The switch on the Round's status page: device_info lists the collections,
    POST /api/device/collection shows one (as device controls), and the app's
    library changes reach online Rounds."""
    from server.app import routes_device as r
    st = rounds_state
    await r.device_info(_req("rnd"))                       # marks it a Round
    home = await r.collection_create(_Req("phone", {"name": "Home", "controls": [{"entity": "light.desk"}]}))
    assert st.satellite_ws["rnd"].sent[-1] == {"type": "device_collections", "collection": "",
                                               "collections": [{"id": home["id"], "name": "Home"}]}
    gym = await r.collection_create(_Req("phone", {"name": "Gym", "controls": [{"entity": "light.desk", "name": "Gym lamp"}]}))
    info = await r.device_info(_req("rnd"))
    assert [c["name"] for c in info["collections"]] == ["Home", "Gym"] and info["collection"] == ""

    out = await r.device_collection(_req("rnd", body={"collection": gym["id"]}))
    assert out["source"] == "@controls" and out["collection"] == gym["id"]
    cfg = st.pairing.device_setting("rnd", "round_pages")
    assert cfg["source"] == "@controls" and cfg["collection"] == gym["id"]
    pages = await r.device_pages(_req("rnd", {"src": "@controls"}))
    assert pages["pages"][0]["title"] == "Gym lamp"
    assert (await r.device_info(_req("rnd")))["collection"] == gym["id"]

    assert (await r.device_collection(_req("rnd", body={"collection": "nope"}))).status_code == 400
    assert (await r.device_collection(_req("rnd", body=None))).status_code == 400
    assert (await r.device_collection(_req(None, body={"collection": gym["id"]}))).status_code == 401

    # renamed / deleted in the app → the Round's switch follows
    await r.collection_update(_Req("phone", {"name": "Gym bag"}), gym["id"])
    assert st.satellite_ws["rnd"].sent[-1]["collections"][1]["name"] == "Gym bag"
    await r.collection_delete(_Req("phone"), gym["id"])
    msg = st.satellite_ws["rnd"].sent[-1]
    assert msg["type"] == "device_collections" and msg["collection"] == home["id"]
    assert [c["name"] for c in msg["collections"]] == ["Home"]


def test_each_round_board_gets_its_own_firmware(tmp_path, monkeypatch):
    """The 1.75C ("pal-round") and the 1.85B ("pal-round-185b") must never be
    offered each other's OTA image."""
    from server.app import routes_device
    monkeypatch.setattr(routes_device, "_firmware_dir", lambda: str(tmp_path))
    for model, ver, body in (("pal-round", "0.2.24", b"a" * 10), ("pal-round-185b", "0.3.0", b"b" * 20)):
        d = tmp_path / model
        d.mkdir()
        (d / "firmware.bin").write_bytes(body)
        (d / "version").write_text(ver)
    a = routes_device.firmware_info("pal-round")
    b = routes_device.firmware_info("pal-round-185b")
    assert (a["version"], a["size"]) == ("0.2.24", 10)
    assert (b["version"], b["size"], b["url"]) == ("0.3.0", 20, "/api/device/firmware/pal-round-185b.bin")
    assert routes_device.firmware_info("../pal-round") is None
