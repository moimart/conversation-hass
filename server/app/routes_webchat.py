"""PAL web chat routes (webchat.py has the model and the security notes).

Browser (the chat site; through the gateway only on the chat hostname, which
maps / → /webchat/):

    GET  /webchat/                       the page (+ chat.js, chat.css)
    POST /webchat/api/login/start        → {qr_png, match, expires}  (+ request cookie)
    GET  /webchat/api/login/poll         → {status}  (+ session cookie once allowed)
    GET  /webchat/api/me                 → {signed_in, expires, device}
    POST /webchat/api/logout
    POST /webchat/api/upload             raw image/video body → {id}
    GET  /webchat/api/upload/{id}        → {status, kind, name, poster}
    POST /webchat/api/send               {text, attachments:[id]} → {seq}
    GET  /webchat/api/thread?after=N&wait=1  → {messages, busy}  (long-poll ≤ 25 s)
    POST /webchat/api/clear
    GET  /webchat/media/{name}

Paired app (Bearer, not watch tokens):

    POST /api/webchat/app-link           → {code, chat_url}  open the chat signed in as this device
    GET  /webchat/api/login/link?code=…  (the browser) trades the code for a session, → the chat

    GET  /api/webchat/request?id=…       what a scanned QR asks for
    POST /api/webchat/request            {id, allow}

Settings page (`agent` scope, like the rest of that page):

    GET  /api/webchat/admin              {enabled, url, sessions, pending}
    POST /api/webchat/admin/decide       {id, allow}
    POST /api/webchat/admin/signout      {id} | {all: true}
"""
from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import secrets
import time

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from . import webchat as wc

log = logging.getLogger("hal.webchat")
router = APIRouter()

_STATIC = os.path.join(os.path.dirname(__file__), "webchat_static")
_MEDIA_RE = re.compile(r"^(in|out)-[0-9a-f]{12}(-f\d)?\.(jpg|mp4)$")
_UPLOAD_ID = re.compile(r"^[0-9a-f]{12}$")
_SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Cache-Control": "no-store",
}


def _state(request: Request):
    from .main import _get_state
    return _get_state(request.app)


def _json(data, status: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status, headers=_SECURITY_HEADERS)


def _err(status: int, message: str) -> JSONResponse:
    return _json({"error": message}, status)


def _ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()[:64]
    return request.client.host if request.client else "?"


def _secure(request: Request) -> bool:
    return request.headers.get("x-forwarded-proto", "").lower() == "https" or \
        request.url.scheme == "https"


_PREFIX_RE = re.compile(r"^/([a-z0-9_-]{1,32})?$")


def _cookie_path(request: Request) -> str:
    """Scope the cookies to where the chat lives: the gateway says so in
    X-Forwarded-Prefix ("/" on the chat hostname, "/chat" for a path); a
    direct LAN visit uses /webchat."""
    prefix = request.headers.get("x-forwarded-prefix", "")
    return prefix if _PREFIX_RE.match(prefix) else "/webchat"


def _set_cookie(resp: Response, request: Request, name: str, value: str, max_age: int) -> None:
    resp.set_cookie(name, value, max_age=max_age, path=_cookie_path(request), httponly=True,
                    secure=_secure(request), samesite="strict")


def _clear_cookie(resp: Response, request: Request, name: str) -> None:
    resp.delete_cookie(name, path=_cookie_path(request), httponly=True,
                       secure=_secure(request), samesite="strict")


def _same_origin(request: Request) -> bool:
    """State changes need the chat's own header and, when the browser sends an
    Origin, the same host the page came from (CSRF; the cookie is also
    SameSite=Strict)."""
    if request.headers.get("x-pal-chat") != "1":
        return False
    origin = request.headers.get("origin")
    if not origin:
        return True
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    return origin.split("://", 1)[-1].rstrip("/").lower() == host.lower()


def _cookie_values(request: Request, name: str) -> list[str]:
    """Every value the browser sent for `name`. A browser can hold the same
    name at several paths (e.g. an old cookie from before the chat moved);
    the parsed cookie dict keeps only one of them, possibly the stale one."""
    out = []
    for part in request.headers.get("cookie", "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == name and v:
            out.append(v)
    return out[:4]


def _enabled(state) -> bool:
    return state.webchat is not None and wc.webchat_enabled(state)


def _session_and_token(request: Request, state):
    if not _enabled(state):
        return None, None
    for token in _cookie_values(request, wc.COOKIE):
        s = state.webchat.session_for(token)
        if s is not None:
            return s, token
    return None, None


def _session(request: Request, state):
    return _session_and_token(request, state)[0]


# ---- the page ---------------------------------------------------------------------

def _static(name: str, media_type: str) -> Response:
    with open(os.path.join(_STATIC, name), encoding="utf-8") as f:
        return Response(f.read(), media_type=media_type, headers=_SECURITY_HEADERS)


@router.get("/webchat")
async def page_redirect():
    return Response(status_code=308, headers={"Location": "/webchat/"})


@router.get("/webchat/")
async def page(request: Request):
    if not _enabled(_state(request)):
        return HTMLResponse("<h1>PAL web chat is turned off</h1>", status_code=404,
                            headers=_SECURITY_HEADERS)
    return _static("index.html", "text/html; charset=utf-8")


@router.get("/webchat/bucket")
async def bucket_page(request: Request):
    """The bucket list on its own page: the chat's page in bucket-only mode,
    so it shares the chat's sign-in (same cookie, same path)."""
    if not _enabled(_state(request)):
        return HTMLResponse("<h1>PAL web chat is turned off</h1>", status_code=404,
                            headers=_SECURITY_HEADERS)
    with open(os.path.join(_STATIC, "index.html"), encoding="utf-8") as f:
        html = f.read()
    html = html.replace("<body>", '<body class="bucket-only">', 1) \
               .replace("<title>PAL</title>", "<title>PAL · Bucket list</title>", 1)
    return Response(html, media_type="text/html; charset=utf-8", headers=_SECURITY_HEADERS)


@router.get("/webchat/chat.js")
async def script():
    return _static("chat.js", "text/javascript; charset=utf-8")


@router.get("/webchat/chat.css")
async def style():
    return _static("chat.css", "text/css; charset=utf-8")


@router.get("/webchat/theme.css")
async def theme(request: Request):
    """The chosen PAL theme's colours for the chat (settings page: Chat theme)."""
    return Response(wc.theme_css(_state(request)), media_type="text/css; charset=utf-8",
                    headers=_SECURITY_HEADERS)


# ---- the orb ------------------------------------------------------------------------

@router.get("/webchat/api/orb")
async def orb_info(request: Request):
    """Which orb to draw in the header. Signed-in only: a custom orb can be a
    personal photo or video."""
    state = _state(request)
    if _session(request, state) is None:
        return _err(401, "signed out")
    src = wc.orb_sources(state)
    return _json({"kind": src["kind"], "states": {
        st: {"url": f"orb/{st}?v={version}", "type": kind}
        for st, (_path, kind, version) in src["states"].items()}})


@router.get("/webchat/orb/{orb_state}")
async def orb_media(orb_state: str, request: Request):
    state = _state(request)
    if _session(request, state) is None or orb_state not in wc.ORB_STATES:
        return _err(404, "not found")
    got = wc.orb_sources(state)["states"].get(orb_state)
    if got is None:
        return _err(404, "not found")
    path, kind, _ = got
    headers = {k: v for k, v in _SECURITY_HEADERS.items() if k != "Cache-Control"}
    headers["Cache-Control"] = "private, max-age=86400"
    mt = "video/mp4" if kind == "video" else "image/jpeg"
    return FileResponse(path, media_type=mt, headers=headers)


# ---- login -------------------------------------------------------------------------

def _qr_png(data: str) -> str:
    import io

    import qrcode
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=3)
    qr.add_data(data)
    qr.make(fit=True)
    buf = io.BytesIO()
    qr.make_image(fill_color="black", back_color="white").save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


@router.post("/webchat/api/login/start")
async def login_start(request: Request):
    state = _state(request)
    if not _enabled(state):
        return _err(404, "web chat is off")
    if not _same_origin(request):
        return _err(403, "forbidden")
    got = state.webchat.start(_ip(request), request.headers.get("user-agent", ""))
    if got is None:
        return _err(429, "Too many sign-in attempts. Try again in a few minutes.")
    browser, info = got
    resp = _json({"qr_png": _qr_png(info["qr"]), "match": info["match"],
                  "expires": info["expires"], "ttl": wc.REQUEST_TTL_S})
    _set_cookie(resp, request, wc.REQUEST_COOKIE, browser, wc.REQUEST_TTL_S + 30)
    return resp


@router.get("/webchat/api/login/poll")
async def login_poll(request: Request):
    state = _state(request)
    if not _enabled(state):
        return _err(404, "web chat is off")
    status, token = "expired", None
    for browser in _cookie_values(request, wc.REQUEST_COOKIE):
        status, token = state.webchat.poll(browser)
        if status != "expired":
            break
    resp = _json({"status": status})
    if status != "pending":
        _clear_cookie(resp, request, wc.REQUEST_COOKIE)
    if token:
        _set_cookie(resp, request, wc.COOKIE, token, wc.SESSION_TTL_S)
    return resp


@router.get("/webchat/api/login/link")
async def login_link(request: Request):
    """A one-time code from the paired app (POST /api/webchat/app-link) → a
    session cookie, then the chat page. A bad or used code lands on the page
    signed out (it shows the QR sign-in)."""
    from fastapi.responses import RedirectResponse
    state = _state(request)
    if not _enabled(state):
        return _err(404, "web chat is off")
    token = state.webchat.redeem_link(request.query_params.get("code"), _ip(request),
                                      request.headers.get("user-agent", ""))
    path = _cookie_path(request)
    resp = RedirectResponse(path.rstrip("/") + "/", status_code=303)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    if token:
        _set_cookie(resp, request, wc.COOKIE, token, wc.SESSION_TTL_S)
    return resp


@router.get("/webchat/api/me")
async def me(request: Request):
    state = _state(request)
    s = _session(request, state)
    if s is None:
        return _json({"signed_in": False, "enabled": _enabled(state)})
    from .pal_browser import enabled as browser_enabled
    return _json({"signed_in": True, "expires": s.expires, "device": wc.describe_agent(s.agent),
                  "browser": browser_enabled()})


@router.post("/webchat/api/logout")
async def logout(request: Request):
    state = _state(request)
    if not _same_origin(request):
        return _err(403, "forbidden")
    if state.webchat is not None:
        _, token = _session_and_token(request, state)
        state.webchat.logout(token)
    resp = _json({"ok": True})
    _clear_cookie(resp, request, wc.COOKIE)
    return resp


# ---- chat ---------------------------------------------------------------------------

async def _process_upload(thread: wc.Thread, uid: str, raw: str, kind: str) -> None:
    entry = thread.uploads[uid]
    try:
        if kind == "image":
            name = f"in-{uid}.jpg"
            ok = await wc.make_image(raw, os.path.join(thread.dir, name))
            entry.update(status="ready" if ok else "failed", name=name, poster=name)
        else:
            name = f"in-{uid}.mp4"
            ok = await wc.make_video(raw, os.path.join(thread.dir, name))
            frames, duration = ([], 0.0)
            if ok:
                frames, duration = await wc.video_frames(os.path.join(thread.dir, name),
                                                         os.path.join(thread.dir, f"in-{uid}-f"))
            entry.update(status="ready" if ok else "failed", name=name, duration=duration,
                         frames=[os.path.basename(f) for f in frames],
                         poster=os.path.basename(frames[0]) if frames else "")
    except Exception as e:
        log.warning(f"[webchat] upload {uid} failed: {e}")
        entry["status"] = "failed"
    finally:
        try:
            os.remove(raw)
        except OSError:
            pass
        thread.save()
        thread.touch()


@router.post("/webchat/api/upload")
async def upload(request: Request):
    state = _state(request)
    s = _session(request, state)
    if s is None:
        return _err(401, "signed out")
    if not _same_origin(request):
        return _err(403, "forbidden")
    ctype = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    kind = "image" if ctype.startswith("image/") else "video" if ctype.startswith("video/") else None
    if kind is None:
        return _err(415, "Only images and videos can be attached.")
    thread = state.webchat.thread(s)
    if thread.used_bytes() > wc.SESSION_QUOTA:
        return _err(413, "This chat is full. Start a new conversation.")
    uid = secrets.token_hex(6)
    raw = os.path.join(thread.dir, f"raw-{uid}")
    size = 0
    try:
        with open(raw, "wb") as f:
            async for chunk in request.stream():
                size += len(chunk)
                if size > wc.MAX_UPLOAD:
                    raise ValueError("too large")
                f.write(chunk)
    except ValueError:
        os.remove(raw)
        return _err(413, "That file is too large (100 MB at most).")
    if size == 0:
        os.remove(raw)
        return _err(400, "empty file")
    thread.uploads[uid] = {"status": "processing", "kind": kind, "created": time.time()}
    thread.save()
    asyncio.create_task(_process_upload(thread, uid, raw, kind))
    return _json({"id": uid, "kind": kind, "status": "processing"})


@router.get("/webchat/api/upload/{uid}")
async def upload_status(uid: str, request: Request):
    state = _state(request)
    s = _session(request, state)
    if s is None:
        return _err(401, "signed out")
    entry = state.webchat.thread(s).uploads.get(uid) if _UPLOAD_ID.match(uid) else None
    if entry is None:
        return _err(404, "no such upload")
    return _json({k: entry.get(k) for k in ("status", "kind", "name", "poster", "duration")})


async def _answer(state, s, thread: wc.Thread, text: str, attachments: list[dict]) -> None:
    try:
        result = await wc.run_turn(state, s, thread, text, attachments)
        thread.add("assistant", result["text"], result["media"], cards=result.get("cards") or [])
    except Exception as e:
        log.error(f"[webchat] turn crashed: {e}", exc_info=True)
        thread.add("assistant", "Something went wrong. Try again.", [])
    finally:
        thread.busy = False
        thread.save()
        thread.touch()


@router.post("/webchat/api/send")
async def send(request: Request):
    state = _state(request)
    s = _session(request, state)
    if s is None:
        return _err(401, "signed out")
    if not _same_origin(request):
        return _err(403, "forbidden")
    try:
        body = await request.json()
    except Exception:
        return _err(400, "invalid JSON")
    text = str((body or {}).get("text") or "").strip()[:8000]
    ids = (body or {}).get("attachments") or []
    if not isinstance(ids, list) or len(ids) > wc.MAX_ATTACHMENTS:
        return _err(400, f"at most {wc.MAX_ATTACHMENTS} attachments")
    thread = state.webchat.thread(s)
    if thread.busy:
        return _err(409, "PAL is still answering.")
    attachments = []
    for uid in ids:
        entry = thread.uploads.get(str(uid))
        if entry is None or entry.get("status") != "ready":
            return _err(400, "An attachment isn't ready yet.")
        attachments.append(entry)
    if not text and not attachments:
        return _err(400, "empty message")
    media = [{"kind": a["kind"], "name": a["name"], "poster": a.get("poster", "")} for a in attachments]
    msg = thread.add("user", text, media)
    thread.busy = True
    thread.save()
    thread.touch()
    logger = getattr(state, "conversation_event_logger", None)
    if logger is not None:
        try:
            note = f" [+{len(media)} attachment{'s' if len(media) > 1 else ''}]" if media else ""
            await logger("user", text + note, source="Web chat", person=s.person or None)
        except Exception:
            pass
    asyncio.create_task(_answer(state, s, thread, text, attachments))
    return _json({"seq": msg["seq"]})


_ENTITY_RE = re.compile(r"^(light|switch|climate|media_player)\.[a-z0-9_]{1,120}$")
_CARD_ACTIONS = ("toggle", "brightness", "target", "mode", "play_pause", "next", "previous", "volume", "mute")


@router.post("/webchat/api/entity")
async def entity_control(request: Request):
    """A tap or slide on an entity card: one Home Assistant service call, then
    the card as it is now. Only entities this thread already shows."""
    from . import webchat_cards
    state = _state(request)
    s = _session(request, state)
    if s is None:
        return _err(401, "signed out")
    if not _same_origin(request):
        return _err(403, "forbidden")
    try:
        body = await request.json()
    except Exception:
        return _err(400, "invalid JSON")
    eid = str((body or {}).get("entity_id") or "")
    action = str((body or {}).get("action") or "")
    if not _ENTITY_RE.match(eid) or action not in _CARD_ACTIONS:
        return _err(400, "unknown control")
    thread = state.webchat.thread(s)
    shown = [c for m in thread.messages for c in (m.get("cards") or []) if c.get("entity_id") == eid]
    if not shown:
        return _err(403, "That device isn't in this chat.")
    try:
        card = await webchat_cards.act(eid, action, (body or {}).get("value"), thread.dir,
                                       lambda ext: f"out-{secrets.token_hex(6)}.{ext}")
    except webchat_cards.BadAction as e:
        return _err(400, str(e))
    except Exception as e:
        log.warning(f"[webchat] card control failed: {e}")
        return _err(502, "Home Assistant didn't answer.")
    if card is None:
        return _err(400, "unknown control")
    prev = shown[-1]
    if card.get("art") and prev.get("art") and (card.get("title"), card.get("album")) == (prev.get("title"), prev.get("album")) \
            and os.path.exists(os.path.join(thread.dir, prev["art"])):
        try:                                  # same track: keep the artwork we already have
            os.remove(os.path.join(thread.dir, card["art"]))
        except OSError:
            pass
        card["art"] = prev["art"]
    for m in thread.messages:                 # every card of it shows the new state
        cards = m.get("cards") or []
        for i, c in enumerate(cards):
            if c.get("entity_id") == eid:
                cards[i] = card
    thread.save()
    return _json({"card": card})


@router.get("/webchat/api/thread")
async def thread_view(request: Request):
    state = _state(request)
    s = _session(request, state)
    if s is None:
        return _err(401, "signed out")
    thread = state.webchat.thread(s)
    try:
        after = int(request.query_params.get("after", "0"))
    except ValueError:
        after = 0
    if request.query_params.get("wait") == "1":
        last = thread.messages[-1]["seq"] if thread.messages else 0
        if last <= after:
            await thread.wait(25)
            if thread.closed:
                return _err(401, "signed out")
    msgs = [m for m in thread.messages if m["seq"] > after]
    return _json({"messages": msgs, "busy": thread.busy})


@router.post("/webchat/api/clear")
async def clear(request: Request):
    state = _state(request)
    s = _session(request, state)
    if s is None:
        return _err(401, "signed out")
    if not _same_origin(request):
        return _err(403, "forbidden")
    thread = state.webchat.thread(s)
    if thread.busy:
        return _err(409, "PAL is still answering.")
    thread.clear()
    return _json({"ok": True})


@router.get("/webchat/media/{name}")
async def media(name: str, request: Request):
    state = _state(request)
    s = _session(request, state)
    if s is None or not _MEDIA_RE.match(name):
        return _err(404, "not found")
    path = os.path.join(state.webchat.session_dir(s), name)
    if not os.path.isfile(path):
        return _err(404, "not found")
    headers = {k: v for k, v in _SECURITY_HEADERS.items() if k != "Cache-Control"}
    headers["Cache-Control"] = "private, max-age=86400"
    return FileResponse(path, media_type="video/mp4" if name.endswith(".mp4") else "image/jpeg",
                        headers=headers)


# ---- the paired app ---------------------------------------------------------------------

def _caller(request: Request, permission: str):
    """(state, who) for a paired device (Bearer) or the trusted LAN; else an error."""
    from .pairing import extract_bearer, require_token_enabled
    state = _state(request)
    token = extract_bearer(request) or request.query_params.get("token") or None
    pairing = state.pairing
    if token:
        if not (pairing and pairing.is_valid_token(token)):
            return _err(401, "unauthorized"), None
        if not pairing.scope_allows(token, permission):
            return _err(403, "forbidden_scope"), None
        request.state.pal_token = token
        return state, pairing.device_name(token) or "a paired device"
    if require_token_enabled():
        return _err(401, "unauthorized"), None
    return state, "the settings page"


@router.get("/api/webchat/request")
async def app_request(request: Request):
    state, who = _caller(request, "webchat")
    if who is None:
        return state
    if not _enabled(state):
        return _err(404, "web chat is off")
    rid = wc.parse_qr(request.query_params.get("id", "")) or request.query_params.get("id", "")
    r = state.webchat.lookup(rid)
    if r is None:
        return _err(404, "This sign-in request has expired. Refresh the page in the browser.")
    return _json(r.public())


@router.post("/api/webchat/request")
async def app_decide(request: Request):
    state, who = _caller(request, "webchat")
    if who is None:
        return state
    if not _enabled(state):
        return _err(404, "web chat is off")
    try:
        body = await request.json()
    except Exception:
        return _err(400, "invalid JSON")
    rid = wc.parse_qr(str(body.get("id") or "")) or str(body.get("id") or "")
    r = state.webchat.lookup(rid)
    if r is None:
        return _err(404, "This sign-in request has expired. Refresh the page in the browser.")
    # The browser becomes the approving device's person (people.py).
    from .people import caller_for_token
    person = caller_for_token(state, getattr(request.state, "pal_token", None)).person or ""
    state.webchat.decide(r, bool(body.get("allow")), who, person)
    name = state.people.name(person) if (person and getattr(state, "people", None)) else ""
    return _json({"ok": True, "allowed": bool(body.get("allow")), "as": name})


@router.post("/api/webchat/app-link")
async def app_link(request: Request):
    """The app's chat button: a one-time code (60 s) for its in-app browser. The
    session belongs to this device's person, like a QR sign-in it approved."""
    state, who = _caller(request, "webchat")
    if who is None:
        return state
    token = getattr(request.state, "pal_token", None)
    if not token:
        return _err(401, "unauthorized")
    if not _enabled(state):
        return _err(404, "The web chat is turned off. Turn it on in PAL's settings page.")
    from .people import caller_for_token
    person = caller_for_token(state, token).person or ""
    pub = getattr(state.pairing, "public_id", lambda t: None)(token)
    code = state.webchat.app_link(pub or who, who, person)
    if code is None:
        return _err(429, "Too many tries. Wait a few minutes.")
    return _json({"code": code, "chat_url": os.environ.get("PAL_WEBCHAT_URL", "").strip()})


# ---- the settings page --------------------------------------------------------------------

def _admin(request: Request):
    from .routes_agent import _authorize
    return _authorize(request)


@router.get("/api/webchat/admin")
async def admin(request: Request):
    state = _admin(request)
    if isinstance(state, Response):
        return state
    if state.webchat is None:
        return _err(503, "not ready")
    return _json({"enabled": wc.webchat_enabled(state),
                  "url": os.environ.get("PAL_WEBCHAT_URL", "").strip(),
                  **state.webchat.listing()})


@router.post("/api/webchat/admin/decide")
async def admin_decide(request: Request):
    state = _admin(request)
    if isinstance(state, Response):
        return state
    body = await request.json()
    ok = state.webchat.decide_by_id(str(body.get("id") or ""), bool(body.get("allow")),
                                    "the settings page")
    return _json({"ok": ok}) if ok else _err(404, "That request has expired.")


@router.post("/api/webchat/admin/signout")
async def admin_signout(request: Request):
    state = _admin(request)
    if isinstance(state, Response):
        return state
    body = await request.json()
    if body.get("all"):
        return _json({"signed_out": state.webchat.signout_all()})
    ok = state.webchat.signout(str(body.get("id") or ""))
    return _json({"signed_out": 1}) if ok else _err(404, "no such browser")
