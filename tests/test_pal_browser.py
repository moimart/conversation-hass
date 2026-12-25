"""PAL's own browser: who may use it, confirmations, signed-in sites, relay rules."""
from types import SimpleNamespace

import pytest

from server.app import pal_browser as pb


class Pairing:
    def __init__(self, scopes):
        self.scopes = scopes

    def token_scope(self, t):
        return self.scopes.get(t)


def _state(origin=None, sink=None, history=None):
    conv = SimpleNamespace(_turn_origin=origin, history=history or [])
    return SimpleNamespace(conversation=conv, webchat_sink=sink,
                           pairing=Pairing({"phone-token": "full", "watch-token": "watch"}))


def test_only_web_chat_and_paired_phones_may_use_it():
    assert pb.refusal(_state(sink=object())) is None
    assert pb.refusal(_state(origin="phone-token")) is None
    for st in (_state(), _state(origin="watch-token"), _state(origin="phone:101"), _state(origin="nope")):
        assert "web chat" in pb.refusal(st)


def test_spec_follows_the_env(monkeypatch):
    monkeypatch.delenv("PAL_BROWSER_URL", raising=False)
    assert pb.spec() is None and not pb.enabled()
    monkeypatch.setenv("PAL_BROWSER_URL", "http://pal-browser:8931/mcp")
    s = pb.spec()
    assert s["name"] == "pal_browser" and "page_evaluate" in s["exclude"] and "page_run_code_unsafe" in s["exclude"]
    assert pb.agent_name("browser_click") == "page_click" and pb.tool_name("page_click") == "browser_click"


def test_consequential_actions():
    assert pb.consequential("browser_click", {"element": "Place order button", "ref": "e1"})
    assert pb.consequential("browser_click", {"element": "Jetzt kaufen"})
    assert pb.consequential("browser_click", {"element": "Send message"})
    assert pb.consequential("browser_type", {"element": "Search", "text": "x", "submit": True})
    assert pb.consequential("browser_click", {"element": "Next page link"}) is None
    assert pb.consequential("browser_navigate", {"url": "https://shop/checkout"}) is None
    assert pb.consequential("browser_type", {"element": "Search", "text": "x"}) is None


def _web_state(text, seq):
    thread = SimpleNamespace(messages=[{"role": "user", "seq": seq, "text": text}])
    return _state(sink=SimpleNamespace(thread=thread))


def test_confirmation_needs_a_yes_in_the_next_message():
    conf = pb.Confirmations(clock=lambda: 1000.0)
    args = {"element": "Place order", "ref": "e7"}
    ask = conf.check(_web_state("order the usual coffee", 1), "browser_click", args)
    assert ask and "NOT DONE" in ask and "Place order" in ask
    # the same turn can't confirm itself, even if the model retries
    assert conf.check(_web_state("order the usual coffee", 1), "browser_click", args)
    # a "no" (or anything else) doesn't confirm
    assert conf.check(_web_state("hmm, what does it cost?", 2), "browser_click", args)
    # yes in a later message: goes through once (refs may change between snapshots)
    assert conf.check(_web_state("yes, do it", 3), "browser_click", {"element": "Place order", "ref": "e9"}) is None
    assert conf.check(_web_state("yes, do it", 3), "browser_click", args)       # used up: asks again


def test_confirmation_expires():
    now = [1000.0]
    conf = pb.Confirmations(clock=lambda: now[0])
    args = {"element": "Delete account"}
    conf.check(_web_state("delete it", 1), "browser_click", args)
    now[0] += pb.PENDING_TTL_S + 1
    assert conf.check(_web_state("yes", 2), "browser_click", args)


def test_confirmation_in_the_app():
    conf = pb.Confirmations(clock=lambda: 1.0)
    st = _state(origin="phone-token", history=[{"role": "user", "content": "send the email"}])
    assert conf.check(st, "browser_click", {"element": "Send"})
    st.conversation.history += [{"role": "assistant", "content": "Send it?"}, {"role": "user", "content": "Yes"}]
    assert conf.check(st, "browser_click", {"element": "Send"}) is None


def test_sites_are_grouped():
    cookies = [{"domain": ".amazon.de", "expires": 2_000_000_000}, {"domain": "www.amazon.de", "expires": -1},
               {"domain": "accounts.google.com", "expires": 1_900_000_000}, {"domain": ".bbc.co.uk", "expires": 0}]
    sites = pb.group_sites(cookies, now=1_800_000_000)
    assert [(x["site"], x["cookies"], x["expires"]) for x in sites] == [
        ("amazon.de", 2, 2_000_000_000), ("bbc.co.uk", 1, 0), ("google.com", 1, 1_900_000_000)]


@pytest.mark.asyncio
async def test_forget_expires_that_sites_cookies(monkeypatch):
    calls = []

    async def cdp(method, params=None):
        calls.append((method, params))
        if method == "Storage.getCookies":
            return {"cookies": [{"name": "s", "domain": ".amazon.de", "path": "/", "secure": True},
                                {"name": "g", "domain": "accounts.google.com", "path": "/"}]}
        return {}
    monkeypatch.setattr(pb, "_cdp", cdp)
    assert await pb.forget("amazon.de") == 1
    setc = [p for m, p in calls if m == "Storage.setCookies"][0]["cookies"]
    assert setc == [{"name": "s", "value": "", "domain": ".amazon.de", "path": "/", "secure": True,
                     "httpOnly": False, "expires": 1}]
    cleared = {p["origin"] for m, p in calls if m == "Storage.clearDataForOrigin"}
    assert "https://amazon.de" in cleared and not any("google" in o for o in cleared)


@pytest.mark.asyncio
async def test_relay_applies_the_browser_rules(monkeypatch):
    """Through /agent-mcp/ext/browser/mcp: excluded tools hidden and refused,
    the who-rule and the confirmation enforced, the rest forwarded."""
    from server.app import agent_mcp
    forwarded = []

    class Up:
        connected = True
        _tools = [{"name": n, "description": "d", "input_schema": {"type": "object"}}
                  for n in ("browser_navigate", "browser_click", "browser_evaluate", "browser_run_code_unsafe")]

        async def call_tool_result(self, name, args):
            forwarded.append(name)
            import mcp.types as types
            return SimpleNamespace(isError=False, content=[types.TextContent(type="text", text="ok")])

    class Relay:
        async def client(self, name):
            return Up()
    thread = SimpleNamespace(messages=[{"role": "user", "seq": 1, "text": "buy it"}])
    st = _state(sink=SimpleNamespace(thread=thread, note_tool=lambda *a: None))
    st.ext_mcp = Relay()
    tools = await agent_mcp._ext_tools(st, pb.NAME)
    assert [t.name for t in tools] == ["page_navigate", "page_click"]   # Hermes drops browser_* names
    assert "Never type passwords" in tools[0].description
    await agent_mcp._ext_call(st, pb.NAME, "page_navigate", {"url": "https://example.com"})
    with pytest.raises(RuntimeError, match="isn't available"):
        await agent_mcp._ext_call(st, pb.NAME, "page_evaluate", {"function": "() => 1"})
    with pytest.raises(RuntimeError, match="NOT DONE"):
        await agent_mcp._ext_call(st, pb.NAME, "page_click", {"element": "Buy now"})
    assert forwarded == ["browser_navigate"]
    # by voice at home: refused
    home = _state()
    home.ext_mcp = Relay()
    with pytest.raises(RuntimeError, match="web chat"):
        await agent_mcp._ext_call(home, pb.NAME, "page_navigate", {"url": "https://example.com"})
    # other relayed servers don't get the browser rules
    await agent_mcp._ext_call(home, "caelestia", "browser_evaluate", {})
    assert forwarded[-1] == "browser_evaluate"


@pytest.mark.asyncio
async def test_config_and_relay_include_the_browser(monkeypatch):
    from server.app import hermes_agent as ha
    from server.app.ext_mcp import ExtRelay
    monkeypatch.setenv("PAL_BROWSER_URL", "http://pal-browser:8931/mcp")
    made = []

    class C:
        connected = False
        tool_names = []

        def __init__(self, spec):
            made.append(spec)

        async def connect(self, timeout=20):
            self.connected = True

        async def disconnect(self):
            pass
    relay = ExtRelay(client_factory=C)
    await relay.sync([])
    assert made == [{"url": "http://pal-browser:8931/mcp", "transport": "http", "headers": {},
                     "auth": "headers", "name": "pal_browser"}]
    for taken in ("browser", "pal_browser"):
        with pytest.raises(ha.ServerError):
            ha.clean_server({"name": taken, "url": "http://x/mcp"})
    # the server name must not be a Hermes toolset PAL disables (it would vanish)
    from server.app.pal_browser import NAME
    assert NAME not in ha.DISABLED_TOOLSETS


@pytest.mark.asyncio
async def test_live_view_needs_a_chat_session(monkeypatch):
    from server.app import routes_browser as rb
    from server.app import routes_webchat as rw
    monkeypatch.setenv("PAL_BROWSER_URL", "http://pal-browser:8931/mcp")
    monkeypatch.setattr(rw, "_state", lambda r: SimpleNamespace())
    monkeypatch.setattr(rw, "_session", lambda r, st: None)
    r = await rb.live_page(SimpleNamespace())
    assert r.status_code == 303 and r.headers["location"] == "../"
    assert (await rb.novnc("core/rfb.js", SimpleNamespace())).status_code == 404
    monkeypatch.setattr(rw, "_session", lambda r, st: object())
    r = await rb.live_page(SimpleNamespace())
    assert r.status_code == 200 and b"live.js" in r.body
    assert "connect-src 'self'" in r.headers["content-security-policy"]
    for bad in ("../app/ui.js", "core/../../x.js", "app/ui.js", "core/rfb.html"):
        assert (await rb.novnc(bad, SimpleNamespace())).status_code == 404, bad
    monkeypatch.delenv("PAL_BROWSER_URL")
    assert (await rb.live_page(SimpleNamespace())).status_code == 303      # browser off
