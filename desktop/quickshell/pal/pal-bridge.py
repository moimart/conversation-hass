#!/usr/bin/env python3
"""The PAL desktop add-on's link to PAL (Quickshell runs it; JSON lines both ways).

    pal-bridge.py [config file]      default ~/.config/pal/desktop.json

Holds the pairing token (never sent to the QML), keeps the satellite socket
(/ws/ui) open, plays PAL's spoken replies, and does the HTTP: pairing,
commands, bucket list items with their files.

  in (stdin), one object per line:
    {"op": "status"}
    {"op": "find"}                                  look for PAL on the LAN (avahi)
    {"op": "pair_request", "home"}                  show a pairing code on PAL
    {"op": "pair", "home", "code", "name"}
    {"op": "unpair"}
    {"op": "command", "text"}
    {"op": "bucket", "text", "files": [paths]}      files are uploaded, then the
                                                    ones under the paste folder deleted
    {"op": "alarm_stop", "alarm_id", "action": "stop" | "snooze"}
    {"op": "speak", "on": bool}                      say replies out loud (saved)
    {"op": "window"}                                 open (or raise) the PAL window: the
                                                     satellite screen (web/, built from
                                                     mobile/www) in a Chromium app window
  out (stdout):
    {"type": "status", "paired", "connected", "name", "home", "gateway", "speak"}
    {"type": "found", "home"}
    {"type": "result", "op", "ok", "message"}
    {"type": "response", "text"}
    {"type": "image", "path"}                        a picture PAL showed (temp file)
    {"type": "alarm_ringing", "alarm_id", "time", "label", "snooze_min"}
    {"type": "alarm_stopped", "alarm_id"}

Reconnects on its own and exits when stdin closes.
"""

import asyncio
import base64
import json
import mimetypes
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

import functools
import http.server as httpserver
import threading

import websockets

CONFIG = sys.argv[1] if len(sys.argv) > 1 else os.path.expanduser("~/.config/pal/desktop.json")
PASTE_DIR = os.path.join(tempfile.gettempdir(), "pal-paste")
TMP = os.path.join(tempfile.gettempdir(), "pal-desktop")
os.makedirs(TMP, exist_ok=True)


def out(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def load() -> dict:
    try:
        with open(CONFIG) as f:
            return json.load(f)
    except Exception:
        return {}


def save(cfg: dict) -> None:
    os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
    tmp = CONFIG + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(cfg, f, indent=1)
    os.replace(tmp, CONFIG)


cfg = load()
connected = False
active_base = None
ws_conn = None
wake = asyncio.Event()


def paired() -> bool:
    return bool(cfg.get("token")) and bool(cfg.get("home") or cfg.get("gateway"))


def status() -> None:
    out({"type": "status", "paired": paired(), "connected": connected, "name": cfg.get("name") or socket.gethostname(),
         "home": cfg.get("home", ""), "gateway": cfg.get("gateway", ""), "speak": cfg.get("speak", True)})


def clean(base: str) -> str:
    return (base or "").strip().rstrip("/")


def http(method, url, body=None, headers=None, timeout=30):
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def error_of(code, data) -> str:
    try:
        return json.loads(data).get("error") or f"PAL answered {code}."
    except Exception:
        return f"PAL answered {code}."


def pick_base() -> str | None:
    """Home when /health answers within 2 s, else the gateway (like the apps)."""
    global active_base
    home, gw = clean(cfg.get("home")), clean(cfg.get("gateway"))
    if home:
        try:
            code, _ = http("GET", home + "/health", timeout=2)
            if code == 200:
                active_base = home
                return home
        except Exception:
            pass
    active_base = gw or home or None
    return active_base


def api(method, path, obj=None, raw=None, headers=None, timeout=30, base=None, auth=True):
    b = base or pick_base()
    if not b:
        raise RuntimeError("Not paired with PAL.")
    h = dict(headers or {})
    if auth:
        h["Authorization"] = "Bearer " + cfg.get("token", "")
    body = raw
    if obj is not None:
        body = json.dumps(obj).encode()
        h["Content-Type"] = "application/json"
    code, data = http(method, b + path, body, h, timeout)
    if not 200 <= code < 300:
        raise RuntimeError(error_of(code, data))
    return data


# ---- the satellite socket ---------------------------------------------------------------

async def socket_loop():
    global connected, ws_conn
    pause = 2
    while True:
        if not paired():
            connected = False
            wake.clear()
            await wake.wait()
            continue
        base = await asyncio.to_thread(pick_base)
        url = (base or "").replace("https://", "wss://").replace("http://", "ws://") + \
            "/ws/ui?token=" + urllib.parse.quote(cfg.get("token", ""), safe="")
        try:
            async with websockets.connect(url, ping_interval=20, max_size=None) as ws:
                ws_conn, connected, pause = ws, True, 2
                status()
                async for raw in ws:
                    if isinstance(raw, str):
                        await handle(raw)
        except Exception:
            pass
        ws_conn = None
        if connected:
            connected = False
            status()
        try:
            await asyncio.wait_for(wake.wait(), pause)
            wake.clear()
        except asyncio.TimeoutError:
            pass
        pause = min(pause * 2, 60)


async def handle(raw: str) -> None:
    try:
        m = json.loads(raw)
    except ValueError:
        return
    t = m.get("type")
    if t == "response" and m.get("text"):
        out({"type": "response", "text": m["text"]})
    elif t == "tts_play" and m.get("url") and cfg.get("speak", True):
        asyncio.create_task(asyncio.to_thread(play, m["url"]))
    elif t == "show_camera" and m.get("image"):
        ext = ".png" if "png" in (m.get("mime") or "") else ".jpg"
        fd, path = tempfile.mkstemp(dir=TMP, suffix=ext)
        with os.fdopen(fd, "wb") as f:
            f.write(base64.b64decode(m["image"]))
        out({"type": "image", "path": path})
    elif t == "alarm_ringing":
        out({k: m.get(k) for k in ("type", "alarm_id", "time", "label", "snooze_min")})
    elif t == "alarm_stopped":
        out({"type": "alarm_stopped", "alarm_id": m.get("alarm_id")})


player = None

# ---- the PAL window -------------------------------------------------------------------------
# The phone app's satellite screen, served from web/ on 127.0.0.1 (a secure
# context, so the mic works) and shown in a Chromium app window with its own
# profile. boot.html hands it this computer's pairing, then loads the app.
# While the window is open it holds the satellite connection (same device), so
# answers show and play there; when it closes, ours takes over again.
WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
PROFILE = os.path.join(os.path.dirname(CONFIG), "web-profile")
web_server = None
window_proc = None


class _Web(httpserver.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def do_GET(self):
        if self.path.split("?")[0] == "/boot.html":
            home = clean(cfg.get("home"))
            conf = {"serverBaseUrl": home, "wsUrl": home.replace("http", "ws", 1) + "/ws/ui",
                    "gatewayBaseUrl": clean(cfg.get("gateway")), "serverName": "PAL"}
            page = ("<!doctype html><meta charset=utf-8><script>"
                    f"localStorage.setItem('CapacitorStorage.hal.config.v1', {json.dumps(json.dumps(conf))});"
                    f"localStorage.setItem('CapacitorStorage.hal.device.token', {json.dumps(cfg.get('token', ''))});"
                    "location.replace('index.html');</script>").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
            return
        super().do_GET()


def web_port() -> int:
    global web_server
    if web_server is None:
        handler = functools.partial(_Web, directory=WEB_DIR)
        web_server = httpserver.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=web_server.serve_forever, daemon=True).start()
    return web_server.server_address[1]


def browser() -> str | None:
    for b in ("chromium", "google-chrome-stable", "google-chrome", "brave", "microsoft-edge-stable"):
        if shutil.which(b):
            return b
    return None


def open_window() -> str:
    global window_proc
    if not paired():
        return "Pair this computer with PAL first."
    if not os.path.isfile(os.path.join(WEB_DIR, "index.html")):
        return "The PAL window isn't installed (run install.sh)."
    if window_proc and window_proc.poll() is None:
        subprocess.run(["hyprctl", "dispatch", "focuswindow", "class:pal"], capture_output=True)
        return ""
    b = browser()
    if not b:
        return "The PAL window needs Chromium (or Chrome)."
    os.makedirs(PROFILE, mode=0o700, exist_ok=True)
    url = f"http://127.0.0.1:{web_port()}/boot.html"
    window_proc = subprocess.Popen([b, f"--app={url}", f"--user-data-dir={PROFILE}", "--class=pal",
                                    "--autoplay-policy=no-user-gesture-required", "--window-size=1100,720",
                                    "--no-first-run", "--no-default-browser-check"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return ""


async def watch_window():
    """When the window closes, reconnect our socket so replies come here again."""
    while True:
        await asyncio.sleep(2)
        if window_proc is not None and window_proc.poll() is not None and getattr(watch_window, "open", False):
            watch_window.open = False
            if ws_conn is not None:
                await ws_conn.close()          # socket_loop reconnects at once
            wake.set()
        elif window_proc is not None and window_proc.poll() is None:
            watch_window.open = True


def play(path: str) -> None:
    global player
    try:
        data = api("GET", path if path.startswith("/") else "/" + path, timeout=20, base=active_base)
    except Exception:
        return
    wav = os.path.join(TMP, "reply.wav")
    with open(wav, "wb") as f:
        f.write(data)
    if player and player.poll() is None:
        player.terminate()
    cmd = ["pw-play", wav] if shutil.which("pw-play") else ["paplay", wav]
    player = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def stop_audio() -> None:
    if player and player.poll() is None:
        player.terminate()


# ---- operations ----------------------------------------------------------------------------

def find_pal() -> str:
    """The first _pal._tcp service avahi sees on the LAN."""
    try:
        r = subprocess.run(["avahi-browse", "-rpt", "_pal._tcp"], capture_output=True, text=True, timeout=6)
    except Exception:
        return ""
    for line in r.stdout.splitlines():
        f = line.split(";")
        if f and f[0] == "=" and len(f) > 8 and f[2] == "IPv4":
            return f"http://{f[7]}:{f[8]}"
    return ""


def upload_bucket(text: str, files: list) -> str:
    body = {"text": text.strip()}
    if files:
        body["media"] = len(files)
    item = json.loads(api("POST", "/api/bucket", body))
    for p in files:
        with open(p, "rb") as f:
            data = f.read()
        mime = mimetypes.guess_type(p)[0] or "application/octet-stream"
        name = urllib.parse.quote(os.path.basename(p))
        api("POST", f"/api/bucket/{item['id']}/media", raw=data,
            headers={"Content-Type": mime, "X-Filename": name}, timeout=600)
    for p in files:                         # pasted pictures were ours: tidy up
        if os.path.dirname(os.path.abspath(p)) == PASTE_DIR:
            try:
                os.remove(p)
            except OSError:
                pass
    return item.get("title") or text.strip()


async def run_op(m: dict) -> None:
    op = m.get("op")

    def result(ok, message=""):
        out({"type": "result", "op": op, "ok": ok, "message": message})
    try:
        if op == "status":
            status()
        elif op == "find":
            home = await asyncio.to_thread(find_pal)
            out({"type": "found", "home": home})
        elif op == "pair_request":
            await asyncio.to_thread(api, "POST", "/api/pair/request", {}, None, None, 8, clean(m.get("home")), False)
            result(True, "Type the code PAL shows on the hub (or on your phone).")
        elif op == "pair":
            name = (m.get("name") or socket.gethostname()).strip()[:60]
            data = await asyncio.to_thread(api, "POST", "/api/pair/redeem",
                                           {"code": "".join(c for c in str(m.get("code")) if c.isdigit()),
                                            "device_name": name}, None, None, 10, clean(m.get("home")), False)
            got = json.loads(data)
            cfg.update(home=clean(m.get("home")), gateway=clean(got.get("gateway_url") or ""),
                       token=got["token"], name=name)
            save(cfg)
            wake.set()
            result(True, "Paired.")
            status()
        elif op == "unpair":
            for k in ("token",):
                cfg.pop(k, None)
            save(cfg)
            if ws_conn is not None:
                await ws_conn.close()
            result(True, "Unpaired.")
            status()
        elif op == "command":
            if ws_conn is None:
                wake.set()
            await asyncio.to_thread(api, "POST", "/api/command", {"text": m.get("text", "")}, None, None, 15)
            result(True)
        elif op == "bucket":
            title = await asyncio.to_thread(upload_bucket, m.get("text", ""), list(m.get("files") or []))
            result(True, f"Added: {title}" if title else "Added.")
        elif op == "alarm_stop":
            stop_audio()
            if ws_conn is not None:
                await ws_conn.send(json.dumps({"type": "alarm_stop", "alarm_id": m.get("alarm_id"),
                                               "action": m.get("action") or "stop"}))
        elif op == "window":
            msg = await asyncio.to_thread(open_window)
            result(not msg, msg)
        elif op == "speak":
            cfg["speak"] = bool(m.get("on"))
            save(cfg)
            if not cfg["speak"]:
                stop_audio()
            status()
    except Exception as e:
        result(False, str(e) or type(e).__name__)


async def main():
    os.makedirs(PASTE_DIR, exist_ok=True)
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    asyncio.create_task(socket_loop())
    asyncio.create_task(watch_window())
    status()
    while True:
        line = await reader.readline()
        if not line:
            break
        try:
            m = json.loads(line)
        except ValueError:
            continue
        asyncio.create_task(run_op(m))
    stop_audio()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
