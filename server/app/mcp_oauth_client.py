"""OAuth sign-in for the MCP servers added on the settings page.

Some MCP servers (n8n's, for one) don't take a fixed API key: they want the
client to sign in with OAuth 2.1, the way the MCP spec describes it. PAL is that
client here, so the agent can use the server without anyone pasting a token:

1. **Discovery.** An unauthenticated request gets a 401 whose
   `WWW-Authenticate: Bearer resource_metadata="…"` points at the server's
   protected-resource metadata (RFC 9728); that names the authorization server,
   whose metadata (RFC 8414) gives the authorize / token / register endpoints.
2. **Registration.** PAL registers itself with dynamic client registration
   (RFC 7591) as a public client, once per server, with the settings page's
   callback as its redirect URI.
3. **Sign-in.** The settings page opens the authorize URL (S256 PKCE, a 256-bit
   `state`, the `resource` indicator) in the person's browser; they sign in and
   consent at the service; the browser comes back to
   `/api/agent/oauth/callback`, and PAL swaps the code for tokens.
4. **Use.** The relay (ext_mcp.py) asks `access_token(name)` before each
   connection; tokens are refreshed shortly before they expire. If the refresh
   fails the server shows "needs sign-in" on the page again.

Store: `runtime/mcp_oauth.json` (0600) — per server name: the client
registration and the tokens. Tokens never leave PAL (Hermes only ever talks to
PAL's relay). Pending sign-ins live in memory for 10 minutes.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
from urllib.parse import urlencode, urlsplit

log = logging.getLogger("hal.mcp_oauth")

PENDING_TTL_S = 600
REFRESH_EARLY_S = 120          # refresh this long before the access token runs out
HTTP_TIMEOUT_S = 15
_META_RE = re.compile(r'resource_metadata="([^"]+)"')


class OAuthError(Exception):
    pass


def store_path() -> str:
    from .hermes_agent import runtime_dir
    return os.path.join(runtime_dir(), "mcp_oauth.json")


def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def pkce_pair() -> tuple[str, str]:
    verifier = _b64url(secrets.token_bytes(32))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge


def well_known(url: str, name: str) -> list[str]:
    """RFC 8414 / 9728 metadata URLs for `url`: the path-inserted form first,
    then the origin's own."""
    p = urlsplit(url)
    origin = f"{p.scheme}://{p.netloc}"
    path = p.path.rstrip("/")
    out = [f"{origin}/.well-known/{name}{path}"] if path else []
    out.append(f"{origin}/.well-known/{name}")
    return out


class OAuthStore:
    """The registrations and tokens, per server name (thread-safe, 0600)."""

    def __init__(self, path: str | None = None):
        self.path = path or store_path()
        self._lock = threading.Lock()

    def _read(self) -> dict:
        try:
            with open(self.path) as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except FileNotFoundError:
            return {}
        except Exception as e:
            log.warning(f"[mcp-oauth] store unreadable: {e}")
            return {}

    def _write(self, d: dict) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(d, f, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def get(self, name: str) -> dict:
        with self._lock:
            return dict(self._read().get(name) or {})

    def put(self, name: str, entry: dict) -> None:
        with self._lock:
            d = self._read()
            d[name] = entry
            self._write(d)

    def drop(self, name: str) -> None:
        with self._lock:
            d = self._read()
            if d.pop(name, None) is not None:
                self._write(d)

    def rename(self, old: str, new: str) -> None:
        with self._lock:
            d = self._read()
            if old in d and old != new:
                d[new] = d.pop(old)
                self._write(d)


class MCPOAuth:
    """Discovery, registration, sign-in and token refresh for user MCP servers."""

    def __init__(self, store: OAuthStore | None = None, http=None):
        self.store = store or OAuthStore()
        self._http = http                 # an httpx.AsyncClient-like, for tests
        self._pending: dict[str, dict] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    # ---- HTTP ---------------------------------------------------------------------
    async def _request(self, method: str, url: str, **kw):
        if self._http is not None:
            return await self._http.request(method, url, **kw)
        import httpx
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_S, follow_redirects=True) as c:
            return await c.request(method, url, **kw)

    async def _json(self, url: str) -> dict | None:
        try:
            r = await self._request("GET", url, headers={"Accept": "application/json"})
        except Exception as e:
            log.debug(f"[mcp-oauth] GET {url}: {e}")
            return None
        if r.status_code != 200:
            return None
        try:
            d = r.json()
        except Exception:
            return None
        return d if isinstance(d, dict) else None

    # ---- discovery ----------------------------------------------------------------
    async def needs_sign_in(self, url: str) -> bool:
        """True when the server answers an unauthenticated request with an OAuth
        challenge (a 401 that points at resource metadata)."""
        try:
            r = await self._request(
                "POST", url, headers={"Content-Type": "application/json",
                                      "Accept": "application/json, text/event-stream"},
                content=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                    "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                               "clientInfo": {"name": "PAL", "version": "1"}}}))
        except Exception:
            return False
        return r.status_code == 401 and bool(_META_RE.search(r.headers.get("www-authenticate", "")))

    async def discover(self, url: str) -> dict:
        """{resource, scopes, issuer, authorization_endpoint, token_endpoint,
        registration_endpoint, revocation_endpoint} for an MCP server URL."""
        prm = None
        try:
            r = await self._request(
                "POST", url, headers={"Content-Type": "application/json",
                                      "Accept": "application/json, text/event-stream"},
                content=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                    "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                               "clientInfo": {"name": "PAL", "version": "1"}}}))
            m = _META_RE.search(r.headers.get("www-authenticate", "")) if r.status_code == 401 else None
            if m:
                prm = await self._json(m.group(1))
        except Exception as e:
            log.debug(f"[mcp-oauth] probe {url}: {e}")
        if prm is None:
            for u in well_known(url, "oauth-protected-resource"):
                prm = await self._json(u)
                if prm:
                    break
        issuers = (prm or {}).get("authorization_servers") or []
        issuer = issuers[0] if issuers else "{0.scheme}://{0.netloc}".format(urlsplit(url))
        asm = None
        for u in well_known(issuer, "oauth-authorization-server") + well_known(issuer, "openid-configuration"):
            asm = await self._json(u)
            if asm and asm.get("authorization_endpoint") and asm.get("token_endpoint"):
                break
            asm = None
        if asm is None:
            raise OAuthError("this server doesn't offer an OAuth sign-in PAL can use")
        if "S256" not in (asm.get("code_challenge_methods_supported") or ["S256"]):
            raise OAuthError("the server's sign-in doesn't support PKCE (S256)")
        return {"resource": (prm or {}).get("resource") or url,
                "scopes": [str(s) for s in ((prm or {}).get("scopes_supported")
                                            or asm.get("scopes_supported") or [])][:100],
                "issuer": asm.get("issuer") or issuer,
                "authorization_endpoint": asm["authorization_endpoint"],
                "token_endpoint": asm["token_endpoint"],
                "registration_endpoint": asm.get("registration_endpoint") or "",
                "revocation_endpoint": asm.get("revocation_endpoint") or ""}

    async def _register(self, meta: dict, redirect_uri: str) -> dict:
        if not meta["registration_endpoint"]:
            raise OAuthError("the server doesn't let new apps register (no dynamic client registration)")
        body = {"client_name": "PAL", "redirect_uris": [redirect_uri],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"], "token_endpoint_auth_method": "none"}
        if meta["scopes"]:
            body["scope"] = " ".join(meta["scopes"])
        r = await self._request("POST", meta["registration_endpoint"], json=body,
                                headers={"Accept": "application/json"})
        if r.status_code not in (200, 201):
            raise OAuthError(f"registering PAL with the server failed (HTTP {r.status_code})")
        d = r.json()
        if not d.get("client_id"):
            raise OAuthError("the server didn't return a client id")
        return {"client_id": d["client_id"], "client_secret": d.get("client_secret") or "",
                "redirect_uri": redirect_uri}

    # ---- sign-in ------------------------------------------------------------------
    def _sweep(self) -> None:
        now = time.time()
        for k in [k for k, v in self._pending.items() if v["created"] + PENDING_TTL_S < now]:
            del self._pending[k]

    async def start(self, name: str, url: str, redirect_uri: str) -> str:
        """The URL to open in the browser to sign in to server `name`."""
        meta = await self.discover(url)
        entry = self.store.get(name)
        client = entry.get("client") or {}
        if (not client.get("client_id") or client.get("redirect_uri") != redirect_uri
                or entry.get("issuer") != meta["issuer"]):
            client = await self._register(meta, redirect_uri)
        entry.update({"url": url, "issuer": meta["issuer"], "meta": meta, "client": client})
        self.store.put(name, entry)
        verifier, challenge = pkce_pair()
        state = secrets.token_urlsafe(32)
        self._sweep()
        self._pending[state] = {"name": name, "verifier": verifier, "redirect_uri": redirect_uri,
                                "created": time.time()}
        q = {"response_type": "code", "client_id": client["client_id"], "redirect_uri": redirect_uri,
             "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
             "resource": meta["resource"]}
        if meta["scopes"]:
            q["scope"] = " ".join(meta["scopes"])
        sep = "&" if "?" in meta["authorization_endpoint"] else "?"
        log.info(f"[mcp-oauth] {name}: sign-in started ({meta['issuer']})")
        return meta["authorization_endpoint"] + sep + urlencode(q)

    async def finish(self, state: str, code: str, iss: str = "") -> str:
        """Complete a sign-in from the browser's redirect; returns the server name."""
        self._sweep()
        p = self._pending.pop(state or "", None)
        if p is None:
            raise OAuthError("this sign-in link has expired or was already used — start again on the settings page")
        name = p["name"]
        entry = self.store.get(name)
        meta, client = entry.get("meta") or {}, entry.get("client") or {}
        if not meta or not client:
            raise OAuthError("the server was changed during sign-in — start again")
        if iss and meta.get("issuer") and iss != meta["issuer"]:
            raise OAuthError("the sign-in came back from a different server than it was sent to")
        form = {"grant_type": "authorization_code", "code": code, "redirect_uri": p["redirect_uri"],
                "client_id": client["client_id"], "code_verifier": p["verifier"],
                "resource": meta["resource"]}
        tokens = await self._token_request(meta, client, form)
        entry["tokens"] = tokens
        self.store.put(name, entry)
        log.info(f"[mcp-oauth] {name}: signed in")
        return name

    async def _token_request(self, meta: dict, client: dict, form: dict) -> dict:
        if client.get("client_secret"):
            form = {**form, "client_secret": client["client_secret"]}
        r = await self._request("POST", meta["token_endpoint"], data=form,
                                headers={"Accept": "application/json"})
        try:
            d = r.json()
        except Exception:
            d = {}
        if r.status_code != 200 or not d.get("access_token"):
            raise OAuthError(f"the server refused the sign-in ({d.get('error') or 'HTTP ' + str(r.status_code)})")
        exp = d.get("expires_in")
        return {"access_token": d["access_token"],
                "refresh_token": d.get("refresh_token") or form.get("refresh_token", ""),
                "expires_at": int(time.time() + float(exp)) if exp else 0,
                "scope": d.get("scope", "")}

    # ---- use ----------------------------------------------------------------------
    def status(self, name: str) -> dict:
        t = self.store.get(name).get("tokens") or {}
        return {"signed_in": bool(t.get("access_token") or t.get("refresh_token")),
                "expires_at": t.get("expires_at", 0)}

    async def access_token(self, name: str) -> tuple[str, int]:
        """(a current access token, its expiry) for `name`, refreshing if it is
        about to run out; ("", 0) when the server needs a new sign-in."""
        lock = self._locks.setdefault(name, asyncio.Lock())
        async with lock:
            entry = self.store.get(name)
            t = entry.get("tokens") or {}
            if not t:
                return "", 0
            exp = int(t.get("expires_at") or 0)
            if t.get("access_token") and (not exp or exp - time.time() > REFRESH_EARLY_S):
                return t["access_token"], exp
            if not t.get("refresh_token"):
                return "", 0
            form = {"grant_type": "refresh_token", "refresh_token": t["refresh_token"],
                    "client_id": (entry.get("client") or {}).get("client_id", ""),
                    "resource": (entry.get("meta") or {}).get("resource", "")}
            try:
                entry["tokens"] = await self._token_request(entry.get("meta") or {},
                                                            entry.get("client") or {}, form)
            except Exception as e:
                log.warning(f"[mcp-oauth] {name}: refresh failed, needs a new sign-in: {e}")
                entry.pop("tokens", None)
                self.store.put(name, entry)
                return "", 0
            self.store.put(name, entry)
            log.info(f"[mcp-oauth] {name}: token refreshed")
            return entry["tokens"]["access_token"], int(entry["tokens"].get("expires_at") or 0)

    async def sign_out(self, name: str) -> None:
        """Forget the tokens (revoking the refresh token at the server if it can)."""
        entry = self.store.get(name)
        t, meta, client = entry.get("tokens") or {}, entry.get("meta") or {}, entry.get("client") or {}
        if t.get("refresh_token") and meta.get("revocation_endpoint"):
            try:
                await self._request("POST", meta["revocation_endpoint"],
                                    data={"token": t["refresh_token"], "token_type_hint": "refresh_token",
                                          "client_id": client.get("client_id", "")})
            except Exception as e:
                log.debug(f"[mcp-oauth] {name}: revoke: {e}")
        entry.pop("tokens", None)
        self.store.put(name, entry)

    def forget(self, name: str) -> None:
        self.store.drop(name)


_instance: MCPOAuth | None = None


def get() -> MCPOAuth:
    global _instance
    if _instance is None:
        _instance = MCPOAuth()
    return _instance
