"""Routes for native satellites (PAL Round, firmware/pal-round). See
device_api.py for what each one pre-digests. All need a paired token whose
scope grants `device` (full tokens; watch → 403).

    GET /api/device/info                 colours, time zone, orb, firmware
    GET /api/device/orb?orb=&size=&fps=  orb manifest (renders .palm clips)
    GET /api/device/orb/{key}.palm       a rendered clip
    GET /api/device/pages?src=[&set=1]   an HA dashboard or device controls as pages
    GET /api/device/firmware/{model}.bin OTA image
    GET /api/satellite/rounds            (phone app, `ha` scope) paired Rounds +
    PUT /api/satellite/rounds/{id}       what each shows (dashboard / ≤3 controls)
    POST /api/satellite/ble_pair         a phone asks online PAL Rounds to open
                                         Bluetooth pairing (see BLE_LINK.md)
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import time

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from . import device_api

log = logging.getLogger("hal.device")
router = APIRouter()

_KEY_RE = re.compile(r"^[0-9a-f]{20}$")
_MODEL_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_MAX_CACHE_FILES = 120
_render_locks: dict[str, asyncio.Lock] = {}


def _cache_dir() -> str:
    d = os.environ.get("DEVICE_ORB_CACHE", "/app/runtime/device_orbs")
    os.makedirs(d, exist_ok=True)
    return d


def _firmware_dir() -> str:
    return os.environ.get("DEVICE_FIRMWARE_DIR", "/app/runtime/firmware")


def _auth(request: Request):
    from .routes_ha import _authorize
    return _authorize(request, "device")


def firmware_info(model: str) -> dict | None:
    """{version, size, sha256} of runtime/firmware/<model>/firmware.bin (with
    its `version` file), or None."""
    if not _MODEL_RE.match(model or ""):
        return None
    d = os.path.join(_firmware_dir(), model)
    binp, verp = os.path.join(d, "firmware.bin"), os.path.join(d, "version")
    if not (os.path.isfile(binp) and os.path.isfile(verp)):
        return None
    with open(verp) as f:
        version = f.read().strip()[:32]
    h = hashlib.sha256()
    with open(binp, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return {"version": version, "size": os.path.getsize(binp), "sha256": h.hexdigest(),
            "url": f"/api/device/firmware/{model}.bin"}


def _theme(state):
    reg = getattr(state, "themes", None)
    return reg.get(state.current_theme) if reg is not None and hasattr(reg, "get") else None


@router.get("/api/device/info")
async def device_info(request: Request):
    auth = _auth(request)
    if isinstance(auth, Response):
        return auth
    state, token = auth
    theme = _theme(state)
    colors = {}
    if theme is not None:
        try:
            with open(os.path.join(theme.dir_path, "theme.css")) as f:
                colors = device_api.theme_colors(f.read())
        except OSError:
            pass
    tz = ""
    bridge = getattr(state, "ha_bridge", None)
    if bridge is not None:
        try:
            boot = await asyncio.wait_for(bridge.bootstrap(), 5)
            tz = (boot.get("config") or {}).get("time_zone") or ""
        except Exception:
            pass
    tz = tz or os.environ.get("TZ", "") or "Europe/Berlin"
    model = request.query_params.get("model") or "pal-round"
    _mark_round(state, token)
    return {
        "server_name": os.environ.get("HAL_DEVICE_NAME", "PAL"),
        "device_name": state.pairing.device_name(token) if state.pairing else None,
        "tz": tz,
        "tz_posix": device_api.posix_tz(tz),
        "theme": {"name": getattr(state, "current_theme", ""),
                  "kind": getattr(theme, "kind", "dark"), "colors": colors},
        "orb": getattr(state, "current_orb", "default"),
        "firmware": firmware_info(model),
    }


async def _render_cached(src: str, kind: str, size: int, fps: int) -> str:
    key = device_api.source_key(src, size, fps, 10.0)
    path = os.path.join(_cache_dir(), f"{key}.palm")
    if os.path.isfile(path):
        return key
    lock = _render_locks.setdefault(key, asyncio.Lock())
    async with lock:
        if not os.path.isfile(path):
            blob = await device_api.render_palm(src, kind, size, fps)
            tmp = path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(blob)
            os.replace(tmp, path)
            _prune_cache()
    _render_locks.pop(key, None)
    return key


def _prune_cache() -> None:
    d = _cache_dir()
    files = sorted((os.path.join(d, n) for n in os.listdir(d) if n.endswith(".palm")),
                   key=os.path.getmtime)
    for p in files[:-_MAX_CACHE_FILES]:
        try:
            os.unlink(p)
        except OSError:
            pass


@router.get("/api/device/orb")
async def device_orb(request: Request):
    """{id, name, states: {state: {key, url}}} for the orb this device shows
    (?orb=<id> = its own pick; absent/"follow" = the household selection).
    Empty `states` → no media: the device draws its native orb."""
    auth = _auth(request)
    if isinstance(auth, Response):
        return auth
    state, _token = auth
    q = request.query_params
    size, fps = device_api.orb_params(q.get("size"), q.get("fps"))
    orb_id = q.get("orb") or "follow"
    if orb_id == "follow":
        orb_id = getattr(state, "current_orb", "default") or "default"
    store = getattr(state, "orbs", None)
    orb = None
    if orb_id != "default" and store is not None:
        o = store.get(orb_id)
        orb = {"id": orb_id, **o} if o else None
    root = getattr(store, "root", "") if store is not None else ""
    sources = device_api.resolve_orb_sources(_theme(state), orb, root)
    out = {"id": orb_id if orb else "default",
           "name": (orb or {}).get("name") or "default",
           "theme": getattr(state, "current_theme", ""), "size": size, "fps": fps, "states": {}}
    keys: dict[str, str] = {}
    try:
        for st, (src, kind) in sources.items():
            if src not in keys:
                keys[src] = await _render_cached(src, kind, size, fps)
            out["states"][st] = {"key": keys[src], "url": f"/api/device/orb/{keys[src]}.palm"}
    except Exception as e:
        log.warning(f"device orb render failed: {type(e).__name__}: {e}")
        return JSONResponse({"error": "orb render failed"}, status_code=502)
    return out


@router.get("/api/device/orb/{key}.palm")
async def device_orb_clip(request: Request, key: str):
    auth = _auth(request)
    if isinstance(auth, Response):
        return auth
    if not _KEY_RE.match(key):
        return Response(status_code=404)
    path = os.path.join(_cache_dir(), f"{key}.palm")
    if not os.path.isfile(path):
        return Response(status_code=404)
    return FileResponse(path, media_type="application/octet-stream",
                        headers={"Cache-Control": "max-age=31536000, immutable"})


def _pages_setting(state, token) -> dict:
    p = getattr(state, "pairing", None)
    v = p.device_setting(token, "round_pages") if p is not None and hasattr(p, "device_setting") else None
    return v if isinstance(v, dict) else {}


def _mark_round(state, token, **flags) -> None:
    """Remember that this token is a PAL Round that actually connects (and
    when, at most hourly, so the file isn't rewritten on every request)."""
    p = getattr(state, "pairing", None)
    if p is None or not hasattr(p, "set_device_setting"):
        return
    for k, v in {"round": True, **flags}.items():
        if p.device_setting(token, k) != v:
            p.set_device_setting(token, k, v)
    now = int(time.time())
    if now - int(p.device_setting(token, "round_seen") or 0) > 3600:
        p.set_device_setting(token, "round_seen", now)


@router.get("/api/device/pages")
async def device_pages(request: Request):
    """What the Round shows right of its home screen, as device pages.

    Old firmware: ?dashboard=<url_path> → that dashboard.
    Firmware ≥ 0.2.21: ?src=<source>[&set=1] where source is "-", "_default",
    "@controls" or a dashboard url_path (device_api). The Round's choice is kept
    on its pairing entry so the phone app can see and change it: set=1 (picked
    on the Round) or no stored choice yet → store src; otherwise the stored one
    wins (the app changed it while the Round was away). The answer's `source`
    is what was used, so the Round can update its own setting."""
    auth = _auth(request)
    if isinstance(auth, Response):
        return auth
    state, token = auth
    from .ha_bridge import HAError
    q = request.query_params
    v2 = "src" in q
    if v2:
        src = q.get("src") or ""
        cfg = _pages_setting(state, token)
        stored = cfg.get("source")
        if valid := device_api.valid_source(src):
            if q.get("set") == "1" or not device_api.valid_source(stored):
                cfg = {**cfg, "source": src}
                state.pairing.set_device_setting(token, "round_pages", cfg)
        source = cfg.get("source") if device_api.valid_source(cfg.get("source")) else (src if valid else "-")
        _mark_round(state, token, round_controls=True)
    else:
        source = q.get("dashboard") or device_api.SOURCE_DEFAULT
    if source == device_api.SOURCE_NONE:
        return {"source": source, "dashboard": "", "pages": []}
    bridge = getattr(state, "ha_bridge", None)
    if bridge is None:
        return JSONResponse({"error": "Home Assistant is not configured"}, status_code=503)
    states = getattr(bridge, "states", {}) or {}
    try:
        boot = await bridge.bootstrap()
        reg_icons = {e.get("ei"): e.get("ic") for e in (boot.get("registry") or {}).get("entities", [])
                     if isinstance(e, dict) and e.get("ic")}
        if source == device_api.SOURCE_CONTROLS:
            pages = device_api.controls_to_pages(_pages_setting(state, token).get("controls") or [],
                                                 states, reg_icons)
            return {"source": source, "dashboard": "", "pages": pages}
        dashboard = None if source == device_api.SOURCE_DEFAULT else source
        lcfg = await bridge.send({"type": "lovelace/config", "url_path": dashboard})
    except HAError as e:
        return JSONResponse({"error": str(e)}, status_code=getattr(e, "status", 502))
    pages = device_api.lovelace_to_pages(lcfg if isinstance(lcfg, dict) else {}, states, reg_icons)
    return {"source": source, "dashboard": dashboard or "", "pages": pages}


# --- the phone app sets up each PAL Round's pages ----------------------------------------

def _is_round(pairing, token) -> bool:
    return bool(pairing.device_setting(token, "round")) or \
        (pairing.device_name(token) or "").startswith(ROUND_NAME_PREFIX)


def _listed_rounds(state) -> list[str]:
    """The Rounds to offer in the app, one per name (a re-paired Round leaves
    its old, never-used tokens behind): the online token, else one that has
    connected since this was added (most recently seen), else the newest."""
    pairing = state.pairing
    online = getattr(state, "satellite_ws", None) or {}
    best: dict[str, tuple] = {}
    for t in pairing.tokens():
        if not _is_round(pairing, t):
            continue
        name = pairing.device_name(t) or "PAL Round"
        rank = (t in online, bool(pairing.device_setting(t, "round")),
                int(pairing.device_setting(t, "round_seen") or 0),
                float(pairing.device_setting(t, "created_at") or 0))
        if name not in best or rank > best[name][0]:
            best[name] = (rank, t)
    return [best[n][1] for n in sorted(best)]


def _round_info(state, token) -> dict:
    pairing = state.pairing
    cfg = _pages_setting(state, token)
    return {
        "id": pairing.public_id(token),
        "name": pairing.device_name(token) or "PAL Round",
        "online": token in (getattr(state, "satellite_ws", None) or {}),
        "source": cfg.get("source") or "",
        "controls": cfg.get("controls") or [],
        "supports_controls": bool(pairing.device_setting(token, "round_controls")),
    }


@router.get("/api/satellite/rounds")
async def rounds_list(request: Request):
    """The paired PAL Rounds and what each shows, plus the HA dashboards and
    the entities that can be device controls (for the app's editor)."""
    from .routes_ha import _authorize
    auth = _authorize(request, "ha")
    if isinstance(auth, Response):
        return auth
    state, _token = auth
    rounds = [_round_info(state, t) for t in _listed_rounds(state)]
    bridge = getattr(state, "ha_bridge", None)
    dashboards, entities = [], []
    if bridge is not None:
        try:
            dashboards = await asyncio.wait_for(bridge.dashboards(), 8)
        except Exception:
            dashboards = []
        entities = device_api.controllable_entities(getattr(bridge, "states", {}) or {})
    return {"rounds": rounds, "dashboards": dashboards, "entities": entities,
            "max_controls": device_api.MAX_CONTROLS}


@router.put("/api/satellite/rounds/{rid}")
async def rounds_set(request: Request, rid: str):
    """Set what a PAL Round shows: {"source": "-"|"_default"|"@controls"|<url_path>,
    "controls": [{entity, name?}]} (either may be omitted). An online Round is
    told right away and reloads its pages."""
    from .routes_ha import _authorize
    auth = _authorize(request, "ha")
    if isinstance(auth, Response):
        return auth
    state, _token = auth
    pairing = state.pairing
    token = pairing.token_for_public_id(rid) if re.match(r"^[0-9a-f]{16}$", rid or "") else None
    if not token or not _is_round(pairing, token):
        return JSONResponse({"error": "no such PAL Round"}, status_code=404)
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be an object"}, status_code=400)
    cfg = dict(_pages_setting(state, token))
    if "controls" in body:
        try:
            cfg["controls"] = device_api.clean_controls(body["controls"])
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
    if "source" in body:
        if not device_api.valid_source(body["source"]):
            return JSONResponse({"error": "bad source"}, status_code=400)
        cfg["source"] = body["source"]
    pairing.set_device_setting(token, "round_pages", cfg)
    ws = (getattr(state, "satellite_ws", None) or {}).get(token)
    if ws is not None and cfg.get("source"):
        try:
            await ws.send_json({"type": "device_pages", "source": cfg["source"]})
        except Exception:
            pass
    log.info(f"{pairing.device_name(token)!r} pages → {cfg.get('source')} "
             f"({len(cfg.get('controls') or [])} controls)")
    return _round_info(state, token)


@router.get("/api/device/firmware/{model}.bin")
async def device_firmware(request: Request, model: str):
    auth = _auth(request)
    if isinstance(auth, Response):
        return auth
    if not firmware_info(model):
        return Response(status_code=404)
    return FileResponse(os.path.join(_firmware_dir(), model, "firmware.bin"),
                        media_type="application/octet-stream")


ROUND_NAME_PREFIX = "PAL Round"


@router.post("/api/satellite/ble_pair")
async def ble_pair(request: Request):
    """A paired phone (the Android app) asks every online PAL Round to open
    Bluetooth pairing for 2 minutes, so the phone can bond and relay the
    Round's traffic when it has no Wi-Fi. The Round then shows a passkey the
    user types into Android's pairing dialog. -> {"ok", "devices": N}."""
    from .main import _get_state
    from .pairing import extract_bearer
    state = _get_state(request.app)
    token = extract_bearer(request)
    if not (token and state.pairing and state.pairing.is_valid_token(token)):
        return Response(status_code=401)
    if not state.pairing.scope_allows(token, "ws_ui"):
        return Response(status_code=403)
    requester = state.pairing.device_name(token) or "a phone"
    sent = 0
    for tok, ws in list(state.satellite_ws.items()):
        name = state.pairing.device_name(tok) or ""
        if tok == token or not name.startswith(ROUND_NAME_PREFIX):
            continue
        try:
            await ws.send_json({"type": "ble_pair", "from": requester})
            sent += 1
        except Exception:
            pass
    log.info(f"ble_pair requested by {requester}: {sent} PAL Round(s)")
    return {"ok": True, "devices": sent}
