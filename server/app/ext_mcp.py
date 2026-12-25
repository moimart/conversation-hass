"""PAL relays the MCP servers added on the settings page.

Hermes doesn't connect to them directly: it connects to
`/agent-mcp/ext/<name>/mcp` (agent_mcp.py), and PAL forwards each call to the
real server with the stored headers (or, for a server you sign in to, a
current OAuth access token — mcp_oauth_client.py). So every tool call — PAL's own or a
user server's — passes through PAL: pictures a tool returns (a desktop
screenshot, a camera frame) land in the web chat, entity / calendar cards see
the call, and the secrets in the headers never reach Hermes' config.
"""
from __future__ import annotations

import asyncio
import logging
import time

log = logging.getLogger("hal.ext_mcp")


class ExtRelay:
    """name → a live MCP client for each enabled user server."""

    def __init__(self, client_factory=None, oauth=None):
        from .mcp_client import MCPClient
        self._factory = client_factory or (lambda spec: MCPClient(
            server_url=spec["url"], headers=spec.get("headers"), transport=spec.get("transport", "http")))
        self._oauth = oauth
        self._expires: dict[str, int] = {}
        self.specs: dict[str, dict] = {}
        self.clients: dict[str, object] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    @staticmethod
    def _spec(s: dict) -> dict:
        return {"url": s["url"], "transport": s.get("transport", "http"), "headers": dict(s.get("headers") or {}),
                "auth": s.get("auth", "headers"), "name": s.get("name", "")}

    def oauth(self):
        if self._oauth is None:
            from . import mcp_oauth_client
            self._oauth = mcp_oauth_client.get()
        return self._oauth

    async def sync(self, servers: list[dict]) -> None:
        """Follow the saved list: connect new / changed servers, drop removed ones."""
        from .pal_browser import spec as browser_spec
        builtin = browser_spec()
        servers = list(servers) + ([builtin] if builtin else [])
        wanted = {s["name"]: self._spec(s) for s in servers if s.get("enabled", True)}
        for name in list(self.clients):
            if name not in wanted or wanted[name] != self.specs.get(name):
                await self._drop(name)
        self.specs = wanted
        await asyncio.gather(*(self.client(n) for n in wanted), return_exceptions=True)

    async def _drop(self, name: str) -> None:
        c = self.clients.pop(name, None)
        if c is not None:
            try:
                await c.disconnect()
            except Exception as e:
                log.debug(f"[ext-mcp] {name} disconnect: {e}")

    async def client(self, name: str):
        """The connected client for `name` (reconnecting if needed), or None."""
        spec = self.specs.get(name)
        if spec is None:
            return None
        lock = self._locks.setdefault(name, asyncio.Lock())
        async with lock:
            c = self.clients.get(name)
            exp = self._expires.get(name, 0)
            fresh = not exp or exp - time.time() > 60
            if c is not None and getattr(c, "connected", False) and fresh:
                return c
            await self._drop(name)
            if spec.get("auth") == "oauth":
                token, exp = await self.oauth().access_token(name)
                if not token:
                    log.warning(f"[ext-mcp] {name}: not signed in (settings page → Sign in)")
                    return None
                spec = {**spec, "headers": {**spec["headers"], "Authorization": f"Bearer {token}"}}
                self._expires[name] = exp
            else:
                self._expires.pop(name, None)
            c = self._factory(spec)
            try:
                await c.connect(timeout=20)
            except Exception as e:
                log.warning(f"[ext-mcp] {name} unreachable: {e}")
                return None
            self.clients[name] = c
            log.info(f"[ext-mcp] {name}: {len(c.tool_names)} tools")
            return c

    async def close(self) -> None:
        for name in list(self.clients):
            await self._drop(name)
