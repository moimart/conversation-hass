"""desktop/quickshell/pal/pal-bridge.py: the Linux add-on's link to PAL."""
import asyncio
import importlib.util
import json
import os
import sys
from types import SimpleNamespace

import pytest

PATH = os.path.join(os.path.dirname(__file__), "..", "desktop", "quickshell", "pal", "pal-bridge.py")


@pytest.fixture
def bridge(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["pal-bridge.py", str(tmp_path / "desktop.json")])
    spec = importlib.util.spec_from_file_location("pal_bridge", PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "PASTE_DIR", str(tmp_path / "paste"))
    os.makedirs(mod.PASTE_DIR, exist_ok=True)
    return mod


def lines(capsys):
    return [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.strip()]


def test_find_reads_avahi(bridge, monkeypatch):
    out = '=;ens18;IPv4;hub;_pal._tcp;local;llm.local;10.20.30.185;8765;"name=hub"\n'
    monkeypatch.setattr(bridge.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=out))
    assert bridge.find_pal() == "http://10.20.30.185:8765"


def test_bucket_uploads_each_file_and_tidies_pastes(bridge, monkeypatch, tmp_path):
    calls = []

    def api(method, path, obj=None, raw=None, headers=None, timeout=30, base=None, auth=True):
        calls.append((method, path, obj, raw, headers))
        return json.dumps({"id": "b12345678", "title": "Lisbon"}).encode() if path == "/api/bucket" else b"{}"
    monkeypatch.setattr(bridge, "api", api)
    doc = tmp_path / "Flug Lissabon.pdf"
    doc.write_bytes(b"%PDF")
    pasted = os.path.join(bridge.PASTE_DIR, "Pasted.png")
    open(pasted, "wb").write(b"\x89PNG")
    assert bridge.upload_bucket("  go to Lisbon ", [str(doc), pasted]) == "Lisbon"
    assert calls[0][1:3] == ("/api/bucket", {"text": "go to Lisbon", "media": 2})
    up = calls[1]
    assert up[1] == "/api/bucket/b12345678/media" and up[3] == b"%PDF"
    assert up[4] == {"Content-Type": "application/pdf", "X-Filename": "Flug%20Lissabon.pdf"}
    assert calls[2][4]["Content-Type"] == "image/png"
    assert doc.exists() and not os.path.exists(pasted)      # only our own paste is removed


def test_socket_messages_become_lines(bridge, capsys):
    run = lambda m: asyncio.new_event_loop().run_until_complete(bridge.handle(json.dumps(m)))
    run({"type": "response", "text": "It's 7 degrees."})
    run({"type": "alarm_ringing", "alarm_id": "a1", "time": "07:00", "label": "Up", "snooze_min": 9, "x": 1})
    run({"type": "alarm_stopped", "alarm_id": "a1"})
    run({"type": "state", "state": "idle"})
    got = lines(capsys)
    assert got[0] == {"type": "response", "text": "It's 7 degrees."}
    assert got[1] == {"type": "alarm_ringing", "alarm_id": "a1", "time": "07:00", "label": "Up", "snooze_min": 9}
    assert got[2] == {"type": "alarm_stopped", "alarm_id": "a1"}
    assert len(got) == 3


def test_token_file_is_private_and_never_in_status(bridge, capsys):
    bridge.cfg.update(home="http://x:8765", token="secret-token", name="cachyos")
    bridge.save(bridge.cfg)
    assert oct(os.stat(bridge.CONFIG).st_mode & 0o777) == "0o600"
    bridge.status()
    st = lines(capsys)[0]
    assert st["paired"] is True and "secret-token" not in json.dumps(st)


def test_window_server_hands_the_pairing_to_the_satellite_screen(bridge, tmp_path, monkeypatch):
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<html>satellite</html>")
    monkeypatch.setattr(bridge, "WEB_DIR", str(web))
    bridge.cfg.update(home="http://10.20.30.185:8765", gateway="https://pal.example", token="tok-123")
    port = bridge.web_port()
    import urllib.request
    boot = urllib.request.urlopen(f"http://127.0.0.1:{port}/boot.html").read().decode()
    assert "CapacitorStorage.hal.device.token" in boot and '"tok-123"' in boot
    assert "ws://10.20.30.185:8765/ws/ui" in boot and "https://pal.example" in boot
    assert "location.replace('index.html')" in boot
    assert urllib.request.urlopen(f"http://127.0.0.1:{port}/index.html").read() == b"<html>satellite</html>"
    assert bridge.web_server.server_address[0] == "127.0.0.1"     # never on the LAN
    bridge.web_server.shutdown()


def test_window_needs_pairing_and_the_bundle(bridge, monkeypatch, tmp_path):
    bridge.cfg.clear()
    assert "Pair" in bridge.open_window()
    bridge.cfg.update(home="http://x:8765", token="t")
    monkeypatch.setattr(bridge, "WEB_DIR", str(tmp_path / "missing"))
    assert "install.sh" in bridge.open_window()
