"""MCP client supporting multiple MCP servers.

Supports two transport types:
  - HTTP (Streamable HTTP): {"name": "...", "url": "https://..."}
  - stdio (subprocess):     {"name": "...", "command": "uvx", "args": [...], "env": {...}}

Discovers all available tools and routes tool calls to the correct server.
"""

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.streamable_http import streamablehttp_client
from mcp.client.stdio import stdio_client

log = logging.getLogger("hal.mcp")

# Tools hidden from the LLM's tool list but still callable internally
# (via call_tool / tool_names). The local text model can't use a raw camera
# image and should reach for `show_camera`, which fetches the image AND puts it
# on the orb; exposing `ha_get_camera_image` directly just makes the model fetch
# unusable base64 (and floods its context). show_camera invokes it internally.
_LLM_HIDDEN_TOOLS = {"ha_get_camera_image"}


class MCPClient:
    """Manages a persistent connection to an MCP server (HTTP or stdio)."""

    def __init__(self, server_url: str = "", command: str = "", args: list[str] | None = None,
                 env: dict[str, str] | None = None, headers: dict[str, str] | None = None,
                 transport: str = "http"):
        self.server_url = server_url
        self.headers = dict(headers or {})
        self.http_transport = transport
        self.command = command
        self.args = args or []
        self.env = env or {}
        self._session: ClientSession | None = None
        self._tools: list[dict] = []
        self._tools_for_llm: list[dict] = []
        # The session lives inside `_owner` (see _serve): anyio cancel scopes
        # must be entered/exited in one task, so nothing else touches them.
        self._owner: asyncio.Task | None = None
        self._ready: asyncio.Event = asyncio.Event()
        self._closing: asyncio.Event = asyncio.Event()
        self._error: Exception | None = None

    @property
    def transport_type(self) -> str:
        return "stdio" if self.command else "http"

    def _transport(self):
        """Build the (not yet entered) transport context manager."""
        if self.command:
            log.info(f"Starting stdio MCP server: {self.command} {' '.join(self.args)}")
            # Resolve env vars (replace $VAR with actual values from host env)
            resolved_env = {}
            for k, v in self.env.items():
                if isinstance(v, str) and v.startswith("$"):
                    resolved_val = os.environ.get(v[1:], "")
                    resolved_env[k] = resolved_val
                    log.info(f"  env {k}: ${v[1:]} → {'(set)' if resolved_val else '(empty)'}")
                else:
                    resolved_env[k] = v
                    log.info(f"  env {k}: (literal, {len(v)} chars)")

            full_env = {**os.environ, **resolved_env}
            # Verify the keys we care about are in the final env
            for k in self.env:
                val = full_env.get(k, "")
                log.info(f"  final env {k}: {'(set, ' + str(len(val)) + ' chars)' if val else '(MISSING)'}")

            return stdio_client(StdioServerParameters(
                command=self.command,
                args=self.args,
                env=full_env,
            ))
        log.info(f"Connecting to {self.http_transport.upper()} MCP server at {self.server_url}...")
        if self.http_transport == "sse":
            from mcp.client.sse import sse_client
            return sse_client(self.server_url, headers=self.headers or None)
        return streamablehttp_client(self.server_url, headers=self.headers or None)

    def _store_tools(self, tools_result) -> None:
        self._tools = []
        self._tools_for_llm = []
        for tool in tools_result.tools:
            schema = tool.inputSchema if hasattr(tool, "inputSchema") else {}
            self._tools.append({
                "name": tool.name,
                "description": tool.description or "",
                "input_schema": schema,
            })
            # Format for Ollama tool-calling (OpenAI-compatible function format)
            self._tools_for_llm.append({
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description or "",
                    "parameters": schema or {"type": "object", "properties": {}},
                },
            })
        log.info(f"Discovered {len(self._tools)} MCP tools: {[t['name'] for t in self._tools]}")

    async def _serve(self) -> None:
        """Own the transport + session for their whole lifetime.

        Both `streamablehttp_client` and `ClientSession` open anyio task groups,
        whose cancel scopes MUST be entered and exited in the SAME task. This
        task does nothing but hold them open until `disconnect()` sets the event,
        so entry and exit are always here. Tool calls still run from whatever
        task needs them — that is ordinary cross-task use of an open session and
        is safe; only the enter/exit must not straddle tasks.
        """
        try:
            async with self._transport() as streams:
                read, write = streams[0], streams[1]
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    self._store_tools(await session.list_tools())
                    self._session = session
                    self._ready.set()
                    await self._closing.wait()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._error = e
            log.error(f"MCP session ended ({self.server_url or self.command}): {e}")
        finally:
            self._session = None
            self._ready.set()          # unblock a connect() still waiting

    async def connect(self, timeout: float = 60.0):
        """Connect to the MCP server and discover tools.

        Starts the owner task and waits for it to report ready. Raises if the
        session could not be established (callers already handle that).
        """
        self._ready = asyncio.Event()
        self._closing = asyncio.Event()
        self._error = None
        self._owner = asyncio.create_task(
            self._serve(), name=f"mcp-session:{self.server_url or self.command}")
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            self._closing.set()
            self._owner.cancel()
            raise RuntimeError(f"MCP connect timed out after {timeout}s")
        if self._session is None:
            raise RuntimeError(str(self._error) if self._error else "MCP connect failed")

    async def disconnect(self):
        """Clean up the MCP connection.

        Signals the owner task to unwind so the transport/session scopes are
        exited in the task that entered them. Never drives `__aexit__` here.
        """
        self._closing.set()
        owner, self._owner = self._owner, None
        if owner is None or owner.done():
            self._session = None
            return
        try:
            await asyncio.wait_for(asyncio.shield(owner), timeout=10)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            owner.cancel()
        except Exception as e:
            log.warning(f"MCP disconnect error (ignoring): {e}")
        finally:
            self._session = None

    @property
    def tools_for_llm(self) -> list[dict]:
        """Tool definitions for Ollama's tool-calling API, minus LLM-hidden
        tools (still callable internally via call_tool)."""
        return [t for t in self._tools_for_llm
                if t.get("function", {}).get("name") not in _LLM_HIDDEN_TOOLS]

    @property
    def tool_names(self) -> list[str]:
        return [t["name"] for t in self._tools]

    def get_tool_descriptions_text(self) -> str:
        """Return a plain-text summary of available tools for the system prompt."""
        lines = []
        for t in self._tools:
            desc = t["description"][:120] if t["description"] else "No description"
            lines.append(f"- {t['name']}: {desc}")
        return "\n".join(lines)

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> str:
        """
        Execute an MCP tool call and return the result as a string.

        Returns the text content of the tool result, or an error message.
        """
        if not self._session:
            return "Error: MCP client not connected"

        if name not in self.tool_names:
            return f"Error: Unknown tool '{name}'"

        log.info(f"Calling MCP tool: {name}({json.dumps(arguments or {})})")

        try:
            result = await self._session.call_tool(name, arguments or {})

            # Extract text from result content
            text_parts = []
            for content in result.content:
                if hasattr(content, "text"):
                    text_parts.append(content.text)
                else:
                    text_parts.append(str(content))

            result_text = "\n".join(text_parts)
            log.info(f"MCP tool result ({name}): {result_text[:200]}...")
            return result_text

        except Exception as e:
            error_msg = f"Error calling tool {name}: {e}"
            log.error(error_msg)
            return error_msg

    async def call_tool_result(self, name: str, arguments: dict[str, Any] | None = None):
        """The raw CallToolResult (content + isError). Raises when not connected."""
        if not self._session:
            raise RuntimeError("not connected")
        return await self._session.call_tool(name, arguments or {})

    @property
    def connected(self) -> bool:
        return self._session is not None

    async def call_tool_content(self, name: str, arguments: dict[str, Any] | None = None) -> list:
        """Like call_tool, but returns the raw MCP content list.

        Use this when a tool returns non-text content (e.g. ImageContent
        from ha_get_camera_image). Returns an empty list on error.
        """
        if not self._session or name not in self.tool_names:
            return []
        try:
            result = await self._session.call_tool(name, arguments or {})
            return list(result.content)
        except Exception as e:
            log.error(f"Error calling tool {name} for content: {e}")
            return []


class MultiMCPClient:
    """Wraps multiple MCPClient instances, merging tools and routing calls."""

    def __init__(self):
        self._clients: dict[str, MCPClient] = {}  # name → client
        self._tool_to_server: dict[str, str] = {}  # tool_name → server_name
        # Servers whose connect failed, kept so `retry_failed` can reconnect
        # them later: name → kwargs for add_server.
        self._failed: dict[str, dict] = {}

    @property
    def failed_servers(self) -> list[str]:
        """Names of configured servers that are currently NOT connected."""
        return sorted(self._failed)

    async def add_server(self, name: str, url: str = "", command: str = "", args: list[str] | None = None, env: dict[str, str] | None = None):
        """Connect to an MCP server (HTTP or stdio) and register its tools.

        A failure is recorded rather than forgotten: `retry_failed` reconnects
        it later. A transient blip while this server boots used to disable that
        MCP's tools until somebody noticed and restarted the container — and
        because callers guard with `"tool" in tool_names`, the symptom is
        silence (no weather, no theme scheduling), not an error.
        """
        client = MCPClient(server_url=url, command=command, args=args, env=env)
        desc = url or f"{command} {' '.join(args or [])}"
        try:
            await client.connect()
            self._clients[name] = client
            for tool_name in client.tool_names:
                if tool_name in self._tool_to_server:
                    existing = self._tool_to_server[tool_name]
                    log.warning(f"Tool '{tool_name}' from '{name}' shadows same tool from '{existing}'")
                self._tool_to_server[tool_name] = name
            self._failed.pop(name, None)
            log.info(f"MCP server '{name}' ({client.transport_type}): {len(client.tool_names)} tools from {desc}")
            return True
        except Exception as e:
            self._failed[name] = {"url": url, "command": command, "args": args, "env": env}
            log.error(f"Failed to connect to MCP server '{name}' ({desc}): {e} "
                      f"— its tools are unavailable; will retry")
            return False

    async def retry_failed(self) -> list[str]:
        """Re-attempt every server that isn't connected. Returns those recovered."""
        recovered = []
        for name, kw in list(self._failed.items()):
            if await self.add_server(name, **kw):
                recovered.append(name)
        if recovered:
            log.info(f"MCP reconnected: {recovered} (total tools now {len(self.tool_names)})")
        return recovered

    def register_client(self, name: str, client) -> None:
        """Register an already-initialized client (e.g. LocalToolsClient).

        The client must implement: tool_names, tools_for_llm,
        get_tool_descriptions_text(), call_tool(name, args), disconnect().
        """
        self._clients[name] = client
        for tool_name in client.tool_names:
            if tool_name in self._tool_to_server:
                existing = self._tool_to_server[tool_name]
                log.warning(f"Tool '{tool_name}' from '{name}' shadows same tool from '{existing}'")
            self._tool_to_server[tool_name] = name
        log.info(f"Registered client '{name}': {len(client.tool_names)} tools")

    async def disconnect_all(self):
        for name, client in self._clients.items():
            try:
                await client.disconnect()
            except Exception as e:
                log.warning(f"Error disconnecting MCP server '{name}': {e}")

    @property
    def tools_for_llm(self) -> list[dict]:
        tools = []
        for client in self._clients.values():
            tools.extend(client.tools_for_llm)
        return tools

    @property
    def tool_names(self) -> list[str]:
        return list(self._tool_to_server.keys())

    def get_tool_descriptions_text(self) -> str:
        lines = []
        for client in self._clients.values():
            text = client.get_tool_descriptions_text()
            if text:
                lines.append(text)
        return "\n".join(lines)

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> str:
        server_name = self._tool_to_server.get(name)
        if not server_name:
            # The LLM occasionally hallucinates a prefix (e.g. invents
            # `ha_config_show_calendar` because most HASS-MCP tool names
            # start with `ha_config_`). If the suffix after the first
            # underscore-separated token uniquely matches a real tool,
            # route to it instead of returning a silent "unknown" error.
            alias = self._resolve_alias(name)
            if alias:
                log.warning(f"Tool '{name}' not found — routing to '{alias}' as best-effort alias")
                server_name = self._tool_to_server.get(alias)
                if server_name:
                    client = self._clients.get(server_name)
                    if client:
                        return await client.call_tool(alias, arguments)
            return f"Error: Unknown tool '{name}'. Available tools include: {', '.join(sorted(self._tool_to_server.keys())[:20])}..."
        client = self._clients.get(server_name)
        if not client:
            return f"Error: Server '{server_name}' not connected"
        return await client.call_tool(name, arguments)

    def _resolve_alias(self, name: str) -> str | None:
        """Try a few permissive matches for a hallucinated tool name."""
        if not name:
            return None
        known = set(self._tool_to_server.keys())
        # Strip common erroneous prefixes the LLM adds.
        for prefix in ("ha_config_", "ha_", "kiosk_", "hal_"):
            if name.startswith(prefix):
                stripped = name[len(prefix):]
                if stripped in known:
                    return stripped
        # Suffix match: exactly one known tool ends with `_<name>` or equals `<name>`.
        suffix_matches = [k for k in known if k == name or k.endswith("_" + name)]
        if len(suffix_matches) == 1:
            return suffix_matches[0]
        # Prefix-of-known match: exactly one known tool starts with `<name>_`.
        prefix_matches = [k for k in known if k.startswith(name + "_")]
        if len(prefix_matches) == 1:
            return prefix_matches[0]
        return None

    async def call_tool_content(self, name: str, arguments: dict[str, Any] | None = None) -> list:
        """Route to the owning client's call_tool_content if available."""
        server_name = self._tool_to_server.get(name)
        if not server_name:
            return []
        client = self._clients.get(server_name)
        if not client or not hasattr(client, "call_tool_content"):
            return []
        return await client.call_tool_content(name, arguments)
