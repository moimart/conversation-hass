"""The agent settings page: /agent (LAN website; the app opens it too).

Shows the Hermes agent's state (on/offline, local model + context, cloud model,
how to pick local or cloud by voice) and manages the MCP servers Hermes uses.
PAL's own tools ("pal") are always there; other servers are URL-based MCP
servers (Streamable HTTP or SSE) with optional headers (API keys — never sent
back to the page) and tool include/exclude lists. Saving re-renders Hermes'
config and restarts it.

Auth follows the rest of PAL: a token (Bearer, or ?token= for the page itself)
must be a valid full-scope pairing token; without one the request is allowed
on the trusted LAN unless HAL_REQUIRE_TOKEN is set. Through the gateway every
route needs a token.

    GET    /agent
    GET    /api/agent/status
    GET    /api/agent/servers
    POST   /api/agent/servers                 {name, url, transport, headers, include, exclude, enabled}
    PUT    /api/agent/servers/{name}          (same body; empty header value = keep the stored one)
    DELETE /api/agent/servers/{name}
    POST   /api/agent/servers/test            {url, transport, headers[, name]}

The same page carries PAL's other settings that HA and the apps don't show
(settings.py): listening & replies, persona, phone calls, kiosk.

    GET    /settings                          (same page)
    GET    /api/settings                      {schema, values, voices, phone, persona}
    PUT    /api/settings                      {key: value, ...}  all-or-nothing
    PUT    /api/settings/persona              {text}
    DELETE /api/settings/persona              back to the original
    POST   /api/settings/kiosk/reload         reload the hub screen
"""
from __future__ import annotations

import html
import logging
import os
import re

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse

from . import hermes_agent as ha

log = logging.getLogger("hal.agent_page")
router = APIRouter()

_PAGE = os.path.join(os.path.dirname(__file__), "agent_page.html")
_THEME_RE = re.compile(r"^[a-z0-9_-]{1,40}$")


def _err(status: int, message: str) -> Response:
    return JSONResponse({"error": message}, status_code=status)


def _token(request: Request) -> str | None:
    from .pairing import extract_bearer
    return extract_bearer(request) or request.query_params.get("token") or None


def _authorize(request: Request):
    from .main import _get_state
    from .pairing import require_token_enabled
    state = _get_state(request.app)
    token = _token(request)
    pairing = state.pairing
    if token:
        if not (pairing and pairing.is_valid_token(token)):
            return _err(401, "unauthorized")
        if not pairing.scope_allows(token, "agent"):
            return _err(403, "forbidden_scope")
    elif require_token_enabled():
        return _err(401, "unauthorized")
    return state


def _theme(state, request: Request) -> str:
    want = request.query_params.get("theme", "")
    names = set()
    try:
        names = {t.name for t in state.themes.themes}
    except Exception:
        pass
    if want and _THEME_RE.match(want) and (not names or want in names):
        return want
    return getattr(state, "current_theme", "") or "dark"


@router.get("/agent")
@router.get("/settings")
async def agent_page(request: Request):
    state = _authorize(request)
    if isinstance(state, Response):
        return HTMLResponse("<h1>Not allowed</h1>", status_code=state.status_code)
    with open(_PAGE, encoding="utf-8") as f:
        page = f.read()
    theme = html.escape(_theme(state, request))
    page = page.replace("{{THEME}}", theme)
    return HTMLResponse(page, headers={"Cache-Control": "no-store",
                                       "Referrer-Policy": "no-referrer"})


async def _status(state) -> dict:
    from .agent_llm import _local_context, _vllm_model
    conv = state.conversation
    client = getattr(conv, "hermes", None) if conv is not None else None
    healthy = False
    if client is not None:
        healthy = await client.healthy()
    elif ha.hermes_url() and ha.api_key():
        probe = ha.client_from_env()
        try:
            healthy = await probe.healthy()
        finally:
            await probe.close()
    return {
        "hermes": {"configured": bool(ha.hermes_url() and ha.api_key()),
                   "enabled": client is not None, "online": healthy},
        "local": {"model": _vllm_model(state), "context": await _local_context(state),
                  "backend": getattr(conv, "llm_backend", "") if conv is not None else ""},
        "cloud": {"model": getattr(state, "cloud_llm_model", "") or "",
                  "override": bool(conv is not None and conv.cloud_llm is not None
                                   and conv.cloud_llm_model)},
    }


@router.get("/api/agent/status")
async def agent_status(request: Request):
    state = _authorize(request)
    if isinstance(state, Response):
        return state
    return {**await _status(state), "servers": _servers_payload()}


def _servers_payload() -> list[dict]:
    pal = {"name": ha.PAL_SERVER, "url": "PAL's tools: Home Assistant, web search, timers, cameras, …",
           "transport": "sse", "enabled": True, "builtin": True, "headers": {},
           "header_names": [], "include": [], "exclude": []}
    return [pal] + [ha.public_server(s) for s in ha.load_servers()]


@router.get("/api/agent/servers")
async def list_servers(request: Request):
    state = _authorize(request)
    if isinstance(state, Response):
        return state
    return {"servers": _servers_payload()}


async def _body(request: Request) -> dict:
    try:
        data = await request.json()
    except Exception:
        raise ha.ServerError("invalid JSON")
    if not isinstance(data, dict):
        raise ha.ServerError("body must be an object")
    return data


async def _apply(state=None) -> dict:
    """Re-render Hermes' config, follow the change in PAL's relay, restart Hermes."""
    relay = getattr(state, "ext_mcp", None)
    if relay is not None:
        try:
            await relay.sync(ha.load_servers())
        except Exception as e:
            log.warning(f"MCP relay sync: {e}")
    try:
        ha.write_config()
    except Exception as e:
        log.error(f"Hermes config write failed: {e}")
        return {"applied": False, "error": f"config not written: {e}"}
    err = await ha.restart_hermes()
    if err:
        log.warning(f"Hermes restart: {err}")
    return {"applied": not err, "error": err}


@router.post("/api/agent/servers")
async def create_server(request: Request):
    state = _authorize(request)
    if isinstance(state, Response):
        return state
    try:
        new = ha.clean_server(await _body(request))
    except ha.ServerError as e:
        return _err(400, str(e))
    servers = ha.load_servers()
    if any(s["name"] == new["name"] for s in servers):
        return _err(409, f"a server named {new['name']!r} already exists")
    if len(servers) >= ha.MAX_SERVERS:
        return _err(400, f"at most {ha.MAX_SERVERS} servers")
    servers.append(new)
    ha.save_servers(servers)
    log.info(f"agent: MCP server {new['name']!r} added ({new['url']})")
    return {"server": ha.public_server(new), **await _apply(state)}


@router.put("/api/agent/servers/{name}")
async def update_server(name: str, request: Request):
    state = _authorize(request)
    if isinstance(state, Response):
        return state
    servers = ha.load_servers()
    old = next((s for s in servers if s["name"] == name), None)
    if old is None:
        return _err(404, "no such server")
    try:
        raw = await _body(request)
        raw["headers"] = ha.merge_headers(raw.get("headers") or {}, old)
        new = ha.clean_server(raw)
    except ha.ServerError as e:
        return _err(400, str(e))
    if new["name"] != name and any(s["name"] == new["name"] for s in servers):
        return _err(409, f"a server named {new['name']!r} already exists")
    servers = [new if s["name"] == name else s for s in servers]
    ha.save_servers(servers)
    log.info(f"agent: MCP server {name!r} updated")
    return {"server": ha.public_server(new), **await _apply(state)}


@router.delete("/api/agent/servers/{name}")
async def delete_server(name: str, request: Request):
    state = _authorize(request)
    if isinstance(state, Response):
        return state
    servers = ha.load_servers()
    if not any(s["name"] == name for s in servers):
        return _err(404, "no such server")
    ha.save_servers([s for s in servers if s["name"] != name])
    log.info(f"agent: MCP server {name!r} removed")
    return {"deleted": name, **await _apply(state)}


@router.post("/api/agent/servers/test")
async def test_server(request: Request):
    state = _authorize(request)
    if isinstance(state, Response):
        return state
    try:
        raw = await _body(request)
        name = str(raw.get("name") or "")
        if name == ha.PAL_SERVER:
            url, transport = f"http://127.0.0.1:{os.environ.get('PORT', '8765')}/agent-mcp/mcp", "http"
            headers = {"Authorization": f"Bearer {ha.api_key()}"}
        else:
            old = next((s for s in ha.load_servers() if s["name"] == name), None) if name else None
            raw["headers"] = ha.merge_headers(raw.get("headers") or {}, old)
            raw.setdefault("name", "probe")
            if raw["name"] in ("", ha.PAL_SERVER):
                raw["name"] = "probe"
            s = ha.clean_server(raw)
            url, transport, headers = s["url"], s["transport"], s["headers"]
    except ha.ServerError as e:
        return _err(400, str(e))
    return await ha.probe_mcp(url, transport, headers)


# --- PAL settings (settings.py) ----------------------------------------------

def _theme_choices(state) -> list[dict]:
    registry = getattr(state, "themes", None)
    try:
        themes = sorted(registry.themes, key=lambda t: t.display_name.lower()) if registry else []
    except Exception:
        themes = []
    return [{"name": t.name, "label": t.display_name or t.name} for t in themes]


def _settings_payload(state) -> dict:
    from . import settings as st
    persona, edited = st.load_persona(state)
    return {
        "schema": st.schema(),
        "values": st.values(state.runtime_config),
        "voices": list(getattr(state, "voice_options", None) or []),
        "themes": _theme_choices(state),
        "phone": {"line_password": bool(os.environ.get("PAL_PHONE_KEY", "").strip())},
        "persona": {"text": persona, "edited": edited, "max": st.PERSONA_MAX},
        "kiosk": {"connected": getattr(state, "audio_websocket", None) is not None},
        "kiosks": state.kiosks.summary() if getattr(state, "kiosks", None) is not None else [],
    }


@router.get("/api/settings")
async def get_settings(request: Request):
    state = _authorize(request)
    if isinstance(state, Response):
        return state
    if state.runtime_config is None:
        return _err(503, "settings are not available yet")
    from .calendar_ha import writable_calendars
    out = _settings_payload(state)
    try:
        out["calendars"] = await writable_calendars()
    except Exception:
        out["calendars"] = []
    return out


@router.put("/api/settings")
async def put_settings(request: Request):
    from . import settings as st
    state = _authorize(request)
    if isinstance(state, Response):
        return state
    if state.runtime_config is None:
        return _err(503, "settings are not available yet")
    body = await _body(request)
    if isinstance(body, dict) and "people_private_local" in body:
        ppl = getattr(state, "people", None)
        token = _token(request)
        me = ppl.person_for(state.pairing.public_id(token)) if (ppl and token and state.pairing) else None
        if ppl is not None and not (ppl.setup_open() or ppl.is_admin(me)):
            return _err(403, "Only an admin can change that.")
    try:
        values = await st.update(state, body)
    except (st.SettingError, ha.ServerError) as e:
        return _err(400, str(e))
    return {"values": values}


@router.put("/api/settings/persona")
async def put_persona(request: Request):
    from . import settings as st
    state = _authorize(request)
    if isinstance(state, Response):
        return state
    try:
        text = st.save_persona(state, (await _body(request)).get("text"))
    except (st.SettingError, ha.ServerError) as e:
        return _err(400, str(e))
    return {"text": text, "edited": True}


@router.delete("/api/settings/persona")
async def delete_persona(request: Request):
    from . import settings as st
    state = _authorize(request)
    if isinstance(state, Response):
        return state
    return {"text": st.reset_persona(state), "edited": False}


@router.post("/api/settings/kiosk/reload")
async def reload_kiosk(request: Request):
    from .main import _push_to_rpi
    state = _authorize(request)
    if isinstance(state, Response):
        return state
    if not await _push_to_rpi(state, {"type": "kiosk_reload"}):
        return _err(503, "the hub screen isn't connected")
    log.info("settings: hub screen reload requested")
    return {"ok": True}


@router.post("/api/kiosks/{kid}/reload")
async def reload_extra_kiosk(kid: str, request: Request):
    from . import kiosks
    state = _authorize(request)
    if isinstance(state, Response):
        return state
    k = state.kiosks.get(kid) if state.kiosks is not None else None
    if k is None:
        return _err(404, "no such kiosk")
    if not await kiosks.send(state, kid, {"type": "kiosk_reload"}):
        return _err(503, f"{k.name} isn't connected")
    return {"ok": True}


@router.delete("/api/kiosks/{kid}")
async def forget_kiosk(kid: str, request: Request):
    """Forget an extra kiosk (and its HA device). A kiosk that's still running
    comes back the next time it connects."""
    from . import kiosks
    state = _authorize(request)
    if isinstance(state, Response):
        return state
    if not await kiosks.forget(state, kid):
        return _err(404, "no such kiosk")
    log.info(f"settings: kiosk {kid} forgotten")
    return {"kiosks": state.kiosks.summary()}
