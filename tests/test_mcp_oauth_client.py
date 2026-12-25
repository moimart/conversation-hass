"""OAuth sign-in for user MCP servers: discovery, registration, PKCE sign-in,
refresh, sign-out, the relay using the token, and the settings routes."""
import asyncio
import base64
import hashlib
import json
import os
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from server.app import mcp_oauth_client as mo

MCP = "https://svc.example/mcp-server/http"
ISS = "https://svc.example"


class Resp:
    def __init__(self, status, body=None, headers=None):
        self.status_code = status
        self._body = body
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


class FakeService:
    """A small OAuth-protected MCP service, shaped like n8n's."""

    def __init__(self, dcr=True, expires_in=3600):
        self.calls = []
        self.dcr = dcr
        self.expires_in = expires_in
        self.codes = {}
        self.refreshes = 0
        self.revoked = []
        self.refresh_ok = True

    async def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        if url == MCP and method == "POST":
            return Resp(401, {"message": "no"}, {"WWW-Authenticate":
                        f'Bearer resource_metadata="{ISS}/.well-known/oauth-protected-resource/mcp-server/http"'})
        if url == f"{ISS}/.well-known/oauth-protected-resource/mcp-server/http":
            return Resp(200, {"resource": MCP, "authorization_servers": [ISS],
                              "scopes_supported": ["workflow:read", "workflow:execute"]})
        if url == f"{ISS}/.well-known/oauth-authorization-server":
            meta = {"issuer": ISS, "authorization_endpoint": f"{ISS}/oauth/authorize",
                    "token_endpoint": f"{ISS}/oauth/token", "revocation_endpoint": f"{ISS}/oauth/revoke",
                    "code_challenge_methods_supported": ["S256"]}
            if self.dcr:
                meta["registration_endpoint"] = f"{ISS}/oauth/register"
            return Resp(200, meta)
        if url == f"{ISS}/oauth/register":
            assert kw["json"]["token_endpoint_auth_method"] == "none"
            return Resp(201, {"client_id": "pal-client", "redirect_uris": kw["json"]["redirect_uris"]})
        if url == f"{ISS}/oauth/token":
            f = kw["data"]
            if f["grant_type"] == "authorization_code":
                want = self.codes.pop(f["code"], None)
                ok = want and base64.urlsafe_b64encode(hashlib.sha256(f["code_verifier"].encode()).digest()) \
                    .rstrip(b"=").decode() == want
                if not ok:
                    return Resp(400, {"error": "invalid_grant"})
                return Resp(200, {"access_token": "at-1", "refresh_token": "rt-1",
                                  "expires_in": self.expires_in})
            if f["grant_type"] == "refresh_token":
                if not self.refresh_ok:
                    return Resp(400, {"error": "invalid_grant"})
                self.refreshes += 1
                return Resp(200, {"access_token": f"at-{self.refreshes + 1}",
                                  "refresh_token": f"rt-{self.refreshes + 1}", "expires_in": 3600})
        if url == f"{ISS}/oauth/revoke":
            self.revoked.append(kw["data"]["token"])
            return Resp(200, {})
        return Resp(404)

    def approve(self, authorize_url):
        """The person signs in and consents: the service redirects with a code."""
        q = {k: v[0] for k, v in parse_qs(urlsplit(authorize_url).query).items()}
        assert q["code_challenge_method"] == "S256" and q["resource"] == MCP
        code = "code-" + q["state"][:6]
        self.codes[code] = q["code_challenge"]
        return q["state"], code


_LOOP = asyncio.new_event_loop()       # not asyncio.run: it unsets the loop for later tests


def run(c):
    return _LOOP.run_until_complete(c)


def make(tmp_path, **kw):
    svc = FakeService(**kw)
    return svc, mo.MCPOAuth(store=mo.OAuthStore(str(tmp_path / "oauth.json")), http=svc)


def test_well_known_inserts_the_path():
    assert mo.well_known("https://a.b/mcp-server/http", "oauth-protected-resource") == [
        "https://a.b/.well-known/oauth-protected-resource/mcp-server/http",
        "https://a.b/.well-known/oauth-protected-resource"]
    assert mo.well_known("https://a.b", "oauth-authorization-server") == [
        "https://a.b/.well-known/oauth-authorization-server"]


def test_discovery_follows_the_401_challenge(tmp_path):
    _, oa = make(tmp_path)
    m = run(oa.discover(MCP))
    assert m["issuer"] == ISS and m["token_endpoint"].endswith("/oauth/token")
    assert m["resource"] == MCP and m["scopes"] == ["workflow:read", "workflow:execute"]
    assert run(oa.needs_sign_in(MCP)) is True


def test_sign_in_end_to_end_and_the_store_is_private(tmp_path):
    svc, oa = make(tmp_path)
    url = run(oa.start("n8n", MCP, "http://pal.lan:8765/api/agent/oauth/callback"))
    assert url.startswith(f"{ISS}/oauth/authorize?")
    q = parse_qs(urlsplit(url).query)
    assert q["client_id"] == ["pal-client"] and q["scope"] == ["workflow:read workflow:execute"]
    assert q["redirect_uri"] == ["http://pal.lan:8765/api/agent/oauth/callback"]
    assert oa.status("n8n")["signed_in"] is False
    state, code = svc.approve(url)
    assert run(oa.finish(state, code, ISS)) == "n8n"
    assert oa.status("n8n")["signed_in"] is True
    assert run(oa.access_token("n8n"))[0] == "at-1"
    assert oct(os.stat(tmp_path / "oauth.json").st_mode & 0o777) == "0o600"
    with pytest.raises(mo.OAuthError, match="expired or was already used"):
        run(oa.finish(state, code))                     # one use only


def test_a_wrong_state_or_issuer_is_refused(tmp_path):
    svc, oa = make(tmp_path)
    url = run(oa.start("n8n", MCP, "http://pal/cb"))
    state, code = svc.approve(url)
    with pytest.raises(mo.OAuthError):
        run(oa.finish("forged", code))
    with pytest.raises(mo.OAuthError, match="different server"):
        run(oa.finish(state, code, "https://evil.example"))
    assert oa.status("n8n")["signed_in"] is False


def test_pending_sign_ins_expire(tmp_path, monkeypatch):
    svc, oa = make(tmp_path)
    url = run(oa.start("n8n", MCP, "http://pal/cb"))
    state, code = svc.approve(url)
    real = time.time
    monkeypatch.setattr(mo.time, "time", lambda: real() + mo.PENDING_TTL_S + 1)
    with pytest.raises(mo.OAuthError, match="expired"):
        run(oa.finish(state, code))


def test_the_token_is_refreshed_before_it_runs_out(tmp_path):
    svc, oa = make(tmp_path, expires_in=30)          # already inside the refresh window
    url = run(oa.start("n8n", MCP, "http://pal/cb"))
    run(oa.finish(*svc.approve(url)))
    tok, exp = run(oa.access_token("n8n"))
    assert tok == "at-2" and svc.refreshes == 1 and exp > time.time() + 3000
    assert run(oa.access_token("n8n"))[0] == "at-2" and svc.refreshes == 1     # cached now


def test_a_failed_refresh_means_sign_in_again(tmp_path):
    svc, oa = make(tmp_path, expires_in=30)
    url = run(oa.start("n8n", MCP, "http://pal/cb"))
    run(oa.finish(*svc.approve(url)))
    svc.refresh_ok = False
    assert run(oa.access_token("n8n")) == ("", 0)
    assert oa.status("n8n")["signed_in"] is False


def test_sign_out_revokes_and_forgets(tmp_path):
    svc, oa = make(tmp_path)
    url = run(oa.start("n8n", MCP, "http://pal/cb"))
    run(oa.finish(*svc.approve(url)))
    run(oa.sign_out("n8n"))
    assert svc.revoked == ["rt-1"] and oa.status("n8n")["signed_in"] is False


def test_no_dynamic_registration_is_explained(tmp_path):
    _, oa = make(tmp_path, dcr=False)
    with pytest.raises(mo.OAuthError, match="register"):
        run(oa.start("n8n", MCP, "http://pal/cb"))


def test_the_registration_is_reused(tmp_path):
    svc, oa = make(tmp_path)
    run(oa.start("n8n", MCP, "http://pal/cb"))
    run(oa.start("n8n", MCP, "http://pal/cb"))
    assert sum(1 for m, u, _ in svc.calls if u.endswith("/oauth/register")) == 1


# ---- the relay ------------------------------------------------------------------

class FakeClient:
    def __init__(self, spec):
        self.spec, self.connected, self.tool_names = spec, False, ["run_workflow"]

    async def connect(self, timeout=20):
        self.connected = True

    async def disconnect(self):
        self.connected = False


def test_the_relay_connects_with_the_access_token(tmp_path):
    from server.app.ext_mcp import ExtRelay
    svc, oa = make(tmp_path)
    made = []
    relay = ExtRelay(client_factory=lambda s: made.append(FakeClient(s)) or made[-1], oauth=oa)
    server = {"name": "n8n", "url": MCP, "transport": "http", "auth": "oauth", "headers": {}, "enabled": True}
    run(relay.sync([server]))
    assert made == []                                   # not signed in: no connection
    url = run(oa.start("n8n", MCP, "http://pal/cb"))
    run(oa.finish(*svc.approve(url)))
    c = run(relay.client("n8n"))
    assert c.spec["headers"]["Authorization"] == "Bearer at-1"
    assert "Authorization" not in relay.specs["n8n"]["headers"]     # the token isn't kept in the spec


def test_the_relay_reconnects_when_the_token_is_about_to_expire(tmp_path):
    from server.app.ext_mcp import ExtRelay
    svc, oa = make(tmp_path)
    made = []
    relay = ExtRelay(client_factory=lambda s: made.append(FakeClient(s)) or made[-1], oauth=oa)
    url = run(oa.start("n8n", MCP, "http://pal/cb"))
    run(oa.finish(*svc.approve(url)))
    run(relay.sync([{"name": "n8n", "url": MCP, "auth": "oauth", "headers": {}, "enabled": True}]))
    first = run(relay.client("n8n"))
    assert run(relay.client("n8n")) is first
    relay._expires["n8n"] = int(time.time()) + 30
    e = oa.store.get("n8n")
    e["tokens"]["expires_at"] = int(time.time()) + 30
    oa.store.put("n8n", e)
    second = run(relay.client("n8n"))
    assert second is not first and second.spec["headers"]["Authorization"] == "Bearer at-2"


# ---- the server record -------------------------------------------------------------

def test_servers_carry_their_sign_in_mode():
    from server.app import hermes_agent as ha
    s = ha.clean_server({"name": "n8n", "url": MCP, "auth": "oauth"})
    assert s["auth"] == "oauth"
    assert ha.clean_server({"name": "x", "url": MCP})["auth"] == "headers"
    with pytest.raises(ha.ServerError):
        ha.clean_server({"name": "x", "url": MCP, "auth": "magic"})


def test_the_callback_route_is_not_proxied_by_the_gateway():
    import pathlib
    src = pathlib.Path(__file__).resolve().parents[1].joinpath("gateway", "gateway.py").read_text()
    assert "oauth/callback" not in src and "oauth/start" not in src
