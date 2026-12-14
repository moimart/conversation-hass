"""PAL web chat: a browser chat with PAL (text, images, video both ways),
reachable from the internet through the gateway on its own hostname.

Login = a paired PAL app approves the browser (like WhatsApp Web):
1. The browser asks for a login request. It gets a QR code carrying a random
   256-bit request id, a short match code to compare by eye, and a cookie with
   a separate 256-bit browser secret that ties the request to THIS browser.
2. A paired app scans the QR (or someone checks the match code on the
   settings page) and allows or denies it, seeing the browser's address and
   device first.
3. The browser, polling with its secret, receives its session: a 256-bit
   token in an HttpOnly, SameSite=Strict cookie (Secure through the gateway).

Why this holds up:
- Nothing on the internet can be guessed: request ids, browser secrets and
  session tokens are 256-bit `secrets` values (still 128-bit against Grover's
  algorithm, so post-quantum). The match code is only compared by a person; it
  is never accepted as a password.
- Seeing someone's QR code approves *their* browser, never yours: the session
  goes only to the browser holding the secret cookie.
- The server keeps only SHA3-256 hashes of browser secrets and session tokens.
- Requests expire after 2 minutes; sessions after 24 hours. "Sign out all
  browsers" ends every session; each new login pushes a notification.
- Remaining risk: being talked into approving someone else's QR. The app
  shows the browser's address and device before you allow it.

A web session can do everything PAL can (user decision): it runs PAL turns
with all tools, on its own conversation thread. Uploads are never served back
as sent: images are re-encoded by a separate Python process and videos by
ffmpeg, both under CPU / memory / file-size limits and a timeout.

State lives in runtime/webchat.json (0600) and runtime/webchat/<session>/.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sys
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field

log = logging.getLogger("hal.webchat")

ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"          # match codes: no 0/O/1/I/L
MATCH_LEN = 6
QR_PREFIX = "PALCHAT1:"                 # older QR codes (only PAL's own scanner reads them)
QR_LINK = "palapp://signin?id="          # QR codes now: a phone's camera opens PAL on the request
REQUEST_TTL_S = 120
SESSION_TTL_S = 24 * 3600
LINK_TTL_S = 60                    # the app's one-time "open the chat" code
LINKS_PER_DEVICE = 10              # … at most this many per device …
LINK_WINDOW_S = 10 * 60            # … in this window
COOKIE = "pal_chat"
REQUEST_COOKIE = "pal_chat_req"
STARTS_PER_IP, START_WINDOW_S = 20, 10 * 60
MAX_PENDING = 30
MAX_UPLOAD = 100 * 1024 * 1024
SESSION_QUOTA = 1024 * 1024 * 1024
MAX_ATTACHMENTS = 6
VIDEO_MAX_S = 180
VIDEO_FRAMES = 6
HISTORY_TURNS = 20

WEB_NOTE = (
    "This conversation is PAL's web chat: the user is typing in a browser, "
    "possibly far from home, and cannot see the hub screen. Never say something "
    "is 'on screen' or 'displayed'; everything you show goes into this chat. "
    "Images from show_camera / show_image and videos from play_video appear in "
    "the chat; stream_camera puts a short clip of the camera here. For lists "
    "(the activity log, calendar, notes, timers) fetch the data and write it "
    "in your reply. The user can attach images and videos (videos arrive as a "
    "few still frames). Replies are read, not spoken: short lists and a little "
    "more detail than on voice are fine. Only touch the hub itself (its theme, "
    "photo frame, display power, speaking out loud) when the user asks for "
    "that, and then say it happened at home. PAL's own browser (the page_* tools) "
    "works from here: when a site needs the user to sign in, verify or solve a "
    "captcha, tell them to tap Browser at the top of the chat and do it there.")


def secret() -> str:
    return secrets.token_urlsafe(32)                      # 256 bits


def digest(value: str) -> str:
    return hashlib.sha3_256(value.encode()).hexdigest()


def public_id(value_hash: str) -> str:
    return value_hash[:16]


def match_code() -> str:
    c = "".join(secrets.choice(ALPHABET) for _ in range(MATCH_LEN))
    return f"{c[:3]}-{c[3:]}"


def parse_qr(text: str) -> str | None:
    """The request id from a scanned QR, or None if it isn't ours."""
    t = (text or "").strip()
    if t.startswith(QR_PREFIX):
        rid = t[len(QR_PREFIX):]
    elif t.startswith(QR_LINK):
        rid = t[len(QR_LINK):]
    else:
        return None
    return rid if 20 <= len(rid) <= 100 and rid.replace("-", "").replace("_", "").isalnum() else None


def describe_agent(ua: str) -> str:
    """'Chrome on Android' from a User-Agent, for the approval prompt."""
    ua = ua or ""
    browser = next((b for k, b in (("Edg/", "Edge"), ("OPR/", "Opera"), ("Firefox/", "Firefox"),
                                   ("CriOS", "Chrome"), ("Chrome/", "Chrome"), ("Safari/", "Safari"))
                    if k in ua), "A browser")
    system = next((o for k, o in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"),
                                  ("Mac OS X", "Mac"), ("Windows", "Windows"), ("CrOS", "ChromeOS"),
                                  ("Linux", "Linux")) if k in ua), "")
    return f"{browser} on {system}" if system else browser


# ---- store ------------------------------------------------------------------------

@dataclass
class Session:
    hash: str
    created: float
    expires: float
    ip: str = ""
    agent: str = ""
    approved_by: str = ""
    person: str = ""              # whose session (people.py): the approving device's person

    @property
    def id(self) -> str:
        return public_id(self.hash)

    def public(self) -> dict:
        return {"id": self.id, "created": self.created, "expires": self.expires,
                "ip": self.ip, "device": describe_agent(self.agent), "approved_by": self.approved_by,
                "person": self.person}


@dataclass
class LoginRequest:
    rid_hash: str                 # sha3(request id) — the id itself is only in the QR
    browser_hash: str             # sha3(browser secret) — only the browser has it
    match: str
    ip: str
    agent: str
    expires: float
    status: str = "pending"       # pending | allowed | denied
    session_token: str = ""       # handed to the browser once, then cleared
    approved_by: str = ""

    @property
    def id(self) -> str:
        return public_id(self.rid_hash)

    def public(self) -> dict:
        return {"id": self.id, "match": self.match, "ip": self.ip,
                "device": describe_agent(self.agent), "expires": self.expires}


class WebChat:
    """Login requests, sessions and per-session threads (state.webchat)."""

    def __init__(self, runtime_dir: str, clock=time.time):
        self.dir = runtime_dir
        self.path = os.path.join(runtime_dir, "webchat.json")
        self.media_root = os.path.join(runtime_dir, "webchat")
        self.clock = clock
        self.sessions: dict[str, Session] = {}
        self.requests: dict[str, LoginRequest] = {}     # by rid_hash, memory only
        self._starts: dict[str, deque] = {}
        self.links: dict[str, dict] = {}                 # sha3(code) → {expires, by, person}, memory only
        self._link_times: dict[str, deque] = {}
        self.turn_lock = asyncio.Lock()
        self.notify = None          # async (kind, text) → push to the phones
        self._threads: dict[str, Thread] = {}
        self._load()
        self._purge()

    # ---- persistence (sessions only; login requests live 2 min in memory) ----
    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            return
        for h, s in (d.get("sessions") or {}).items():
            try:
                self.sessions[h] = Session(hash=h, **s)
            except TypeError:
                continue

    def _save(self) -> None:
        os.makedirs(self.dir, exist_ok=True)
        data = {"sessions": {h: {k: v for k, v in s.__dict__.items() if k != "hash"}
                             for h, s in self.sessions.items()}}
        fd, tmp = tempfile.mkstemp(prefix=".webchat.", dir=self.dir)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def _drop(self, h: str) -> None:
        s = self.sessions.pop(h, None)
        if s is not None:
            t = self._threads.pop(s.id, None)
            if t is not None:
                t.closed = True
                t.touch()
            shutil.rmtree(os.path.join(self.media_root, s.id), ignore_errors=True)

    def _purge(self) -> None:
        now = self.clock()
        for h, s in list(self.sessions.items()):
            if now >= s.expires:
                self._drop(h)
                self._save()
        for h, r in list(self.requests.items()):
            if now >= r.expires:
                del self.requests[h]
        for h, link in list(self.links.items()):
            if now >= link["expires"]:
                del self.links[h]
        # Media dirs left behind by sessions that no longer exist.
        try:
            live = {s.id for s in self.sessions.values()}
            for name in os.listdir(self.media_root):
                if name not in live:
                    shutil.rmtree(os.path.join(self.media_root, name), ignore_errors=True)
        except OSError:
            pass

    # ---- login requests ----
    def start(self, ip: str, agent: str) -> tuple[str, dict] | None:
        """A browser asks to log in → (browser secret, {qr, match, expires}),
        or None when this address (or everyone) is asking too often."""
        now = self.clock()
        self._purge()
        q = self._starts.setdefault(ip, deque())
        while q and now - q[0] > START_WINDOW_S:
            q.popleft()
        pending = sum(1 for r in self.requests.values() if r.status == "pending")
        if len(q) >= STARTS_PER_IP or pending >= MAX_PENDING:
            return None
        q.append(now)
        rid, browser = secret(), secret()
        r = LoginRequest(rid_hash=digest(rid), browser_hash=digest(browser), match=match_code(),
                         ip=ip[:64], agent=(agent or "")[:300], expires=now + REQUEST_TTL_S)
        self.requests[r.rid_hash] = r
        return browser, {"qr": QR_LINK + rid, "match": r.match, "expires": r.expires}

    def _request_by_browser(self, browser: str | None) -> LoginRequest | None:
        if not browser or len(browser) > 200:
            return None
        h = digest(browser)
        return next((r for r in self.requests.values() if r.browser_hash == h), None)

    def poll(self, browser: str | None) -> tuple[str, str | None]:
        """The waiting browser → (status, session token once allowed).
        status: pending | allowed | denied | expired."""
        self._purge()
        r = self._request_by_browser(browser)
        if r is None:
            return "expired", None
        if r.status == "allowed":
            token, r.session_token = r.session_token, ""
            del self.requests[r.rid_hash]                 # one-shot
            return "allowed", token
        if r.status == "denied":
            del self.requests[r.rid_hash]
            return "denied", None
        return "pending", None

    def lookup(self, request_id: str) -> LoginRequest | None:
        """The pending request a scanned QR points at."""
        self._purge()
        r = self.requests.get(digest(request_id or ""))
        return r if r is not None and r.status == "pending" else None

    def decide(self, r: LoginRequest, allow: bool, by: str, person: str = "") -> None:
        now = self.clock()
        if not allow:
            r.status = "denied"
            log.info(f"[webchat] login {r.id} from {r.ip} denied by {by}")
            return
        token = secret()
        s = Session(hash=digest(token), created=now, expires=now + SESSION_TTL_S,
                    ip=r.ip, agent=r.agent, approved_by=by[:60], person=person or "")
        self.sessions[s.hash] = s
        self._save()
        r.status, r.session_token, r.approved_by = "allowed", token, by
        log.info(f"[webchat] browser {s.id} ({describe_agent(r.agent)}, {r.ip}) allowed by {by}")
        self._notify(f"{describe_agent(r.agent)} ({r.ip}) signed in to PAL web chat, "
                     f"allowed by {by}.")

    def decide_by_id(self, public: str, allow: bool, by: str) -> bool:
        """The settings page: allow / deny by the request's public id."""
        self._purge()
        r = next((r for r in self.requests.values()
                  if r.id == public and r.status == "pending"), None)
        if r is None:
            return False
        self.decide(r, allow, by)
        return True

    # ---- the paired app opens the chat ----
    def app_link(self, device: str, by: str, person: str = "") -> str | None:
        """A paired app asks to open the chat: a one-time code (60 s) that a browser
        trades for a session of that device's person. None when asked too often."""
        now = self.clock()
        self._purge()
        q = self._link_times.setdefault(device, deque())
        while q and now - q[0] > LINK_WINDOW_S:
            q.popleft()
        if len(q) >= LINKS_PER_DEVICE:
            return None
        q.append(now)
        code = secret()
        self.links[digest(code)] = {"expires": now + LINK_TTL_S, "by": by[:60], "person": person or ""}
        return code

    def redeem_link(self, code: str | None, ip: str, agent: str) -> str | None:
        """The browser's side: a session token, once; None for an unknown/used/old code."""
        if not code or len(code) > 200:
            return None
        self._purge()
        link = self.links.pop(digest(code), None)
        if link is None:
            return None
        now = self.clock()
        token = secret()
        s = Session(hash=digest(token), created=now, expires=now + SESSION_TTL_S, ip=ip[:64],
                    agent=(agent or "")[:300], approved_by=link["by"], person=link["person"])
        self.sessions[s.hash] = s
        self._save()
        log.info(f"[webchat] browser {s.id} ({describe_agent(s.agent)}, {s.ip}) opened from the app on {link['by']}")
        return token

    # ---- sessions ----
    def session_for(self, token: str | None) -> Session | None:
        if not token or len(token) > 200:
            return None
        s = self.sessions.get(digest(token))
        if s is not None and self.clock() >= s.expires:
            self._drop(s.hash)
            self._save()
            return None
        return s

    def logout(self, token: str | None) -> None:
        if token and digest(token) in self.sessions:
            self._drop(digest(token))
            self._save()

    def signout(self, public: str) -> bool:
        for h, s in list(self.sessions.items()):
            if s.id == public:
                self._drop(h)
                self._save()
                return True
        return False

    def signout_all(self) -> int:
        n = len(self.sessions)
        for h in list(self.sessions):
            self._drop(h)
        self._save()
        log.info(f"[webchat] signed out {n} browser(s)")
        return n

    def listing(self) -> dict:
        self._purge()
        return {"sessions": [s.public() for s in self.sessions.values()],
                "pending": [r.public() for r in self.requests.values() if r.status == "pending"]}

    def _notify(self, text: str) -> None:
        if self.notify is not None:
            try:
                asyncio.get_running_loop().create_task(self.notify("webchat", text))
            except RuntimeError:
                pass

    # ---- threads ----
    def session_dir(self, s: Session) -> str:
        d = os.path.join(self.media_root, s.id)
        os.makedirs(d, exist_ok=True)
        return d

    def thread(self, s: Session) -> "Thread":
        t = self._threads.get(s.id)
        if t is None:
            t = self._threads[s.id] = Thread(self.session_dir(s))
        return t


class Thread:
    """One browser session's conversation: thread.json + its media files."""

    def __init__(self, d: str):
        self.dir = d
        self.path = os.path.join(d, "thread.json")
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        self.messages: list[dict] = data.get("messages") or []
        self.uploads: dict[str, dict] = data.get("uploads") or {}
        self.busy = False                   # a turn never survives a restart
        self.sticky = str(data.get("sticky") or "")
        self.closed = False
        self._changed = asyncio.Event()

    def touch(self) -> None:
        """Wake every browser long-polling this thread."""
        ev, self._changed = self._changed, asyncio.Event()
        ev.set()

    async def wait(self, timeout: float) -> None:
        try:
            await asyncio.wait_for(self._changed.wait(), timeout)
        except asyncio.TimeoutError:
            pass

    def save(self) -> None:
        if self.closed:
            return
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"messages": self.messages, "uploads": self.uploads,
                       "busy": self.busy, "sticky": self.sticky}, f)
        os.replace(tmp, self.path)

    def next_seq(self) -> int:
        return (self.messages[-1]["seq"] + 1) if self.messages else 1

    def add(self, role: str, text: str, media: list[dict] | None = None, **extra) -> dict:
        m = {"seq": self.next_seq(), "role": role, "text": text, "media": media or [],
             "ts": time.time(), **extra}
        self.messages.append(m)
        return m

    def used_bytes(self) -> int:
        total = 0
        for name in os.listdir(self.dir):
            try:
                total += os.path.getsize(os.path.join(self.dir, name))
            except OSError:
                pass
        return total

    def clear(self) -> None:
        for name in os.listdir(self.dir):
            if name != "thread.json":
                try:
                    os.remove(os.path.join(self.dir, name))
                except OSError:
                    pass
        self.messages, self.uploads, self.sticky = [], {}, ""
        self.save()
        self.touch()


# ---- media processing (sandboxed subprocesses) --------------------------------------

def _limits(cpu_s: int, mem: int, fsize: int):
    def apply():
        import resource
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_s, cpu_s))
        resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
        resource.setrlimit(resource.RLIMIT_FSIZE, (fsize, fsize))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    return apply


async def _run(args: list[str], timeout: float, cpu_s: int, mem: int = 3 << 30,
               fsize: int = 300 << 20) -> tuple[int, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, preexec_fn=_limits(cpu_s, mem, fsize))
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, b"timed out"
    return proc.returncode, (out or b"") + (err or b"")


_IMAGE_SCRIPT = r"""
import sys
from PIL import Image, ImageOps
Image.MAX_IMAGE_PIXELS = 60_000_000
src, dst, edge = sys.argv[1], sys.argv[2], int(sys.argv[3])
im = Image.open(src)
im.load()
im = ImageOps.exif_transpose(im)
if im.mode not in ("RGB", "L"):
    bg = Image.new("RGB", im.size, (255, 255, 255))
    im = im.convert("RGBA")
    bg.paste(im, mask=im.split()[-1])
    im = bg
im = im.convert("RGB")
im.thumbnail((edge, edge))
im.save(dst, "JPEG", quality=85)
print(f"{im.width}x{im.height}")
"""


async def make_image(src: str, dst: str, edge: int = 1600) -> bool:
    """Re-encode any image a person sends as a clean JPEG (≤ edge px)."""
    rc, out = await _run([sys.executable, "-I", "-c", _IMAGE_SCRIPT, src, dst, str(edge)],
                         timeout=60, cpu_s=40, mem=2 << 30)
    if rc != 0:
        log.info(f"[webchat] image rejected: {out[-200:]!r}")
    return rc == 0 and os.path.isfile(dst) and os.path.getsize(dst) > 0


_SCALE = "scale=w='min({e},iw)':h='min({e},ih)':force_original_aspect_ratio=decrease"


async def make_video(src: str, dst: str, max_s: int = VIDEO_MAX_S,
                     input_args: list[str] | None = None) -> bool:
    """Re-encode a video as H.264/AAC MP4, ≤720 px, ≤ max_s seconds."""
    vf = _SCALE.format(e=720) + ",scale=trunc(iw/2)*2:trunc(ih/2)*2"
    rc, out = await _run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
         "-protocol_whitelist", "file,http,https,tcp,tls,crypto",
         *(input_args or []),
         "-i", src, "-t", str(max_s), "-map", "0:v:0", "-map", "0:a:0?",
         "-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", "-threads", "2",
         "-movflags", "+faststart", dst],
        timeout=600, cpu_s=1200)
    if rc != 0:
        log.info(f"[webchat] video rejected: {out[-300:]!r}")
    return rc == 0 and os.path.isfile(dst) and os.path.getsize(dst) > 0


async def video_frames(src: str, prefix: str, n: int = VIDEO_FRAMES) -> tuple[list[str], float]:
    """A few evenly spaced stills (768 px) so the model can see a video."""
    rc, out = await _run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "default=nw=1:nk=1", src], timeout=30, cpu_s=20)
    try:
        duration = max(0.1, float(out.decode().strip().splitlines()[0]))
    except (ValueError, IndexError):
        duration = 1.0
    frames = []
    for i in range(n):
        t = duration * (i + 0.5) / n
        dst = f"{prefix}{i}.jpg"
        rc, _ = await _run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                            "-ss", f"{t:.2f}", "-i", src, "-frames:v", "1",
                            "-vf", _SCALE.format(e=768), dst], timeout=30, cpu_s=30)
        if rc == 0 and os.path.isfile(dst):
            frames.append(dst)
    return frames, duration


def data_url(path: str) -> str:
    with open(path, "rb") as f:
        return "data:image/jpeg;base64," + base64.b64encode(f.read()).decode()


# ---- what PAL shows during a web turn -------------------------------------------------

class MediaSink:
    """Collects images / videos PAL's tools show while a web turn runs (set on
    state.webchat_sink; media.py's dispatchers deliver here instead of the hub)."""

    def __init__(self, thread: Thread):
        self.thread = thread
        self.media: list[dict] = []
        self.tasks: list[asyncio.Task] = []
        from .webchat_cards import Tracker
        self.entities = Tracker()      # lights / switches / thermostats / players touched
        self.extra_cards: list[dict] = []  # e.g. a calendar preview
        self.tool_names: list[str] = []    # MCP tools the agent called this turn
        self.user_media: list[tuple[str, str]] = []   # (path, "image"|"video") sent this turn
        self.calendar_hint: dict | None = None  # the time the question names
        from .webchat_cards import CalendarReads
        self.calendar_reads = CalendarReads()

    def add_card(self, card: dict | None) -> None:
        if card and len(self.extra_cards) < 4:
            self.extra_cards.append(card)

    def note_tool(self, name: str, arguments, result) -> None:
        self.tool_names.append(name or "")
        self.entities.note(name, arguments, result)
        self.calendar_reads.note(name, arguments)

    def used_tool(self, part: str) -> bool:
        return any(part in n for n in self.tool_names)

    async def cards(self, reply: str) -> list[dict]:
        from .webchat_cards import calendar_from_reads, collect
        try:
            # whichever calendar tool the agent used, the reply gets the calendar card
            if self.calendar_reads.used and not any(c.get("domain") == "calendar" for c in self.extra_cards):
                try:
                    self.add_card(await calendar_from_reads(self.calendar_reads))
                except Exception as e:
                    log.warning(f"[webchat] calendar card failed: {e}")
            return self.extra_cards + await collect(self.entities, reply, self.thread.dir, self._name)
        except Exception as e:
            log.warning(f"[webchat] entity cards failed: {e}")
            return list(self.extra_cards)

    def _name(self, ext: str) -> str:
        return f"out-{secrets.token_hex(6)}.{ext}"

    async def add_image(self, image_b64: str, mime: str, label: str = "") -> None:
        raw_fd, raw = tempfile.mkstemp(dir=self.thread.dir, suffix=".in")
        with os.fdopen(raw_fd, "wb") as f:
            f.write(base64.b64decode(image_b64))
        name = self._name("jpg")
        try:
            if await make_image(raw, os.path.join(self.thread.dir, name), edge=1920):
                self.media.append({"kind": "image", "name": name, "label": label})
        finally:
            os.remove(raw)

    async def add_camera_clip(self, entity_id: str, seconds: int = 8) -> bool:
        """Record a few seconds of a Home Assistant camera's live stream into
        the chat (a live stream can't play in the chat itself)."""
        ha_url = os.environ.get("HA_URL", "").strip().rstrip("/")
        token = os.environ.get("HA_TOKEN", "").strip()
        if not ha_url or not token or not entity_id.startswith("camera."):
            return False
        name = self._name("mp4")
        ok = await make_video(f"{ha_url}/api/camera_proxy_stream/{entity_id}",
                              os.path.join(self.thread.dir, name), max_s=seconds,
                              input_args=["-headers", f"Authorization: Bearer {token}\r\n",
                                          "-rw_timeout", "15000000"])
        if ok:
            self.media.append({"kind": "video", "name": name, "label": entity_id})
        return ok

    def add_video_url(self, url: str) -> None:
        name = self._name("mp4")

        async def fetch():
            if await make_video(url, os.path.join(self.thread.dir, name), max_s=120):
                self.media.append({"kind": "video", "name": name, "label": ""})
        self.tasks.append(asyncio.create_task(fetch()))

    async def finish(self) -> list[dict]:
        if self.tasks:
            await asyncio.wait(self.tasks, timeout=150)
        return self.media


# ---- the turn ---------------------------------------------------------------------------

_SCREEN_CLAIM = re.compile(r"\b(on (the )?(screen|orb|hub|kiosk)|(is|are) (now )?(displayed|shown|up)\b)", re.I)

# Web-only wording on top of the voice hints (conversation._INTENT_HINTS).
_WEB_HINTS = [
    (re.compile(r"\b(show|open|display|bring up|pull up|see|list|give)\b.{0,40}\bactivity (log|history)\b", re.I),
     "show_conversation_log"),
]

# Calendar questions, in any wording: they get the calendar card. "calendar",
# "schedule" or "agenda" alone is enough; appointments / meetings / plans /
# events need a time word; "what do I have tomorrow" too.
_TIME_WORDS = (r"(today|tonight|tomorrow|yesterday|this|next|last|weekend|week|month|"
               r"(mon|tues|wednes|thurs|fri|satur|sun)day)")
_CALENDAR_ASK = re.compile(
    r"\b(calendar|schedule|agenda|diary)\b"
    r"|\b(appointments?|meetings?|plans|events?|birthdays?)\b.{0,40}\b" + _TIME_WORDS + r"\b"
    r"|\b" + _TIME_WORDS + r"\b.{0,30}\b(appointments?|meetings?|plans|events?|birthdays?)\b"
    r"|\bwhat(?:'?s| is| do| have| am)? (?:i |we )?(?:got |have |doing |planned |on )*(?:for |on )?"
    r"(today|tonight|tomorrow|this|next|on (mon|tues|wednes|thurs|fri|satur|sun)day)", re.I)
# "show it to me" right after a calendar question
_SHOW_IT = re.compile(r"^\W*(please\W+)?(show|display|let me see|can i see|could you show|open|"
                      r"put it up|i want to see)\b.{0,20}$", re.I)
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def calendar_hint(text: str, today=None) -> dict | None:
    """calendar_args only when the question names its time (today, next week,
    a weekday, next month…); None when it doesn't say."""
    t = (text or "").lower()
    if not re.search(r"\b(today|tonight|tomorrow|yesterday|weekend|week|(next|last) month|"
                     r"(mon|tues|wednes|thurs|fri|satur|sun)day)\b", t):
        return None
    return calendar_args(text, today)


def calendar_args(text: str, today=None) -> dict:
    """show_calendar arguments that fit a question (pure; `today` = a date)."""
    import datetime as _dt
    today = today or _dt.date.today()
    t = (text or "").lower()
    nxt = bool(re.search(r"\bnext\b", t))
    if "tomorrow" in t:
        return {"view": "day", "anchor_date": (today + _dt.timedelta(days=1)).isoformat()}
    if "yesterday" in t:
        return {"view": "day", "anchor_date": (today - _dt.timedelta(days=1)).isoformat()}
    if re.search(r"\b(today|tonight)\b", t):
        return {"view": "day", "anchor_date": today.isoformat()}
    for i, name in enumerate(_WEEKDAYS):
        if re.search(rf"\b{name}\b", t):
            ahead = (i - today.weekday()) % 7
            if ahead == 0 and nxt:
                ahead = 7
            return {"view": "day", "anchor_date": (today + _dt.timedelta(days=ahead)).isoformat()}
    if "weekend" in t:
        sat = today + _dt.timedelta(days=(5 - today.weekday()) % 7 + (7 if nxt else 0))
        return {"view": "week", "anchor_date": sat.isoformat()}
    if re.search(r"\bweek\b", t):
        delta = 7 if nxt else (-7 if re.search(r"\blast week\b", t) else 0)
        return {"view": "week", "anchor_date": (today + _dt.timedelta(days=delta)).isoformat()}
    if re.search(r"\bmonth\b", t) and (nxt or re.search(r"\blast month\b", t)):
        first = today.replace(day=1)
        if nxt:
            first = (first + _dt.timedelta(days=32)).replace(day=1)
        else:
            first = (first - _dt.timedelta(days=1)).replace(day=1)
        return {"view": "month", "anchor_date": first.isoformat()}
    return {"view": "month", "anchor_date": today.isoformat()}


def web_intent(text: str, previous: str = ""):
    """(tool, guard_args or None) for a request that maps to a screen tool.
    `previous` = the user's message before this one (for "show it to me")."""
    from .conversation import _match_intent_hint
    hint = _match_intent_hint(text or "")
    if hint is not None:
        return hint.tool, hint.guard_args
    for rx, tool in _WEB_HINTS:
        if rx.search(text or ""):
            return tool, {}
    if _CALENDAR_ASK.search(text or ""):
        return "show_calendar", calendar_args(text)
    if previous and len(text or "") <= 40 and _SHOW_IT.search(text or "") and _CALENDAR_ASK.search(previous):
        return "show_calendar", calendar_args(previous)
    return None


# A screen tool's request is also met when the model read the same content
# with the matching data tool.
_SAME_CONTENT = {
    "show_conversation_log": ("show_conversation_log", "get_conversation_log"),
    "show_notes": ("show_notes", "list_notes", "get_note"),
    "show_calendar": ("show_calendar",),
}


def _tool_was_used(tools, tool: str, since: float) -> bool:
    return any(tools.called_since(t, since) for t in _SAME_CONTENT.get(tool, (tool,)))


def web_hint_note(tool: str) -> str:
    if tool == "show_calendar":
        return ("[system note for the assistant: call the show_calendar tool now, with the view "
                "and anchor_date that fit the question (a single day → view day with that date; "
                "this/next week → view week; a month → view month). In this web chat it puts a "
                "detailed calendar card above your reply showing every event; so answer with a "
                "short, friendly summary instead of repeating every event. Never say something "
                "is on a screen.]")
    return (f"[system note for the assistant: call the {tool} tool now. In this web chat it "
            "returns the content instead of opening anything on a screen; put that content "
            "in your reply. Never say something is on a screen.]")


def _clean_tool_text(text: str) -> str:
    """A tool's web-chat answer as a reply: drop its notes to the model."""
    lines = [ln for ln in (text or "").splitlines()
             if not re.match(r"^\((Give|list) (these|them)", ln.strip(), re.I)]
    text = "\n".join(lines)
    text = re.sub(r"\s*\((?:a calendar preview|mention the ones|list them)[^)]*\)", "", text, flags=re.I)
    return text.strip()


def _model_messages(history: list[dict], user_parts: list[dict]) -> list[dict]:
    """Earlier messages (text only; their media become a short note) + this turn."""
    out = []
    for m in history[-HISTORY_TURNS * 2:]:
        if m.get("role") not in ("user", "assistant") or m.get("pending"):
            continue
        if m["role"] == "assistant" and _SCREEN_CLAIM.search(m.get("text") or "") and not m.get("media"):
            continue      # an old "…is on screen" reply would teach the model to say it again
        text = m.get("text") or ""
        media = m.get("media") or []
        if media:
            kinds = [x["kind"] for x in media]
            note = ", ".join(f"{kinds.count(k)} {k}{'s' if kinds.count(k) > 1 else ''}"
                             for k in dict.fromkeys(kinds))
            text = f"{text}\n[{'sent' if m['role'] == 'user' else 'showed'} {note}]".strip()
        out.append({"role": m["role"], "content": text})
    out.append({"role": "user", "content": user_parts})
    return out


async def system_prompt(state, text: str, person: str | None = None) -> str:
    from datetime import datetime

    from .conversation import spoken_now
    conv = state.conversation
    prompt = (f"{conv._system_prompt}\n\nCurrent date and time: "
              f"{spoken_now(datetime.now().astimezone())}\n\n{WEB_NOTE}")
    for extra in getattr(conv, "prompt_extras", None) or []:
        try:
            line = extra()
        except Exception as e:
            log.debug(f"[webchat] prompt extra failed: {e}")
            line = ""
        if line:
            prompt += f"\n\n{line}"
    memory = getattr(conv, "memory", None)
    if memory is not None and getattr(memory, "available", False):
        try:
            found = await memory.recall(text, limit=3, person=person)
            if found:
                prompt += "\n\n" + memory.format_memories_for_prompt(found)
        except Exception as e:
            log.debug(f"[webchat] memory recall failed: {e}")
    return prompt


def choose_model(state, thread: Thread, text: str) -> tuple[str, str]:
    """(model for Hermes, the text without a spoken engine cue)."""
    from .engine_choice import CLOUD as CLOUD_MODE, LOCAL as LOCAL_MODE, parse as parse_engine_choice
    conv = state.conversation
    spoken = parse_engine_choice(text)
    mode = spoken.mode
    if spoken.sticky:
        thread.sticky = spoken.mode or ""
    elif spoken.mode:
        text = spoken.text or text
    mode = mode or thread.sticky or None
    if mode == LOCAL_MODE:
        return "pal-local", text
    if mode == CLOUD_MODE:
        cloud = conv._cloud_any()
        if cloud is not None:
            return f"cloud:{cloud[1]}", text
    if conv.cloud_llm is not None and conv.cloud_llm_model:
        return f"cloud:{conv.cloud_llm_model}", text
    return "pal-local", text


async def run_turn(state, session: Session, thread: Thread, text: str,
                   attachments: list[dict]) -> dict:
    """One PAL turn for a web session. The caller marked the thread busy."""
    conv = state.conversation
    model, text = choose_model(state, thread, text)
    parts: list[dict] = [{"type": "text", "text": text or "(no message — see the attachments)"}]
    for a in attachments:
        if a["kind"] == "image":
            parts.append({"type": "image_url", "image_url": {"url": data_url(os.path.join(thread.dir, a["name"]))}})
        elif a["kind"] == "video":
            parts.append({"type": "text", "text": f"[video, {a.get('duration', 0):.0f} s — "
                                                  f"{len(a.get('frames', []))} frames follow]"})
            for fr in a.get("frames", []):
                parts.append({"type": "image_url", "image_url": {"url": data_url(os.path.join(thread.dir, fr))}})
    previous = next((m.get("text", "") for m in reversed(thread.messages[:-1]) if m.get("role") == "user"), "")
    intent = web_intent(text, previous)
    cal_hint = None
    if intent is not None and intent[0] == "show_calendar":
        cal_hint = calendar_hint(text) or (calendar_hint(previous) if previous and _SHOW_IT.search(text or "") else None)
    if intent is not None:
        parts[0] = {"type": "text", "text": f"{parts[0]['text']}\n\n{web_hint_note(intent[0])}"}
    tools = getattr(state, "local_tools", None)
    from . import people
    person = getattr(session, "person", "") or None
    caller = people.Caller(person=person,
                           hide_private=bool(person) and model.startswith("cloud:")
                           and people.private_stays_home(state))
    with people.turn(caller):
        return await _run_turn_as(state, session, thread, text, parts, model, previous, intent,
                                  cal_hint, attachments, tools, caller)


async def _run_turn_as(state, session, thread, text, parts, model, previous, intent, cal_hint,
                       attachments, tools, caller) -> dict:
    conv = state.conversation
    async with state.webchat.turn_lock:
        sink = MediaSink(thread)
        sink.calendar_hint = cal_hint
        # what the user sent with this message (a bucket list item can keep it)
        sink.user_media = [(os.path.join(thread.dir, a["name"]), a["kind"]) for a in attachments
                           if a.get("kind") in ("image", "video") and a.get("name")]
        state.webchat_sink = sink
        t0 = time.monotonic()
        try:
            sys_prompt = await system_prompt(state, text, caller.viewer())
            messages = [{"role": "system", "content": sys_prompt}] + _model_messages(thread.messages[:-1], parts)
            client = getattr(conv, "hermes", None)
            if client is None:
                reply = "PAL's agent is turned off, so the web chat can't answer right now."
            else:
                try:
                    from .action_check import chat_checked
                    r = await chat_checked(client, messages, model, text, previous)   # stateless, like voice turns
                    reply = r.text or "I couldn't come up with an answer to that."
                    log.info(f"[webchat] {session.id} {model} answered in {r.elapsed_s:.1f}s")
                except Exception as e:
                    log.error(f"[webchat] turn failed on {model}: {e}")
                    reply = "Something went wrong reaching PAL's agent. Try again in a moment."
            # Guard (as on voice): the request maps to a tool the model didn't
            # call — call it here (its web-chat version) and answer with that.
            if (intent is not None and intent[1] is not None and tools is not None
                    and client is not None and not _tool_was_used(tools, intent[0], t0)
                    and not (intent[0] == "show_calendar" and sink.calendar_reads.used)):
                log.info(f"[webchat] {intent[0]} wasn't called; calling it directly")
                result = _clean_tool_text(await tools.call_tool(intent[0], intent[1]))
                if intent[0] == "show_calendar":
                    # the card carries the calendar; keep the model's answer when it
                    # read the calendar itself, else just introduce the card
                    if not sink.used_tool("calendar") or _SCREEN_CLAIM.search(reply or ""):
                        card = sink.extra_cards[-1] if sink.extra_cards else None
                        reply = (f"Here's your calendar for {card['title']}." if card and card.get("title")
                                 else (result or reply))
                elif result:
                    reply = result
        finally:
            state.webchat_sink = None
        media = await sink.finish()
        cards = await sink.cards(reply)
    logger = getattr(state, "conversation_event_logger", None)
    if logger is not None:
        try:
            await logger("assistant", reply, source="Web chat", person=caller.person)
        except Exception:
            pass
    return {"text": reply, "media": media, "cards": cards}


def webchat_enabled(state) -> bool:
    cfg = getattr(state, "runtime_config", None)
    return bool(cfg.get("webchat_enabled", False)) if cfg is not None else False


# ---- theme ---------------------------------------------------------------------------

_THEME_VARS = ("bg", "surface", "border", "text", "text-dim", "accent", "accent-rgb",
               "accent-glow", "success")
# Colours only: #hex, rgb()/hsl() with numbers, "r, g, b" triples, or a colour name.
_SAFE_VALUE = re.compile(
    r"^(#[0-9a-fA-F]{3,8}|(rgb|rgba|hsl|hsla)\([0-9.,%\s/]+\)"
    r"|\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}|[a-zA-Z]{3,20})$")


def _luminance(color: str) -> float | None:
    m = re.match(r"^#([0-9a-fA-F]{6})$", color.strip())
    if not m:
        return None
    r, g, b = (int(m.group(1)[i:i + 2], 16) / 255 for i in (0, 2, 4))
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in (r, g, b)]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def chat_theme(state):
    """The theme the chat wears: its own setting, else the hub's current one."""
    cfg = getattr(state, "runtime_config", None)
    name = str(cfg.get("webchat_theme", "") or "") if cfg is not None else ""
    registry = getattr(state, "themes", None)
    theme = registry.get(name) if (registry is not None and name) else None
    if theme is None and registry is not None:
        theme = registry.get(getattr(state, "current_theme", "") or "")
    return theme


ORB_STATES = ("idle", "listening", "processing", "speaking")
_ORB_FALLBACK = {"listening": ("idle",), "processing": ("listening", "idle"), "speaking": ("idle",)}


def orb_sources(state) -> dict:
    """The orb the chat shows, like the hub: the selected custom orb, else the
    chat theme's state clips, else none (the page draws one in the theme's
    colours). → {"kind": "media"|"drawn", "states": {state: (path, "video"|"image", version)}}"""
    found: dict[str, tuple[str, str, str]] = {}
    store = getattr(state, "orbs", None)
    orb_id = str(getattr(state, "current_orb", "default") or "default")
    orb = store.get(orb_id) if (store is not None and orb_id != "default") else None
    if orb and (orb.get("media") or {}).get("idle"):
        version = str(int(orb.get("updated_at") or orb.get("created_at") or 0))
        for st, m in orb["media"].items():
            path = store.media_path(orb_id, m.get("file", "")) if st in ORB_STATES else None
            if path and os.path.isfile(path):
                found[st] = (path, "image" if m.get("kind") == "image" else "video", version)
    else:
        theme = chat_theme(state)
        for st, fname in (getattr(theme, "state_videos", None) or ()):
            path = os.path.join(theme.dir_path, fname)
            if st in ORB_STATES and os.path.isfile(path):
                found[st] = (path, "video", theme.fingerprint[:12])
    if "idle" not in found:
        return {"kind": "drawn", "states": {}}
    for st, chain in _ORB_FALLBACK.items():
        if st not in found:
            found[st] = next(found[c] for c in chain if c in found)
    return {"kind": "media", "states": found}


def theme_css(state) -> str:
    """The chat's colours from a PAL theme: only its core colour variables,
    validated, as one :root block (no url()s, no imports). The chat's own
    setting picks the theme; empty = whatever the hub shows now."""
    theme = chat_theme(state)
    if theme is None:
        return "/* default colours */\n"
    try:
        with open(os.path.join(theme.dir_path, "theme.css"), encoding="utf-8") as f:
            css = f.read()
    except OSError:
        return "/* default colours */\n"
    found = {}
    for var in _THEME_VARS:
        m = re.search(rf"--{re.escape(var)}\s*:\s*([^;}}]+);", css)
        if m:
            value = re.sub(r"/\*.*?\*/", "", m.group(1)).strip()
            if _SAFE_VALUE.match(value):
                found[var] = value
    lines = [f"  --{k}: {v};" for k, v in found.items()]
    if "text-dim" in found:
        lines.append(f"  --dim: {found['text-dim']};")
    if "success" in found:
        lines.append(f"  --ok: {found['success']};")
    lum = _luminance(found.get("accent", ""))
    if lum is not None:
        # whichever of black / white contrasts more with the accent (WCAG ratio)
        lines.append(f"  --on-accent: {'#000' if (lum + 0.05) / 0.05 > 1.05 / (lum + 0.05) else '#fff'};")
    lum_bg = _luminance(found.get("bg", ""))
    if lum_bg is not None:
        lines.append(f"  color-scheme: {'light' if lum_bg > 0.4 else 'dark'};")
    return f"/* PAL theme: {theme.name} */\n:root {{\n" + "\n".join(lines) + "\n}\n"
