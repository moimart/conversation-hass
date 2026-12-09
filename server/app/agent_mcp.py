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
        return [types.Tool(**d) for d in tool_defs(state)]

    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict) -> list[types.TextContent]:
        conv = state.conversation
        if conv is None or conv.mcp is None:
            raise RuntimeError("PAL's tools are not ready")
        log.info(f"[agent-mcp] {name}({json.dumps(arguments or {})[:200]})")
        result = await conv.mcp.call_tool(name, arguments or {})
        return [types.TextContent(type="text", text=result if isinstance(result, str) else str(result))]

    return server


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
