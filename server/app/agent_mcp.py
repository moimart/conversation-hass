"""PAL's tools for its Hermes agent: one MCP endpoint, /agent-mcp/mcp.

It serves exactly the tools PAL's own tool loop offers the model — the MCP
servers in server/mcp_servers.json (Home Assistant, web search, …) plus PAL's
local tools — by proxying PAL's MCP client. So Hermes needs none of their
secrets or runtimes (stdio servers keep running inside PAL), every tool call
still goes through PAL's single dispatch point (the intent guard sees it), and
the LLM-hidden tools stay hidden.

Streamable HTTP, stateless, JSON responses. Auth: Bearer HERMES_API_KEY — the
endpoint is on the LAN port but never proxied by the gateway; without the key
configured it is not mounted.
"""
from __future__ import annotations

import hmac
import json
import re
import logging

log = logging.getLogger("hal.agent_mcp")

PATH = "/agent-mcp"


def _tools(state) -> list[dict]:
    conv = getattr(state, "conversation", None)
    client = getattr(conv, "mcp", None) if conv is not None else None
    if client is None:
        return []
    try:
        return list(client.tools_for_llm or [])
    except Exception as e:
        log.warning(f"tool list unavailable: {e}")
        return []


def tool_defs(state) -> list[dict]:
    """[{name, description, inputSchema}] from PAL's OpenAI-shaped tool list (pure)."""
    out, seen = [], set()
    for t in _tools(state):
        fn = t.get("function") or {}
        name = fn.get("name")
        if not name or name in seen:
            continue
        seen.add(name)
        schema = fn.get("parameters") or {"type": "object", "properties": {}}
        out.append({"name": name, "description": fn.get("description") or "",
                    "inputSchema": schema})
    return out


def build_server(state):
    import mcp.types as types
    from mcp.server.lowlevel import Server

    server = Server("pal")

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        ext = _ext_name(server)
        if ext is not None:
            return await _ext_tools(state, ext)
        return [types.Tool(**d) for d in tool_defs(state)]

    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict) -> list:
        from .action_check import record_tool_call
        record_tool_call()   # lets PAL tell a real action from a claimed one
        ext = _ext_name(server)
        if ext is not None:
            return await _ext_call(state, ext, name, arguments or {})
        conv = state.conversation
        if conv is None or conv.mcp is None:
            raise RuntimeError("PAL's tools are not ready")
        # Who is asking: the one turn in flight (Hermes' calls carry nothing
        # that ties them to a turn; with two turns at once, the household).
        from . import people
        people.current.set(people.turn_caller())
        log.info(f"[agent-mcp] {name}({json.dumps(arguments or {})[:200]})")
        if getattr(state, "webchat_sink", None) is not None and _IMAGE_TOOL.search(name):
            text = await _images_to_chat(state, conv, name, arguments or {})
            if text is not None:
                return [types.TextContent(type="text", text=text)]
        result = await conv.mcp.call_tool(name, arguments or {})
        sink = getattr(state, "webchat_sink", None)
        if sink is not None:
            try:
                sink.note_tool(name, arguments or {}, result if isinstance(result, str) else str(result))
            except Exception as e:
                log.debug(f"[agent-mcp] entity note failed: {e}")
        return [types.TextContent(type="text", text=result if isinstance(result, str) else str(result))]

    return server


# ---- user MCP servers, relayed (ext_mcp.py) ---------------------------------------

_EXT_PATH = re.compile(r"/agent-mcp/ext/([a-z0-9_-]{1,32})/mcp/?$")


def _ext_name(server) -> str | None:
    """The user server a request is for (/agent-mcp/ext/<name>/mcp), else None."""
    try:
        req = server.request_context.request
    except LookupError:
        return None
    path = getattr(getattr(req, "url", None), "path", "") or ""
    m = _EXT_PATH.search(path)
    return m.group(1) if m else None


async def _ext_client(state, ext: str):
    relay = getattr(state, "ext_mcp", None)
    c = await relay.client(ext) if relay is not None else None
    if c is None:
        raise RuntimeError(f"the MCP server {ext!r} is not reachable right now")
    return c


async def _ext_tools(state, ext: str) -> list:
    import mcp.types as types
    from . import pal_browser
    c = await _ext_client(state, ext)
    out = []
    for t in c._tools:
        desc = t.get("description") or ""
        name = t["name"]
        if ext == pal_browser.NAME:
            if name in pal_browser.EXCLUDED:
                continue
            if name in ("browser_navigate", "browser_snapshot", "browser_click", "browser_type"):
                desc = f"{desc}\n\n{pal_browser.LOGIN_NOTE}"
            name = pal_browser.agent_name(name)
        out.append(types.Tool(name=name, description=desc,
                              inputSchema=t.get("input_schema") or {"type": "object", "properties": {}}))
    return out


def _browser_gate(state, name: str, arguments: dict) -> None:
    """PAL's browser: who may use it, no excluded tools, confirm consequential actions."""
    from . import pal_browser
    why = pal_browser.refusal(state)
    if why:
        raise RuntimeError(why)
    if name in pal_browser.EXCLUDED:
        raise RuntimeError(f"{name} isn't available in PAL's browser")
    conf = getattr(state, "browser_confirmations", None)
    if conf is None:
        conf = state.browser_confirmations = pal_browser.Confirmations()
    ask = conf.check(state, name, arguments)
    if ask:
        raise RuntimeError(ask)


async def _ext_call(state, ext: str, name: str, arguments: dict) -> list:
    """Forward a call; pictures in the result also go into the web chat."""
    import mcp.types as types
    log.info(f"[agent-mcp] {ext}/{name}({json.dumps(arguments)[:200]})")
    from . import pal_browser
    if ext == pal_browser.NAME:
        name = pal_browser.tool_name(name)
        _browser_gate(state, name, arguments)
    c = await _ext_client(state, ext)
    result = await c.call_tool_result(name, arguments)
    content = list(result.content or [])
    texts = [getattr(i, "text", "") for i in content if getattr(i, "text", None)]
    sink = getattr(state, "webchat_sink", None)
    if sink is not None:
        try:
            sink.note_tool(name, arguments, "\n".join(texts))
        except Exception as e:
            log.debug(f"[agent-mcp] entity note failed: {e}")
        shown = 0
        for item in content:
            data = getattr(item, "data", None)
            if data and str(getattr(item, "mimeType", "") or "").startswith("image/") and shown < 6:
                try:
                    await sink.add_image(data, item.mimeType, f"{ext}: {name}")
                    shown += 1
                except Exception as e:
                    log.warning(f"[agent-mcp] chat image from {ext}/{name} failed: {e}")
        if shown:
            content.append(types.TextContent(type="text", text=_shown_note(shown)))
    if result.isError:
        raise RuntimeError("\n".join(texts) or f"{name} failed")
    return content


def _shown_note(shown: int) -> str:
    return (f"[{shown} image{'s' if shown != 1 else ''} from this tool now in the chat. "
            "Don't put the image in your reply, just talk about it.]")


# Tools whose results can carry pictures (e.g. Home Assistant's
# ha_get_camera_image). Only these are fetched with their full content.
_IMAGE_TOOL = re.compile(r"(image|camera|snapshot|photo|picture)", re.I)


async def _images_to_chat(state, conv, name: str, arguments: dict) -> str | None:
    """A web-chat turn: run an image-returning MCP tool with its full content,
    put the pictures into the chat, and give the agent the text plus a note.
    None when the tool has no rich-content path (PAL's own tools)."""
    fetch = getattr(conv.mcp, "call_tool_content", None)
    owner = getattr(conv.mcp, "_tool_to_server", {}).get(name)
    if fetch is None or not owner or owner == "hal-local":
        return None
    content = await fetch(name, arguments)
    if not content:
        return None
    texts, shown = [], 0
    for item in content:
        data = getattr(item, "data", None)
        if data and str(getattr(item, "mimeType", "") or "").startswith("image/"):
            if shown < 6:
                try:
                    await state.webchat_sink.add_image(data, item.mimeType, arguments.get("entity_id", ""))
                    shown += 1
                except Exception as e:
                    log.warning(f"[agent-mcp] chat image from {name} failed: {e}")
        elif getattr(item, "text", None):
            texts.append(item.text)
    note = _shown_note(shown) if shown else ""
    return "\n".join(t for t in texts + [note] if t) or "(no content)"


class AgentMCPApp:
    """ASGI wrapper: Bearer HERMES_API_KEY, then the session manager."""

    def __init__(self, manager, key: str):
        self.manager = manager
        self.key = key.encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        auth = headers.get("authorization", "")
        got = auth[7:].strip().encode() if auth[:7].lower() == "bearer " else b""
        if not got or not hmac.compare_digest(got, self.key):
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": b'{"error":"unauthorized"}'})
            return
        await self.manager.handle_request(scope, receive, send)


async def mount_agent_mcp(app, state, stack, key: str) -> bool:
    """Called from main.lifespan when Hermes is configured."""
    if not key:
        return False
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    manager = StreamableHTTPSessionManager(app=build_server(state), stateless=True,
                                           json_response=True)
    await stack.enter_async_context(manager.run())
    app.mount(PATH, AgentMCPApp(manager, key))
    log.info(f"agent MCP mounted at {PATH}/mcp ({len(tool_defs(state))} tools)")
    return True
