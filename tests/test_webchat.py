"""PAL web chat: QR sign-in, sessions, chat turns with media both ways."""
import asyncio
import base64
import io
import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.app import media as media_mod, routes_webchat, webchat as wc
from server.app.runtime_config import RuntimeConfig

H = {"X-PAL-Chat": "1"}


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


def png_bytes(color="red", size=(64, 48)) -> bytes:
    from PIL import Image
    b = io.BytesIO()
    Image.new("RGB", size, color).save(b, "PNG")
    return b.getvalue()


# ---- the store ------------------------------------------------------------------------

@pytest.fixture
def store(tmp_path):
    clock = Clock()
    return wc.WebChat(str(tmp_path), clock=clock), clock, tmp_path


def _rid(info):
    return wc.parse_qr(info["qr"])


def test_secrets_are_256_bit_and_match_codes_readable():
    for _ in range(50):
        assert len(base64.urlsafe_b64decode(wc.secret() + "=")) == 32
        m = wc.match_code()
        assert len(m) == 7 and m[3] == "-" and all(c in wc.ALPHABET for c in m.replace("-", ""))
    assert wc.parse_qr("PALCHAT1:" + "a" * 43) == "a" * 43
    assert wc.parse_qr("https://evil.example/x") is None
    assert wc.parse_qr("PALCHAT1:<script>") is None
    assert wc.parse_qr("palapp://signin?id=" + "b" * 43) == "b" * 43     # the QR is a link now
    assert wc.parse_qr("palapp://signin?id=<script>") is None
    assert wc.parse_qr("https://evil.example/?id=" + "b" * 43) is None


@pytest.mark.asyncio
async def test_allowed_browser_gets_exactly_one_session(store):
    w, clock, d = store
    browser, info = w.start("1.2.3.4", "Mozilla/5.0 (iPhone) Safari/605")
    assert w.poll(browser) == ("pending", None)
    r = w.lookup(_rid(info))
    assert r.public()["device"] == "Safari on iPhone" and r.public()["match"] == info["match"]
    w.decide(r, True, "Pixel")
    status, token = w.poll(browser)
    assert status == "allowed" and token
    assert w.poll(browser) == ("expired", None)                  # handed over once
    s = w.session_for(token)
    assert s is not None and s.approved_by == "Pixel"
    raw = (d / "webchat.json").read_text()
    assert token not in raw and browser not in raw and _rid(info) not in raw   # hashes only
    assert oct(os.stat(d / "webchat.json").st_mode)[-3:] == "600"


def test_the_qr_alone_never_yields_a_session(store):
    w, _, _ = store
    browser, info = w.start("1.2.3.4", "")
    w.decide(w.lookup(_rid(info)), True, "Pixel")
    # Someone who saw the QR (the request id) but lacks the browser's secret cookie:
    assert w.poll(_rid(info)) == ("expired", None)
    assert w.poll(wc.secret()) == ("expired", None)
    assert w.poll(browser)[0] == "allowed"


def test_denied_and_expired_requests(store):
    w, clock, _ = store
    b1, i1 = w.start("1.1.1.1", "")
    w.decide(w.lookup(_rid(i1)), False, "Pixel")
    assert w.poll(b1) == ("denied", None)
    b2, i2 = w.start("1.1.1.1", "")
    clock.t += wc.REQUEST_TTL_S + 1
    assert w.lookup(_rid(i2)) is None
    assert w.poll(b2) == ("expired", None)


def test_sessions_last_a_day_and_can_be_ended(store):
    w, clock, d = store
    tokens = []
    for _ in range(3):
        b, i = w.start("1.1.1.1", "")
        w.decide(w.lookup(_rid(i)), True, "Pixel")
        tokens.append(w.poll(b)[1])
    s0 = w.session_for(tokens[0])
    w.thread(s0).save()
    assert (d / "webchat" / s0.id).is_dir()
    assert w.signout(s0.id) and w.session_for(tokens[0]) is None
    assert not (d / "webchat" / s0.id).exists()                  # its chat and media go too
    clock.t += wc.SESSION_TTL_S + 1
    assert w.session_for(tokens[1]) is None
    assert w.signout_all() == 1 or w.listing()["sessions"] == []


def test_starts_are_rate_limited(store):
    w, _, _ = store
    for _ in range(wc.STARTS_PER_IP):
        assert w.start("6.6.6.6", "") is not None
    assert w.start("6.6.6.6", "") is None
    for i in range(wc.MAX_PENDING - wc.STARTS_PER_IP):
        assert w.start(f"7.7.7.{i}", "") is not None
    assert w.start("8.8.8.8", "") is None                        # too many waiting overall


def test_settings_page_decides_by_public_id(store):
    w, _, _ = store
    b, i = w.start("1.1.1.1", "Mozilla/5.0 (Windows NT 10.0) Chrome/130")
    pending = w.listing()["pending"]
    assert pending[0]["device"] == "Chrome on Windows" and "qr" not in pending[0]
    assert w.decide_by_id(pending[0]["id"], True, "the settings page")
    assert w.poll(b)[0] == "allowed"
    assert not w.decide_by_id("nope", True, "x")


# ---- the routes -----------------------------------------------------------------------------

class FakeHermes:
    def __init__(self, state):
        self.state = state
        self.calls = []

    async def chat(self, messages, model, session_key=""):
        self.calls.append((messages, model, session_key))
        last = messages[-1]["content"]
        text = " ".join(p.get("text", "") for p in last if p.get("type") == "text")
        if "camera" in text:                              # a tool shows an image mid-turn
            await media_mod._dispatch_show_image(
                self.state, base64.b64encode(png_bytes("blue")).decode(), "image/png", 30,
                entity_id="camera.front_door")
        return SimpleNamespace(text=f"echo: {text}", elapsed_s=0.1, usage={})


@pytest.fixture
def app(monkeypatch, tmp_path):
    for k in ("HAL_REQUIRE_TOKEN", "PAL_WEBCHAT"):
        monkeypatch.delenv(k, raising=False)
    cfg = RuntimeConfig(str(tmp_path / "config.json"))
    cfg.load()
    cfg.set("webchat_enabled", True)
    logged = []

    async def logger(kind, text, **kw):
        logged.append((kind, text, kw.get("source")))

    state = SimpleNamespace(
        runtime_config=cfg, webchat=wc.WebChat(str(tmp_path)), webchat_sink=None,
        conversation=SimpleNamespace(_system_prompt="You are PAL.", memory=None, hermes=None,
                                     cloud_llm=None, cloud_llm_model="",
                                     _cloud_any=lambda: (None, "anthropic/opus")),
        conversation_event_logger=logger,
        pairing=SimpleNamespace(is_valid_token=lambda t: t in ("full", "watch"),
                                scope_allows=lambda t, p: t == "full",
                                device_name=lambda t: "Pixel"),
        current_theme="dark", themes=SimpleNamespace(themes=[]))
    state.conversation.hermes = FakeHermes(state)
    monkeypatch.setitem(sys.modules, "server.app.main", SimpleNamespace(_get_state=lambda a: state))
    api = FastAPI()
    api.include_router(routes_webchat.router)
    with TestClient(api, base_url="http://testserver") as client:   # one loop for background tasks
        yield SimpleNamespace(client=client, state=state, logged=logged, dir=tmp_path)


def _allow_via_app(app, rid_text):
    c = app.client
    r = c.get("/api/webchat/request", params={"id": rid_text}, headers={"Authorization": "Bearer full"})
    assert r.status_code == 200
    return c.post("/api/webchat/request", json={"id": rid_text, "allow": True},
                  headers={"Authorization": "Bearer full"})


@pytest.fixture
def signed_in(app, monkeypatch):
    original = wc.WebChat.start

    def start(self, ip, agent):
        got = original(self, ip, agent)
        if got is not None:
            app.last_qr = got[1]["qr"]
        return got
    monkeypatch.setattr(wc.WebChat, "start", start)
    c = app.client
    c.post("/webchat/api/login/start", headers=H)
    assert _allow_via_app(app, app.last_qr).status_code == 200
    r = c.get("/webchat/api/login/poll")
    assert r.json()["status"] == "allowed"
    cookie = r.headers["set-cookie"]
    assert "pal_chat=" in cookie and "HttpOnly" in cookie and "samesite=strict" in cookie.lower()
    return app


def test_page_and_security_headers(app):
    r = app.client.get("/webchat/")
    assert r.status_code == 200 and "chat.js" in r.text
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp and "unsafe" not in csp
    assert r.headers["x-content-type-options"] == "nosniff"
    app.state.runtime_config.set("webchat_enabled", False)
    assert app.client.get("/webchat/").status_code == 404
    assert app.client.post("/webchat/api/login/start", headers=H).status_code == 404


def test_csrf_guard(app):
    assert app.client.post("/webchat/api/login/start").status_code == 403
    r = app.client.post("/webchat/api/login/start", headers={**H, "Origin": "https://evil.example"})
    assert r.status_code == 403
    r = app.client.post("/webchat/api/login/start", headers={**H, "Origin": "http://testserver"})
    assert r.status_code == 200


def test_secure_cookie_behind_the_gateway(app, monkeypatch):
    r = app.client.post("/webchat/api/login/start", headers={**H, "X-Forwarded-Proto": "https"})
    assert "secure" in r.headers["set-cookie"].lower()


def test_app_approval_needs_a_full_token(signed_in):
    app = signed_in
    app.client.cookies.clear()
    app.client.post("/webchat/api/login/start", headers=H)
    rid = app.last_qr
    assert app.client.get("/api/webchat/request", params={"id": rid},
                          headers={"Authorization": "Bearer watch"}).status_code == 403
    assert app.client.post("/api/webchat/request", json={"id": rid, "allow": True},
                           headers={"Authorization": "Bearer bogus"}).status_code == 401
    assert app.client.post("/api/webchat/request", json={"id": wc.QR_PREFIX + "x" * 43, "allow": True},
                           headers={"Authorization": "Bearer full"}).status_code == 404


def test_signed_out_browser_is_refused(app):
    assert app.client.get("/webchat/api/thread").status_code == 401
    assert app.client.post("/webchat/api/send", json={"text": "hi"}, headers=H).status_code == 401
    assert app.client.get("/webchat/media/in-0123456789ab.jpg").status_code == 404
    assert app.client.get("/webchat/api/me").json()["signed_in"] is False


async def _settle(cond, timeout=20.0):
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    while not cond():
        if loop.time() - t0 > timeout:
            raise AssertionError("timed out")
        await asyncio.sleep(0.05)


def test_chat_turn_with_image_both_ways(signed_in):
    app = signed_in
    c = app.client
    assert c.get("/webchat/api/me").json()["signed_in"] is True
    up = c.post("/webchat/api/upload", content=png_bytes(), headers={**H, "Content-Type": "image/png"})
    assert up.status_code == 200
    uid = up.json()["id"]
    for _ in range(200):
        st = c.get(f"/webchat/api/upload/{uid}").json()
        if st["status"] != "processing":
            break
        import time
        time.sleep(0.05)
    assert st["status"] == "ready" and st["name"] == f"in-{uid}.jpg"
    r = c.post("/webchat/api/send", json={"text": "show me the camera", "attachments": [uid]}, headers=H)
    assert r.status_code == 200
    for _ in range(200):
        d = c.get("/webchat/api/thread?after=0").json()
        if not d["busy"] and len(d["messages"]) == 2:
            break
        import time
        time.sleep(0.05)
    user, reply = d["messages"]
    assert user["media"][0]["kind"] == "image"
    assert reply["text"] == "echo: show me the camera"
    assert reply["media"] and reply["media"][0]["kind"] == "image"          # shown in the chat
    messages, model, key = app.state.conversation.hermes.calls[-1]
    assert model == "pal-local" and key == ""      # stateless on the agent side
    parts = messages[-1]["content"]
    assert any(p["type"] == "image_url" and p["image_url"]["url"].startswith("data:image/jpeg")
               for p in parts)
    assert "web chat" in messages[0]["content"]
    m = c.get(f"/webchat/media/{reply['media'][0]['name']}")
    assert m.status_code == 200 and m.headers["content-type"] == "image/jpeg"
    assert m.headers["x-content-type-options"] == "nosniff"
    assert ("user", "show me the camera [+1 attachment]", "Web chat") in app.logged
    # follow-up: history carries a note instead of the old image
    c.post("/webchat/api/send", json={"text": "and now?"}, headers=H)
    for _ in range(200):
        if len(c.get("/webchat/api/thread?after=0").json()["messages"]) == 4:
            break
        import time
        time.sleep(0.05)
    messages, _, _ = app.state.conversation.hermes.calls[-1]
    assert "[sent 1 image]" in messages[1]["content"]
    assert "[showed 1 image]" in messages[2]["content"]
    assert sum(1 for m in messages for p in (m["content"] if isinstance(m["content"], list) else [])
               if p.get("type") == "image_url") == 0


def test_rejects_non_media_and_garbage(signed_in):
    c = signed_in.client
    assert c.post("/webchat/api/upload", content=b"<html>", headers={**H, "Content-Type": "text/html"}).status_code == 415
    up = c.post("/webchat/api/upload", content=b"not an image at all", headers={**H, "Content-Type": "image/png"})
    uid = up.json()["id"]
    for _ in range(200):
        st = c.get(f"/webchat/api/upload/{uid}").json()
        if st["status"] != "processing":
            break
        import time
        time.sleep(0.05)
    assert st["status"] == "failed"
    assert c.post("/webchat/api/send", json={"text": "x", "attachments": [uid]}, headers=H).status_code == 400
    assert c.get("/webchat/media/../webchat.json").status_code == 404


def test_cloud_cue_for_one_message(signed_in):
    c = signed_in.client
    c.post("/webchat/api/send", json={"text": "ask the cloud what is 2+2"}, headers=H)
    for _ in range(200):
        if signed_in.state.conversation.hermes.calls:
            break
        import time
        time.sleep(0.05)
    _, model, _ = signed_in.state.conversation.hermes.calls[-1]
    assert model == "cloud:anthropic/opus"


@pytest.mark.skipif(not __import__("shutil").which("ffmpeg"), reason="ffmpeg missing")
@pytest.mark.asyncio
async def test_video_is_reencoded_with_frames(tmp_path):
    src = tmp_path / "clip.mov"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10",
                    "-t", "3", "-pix_fmt", "yuv420p", str(src)], check=True)
    dst = tmp_path / "in-0123456789ab.mp4"
    assert await wc.make_video(str(src), str(dst))
    frames, duration = await wc.video_frames(str(dst), str(tmp_path / "in-0123456789ab-f"))
    assert len(frames) == wc.VIDEO_FRAMES and 2.5 < duration < 3.5
    assert not await wc.make_video(str(tmp_path / "missing.mov"), str(tmp_path / "x.mp4"))


@pytest.mark.asyncio
async def test_play_video_goes_into_the_chat(tmp_path, monkeypatch):
    added = []
    sink = SimpleNamespace(add_video_url=added.append)
    state = SimpleNamespace(webchat_sink=sink)
    assert await media_mod._dispatch_play_video(state, "/api/photo_frame/video") is True
    assert added[0].startswith("http://127.0.0.1:") and added[0].endswith("/api/photo_frame/video")
    assert await media_mod._dispatch_play_video(state, "file:///etc/passwd") is False


def test_admin_routes(signed_in):
    c = signed_in.client
    d = c.get("/api/webchat/admin").json()
    assert d["enabled"] is True and len(d["sessions"]) == 1
    sid = d["sessions"][0]["id"]
    assert c.get("/api/webchat/admin", headers={"Authorization": "Bearer watch"}).status_code == 403
    assert c.post("/api/webchat/admin/signout", json={"id": sid}).json() == {"signed_out": 1}
    assert c.get("/webchat/api/thread").status_code == 401


def test_cookies_are_scoped_to_where_the_chat_lives(app):
    c = app.client
    r = c.post("/webchat/api/login/start", headers=H)
    assert "Path=/webchat" in r.headers["set-cookie"]                 # direct on the LAN
    r = c.post("/webchat/api/login/start", headers={**H, "X-Forwarded-Prefix": "/chat"})
    assert "Path=/chat" in r.headers["set-cookie"]                    # pal.example.com/chat/
    r = c.post("/webchat/api/login/start", headers={**H, "X-Forwarded-Prefix": "/"})
    assert "Path=/;" in r.headers["set-cookie"]                       # its own hostname
    r = c.post("/webchat/api/login/start", headers={**H, "X-Forwarded-Prefix": "/a;b"})
    assert "Path=/webchat" in r.headers["set-cookie"]                 # junk → default


def test_a_stale_cookie_with_the_same_name_does_not_hide_the_live_one(signed_in):
    c = signed_in.client
    live = c.cookies.get("pal_chat")
    c.cookies.clear()
    # The browser sends an old pal_chat (another path) next to the live one.
    hdr = {"Cookie": f"pal_chat=stale-old-token; pal_chat={live}"}
    assert c.get("/webchat/api/me", headers=hdr).json()["signed_in"] is True
    hdr = {"Cookie": f"pal_chat={live}; pal_chat=stale-old-token"}
    assert c.get("/webchat/api/me", headers=hdr).json()["signed_in"] is True
    r = c.post("/webchat/api/login/start", headers=H)
    req = r.cookies.get("pal_chat_req")
    c.cookies.clear()
    hdr = {"Cookie": f"pal_chat_req=stale; pal_chat_req={req}"}
    assert c.get("/webchat/api/login/poll", headers=hdr).json()["status"] == "pending"


# ---- screen tools answer in the chat during web turns ------------------------------------

@pytest.fixture
def tools(monkeypatch):
    from unittest.mock import AsyncMock
    import server.app.main as real_main  # noqa: F401
    from server.app.local_tools_register import build_local_tools
    from server.app.main import AppState
    pushed = []

    async def push(state, msg):
        pushed.append(msg)
        return True

    async def bcast(state, msg):
        pushed.append(msg)
    monkeypatch.setattr("server.app.main._push_to_rpi", push)
    monkeypatch.setattr("server.app.main.broadcast_to_ui", bcast)
    rows = [
        {"id": 7, "ts": "2026-12-11T11:00:00+00:00", "kind": "user", "text": "Who are you?",
         "origin": "Web chat", "has_image": False},
        {"id": 8, "ts": "2026-12-11T11:01:00+00:00", "kind": "image", "text": "Image shown on the orb",
         "origin": "camera.backyard", "has_image": True},
    ]
    store = SimpleNamespace(enabled=True, fetch=AsyncMock(return_value={"rows": rows}),
                            fetch_image=AsyncMock(return_value=(png_bytes(), "image/png")),
                            fetch_notes=AsyncMock(return_value={"rows": []}))
    state = AppState()
    state.conversation_log = store
    t = build_local_tools(state)

    class Sink:
        def __init__(self):
            self.images, self.clips, self.cards = [], [], []

        def add_card(self, card):
            self.cards.append(card)

        async def add_image(self, b64, mime, label=""):
            self.images.append(label)

        async def add_camera_clip(self, entity_id, seconds=8):
            self.clips.append(entity_id)
            return True
    return SimpleNamespace(tools=t, state=state, pushed=pushed, store=store, Sink=Sink)


@pytest.mark.asyncio
async def test_log_tool_reads_the_log(tools):
    out = await tools.tools.call_tool("get_conversation_log", {"limit": 5})
    assert out.index("#8") < out.index("#7")                     # newest first
    assert "Who are you?" in out and "[image]" in out
    out = await tools.tools.call_tool("get_conversation_log", {"images_only": True})
    assert "#8" in out and "#7" not in out


@pytest.mark.asyncio
async def test_screen_tools_stay_on_the_hub_outside_the_chat(tools):
    out = await tools.tools.call_tool("show_conversation_log", {})
    assert "shown on the kiosk" in out
    assert any(m.get("type") == "show_conversation_log" for m in tools.pushed)


@pytest.mark.asyncio
async def test_screen_tools_answer_in_the_web_chat(tools):
    sink = tools.Sink()
    tools.state.webchat_sink = sink
    out = await tools.tools.call_tool("show_conversation_log", {})
    assert "Who are you?" in out and "in the chat" in out
    assert sink.images == ["log #8"]                              # the entry's image joins the chat
    assert tools.pushed == []                                     # nothing opened on the hub
    assert "Nothing to hide" in await tools.tools.call_tool("hide_conversation_log", {})
    assert "8-second clip" in await tools.tools.call_tool("stream_camera", {"entity_id": "camera.door"})
    assert sink.clips == ["camera.door"]
    assert "can't be done from the web chat" in await tools.tools.call_tool("pair_phone", {})
    tools.state.webchat_sink = None
    assert "can't" not in await tools.tools.call_tool("hide_notes", {})


@pytest.mark.asyncio
async def test_web_calendar_lists_events(tools, monkeypatch):
    async def fake(state, view, name, anchor):
        return {"view": view, "title": "December 2026", "source_label": "Family",
                "range_start": "2026-12-01", "range_days": 31,
                "events": [{"start": "2026-12-24", "end": "2026-12-25", "all_day": True,
                            "summary": "Christmas Eve", "calendar_friendly_name": "Family", "color_idx": 2}]}
    monkeypatch.setattr("server.app.calendar_ha.calendar_events", fake)
    sink = tools.state.webchat_sink = tools.Sink()
    out = await tools.tools.call_tool("show_calendar", {"view": "month"})
    assert "Christmas Eve" in out and "(all day)" in out and tools.pushed == []
    assert "calendar preview is now in the chat" in out
    [card] = sink.cards
    assert card["domain"] == "calendar" and card["start"] == "2026-12-01" and card["days"] == 31
    assert card["events"][0]["date"] == "2026-12-24" and card["events"][0]["c"] == 2
    # the guard's reply (tool text) loses the notes meant for the model
    clean = wc._clean_tool_text(out)
    assert "preview" not in clean and "mention" not in clean and "Christmas Eve" in clean


@pytest.mark.asyncio
async def test_tool_images_reach_the_chat(monkeypatch):
    from server.app import agent_mcp
    item_img = SimpleNamespace(data=base64.b64encode(png_bytes()).decode(), mimeType="image/jpeg")
    item_txt = SimpleNamespace(text="camera.front_door snapshot", data=None, mimeType=None)

    async def content(name, args):
        return [item_txt, item_img]
    added = []

    class Sink:
        async def add_image(self, b64, mime, label=""):
            added.append((mime, label))
    mcp = SimpleNamespace(call_tool_content=content,
                          _tool_to_server={"ha_get_camera_image": "home-assistant", "show_camera": "hal-local"})
    state = SimpleNamespace(webchat_sink=Sink())
    conv = SimpleNamespace(mcp=mcp)
    out = await agent_mcp._images_to_chat(state, conv, "ha_get_camera_image", {"entity_id": "camera.front_door"})
    assert added == [("image/jpeg", "camera.front_door")]
    assert "snapshot" in out and "1 image from this tool now in the chat" in out and "Don't put the image" in out
    assert await agent_mcp._images_to_chat(state, conv, "show_camera", {}) is None   # PAL's own: normal path


def test_web_note_forbids_the_screen():
    assert "cannot see the hub screen" in wc.WEB_NOTE and "Never say something" in wc.WEB_NOTE


# ---- theme -------------------------------------------------------------------------------

def _themes(tmp_path):
    from server.app.themes import ThemeRegistry
    root = tmp_path / "themes"
    for name, css in {
        "dark": "body.theme-dark { --bg: #0a0a0c; --surface: #111114; --border: #1a1a20; --text: #e8e8ec;"
                " --text-dim: #6b6b78; --accent: #ff2d2d; --accent-rgb: 255, 45, 45; --success: #22c55e; }",
        "birch": "body.theme-birch {\n  --bg: #d6c69e;  /* beige */\n  --surface: #c9b88c;\n --text: #2c1f10;\n"
                 "  --text-dim: #6b5b42;\n  --accent: #d0a050;\n  --accent-rgb: 208, 160, 80;\n"
                 "  --border: url(evil.png);\n  background: url(x.jpg);\n}",
    }.items():
        (root / name).mkdir(parents=True)
        (root / name / "theme.css").write_text(css)
        (root / name / "manifest.json").write_text(json.dumps(
            {"name": name, "display_name": name.title(), "kind": "dark", "version": "1"}))
    reg = ThemeRegistry(str(root))
    reg.scan()
    return reg


def test_theme_css_takes_only_safe_colours(tmp_path):
    reg = _themes(tmp_path)
    cfg = RuntimeConfig(str(tmp_path / "c.json"))
    cfg.load()
    state = SimpleNamespace(runtime_config=cfg, themes=reg, current_theme="dark")
    css = wc.theme_css(state)                                   # follows the hub
    assert "PAL theme: dark" in css and "--accent: #ff2d2d;" in css
    assert "--on-accent: #000;" in css                         # bright red: black reads better (WCAG)
    assert "color-scheme: dark" in css
    cfg.set("webchat_theme", "birch")
    css = wc.theme_css(state)
    assert "PAL theme: birch" in css and "--bg: #d6c69e;" in css and "/*" not in css.split("\n", 1)[1]
    assert "url(" not in css and "--border" not in css          # url() values are dropped
    assert "--on-accent: #000;" in css and "color-scheme: light" in css
    cfg.set("webchat_theme", "gone")
    assert "PAL theme: dark" in wc.theme_css(state)             # unknown → the hub's


def test_theme_setting_and_route(tmp_path, app):
    from server.app import settings as st
    with pytest.raises(st.SettingError):
        st.validate("webchat_theme", "nope", themes=["dark", "birch"])
    assert st.validate("webchat_theme", "birch", themes=["dark", "birch"]) == "birch"
    assert st.validate("webchat_theme", "", themes=["dark"]) == ""
    app.state.themes = _themes(tmp_path)
    app.state.runtime_config.set("webchat_theme", "birch")
    r = app.client.get("/webchat/theme.css")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/css")
    assert "--bg: #d6c69e;" in r.text and r.headers["x-content-type-options"] == "nosniff"
    page = app.client.get("/webchat/").text
    assert page.index("chat.css") < page.index("theme.css")    # the theme overrides the defaults


# ---- the model must not fake "on screen" ---------------------------------------------------

def test_web_intents():
    assert wc.web_intent("show me my voice notes")[0] == "show_notes"
    assert wc.web_intent("show me the last 10 entries of the activity log here")[0] == "show_conversation_log"
    assert wc.web_intent("what's on my calendar this week")[0] == "show_calendar"
    assert wc.web_intent("how warm is it outside") is None
    assert "Never say something is on a screen" in wc.web_hint_note("show_notes")


def test_old_screen_claims_leave_the_history():
    history = [
        {"seq": 1, "role": "user", "text": "show me the log", "media": []},
        {"seq": 2, "role": "assistant", "text": "The conversation log is now displayed on screen.", "media": []},
        {"seq": 3, "role": "user", "text": "thanks", "media": []},
        {"seq": 4, "role": "assistant", "text": "You're welcome.", "media": []},
        {"seq": 5, "role": "assistant", "text": "The backyard camera is on screen.",
         "media": [{"kind": "image", "name": "out-0123456789ab.jpg"}]},
    ]
    msgs = wc._model_messages(history, [{"type": "text", "text": "hi"}])
    texts = [m["content"] for m in msgs[:-1]]
    assert "The conversation log is now displayed on screen." not in texts
    assert "You're welcome." in texts and any("backyard" in t for t in texts)   # real media stays


def test_guard_answers_when_the_model_skips_the_tool(signed_in):
    app = signed_in
    calls = []

    class Tools:
        def called_since(self, name, t0):
            return False

        async def call_tool(self, name, args):
            calls.append(name)
            assert app.state.webchat_sink is not None            # runs as a web-chat call
            return "2 voice note(s), newest first:\n#2 [2026-12-11 12:00, Fold] buy milk\n(Give these to the user in the chat.)"
    app.state.local_tools = Tools()

    async def lazy(messages, model, session_key=""):
        assert "call the show_notes tool now" in messages[-1]["content"][0]["text"]
        return SimpleNamespace(text="The voice notes are displayed on screen.", elapsed_s=0.1, usage={})
    app.state.conversation.hermes.chat = lazy
    c = app.client
    c.post("/webchat/api/send", json={"text": "show me my voice notes"}, headers=H)
    import time
    for _ in range(200):
        d = c.get("/webchat/api/thread?after=0").json()
        if len(d["messages"]) == 2 and not d["busy"]:
            break
        time.sleep(0.05)
    reply = d["messages"][1]["text"]
    assert calls == ["show_notes"]
    assert reply.startswith("2 voice note(s)") and "buy milk" in reply
    assert "screen" not in reply and "Give these" not in reply


def test_a_data_tool_satisfies_the_guard():
    called = {"list_notes"}
    tools = SimpleNamespace(called_since=lambda name, t0: name in called)
    assert wc._tool_was_used(tools, "show_notes", 0)
    assert not wc._tool_was_used(tools, "show_conversation_log", 0)
    called.add("get_conversation_log")
    assert wc._tool_was_used(tools, "show_conversation_log", 0)
    assert not wc._tool_was_used(SimpleNamespace(called_since=lambda n, t: False), "start_timer", 0)


# ---- the orb in the header ------------------------------------------------------------------

def _theme_with_videos(tmp_path):
    from server.app.themes import ThemeRegistry
    root = tmp_path / "vthemes"
    d = root / "sunset"
    d.mkdir(parents=True)
    (d / "theme.css").write_text("body.theme-sunset { --bg: #2a1a2a; --accent: #ff8050; }")
    (d / "idle.mp4").write_bytes(b"\0\0\0\x18ftypmp42idle")
    (d / "speaking.mp4").write_bytes(b"\0\0\0\x18ftypmp42speak")
    (d / "manifest.json").write_text(json.dumps({
        "name": "sunset", "display_name": "Sunset", "kind": "dark", "version": "1",
        "state_videos": {"idle": "idle.mp4", "speaking": "speaking.mp4"}}))
    reg = ThemeRegistry(str(root))
    reg.scan()
    return reg


def test_orb_sources(tmp_path):
    cfg = RuntimeConfig(str(tmp_path / "c.json"))
    cfg.load()
    # a theme with clips: missing states fall back (processing → listening → idle)
    state = SimpleNamespace(runtime_config=cfg, themes=_theme_with_videos(tmp_path),
                            current_theme="sunset", orbs=None, current_orb="default")
    src = wc.orb_sources(state)
    assert src["kind"] == "media"
    assert src["states"]["speaking"][0].endswith("speaking.mp4")
    assert src["states"]["processing"][0].endswith("idle.mp4")
    assert src["states"]["listening"][0].endswith("idle.mp4")
    # a selected custom orb wins
    img = tmp_path / "orbs" / "mine" / "idle.jpg"
    img.parent.mkdir(parents=True)
    img.write_bytes(png_bytes())
    store = SimpleNamespace(get=lambda i: {"media": {"idle": {"file": "idle.jpg", "kind": "image"}},
                                           "created_at": 5} if i == "mine" else None,
                            media_path=lambda i, f: str(img))
    state.orbs, state.current_orb = store, "mine"
    src = wc.orb_sources(state)
    assert src["states"]["speaking"] == (str(img), "image", "5")
    # no clips and no custom orb → the page draws one
    assert wc.orb_sources(SimpleNamespace(runtime_config=cfg, themes=None, current_theme="",
                                          orbs=None, current_orb="default"))["kind"] == "drawn"


def test_orb_routes_need_a_session(signed_in, tmp_path):
    app = signed_in
    app.state.themes = _theme_with_videos(tmp_path)
    app.state.current_theme, app.state.orbs, app.state.current_orb = "sunset", None, "default"
    d = app.client.get("/webchat/api/orb").json()
    assert d["kind"] == "media" and d["states"]["idle"]["url"].startswith("orb/idle?v=")
    r = app.client.get("/webchat/orb/speaking")
    assert r.status_code == 200 and r.headers["content-type"] == "video/mp4"
    assert r.content.endswith(b"speak")
    assert app.client.get("/webchat/orb/dancing").status_code == 404          # only the four states
    app.client.cookies.clear()
    assert app.client.get("/webchat/api/orb").status_code == 401
    assert app.client.get("/webchat/orb/idle").status_code == 404


def test_calendar_questions_in_any_wording_get_the_calendar():
    import datetime as dt
    for q in ("What's my calendar for next week?", "what do I have tomorrow?", "any meetings this week",
              "what's on my calendar", "Show me my schedule", "agenda for friday", "birthdays this month",
              "what am I doing on saturday"):
        assert wc.web_intent(q) is not None and wc.web_intent(q)[0] == "show_calendar", q
    for q in ("tell me a joke", "turn on the office light", "what's the weather tomorrow"):
        assert wc.web_intent(q) is None, q
    # "show it to me" right after a calendar question
    assert wc.web_intent("Show it to me", "What's my calendar for next week?")[0] == "show_calendar"
    assert wc.web_intent("Show it to me", "turn on the lights") is None
    note = wc.web_hint_note("show_calendar")
    assert "anchor_date" in note and "every event" in note


def test_calendar_args_fit_the_question():
    fri = __import__("datetime").date(2026, 12, 11)          # a Friday
    a = lambda q: wc.calendar_args(q, fri)
    assert a("What's my calendar for next week?") == {"view": "week", "anchor_date": "2026-12-18"}
    assert a("this week") == {"view": "week", "anchor_date": "2026-12-11"}
    assert a("what do I have tomorrow") == {"view": "day", "anchor_date": "2026-12-12"}
    assert a("today") == {"view": "day", "anchor_date": "2026-12-11"}
    assert a("on monday") == {"view": "day", "anchor_date": "2026-12-14"}
    assert a("friday") == {"view": "day", "anchor_date": "2026-12-11"}
    assert a("next friday") == {"view": "day", "anchor_date": "2026-12-18"}
    assert a("this weekend") == {"view": "week", "anchor_date": "2026-12-12"}
    assert a("next month") == {"view": "month", "anchor_date": "2027-01-01"}
    assert a("last month") == {"view": "month", "anchor_date": "2026-11-01"}
    assert a("my calendar") == {"view": "month", "anchor_date": "2026-12-11"}


def _turn_state(tmp_path, reply_text, agent_tools=()):
    import asyncio as _a
    from server.app import webchat as w
    calls = []

    class Tools:
        def called_since(self, name, since):
            return False

        async def call_tool(self, name, args):
            calls.append((name, args))
            w_state.webchat_sink.add_card({"domain": "calendar", "title": "Dec 14 – 20, 2026", "events": []})
            return "All calendars, Dec 14 – 20 (a calendar preview is now in the chat above your answer, so keep the answer short): no events."

    class Hermes:
        async def chat(self, messages, model):
            for n in agent_tools:
                w_state.webchat_sink.note_tool(n, {}, "")
            return SimpleNamespace(text=reply_text, elapsed_s=0.1)
    conv = SimpleNamespace(_system_prompt="You are PAL.", memory=None, hermes=Hermes(), cloud_llm=None,
                           cloud_llm_model="", _cloud_any=lambda: None)
    w_state = SimpleNamespace(conversation=conv, local_tools=Tools(), webchat=SimpleNamespace(turn_lock=_a.Lock()),
                              webchat_sink=None)
    thread = w.Thread(str(tmp_path))
    thread.add("user", "What's my calendar for next week?")
    return w_state, thread, calls


@pytest.mark.asyncio
async def test_any_calendar_tool_gets_the_card_and_keeps_the_answer(tmp_path, monkeypatch):
    import asyncio as _a
    from server.app import calendar_ha
    fetched = []

    async def cals():
        return [{"entity_id": "calendar.garbage_2", "name": "Garbage"},
                {"entity_id": "calendar.family", "name": "Family"}]

    async def evs(ids, start, end):
        fetched.append((ids, start.date().isoformat(), (end - start).days))
        return [{"summary": "Recycling", "start": "2026-12-17", "end": "2026-12-18", "all_day": True,
                 "calendar_friendly_name": "Garbage", "color_idx": 1}]
    monkeypatch.setattr(calendar_ha, "list_calendars", cals)
    monkeypatch.setattr(calendar_ha, "fetch_calendar_events", evs)
    state, thread, calls = _turn_state(tmp_path, "Next week is quiet: recycling on Thursday.")

    async def chat(messages, model):     # the agent reads two calendars with HA's own tool
        for cal in ("calendar.garbage_2", "calendar.family"):
            state.webchat_sink.note_tool("ha_config_get_calendar_events",
                                         {"entity_id": cal, "start": "2026-12-14T00:00:00", "end": "2026-12-21T00:00:00"}, "[]")
        return SimpleNamespace(text="Next week is quiet: recycling on Thursday.", elapsed_s=0.1)
    state.conversation.hermes = SimpleNamespace(chat=chat)
    out = await wc.run_turn(state, SimpleNamespace(id="s"), thread, "What's my calendar for next week?", [])
    assert calls == []                                        # no second fetch through show_calendar
    assert out["text"] == "Next week is quiet: recycling on Thursday."
    card = out["cards"][0]
    assert fetched == [(["calendar.garbage_2", "calendar.family"], "2026-12-14", 7)]
    assert (card["view"], card["start"], card["days"], card["title"]) == ("week", "2026-12-14", 7, "Dec 14 – 20, 2026")
    assert card["source"] == "All calendars" and card["events"][0]["summary"] == "Recycling"


def test_calendar_reads_window():
    import datetime as dt
    from server.app.webchat_cards import CalendarReads, _range_title
    r = CalendarReads()
    r.note("ha_search", {"entity_id": "calendar.x"})
    assert not r.used
    r.note("ha_config_set_calendar_event", {"entity_id": "calendar.family", "summary": "Dentist",
                                            "start": "2026-12-15T10:00:00", "end": "2026-12-15T11:00:00"})
    assert r.used and r.ids == ["calendar.family"] and r.window() == ("2026-12-15", 1, "day")
    m = CalendarReads()
    m.note("get_calendar_events", {"start_date_time": "2026-12-01T00:00:00", "end_date_time": "2027-01-01T00:00:00"})
    assert m.window() == ("2026-12-01", 31, "month")
    assert _range_title("2026-12-01", 31, "month") == "December 2026"
    none = CalendarReads()
    none.note("ha_config_get_calendar_events", {"entity_id": "calendar.family"})
    assert none.window(dt.date(2026, 2, 10)) == ("2026-02-01", 28, "month")
    assert _range_title("2026-12-28", 7, "week") == "Dec 28, 2026 – Jan 3, 2027"


@pytest.mark.asyncio
async def test_calendar_guard_introduces_the_card_when_the_model_did_not_look(tmp_path):
    import asyncio as _a
    state, thread, calls = _turn_state(tmp_path, "It's displayed on screen now.")
    thread.add("assistant", "Next week is quiet.")
    thread.add("user", "Show it to me")
    out = await wc.run_turn(state, SimpleNamespace(id="s"), thread, "Show it to me", [])
    assert calls[0][0] == "show_calendar"
    assert out["text"] == "Here's your calendar for Dec 14 – 20, 2026."
    assert out["cards"][0]["title"] == "Dec 14 – 20, 2026"


def test_calendar_hint_only_when_the_question_names_a_time():
    import datetime as dt
    fri = dt.date(2026, 12, 11)
    assert wc.calendar_hint("What's my calendar for next week?", fri) == {"view": "week", "anchor_date": "2026-12-18"}
    assert wc.calendar_hint("what's on my calendar", fri) is None
    assert wc.calendar_hint("my calendar for December 24", fri) is None


@pytest.mark.asyncio
async def test_web_calendar_uses_the_time_the_question_named(tools, monkeypatch):
    seen = []

    async def fake(state, view, name, anchor):
        seen.append((view, anchor))
        return {"view": view, "title": "t", "source_label": "All", "range_start": "2026-12-14",
                "range_days": 7, "events": []}
    monkeypatch.setattr("server.app.calendar_ha.calendar_events", fake)
    sink = tools.state.webchat_sink = tools.Sink()
    sink.calendar_hint = {"view": "week", "anchor_date": "2026-12-18"}
    await tools.tools.call_tool("show_calendar", {"view": "week", "anchor_date": "2026-12-07"})
    assert seen == [("week", "2026-12-18")]


def test_entity_cards_are_controls_for_shown_entities_only(signed_in, monkeypatch):
    from server.app import webchat_cards
    app = signed_in
    c = app.client
    assert c.post("/webchat/api/entity", json={"entity_id": "light.desk", "action": "toggle"}).status_code == 403  # CSRF
    c.get("/webchat/api/thread")
    thread = next(iter(app.state.webchat._threads.values()))
    old = {"domain": "light", "entity_id": "light.desk", "name": "Desk", "state": "off", "available": True, "on": False}
    thread.add("assistant", "It's off.", [], cards=[old])
    calls = []

    async def act(eid, action, value, d, new_name):
        calls.append((eid, action, value))
        return {**old, "state": "on", "on": True, "brightness": 40}
    monkeypatch.setattr(webchat_cards, "act", act)
    r = c.post("/webchat/api/entity", json={"entity_id": "light.desk", "action": "toggle"}, headers=H)
    assert r.status_code == 200 and r.json()["card"]["on"] is True
    assert calls == [("light.desk", "toggle", None)]
    assert thread.messages[-1]["cards"][0]["on"] is True          # the thread keeps the new state
    # anything not already in this chat, or not a card control, is refused
    assert c.post("/webchat/api/entity", json={"entity_id": "light.kitchen", "action": "toggle"}, headers=H).status_code == 403
    assert c.post("/webchat/api/entity", json={"entity_id": "lock.front", "action": "toggle"}, headers=H).status_code == 400
    assert c.post("/webchat/api/entity", json={"entity_id": "light.desk", "action": "unlock"}, headers=H).status_code == 400
    assert len(calls) == 1
    c.cookies.clear()
    assert c.post("/webchat/api/entity", json={"entity_id": "light.desk", "action": "toggle"}, headers=H).status_code == 401


def test_bucket_page_is_the_chat_page_in_bucket_mode(app):
    r = app.client.get("/webchat/bucket")
    assert r.status_code == 200 and 'class="bucket-only"' in r.text and "chat.js" in r.text
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    app.state.runtime_config.set("webchat_enabled", False)
    assert app.client.get("/webchat/bucket").status_code == 404


# ---- the app's chat button: a one-time link ---------------------------------------------------

def test_app_link_signs_a_browser_in_once(app, monkeypatch):
    monkeypatch.setenv("PAL_WEBCHAT_URL", "https://pal.example.com/chat/")
    c = app.client
    assert c.post("/api/webchat/app-link").status_code == 401                         # needs the app's token
    assert c.post("/api/webchat/app-link", headers={"Authorization": "Bearer watch"}).status_code == 403
    r = c.post("/api/webchat/app-link", headers={"Authorization": "Bearer full"})
    assert r.status_code == 200 and r.json()["chat_url"] == "https://pal.example.com/chat/"
    code = r.json()["code"]
    assert len(code) >= 43
    r = c.get("/webchat/api/login/link", params={"code": code}, follow_redirects=False,
              headers={"X-Forwarded-Prefix": "/chat"})
    assert r.status_code == 303 and r.headers["location"] == "/chat/"
    assert "pal_chat=" in r.headers["set-cookie"] and "Path=/chat" in r.headers["set-cookie"]
    assert r.headers["referrer-policy"] == "no-referrer"
    s = next(iter(app.state.webchat.sessions.values()))
    assert s.approved_by == "Pixel"
    # the same code again: signed out, just the page
    c.cookies.clear()
    r = c.get("/webchat/api/login/link", params={"code": code}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/webchat/" and "set-cookie" not in r.headers
    assert len(app.state.webchat.sessions) == 1


def test_app_link_expires_is_limited_and_off_with_the_chat(app):
    clock = Clock()
    store = wc.WebChat(str(app.dir / "x"), clock=clock)
    code = store.app_link("dev", "Pixel")
    clock.t += wc.LINK_TTL_S + 1
    assert store.redeem_link(code, "1.2.3.4", "ua") is None
    assert all(store.app_link("dev", "Pixel") for _ in range(wc.LINKS_PER_DEVICE - 1))
    assert store.app_link("dev", "Pixel") is None
    assert store.app_link("other", "Fold")                                             # per device
    assert store.redeem_link("x" * 300, "1.2.3.4", "ua") is None
    app.state.runtime_config.set("webchat_enabled", False)
    assert app.client.post("/api/webchat/app-link", headers={"Authorization": "Bearer full"}).status_code == 404
