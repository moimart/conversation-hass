"""Routes for native satellites (PAL Round, firmware/pal-round). See
device_api.py for what each one pre-digests. All need a paired token whose
scope grants `device` (full tokens; watch → 403).

    GET /api/device/info                 colours, time zone, orb, firmware
    GET /api/device/orb?orb=&size=&fps=  orb manifest (renders .palm clips)
    GET /api/device/orb/{key}.palm       a rendered clip
    GET /api/device/pages?src=[&set=1]   an HA dashboard or device controls as pages
    GET /api/device/firmware/{model}.bin OTA image
    POST /api/device/cloud               the Round sets its cloud AI turns (round_cloud.py)
    GET /api/satellite/rounds            (phone app, `ha` scope) paired Rounds +
    PUT /api/satellite/rounds/{id}       what each shows (dashboard / a collection)
    POST/PUT/DELETE /api/satellite/round-collections[/{id}]  named sets of ≤3
                                         controls (round_collections.py)
    POST /api/satellite/ble_pair         a phone asks online PAL Rounds to open
                                         Bluetooth pairing (see BLE_LINK.md)
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from . import device_api
from .round_cloud import MAX_TURNS, clean_turns, turns_setting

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
        "cloud_turns": turns_setting(state.pairing, token),
        **_collections_payload(state, token),
    }


@router.post("/api/device/collection")
async def device_collection(request: Request):
    """The Round picks the collection it shows (the switch on its status page):
    {"collection": <id>}. It also switches the Round to device controls."""
    auth = _auth(request)
    if isinstance(auth, Response):
        return auth
    state, token = auth
    body = await _body_dict(request) or {}
    store = _store(state)
    coll = store.get(body.get("collection"))
    if coll is None:
        return JSONResponse({"error": "no such collection"}, status_code=400)
    cfg = {**_pages_setting(state, token), "source": device_api.SOURCE_CONTROLS,
           "collection": coll["id"]}
    cfg.pop("controls", None)
    state.pairing.set_device_setting(token, "round_pages", cfg)
    log.info(f"{state.pairing.device_name(token)!r} shows collection {coll['name']!r} (picked on the Round)")
    return {"source": cfg["source"], **_collections_payload(state, token)}


@router.post("/api/device/cloud")
async def device_cloud(request: Request):
    """The Round sets its own cloud AI turns (Settings → AI on the Round):
    {"cloud_turns": -1 | 0 | 1..MAX_TURNS} — same setting the phone app edits."""
    auth = _auth(request)
    if isinstance(auth, Response):
        return auth
    state, token = auth
    body = await _body_dict(request)
    try:
        n = clean_turns((body or {}).get("cloud_turns"))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    state.pairing.set_device_setting(token, "cloud_turns", n)
    log.info(f"{state.pairing.device_name(token)!r} cloud turns → {n} (set on the Round)")
    return {"cloud_turns": n}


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
            _store(state)
            pages = device_api.controls_to_pages(_round_controls(state, _pages_setting(state, token)),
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


def _store(state):
    """The shared collection library (round_collections). The first time it is
    created, each Round's own controls from before collections existed become
    a collection ("Home") that the Round then shows."""
    from .round_collections import CollectionStore
    store = getattr(state, "round_collections", None)
    if store is not None:
        return store
    store = CollectionStore()
    if not store.existed:
        pairing = getattr(state, "pairing", None)
        made: dict[str, str] = {}
        for t in (pairing.tokens() if pairing is not None and hasattr(pairing, "tokens") else []):
            cfg = _pages_setting(state, t)
            ctl = cfg.get("controls")
            if not ctl or cfg.get("collection"):
                continue
            key = json.dumps(ctl, sort_keys=True)
            try:
                if key not in made:
                    name = "Home" if not made else f"Home {len(made) + 1}"
                    made[key] = store.create(name, ctl)["id"]
            except ValueError:
                continue
            pairing.set_device_setting(t, "round_pages", {**cfg, "collection": made[key]})
        if not store.existed:
            store._save()
    state.round_collections = store
    return store


def _round_controls(state, cfg: dict) -> list[dict]:
    c = _store(state).get(cfg.get("collection"))
    return c["controls"] if c else (cfg.get("controls") or [])


def _collections_payload(state, token) -> dict:
    """The collection library (ids + names) and the one this Round shows, for
    the switch on the Round's status page."""
    store = _store(state)
    coll = store.get(_pages_setting(state, token).get("collection"))
    return {"collections": [{"id": c["id"], "name": c["name"]} for c in store.list()],
            "collection": coll["id"] if coll else ""}


async def _push_pages(state, token, cfg: dict) -> None:
    """Tell an online Round to reload its pages (it always refetches)."""
    ws = (getattr(state, "satellite_ws", None) or {}).get(token)
    if ws is not None and cfg.get("source"):
        try:
            await ws.send_json({"type": "device_pages", "source": cfg["source"],
                                **_collections_payload(state, token)})
        except Exception:
            pass


async def _push_collections(state) -> None:
    """The library changed (added, renamed, deleted): online Rounds update
    their collection switch."""
    pairing = getattr(state, "pairing", None)
    for t, ws in list((getattr(state, "satellite_ws", None) or {}).items()):
        if pairing is None or not _is_round(pairing, t):
            continue
        try:
            await ws.send_json({"type": "device_collections", **_collections_payload(state, t)})
        except Exception:
            pass


def _round_info(state, token) -> dict:
    pairing = state.pairing
    store = _store(state)          # first: it may migrate this Round's settings
    cfg = _pages_setting(state, token)
    coll = store.get(cfg.get("collection"))
    return {
        "id": pairing.public_id(token),
        "name": pairing.device_name(token) or "PAL Round",
        "online": token in (getattr(state, "satellite_ws", None) or {}),
        "source": cfg.get("source") or "",
        "collection": coll["id"] if coll else "",
        "controls": _round_controls(state, cfg),
        "supports_controls": bool(pairing.device_setting(token, "round_controls")),
        "cloud_turns": turns_setting(pairing, token),
    }


@router.get("/api/satellite/rounds")
async def rounds_list(request: Request):
    """The paired PAL Rounds and what each shows, the collection library, plus
    the HA dashboards and the entities that can be device controls (for the
    app's editor)."""
    from .round_collections import MAX_COLLECTIONS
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
    from .routes_http import _cloud_llm_available
    try:
        cloud_ok = _cloud_llm_available(state)
    except Exception:
        cloud_ok = False
    return {"rounds": rounds, "collections": _store(state).list(),
            "cloud": {"available": cloud_ok, "model": getattr(state, "cloud_llm_model", "") or "",
                      "max_turns": MAX_TURNS},
            "dashboards": dashboards, "entities": entities,
            "max_controls": device_api.MAX_CONTROLS, "max_collections": MAX_COLLECTIONS}


async def _body_dict(request):
    try:
        body = await request.json()
    except Exception:
        body = None
    return body if isinstance(body, dict) else None


@router.put("/api/satellite/rounds/{rid}")
async def rounds_set(request: Request, rid: str):
    """Set what a PAL Round shows: {"source": "-"|"_default"|"@controls"|<url_path>,
    "collection": <collection id>} (either may be omitted). An online Round is
    told right away and reloads its pages. App 1.7 sends "controls" instead of
    a collection: they replace the Round's current collection's controls (or
    become a new collection when it has none)."""
    from .routes_ha import _authorize
    auth = _authorize(request, "ha")
    if isinstance(auth, Response):
        return auth
    state, _token = auth
    pairing = state.pairing
    token = pairing.token_for_public_id(rid) if re.match(r"^[0-9a-f]{16}$", rid or "") else None
    if not token or not _is_round(pairing, token):
        return JSONResponse({"error": "no such PAL Round"}, status_code=404)
    body = await _body_dict(request)
    if body is None:
        return JSONResponse({"error": "body must be an object"}, status_code=400)
    store = _store(state)
    cfg = dict(_pages_setting(state, token))
    if "source" in body and not device_api.valid_source(body["source"]):
        return JSONResponse({"error": "bad source"}, status_code=400)
    if "cloud_turns" in body:
        try:
            pairing.set_device_setting(token, "cloud_turns", clean_turns(body["cloud_turns"]))
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        ws = (getattr(state, "satellite_ws", None) or {}).get(token)
        if ws is not None:
            try:
                await ws.send_json({"type": "device_cloud", "cloud_turns": turns_setting(pairing, token)})
            except Exception:
                pass
        if set(body) == {"cloud_turns"}:
            return _round_info(state, token)
    if body.get("collection"):
        if store.get(body["collection"]) is None:
            return JSONResponse({"error": "no such collection"}, status_code=400)
        cfg["collection"] = body["collection"]
    elif "controls" in body:
        try:
            if store.get(cfg.get("collection")):
                store.update(cfg["collection"], controls=body["controls"])
            else:
                names = {c["name"].lower() for c in store.list()}
                name = next(n for n in ["Home"] + [f"Home {i}" for i in range(2, 99)]
                            if n.lower() not in names)
                cfg["collection"] = store.create(name, body["controls"])["id"]
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        cfg.pop("controls", None)
    if "source" in body:
        cfg["source"] = body["source"]
    pairing.set_device_setting(token, "round_pages", cfg)
    await _push_pages(state, token, cfg)
    log.info(f"{pairing.device_name(token)!r} pages → {cfg.get('source')} "
             f"(collection {cfg.get('collection') or '-'})")
    return _round_info(state, token)


async def _reload_showing(state, cid: str, fallback: str | None = None) -> None:
    """Rounds showing collection `cid`: reload (it changed), or move them to
    `fallback` when it was deleted."""
    pairing = state.pairing
    for t in pairing.tokens():
        cfg = _pages_setting(state, t)
        if cfg.get("collection") != cid:
            continue
        if fallback is not None:
            cfg = {**cfg, "collection": fallback or None}
            if not cfg["collection"]:
                cfg.pop("collection")
            pairing.set_device_setting(t, "round_pages", cfg)
        if cfg.get("source") == device_api.SOURCE_CONTROLS:
            await _push_pages(state, t, cfg)


@router.post("/api/satellite/round-collections")
async def collection_create(request: Request):
    """New collection: {"name", "controls": [{entity, name?}]}."""
    from .routes_ha import _authorize
    auth = _authorize(request, "ha")
    if isinstance(auth, Response):
        return auth
    state, _token = auth
    body = await _body_dict(request)
    if body is None:
        return JSONResponse({"error": "body must be an object"}, status_code=400)
    try:
        out = _store(state).create(body.get("name"), body.get("controls") or [])
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    await _push_collections(state)
    return out


@router.put("/api/satellite/round-collections/{cid}")
async def collection_update(request: Request, cid: str):
    """Rename and/or change a collection's controls: {"name"?, "controls"?}.
    Online Rounds showing it reload."""
    from .round_collections import ID_RE
    from .routes_ha import _authorize
    auth = _authorize(request, "ha")
    if isinstance(auth, Response):
        return auth
    state, _token = auth
    store = _store(state)
    if not ID_RE.match(cid or "") or store.get(cid) is None:
        return JSONResponse({"error": "no such collection"}, status_code=404)
    body = await _body_dict(request)
    if body is None:
        return JSONResponse({"error": "body must be an object"}, status_code=400)
    try:
        out = store.update(cid, name=body.get("name"), controls=body.get("controls"))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    if "controls" in body:
        await _reload_showing(state, cid)
    if "name" in body:
        await _push_collections(state)
    return out


@router.delete("/api/satellite/round-collections/{cid}")
async def collection_delete(request: Request, cid: str):
    """Delete a collection; Rounds that showed it move to the first one left."""
    from .round_collections import ID_RE
    from .routes_ha import _authorize
    auth = _authorize(request, "ha")
    if isinstance(auth, Response):
        return auth
    state, _token = auth
    store = _store(state)
    if not ID_RE.match(cid or "") or not store.delete(cid):
        return JSONResponse({"error": "no such collection"}, status_code=404)
    left = store.list()
    await _reload_showing(state, cid, fallback=left[0]["id"] if left else "")
    await _push_collections(state)
    return {"ok": True, "collections": left}


# --- the agent switches collections (local tools + MCP) ------------------------------------

def describe_rounds(state) -> str:
    """Text for the list_round_collections tool."""
    store = _store(state)
    names = {}
    for e in device_api.controllable_entities(getattr(getattr(state, "ha_bridge", None), "states", {}) or {}):
        names[e["id"]] = e["name"]
    lines = []
    for t in _listed_rounds(state):
        info = _round_info(state, t)
        src = info["source"]
        coll = store.get(info["collection"])
        what = (f"collection '{coll['name']}'" if src == device_api.SOURCE_CONTROLS and coll
                else "device controls" if src == device_api.SOURCE_CONTROLS
                else "nothing" if src in ("", device_api.SOURCE_NONE)
                else "the default dashboard" if src == device_api.SOURCE_DEFAULT
                else f"dashboard {src}")
        lines.append(f"- {info['name']} ({'online' if info['online'] else 'offline'}) shows {what}")
    out = ["PAL Rounds:"] + (lines or ["(none paired)"]) + ["Collections:"]
    for c in store.list():
        ctl = ", ".join(c2.get("name") or names.get(c2["entity"], c2["entity"]) for c2 in c["controls"])
        out.append(f"- {c['name']}: {ctl or '(empty)'}")
    if not store.list():
        out.append("(none; they are made in the PAL app: Settings → PAL Round)")
    return "\n".join(out)


async def show_collection(state, collection: str, round_name: str = "") -> str:
    """Make Round(s) show a collection's controls. round_name empty = every Round."""
    store = _store(state)
    coll = store.find(collection)
    if coll is None:
        have = ", ".join(c["name"] for c in store.list()) or "none"
        return f"No collection called '{collection}'. Collections: {have}"
    tokens = _listed_rounds(state)
    q = " ".join((round_name or "").split()).lower()
    if q:
        tokens = [t for t in tokens if q in (state.pairing.device_name(t) or "").lower()]
        if not tokens:
            return f"No PAL Round matches '{round_name}'"
    if not tokens:
        return "No PAL Round is paired"
    done = []
    for t in tokens:
        cfg = {**_pages_setting(state, t), "source": device_api.SOURCE_CONTROLS,
               "collection": coll["id"]}
        cfg.pop("controls", None)
        state.pairing.set_device_setting(t, "round_pages", cfg)
        await _push_pages(state, t, cfg)
        online = t in (getattr(state, "satellite_ws", None) or {})
        done.append(f"{state.pairing.device_name(t) or 'PAL Round'}"
                    + ("" if online else " (offline; it switches when it reconnects)"))
    log.info(f"collection {coll['name']!r} → {done}")
    return f"Showing the {coll['name']} controls on " + ", ".join(done)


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
    user types into Android's pairing dialog. Body {"skip": [Round names]} leaves
    out the Rounds this phone has already paired. -> {"ok", "devices": N}."""
    from .main import _get_state
    from .pairing import extract_bearer
    state = _get_state(request.app)
    token = extract_bearer(request)
    if not (token and state.pairing and state.pairing.is_valid_token(token)):
        return Response(status_code=401)
    if not state.pairing.scope_allows(token, "ws_ui"):
        return Response(status_code=403)
    requester = state.pairing.device_name(token) or "a phone"
    # {"skip": [names]}: Rounds this phone already relays for. They'd only open a
    # pointless window (and restart when it closes), so they're left alone.
    try:
        body = await request.json()
    except Exception:
        body = None
    skip = body.get("skip") if isinstance(body, dict) else None
    skip = {str(n).strip().lower() for n in skip[:20]} if isinstance(skip, list) else set()
    sent = 0
    for tok, ws in list(state.satellite_ws.items()):
        name = state.pairing.device_name(tok) or ""
        if tok == token or not name.startswith(ROUND_NAME_PREFIX) or name.strip().lower() in skip:
            continue
        try:
            await ws.send_json({"type": "ble_pair", "from": requester})
            sent += 1
        except Exception:
            pass
    log.info(f"ble_pair requested by {requester}: {sent} PAL Round(s)")
    return {"ok": True, "devices": sent}
