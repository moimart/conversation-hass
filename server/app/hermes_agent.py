"""PAL's agent: every turn runs on the Hermes agent (NousResearch hermes-agent).

    voice / app / Round ──► PAL (STT, persona, memory recall, local-or-cloud)
                              │  POST /v1/chat/completions  model=pal-local | pal-cloud | cloud:<p>/<m>
                              ▼
                          Hermes (pal-hermes container, :8642) ── tools ──► MCP servers
                              │                                              (PAL's own tools first)
                              ▼
                          PAL /api/agent-llm/v1  ──►  vLLM (Qwen4)  |  cloud provider

PAL keeps deciding WHERE a turn runs (the global Cloud Override switch, a
Round's cloud turns, a spoken "ask the cloud" — see engine_choice.py) and tells
Hermes by model name; Hermes runs the agent loop on that model. Hermes reaches
the models only through PAL's /api/agent-llm proxy (agent_llm.py), so cloud
keys stay in cloud_providers.json and the HA "Cloud Model" select still picks
the cloud model.

Hermes' config lives in server/runtime/hermes/ (its /opt/data). PAL renders
config.yaml from:
  * the fixed part below (provider = PAL's proxy, API server on, Hermes' own
    memory off — PAL has shodh — and the built-in shell/file/browser toolsets
    off: a voice assistant must not run shell commands on the server), and
  * the MCP servers in runtime/hermes_mcp.json, edited on the /agent page.
PAL's own tools ("pal": everything PAL's own loop offers — Home Assistant, web
search, PAL's local tools — served by agent_mcp.py) are always first and can't
be removed.

A config change restarts Hermes through pal-llm-control (it owns the
container engine socket).
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass

import httpx

log = logging.getLogger("hal.hermes")

PAL_SERVER = "pal"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
URL_RE = re.compile(r"^https?://[^\s]+$")
TRANSPORTS = ("http", "sse")
AUTH_MODES = ("headers", "oauth")          # oauth = sign in at the service (mcp_oauth_client.py)
MAX_SERVERS = 30

# Hermes' built-in toolsets PAL turns off for its API-server agent. Everything
# that touches the server's shell, files, browser or code runner is out; the
# agent's tools come from MCP servers.
DISABLED_TOOLSETS = ("terminal", "file", "browser", "code_execution", "computer_use",
                     "memory", "skills", "delegation", "cronjob", "kanban", "todo",
                     "image_gen", "tts", "vision", "session_search", "clarify", "web",
                     "search", "x_search", "video", "video_gen", "connections")


def runtime_dir() -> str:
    return os.environ.get("HAL_RUNTIME_DIR", "/app/runtime")


def hermes_home() -> str:
    return os.environ.get("HERMES_HOME_DIR", os.path.join(runtime_dir(), "hermes"))


def servers_path() -> str:
    return os.path.join(runtime_dir(), "hermes_mcp.json")


def hermes_url() -> str:
    return os.environ.get("HERMES_URL", "").strip().rstrip("/")


def api_key() -> str:
    return os.environ.get("HERMES_API_KEY", "").strip()


def pal_base_for_hermes() -> str:
    """How Hermes reaches PAL (compose network)."""
    return os.environ.get("HERMES_PAL_URL", "http://ai-server:8765").rstrip("/")


# --- MCP server list (runtime/hermes_mcp.json) --------------------------------

class ServerError(ValueError):
    pass


def clean_server(raw: dict) -> dict:
    """Validate one user MCP server: {name, url, transport, enabled, headers,
    include, exclude}. URL servers only — a command (stdio) server would run a
    program inside the agent's container, which the page does not offer."""
    if not isinstance(raw, dict):
        raise ServerError("server must be an object")
    name = str(raw.get("name", "")).strip().lower()
    if not NAME_RE.match(name):
        raise ServerError("name: lowercase letters, digits, - or _ (max 32)")
    if name == PAL_SERVER:
        raise ServerError("'pal' is PAL's own tools and can't be changed")
    if name in ("browser", "pal_browser"):
        raise ServerError(f"'{name}' is taken by PAL's own browser; pick another name")
    url = str(raw.get("url", "")).strip()
    if not URL_RE.match(url) or len(url) > 500:
        raise ServerError("url must be an http(s) URL")
    transport = str(raw.get("transport", "http") or "http").strip().lower()
    if transport not in TRANSPORTS:
        raise ServerError("transport must be http or sse")
    headers = raw.get("headers") or {}
    if not isinstance(headers, dict) or len(headers) > 10:
        raise ServerError("headers must be an object (max 10)")
    clean_headers = {}
    for k, v in headers.items():
        k, v = str(k).strip(), str(v)
        if not re.match(r"^[A-Za-z0-9-]{1,64}$", k) or len(v) > 2000 or "\n" in v:
            raise ServerError(f"bad header {k!r}")
        clean_headers[k] = v

    def _globs(key):
        v = raw.get(key) or []
        if isinstance(v, str):
            v = [s for s in re.split(r"[,\s]+", v) if s]
        if not isinstance(v, list) or len(v) > 100:
            raise ServerError(f"{key} must be a list of tool names")
        out = [str(s).strip() for s in v if str(s).strip()]
        if any(not re.match(r"^[A-Za-z0-9_.*?-]{1,100}$", s) for s in out):
            raise ServerError(f"{key}: tool names / globs only")
        return out

    auth = str(raw.get("auth") or "headers").strip().lower()
    if auth not in AUTH_MODES:
        raise ServerError("auth must be headers or oauth")
    return {"name": name, "url": url, "transport": transport, "auth": auth,
            "enabled": bool(raw.get("enabled", True)), "headers": clean_headers,
            "include": _globs("include"), "exclude": _globs("exclude")}


def load_servers(path: str | None = None) -> list[dict]:
    try:
        with open(path or servers_path()) as f:
            data = json.load(f)
        out = []
        for s in data.get("servers", []):
            try:
                out.append(clean_server(s))
            except ServerError as e:
                log.warning(f"hermes_mcp.json: skipping a server ({e})")
        return out
    except FileNotFoundError:
        return []
    except Exception as e:
        log.warning(f"hermes_mcp.json unreadable: {e}")
        return []


def save_servers(servers: list[dict], path: str | None = None) -> None:
    path = path or servers_path()
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"servers": servers}, f, indent=2)
    os.chmod(tmp, 0o600)       # headers may carry API keys
    os.replace(tmp, path)


def public_server(s: dict) -> dict:
    """A server for the page: header VALUES are never sent back."""
    out = {**s, "headers": {k: "" for k in s.get("headers", {})},
           "header_names": sorted(s.get("headers", {}))}
    if s.get("auth") == "oauth":
        from . import mcp_oauth_client
        out["oauth"] = mcp_oauth_client.get().status(s["name"])
    return out


def merge_headers(new: dict, old: dict | None) -> dict:
    """The page sends back a header with an empty value to mean "keep it"."""
    out = {}
    for k, v in (new or {}).items():
        out[k] = v if v != "" else (old or {}).get("headers", {}).get(k, "")
    return {k: v for k, v in out.items() if v != ""}


# --- config.yaml rendering ------------------------------------------------------

def render_config(servers: list[dict], *, pal_base: str, key: str,
                  context_length: int = 0) -> dict:
    """Hermes' config.yaml as a dict (pure; unit-tested)."""
    proxy = f"{pal_base}/api/agent-llm/v1"
    model: dict = {"default": "pal-local", "provider": "custom", "base_url": proxy,
                   "api_key": key}
    if context_length:
        model["context_length"] = int(context_length)
    # PAL's tools = everything PAL's own loop offers (HA, web search, PAL's
    # local tools), served by agent_mcp.py.
    mcp: dict = {PAL_SERVER: {"url": f"{pal_base}/agent-mcp/mcp", "timeout": 120,
                              "headers": {"Authorization": f"Bearer {key}"}}}
    for s in servers:
        if not s.get("enabled", True):
            continue
        # PAL relays it (ext_mcp.py): Hermes talks to PAL, PAL to the server,
        # so its pictures reach the web chat and its secrets stay with PAL.
        entry: dict = {"url": f"{pal_base}/agent-mcp/ext/{s['name']}/mcp", "timeout": 120,
                       "headers": {"Authorization": f"Bearer {key}"}}
        tools = {}
        if s.get("include"):
            tools["include"] = list(s["include"])
        if s.get("exclude"):
            tools["exclude"] = list(s["exclude"])
        if tools:
            entry["tools"] = tools
        mcp[s["name"]] = entry
    return {
        "model": model,
        # A failed cloud turn finishes on the local model (Hermes switches at
        # most once per turn and goes back to the request's model next turn).
        "fallback_providers": [{"provider": "custom", "model": "pal-local",
                                "base_url": proxy, "api_key": key}],
        "platforms": {"api_server": {"enabled": True, "extra": {
            "key": key, "host": "0.0.0.0", "port": 8642,
            "direct_model_requests": True,
            "tool_progress_events": False,
        }}},
        "agent": {"disabled_toolsets": list(DISABLED_TOOLSETS), "max_turns": 25},
        "memory": {"memory_enabled": False, "user_profile_enabled": False},
        "skills": {"creation_nudge_interval": 0},
        # Every tool stays in the model's tool list (no tool_search detour: a
        # voice turn can't afford the extra round trip); no third-party
        # connectors, no remote model-catalog fetches.
        "tools": {"tool_search": {"enabled": "off"}, "connectors": {"enabled": False}},
        "model_catalog": {"enabled": False},
        "mcp_servers": mcp,
    }


SOUL = """You are the reasoning and tool-using engine behind PAL, a voice home assistant.
Every request carries PAL's own system message with its persona, the current
time and what it remembers: follow it exactly, including its name and voice.
Never call yourself Hermes and never mention the engine behind you.
Answers are usually spoken aloud: keep them short and natural, no markdown,
no lists unless asked, no emoji. Use the tools when an action or live
information is needed; never claim you did something you did not do.
"""


def write_config(servers: list[dict] | None = None, *, home: str | None = None) -> str:
    """Render and write config.yaml + SOUL.md into Hermes' home. Returns the
    config path. Keeps whatever else Hermes stores there."""
    import yaml
    home = home or hermes_home()
    os.makedirs(home, exist_ok=True)
    from .pal_browser import spec as browser_spec
    servers = load_servers() if servers is None else servers
    from .pal_browser import NAME as BROWSER
    if browser_spec() and not any(s["name"] == BROWSER for s in servers):
        servers = servers + [browser_spec()]          # PAL's own browser, relayed too
    cfg = render_config(servers,
                        pal_base=pal_base_for_hermes(), key=api_key(),
                        context_length=int(os.environ.get("HERMES_CONTEXT_LENGTH", "0") or 0))
    path = os.path.join(home, "config.yaml")
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write("# Written by PAL (server/app/hermes_agent.py) — edits are overwritten.\n"
                "# MCP servers: the /agent page (runtime/hermes_mcp.json).\n")
        yaml.safe_dump(cfg, f, sort_keys=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    soul = os.path.join(home, "SOUL.md")
    try:
        with open(soul) as f:
            current = f.read()
    except FileNotFoundError:
        current = ""
    if current != SOUL:
        with open(soul, "w") as f:
            f.write(SOUL)
    return path


async def restart_hermes() -> str:
    """Ask pal-llm-control to restart the Hermes container (new config).
    Returns "" on success, else a short error."""
    url = os.environ.get("LLM_CONTROL_URL", "").strip().rstrip("/")
    if not url:
        return "no LLM_CONTROL_URL: restart the pal-hermes container by hand"
    try:
        async with httpx.AsyncClient(timeout=90.0) as c:
            r = await c.post(f"{url}/hermes/restart")
            data = r.json()
            return "" if r.status_code == 200 and data.get("ok") else str(data.get("error") or r.status_code)
    except Exception as e:
        return f"{type(e).__name__}: {e}"


async def probe_mcp(url: str, transport: str, headers: dict | None = None,
                    timeout: float = 10.0) -> dict:
    """Connect to an MCP server the way Hermes will and list its tools:
    {ok, tools:[names], error}."""
    try:
        import asyncio
        from mcp import ClientSession
        if transport == "sse":
            from mcp.client.sse import sse_client as connect
            ctx = connect(url, headers=headers or None)
        else:
            from mcp.client.streamable_http import streamablehttp_client as connect
            ctx = connect(url, headers=headers or None)

        async def run():
            async with ctx as streams:
                read, write = streams[0], streams[1]
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    res = await session.list_tools()
                    return sorted(t.name for t in res.tools)

        tools = await asyncio.wait_for(run(), timeout)
        return {"ok": True, "tools": tools, "error": ""}
    except Exception as e:
        msg = str(e) or type(e).__name__
        if hasattr(e, "exceptions") and e.exceptions:        # ExceptionGroup from anyio
            msg = str(e.exceptions[0]) or type(e.exceptions[0]).__name__
        return {"ok": False, "tools": [], "error": msg[:300]}


# --- the client PAL's turns use ---------------------------------------------------

# A picture pasted into the reply as text: markdown image with a data: URL, or a
# bare data: URL. Tools' pictures are already shown in the chat (agent_mcp.py),
# and spoken replies would read the base64 out.
_MD_DATA_IMAGE = re.compile(r"!\[[^\]]*\]\(\s*data:[^)]*\)", re.I)
_BARE_DATA_URL = re.compile(r"data:[a-z]+/[a-z0-9.+-]+;base64,[A-Za-z0-9+/=]{40,}", re.I)


def strip_inline_images(text: str) -> str:
    text = _MD_DATA_IMAGE.sub("", text or "")
    text = _BARE_DATA_URL.sub("", text)
    return _undouble(re.sub(r"\n{3,}", "\n\n", text).strip())


def _undouble(text: str) -> str:
    """The agent sometimes returns its answer twice in a row; keep one."""
    lines = text.split("\n")
    n = len(lines)
    if n >= 2 and n % 2 == 0 and lines[:n // 2] == lines[n // 2:]:
        return "\n".join(lines[:n // 2]).strip()
    blocks = [b for b in text.split("\n\n")]
    m = len(blocks)
    if m >= 2 and m % 2 == 0 and blocks[:m // 2] == blocks[m // 2:]:
        return "\n\n".join(blocks[:m // 2]).strip()
    return text


@dataclass
class HermesReply:
    text: str
    model: str
    elapsed_s: float
    usage: dict


class HermesClient:
    def __init__(self, base_url: str, key: str, http: httpx.AsyncClient | None = None):
        self.base_url = base_url.rstrip("/")
        self.key = key
        self._http = http or httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=5.0))

    async def chat(self, messages: list[dict], model: str, *,
                   session_key: str = "") -> HermesReply:
        """One agent turn (Hermes runs its whole tool loop). `messages` is the
        full context PAL keeps (system + history + this turn); stateless on the
        Hermes side."""
        headers = {"Authorization": f"Bearer {self.key}"}
        if session_key:
            headers["X-Hermes-Session-Key"] = session_key[:256]
        t0 = time.monotonic()
        r = await self._http.post(f"{self.base_url}/v1/chat/completions", headers=headers,
                                  json={"model": model, "messages": messages, "stream": False})
        if r.status_code >= 400:
            raise RuntimeError(f"Hermes {r.status_code}: {r.text[:200]}")
        data = r.json()
        msg = ((data.get("choices") or [{}])[0].get("message") or {})
        return HermesReply(text=strip_inline_images(msg.get("content") or ""),
                           model=str(data.get("model") or model),
                           elapsed_s=time.monotonic() - t0,
                           usage=data.get("usage") or {})

    async def healthy(self) -> bool:
        try:
            r = await self._http.get(f"{self.base_url}/health", timeout=3.0)
            return r.status_code == 200
        except Exception:
            return False

    async def close(self) -> None:
        await self._http.aclose()


def client_from_env() -> HermesClient | None:
    url, key = hermes_url(), api_key()
    if not url or not key:
        return None
    return HermesClient(url, key)
