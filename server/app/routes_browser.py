"""PAL's browser: the live view for the web chat, and the settings page's
signed-in sites list. See pal_browser.py.

    GET  /webchat/live/                  the live view page (signed-in web chat only)
    GET  /webchat/live/live.js|live.css
    GET  /webchat/live/novnc/<core|vendor>/….js   noVNC client, from the browser container
    WS   /webchat/live/ws                the screen (VNC over WebSocket), relayed
    GET  /api/browser                    settings page: {enabled, sites:[{site, cookies, expires}]}
    POST /api/browser/forget             {site}  sign PAL's browser out of a site
"""
from __future__ import annotations

import asyncio
import logging
import os
import re

from fastapi import APIRouter, Request, WebSocket
from fastapi.responses import Response

from . import pal_browser
from . import routes_webchat as rw

log = logging.getLogger("hal.browser")
router = APIRouter()

_NOVNC_PATH = re.compile(r"^(core|vendor)/[A-Za-z0-9_./-]{1,200}\.js$")
_LIVE_CSP = dict(rw._SECURITY_HEADERS)
_LIVE_CSP["Content-Security-Policy"] = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
    "connect-src 'self'; worker-src 'self' blob:; base-uri 'none'; form-action 'none'; "
    "frame-ancestors 'none'")


def _live_base() -> str | None:
    m = re.match(r"^https?://([^/:]+)", pal_browser.url())
    if not m:
        return None
    return f"{m.group(1)}:{os.environ.get('PAL_BROWSER_LIVE_PORT', '6080')}"


def _allowed(request, state) -> bool:
    """Only a signed-in web chat browser (never tokenless LAN access: these
    routes are also reachable through the gateway's chat path)."""
    return pal_browser.enabled() and rw._session(request, state) is not None


def _file(name: str, media: str) -> Response:
    with open(os.path.join(rw._STATIC, name), encoding="utf-8") as f:
        return Response(f.read(), media_type=media, headers=_LIVE_CSP)


@router.get("/webchat/live")
async def live_redirect():
    return Response(status_code=308, headers={"Location": "live/"})


@router.get("/webchat/live/")
async def live_page(request: Request):
    if not _allowed(request, rw._state(request)):
        return Response(status_code=303, headers={"Location": "../"})
    return _file("live.html", "text/html; charset=utf-8")


@router.get("/webchat/live/live.js")
async def live_js():
    return _file("live.js", "text/javascript")


@router.get("/webchat/live/live.css")
async def live_css():
    return _file("live.css", "text/css")


@router.get("/webchat/live/novnc/{path:path}")
async def novnc(path: str, request: Request):
    if not _allowed(request, rw._state(request)) or not _NOVNC_PATH.match(path) or ".." in path:
        return Response(status_code=404)
    base = _live_base()
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(f"http://{base}/{path}")
    except Exception as e:
        log.warning(f"[browser] live view assets unreachable: {e}")
        return Response(status_code=502)
    if r.status_code != 200:
        return Response(status_code=404)
    return Response(r.content, media_type="text/javascript", headers=_LIVE_CSP)


@router.websocket("/webchat/live/ws")
async def live_ws(ws: WebSocket):
    state = rw._state(ws)
    ok = _allowed(ws, state)
    origin = ws.headers.get("origin")
    host = ws.headers.get("x-forwarded-host") or ws.headers.get("host") or ""
    if not ok or (origin and origin.split("://", 1)[-1].rstrip("/").lower() != host.lower()):
        await ws.close(code=4403)
        return
    import websockets
    wants = [p.strip() for p in ws.headers.get("sec-websocket-protocol", "").split(",") if p.strip()]
    try:
        up = await websockets.connect(f"ws://{_live_base()}/websockify", subprotocols=["binary"],
                                      max_size=None, open_timeout=10)
    except Exception as e:
        log.warning(f"[browser] live view unreachable: {e}")
        await ws.close(code=1011)
        return
    await ws.accept(subprotocol="binary" if "binary" in wants else None)
    log.info("[browser] live view opened")

    async def down():
        async for msg in up:
            await ws.send_bytes(msg if isinstance(msg, bytes) else msg.encode())

    async def upward():
        while True:
            m = await ws.receive()
            if m["type"] == "websocket.disconnect":
                return
            data = m.get("bytes") if m.get("bytes") is not None else (m.get("text") or "").encode()
            await up.send(data)
    tasks = [asyncio.create_task(down()), asyncio.create_task(upward())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
        await up.close()
        try:
            await ws.close()
        except Exception:
            pass
        log.info("[browser] live view closed")


# ---- settings page -------------------------------------------------------------------

@router.get("/api/browser")
async def browser_info(request: Request):
    from .routes_agent import _authorize
    st = _authorize(request)
    if isinstance(st, Response):
        return st
    if not pal_browser.enabled():
        return {"enabled": False, "sites": []}
    try:
        return {"enabled": True, "sites": await pal_browser.signed_in_sites()}
    except Exception as e:
        log.warning(f"[browser] sites unavailable: {e}")
        return {"enabled": True, "sites": [], "error": "PAL's browser isn't reachable right now"}


@router.post("/api/browser/forget")
async def browser_forget(request: Request):
    from .routes_agent import _authorize
    st = _authorize(request)
    if isinstance(st, Response):
        return st
    try:
        site = str((await request.json()).get("site") or "").strip().lower()
    except Exception:
        site = ""
    if not re.match(r"^[a-z0-9.-]{1,200}$", site) or not pal_browser.enabled():
        return rw._err(400, "bad site")
    try:
        return {"forgot": site, "cookies": await pal_browser.forget(site)}
    except Exception as e:
        log.warning(f"[browser] forget {site} failed: {e}")
        return rw._err(502, "PAL's browser isn't reachable right now")
