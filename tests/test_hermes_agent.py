"""Hermes agent: MCP server list, config rendering, client, proxy, page API."""
import base64
import json
import sys
from types import SimpleNamespace

import httpx
import pytest
import yaml

from server.app import agent_llm, hermes_agent as ha, routes_agent


# --- MCP server list ------------------------------------------------------------

def test_clean_server_accepts_url_servers():
    s = ha.clean_server({"name": "GitHub", "url": "https://api.example.com/mcp",
                         "headers": {"Authorization": "Bearer x"}, "include": "search_*, get_issue"})
    assert s == {"name": "github", "url": "https://api.example.com/mcp", "transport": "http",
                 "auth": "headers", "enabled": True, "headers": {"Authorization": "Bearer x"},
                 "include": ["search_*", "get_issue"], "exclude": []}


@pytest.mark.parametrize("raw", [
    {"name": "pal", "url": "http://x/mcp"},                     # reserved
    {"name": "bad name", "url": "http://x/mcp"},
    {"name": "x", "url": "file:///etc/passwd"},
    {"name": "x", "url": "http://x", "transport": "stdio"},
    {"name": "x", "url": "http://x", "command": "rm"} | {"url": "ftp://x"},
    {"name": "x", "url": "http://x", "headers": {"Bad Header": "v"}},
    {"name": "x", "url": "http://x", "headers": {"X": "a\nb"}},
    {"name": "x", "url": "http://x", "include": ["rm -rf"]},
])
def test_clean_server_rejects(raw):
    with pytest.raises(ha.ServerError):
        ha.clean_server(raw)


def test_save_load_and_public_view_hides_header_values(tmp_path):
    p = str(tmp_path / "hermes_mcp.json")
    s = ha.clean_server({"name": "gh", "url": "https://x/mcp", "headers": {"Authorization": "secret"}})
    ha.save_servers([s], p)
    assert (tmp_path / "hermes_mcp.json").stat().st_mode & 0o777 == 0o600
    assert ha.load_servers(p) == [s]
    pub = ha.public_server(s)
    assert pub["headers"] == {"Authorization": ""} and pub["header_names"] == ["Authorization"]
    assert "secret" not in json.dumps(pub)
    # an empty value from the page = keep the stored one; a new value replaces it
    assert ha.merge_headers({"Authorization": ""}, s) == {"Authorization": "secret"}
    assert ha.merge_headers({"Authorization": "new"}, s) == {"Authorization": "new"}
    assert ha.merge_headers({}, s) == {}


def test_render_config():
    servers = [ha.clean_server({"name": "gh", "url": "https://x/mcp", "headers": {"A": "b"},
                                "include": ["get_*"]}),
               ha.clean_server({"name": "old", "url": "http://y/sse", "transport": "sse",
                                "enabled": False})]
    cfg = ha.render_config(servers, pal_base="http://ai-server:8765", key="k" * 20,
                           context_length=1048576)
    assert cfg["model"] == {"default": "pal-local", "provider": "custom",
                            "base_url": "http://ai-server:8765/api/agent-llm/v1",
                            "api_key": "k" * 20, "context_length": 1048576}
    assert cfg["platforms"]["api_server"]["extra"]["direct_model_requests"] is True
    assert list(cfg["mcp_servers"]) == ["pal", "gh"]               # disabled one left out
    assert cfg["mcp_servers"]["pal"] == {"url": "http://ai-server:8765/agent-mcp/mcp", "timeout": 120,
                                         "headers": {"Authorization": "Bearer " + "k" * 20}}
    assert cfg["mcp_servers"]["gh"]["tools"] == {"include": ["get_*"]}
    # user servers are relayed by PAL: Hermes gets PAL's URL + key, never the server's secrets
    assert cfg["mcp_servers"]["gh"]["url"] == "http://ai-server:8765/agent-mcp/ext/gh/mcp"
    assert cfg["mcp_servers"]["gh"]["headers"] == {"Authorization": "Bearer " + "k" * 20}
    assert "b" not in str(cfg["mcp_servers"]["gh"])
    assert "terminal" in cfg["agent"]["disabled_toolsets"]
    assert cfg["memory"]["memory_enabled"] is False
    assert cfg["fallback_providers"][0]["model"] == "pal-local"


def test_write_config(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_API_KEY", "x" * 24)
    monkeypatch.setenv("HAL_RUNTIME_DIR", str(tmp_path))
    path = ha.write_config([], home=str(tmp_path / "hermes"))
    cfg = yaml.safe_load(open(path))
    assert cfg["model"]["api_key"] == "x" * 24
    assert (tmp_path / "hermes" / "config.yaml").stat().st_mode & 0o777 == 0o600
    assert "Never call yourself Hermes" in (tmp_path / "hermes" / "SOUL.md").read_text()


# --- the client -------------------------------------------------------------------

@pytest.mark.asyncio
async def test_client_chat():
    seen = {}

    def handler(req: httpx.Request):
        seen["auth"] = req.headers["authorization"]
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"model": "pal-local", "usage": {"completion_tokens": 4},
                                         "choices": [{"message": {"content": " Lights on. "}}]})

    c = ha.HermesClient("http://hermes:8642/", "key",
                        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    r = await c.chat([{"role": "user", "content": "lights"}], "pal-local")
    assert r.text == "Lights on." and r.usage["completion_tokens"] == 4
    assert seen["auth"] == "Bearer key" and seen["body"]["model"] == "pal-local"
    assert seen["body"]["stream"] is False


@pytest.mark.asyncio
async def test_client_raises_on_error():
    c = ha.HermesClient("http://h", "k", http=httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(502, text="bad gateway"))))
    with pytest.raises(RuntimeError, match="502"):
        await c.chat([], "pal-local")


def test_client_from_env(monkeypatch):
    monkeypatch.delenv("HERMES_URL", raising=False)
    monkeypatch.setenv("HERMES_API_KEY", "k")
    assert ha.client_from_env() is None
    monkeypatch.setenv("HERMES_URL", "http://hermes:8642")
    assert isinstance(ha.client_from_env(), ha.HermesClient)


# --- the model proxy ---------------------------------------------------------------

def test_resolve():
    assert agent_llm.resolve("pal-local", "") == ("vllm", "")
    assert agent_llm.resolve("", "") == ("vllm", "")
    assert agent_llm.resolve("pal-local-think", "") == ("vllm-think", "")
    assert agent_llm.resolve("pal-cloud", "openai/gpt-x") == ("cloud", "openai/gpt-x")
    assert agent_llm.resolve("cloud:anthropic/claude-x", "") == ("cloud", "anthropic/claude-x")
    for bad in (("pal-cloud", ""), ("cloud:nomodel", "x"), ("gpt-4o", "x")):
        with pytest.raises(ValueError):
            agent_llm.resolve(*bad)


def test_shaping():
    body = {"model": "pal-local", "messages": [], "reasoning_effort": "medium",
            "chat_template_kwargs": {"x": 1}, "top_k": 5, "temperature": 0.3, "max_tokens": 9}
    v = agent_llm.shape_vllm(body, "qwen4-35b-a3b", think=False)
    assert v["model"] == "qwen4-35b-a3b" and v["reasoning_effort"] == "none"
    assert v["chat_template_kwargs"] == {"x": 1, "enable_thinking": False} and v["top_k"] == 5
    t = agent_llm.shape_vllm(body, "q", think=True)
    assert t["reasoning_effort"] == "medium"
    c = agent_llm.shape_cloud(body, "gpt-x")
    assert c["model"] == "gpt-x" and "top_k" not in c and "chat_template_kwargs" not in c
    k = agent_llm.conservative(c)
    assert "temperature" not in k and k["max_completion_tokens"] == 9 and "max_tokens" not in k


def _proxy_req(body, key="k" * 20):
    async def _json():
        return body
    return SimpleNamespace(app=SimpleNamespace(), json=_json,
                           headers={"authorization": f"Bearer {key}"} if key else {})


@pytest.fixture
def proxy(monkeypatch):
    seen = []

    def handler(req: httpx.Request):
        seen.append((str(req.url), dict(req.headers), json.loads(req.content)))
        if "cloud.example" in str(req.url) and "max_tokens" in json.loads(req.content):
            return httpx.Response(400, json={"error": {"message": "use max_completion_tokens"}})
        if json.loads(req.content).get("stream"):
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  stream=httpx.ByteStream(
                b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
                b'data: {"choices":[],"usage":{"prompt_tokens":7,"completion_tokens":2}}\n\n'
                b'data: [DONE]\n\n'))
        return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}],
                                         "usage": {"prompt_tokens": 3, "completion_tokens": 1}})

    monkeypatch.setenv("HERMES_API_KEY", "k" * 20)
    monkeypatch.setenv("VLLM_URL", "http://vllm:8000")
    monkeypatch.setattr(agent_llm, "_http", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    provider = SimpleNamespace(name="openai", base_url="https://cloud.example/v1", api_key="sk")
    client = SimpleNamespace(registry=SimpleNamespace(get=lambda n: provider if n == "openai" else None))
    state = SimpleNamespace(cloud_llm_model="openai/gpt-x", cloud_llm_client=client,
                            conversation=SimpleNamespace(vllm=SimpleNamespace(model="qwen4-35b-a3b")))
    monkeypatch.setitem(sys.modules, "server.app.main", SimpleNamespace(_get_state=lambda app: state))
    return seen


@pytest.mark.asyncio
async def test_proxy_auth(proxy, monkeypatch):
    r = await agent_llm.chat_completions(_proxy_req({"model": "pal-local"}, key="wrong"))
    assert r.status_code == 401
    monkeypatch.delenv("HERMES_API_KEY")
    r = await agent_llm.chat_completions(_proxy_req({"model": "pal-local"}))
    assert r.status_code == 503
    assert proxy == []


@pytest.mark.asyncio
async def test_proxy_local_and_cloud(proxy):
    r = await agent_llm.chat_completions(_proxy_req({"model": "pal-local", "messages": []}))
    assert r.status_code == 200 and json.loads(r.body)["choices"][0]["message"]["content"] == "hi"
    url, _, body = proxy[-1]
    assert url == "http://vllm:8000/v1/chat/completions" and body["model"] == "qwen4-35b-a3b"
    r = await agent_llm.chat_completions(_proxy_req({"model": "pal-cloud", "messages": [],
                                                      "max_tokens": 50, "top_k": 3}))
    assert r.status_code == 200
    (u1, h1, b1), (u2, _, b2) = proxy[-2:]
    assert u1 == "https://cloud.example/v1/chat/completions" and h1["authorization"] == "Bearer sk"
    assert b1["model"] == "gpt-x" and "top_k" not in b1
    assert b2["max_completion_tokens"] == 50                     # conservative retry
    r = await agent_llm.chat_completions(_proxy_req({"model": "cloud:nobody/x", "messages": []}))
    assert r.status_code == 400


# --- the page API ------------------------------------------------------------------

@pytest.fixture
def page(monkeypatch, tmp_path):
    monkeypatch.setenv("HAL_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("HERMES_API_KEY", "k" * 20)
    monkeypatch.delenv("HAL_REQUIRE_TOKEN", raising=False)
    restarts = []

    async def restart():
        restarts.append(1)
        return ""

    monkeypatch.setattr(ha, "restart_hermes", restart)
    state = SimpleNamespace(
        pairing=SimpleNamespace(is_valid_token=lambda t: t in ("full", "watch"),
                                scope_allows=lambda t, p: t == "full"),
        current_theme="dark", themes=SimpleNamespace(themes=[SimpleNamespace(name="dark")]))
    monkeypatch.setitem(sys.modules, "server.app.main", SimpleNamespace(_get_state=lambda app: state))
    return SimpleNamespace(state=state, restarts=restarts, dir=tmp_path)


def _req(token=None, body=None, query=None):
    async def _json():
        return body
    return SimpleNamespace(app=SimpleNamespace(), json=_json, query_params=query or {},
                           headers={"authorization": f"Bearer {token}"} if token else {})


@pytest.mark.asyncio
async def test_page_auth(page, monkeypatch):
    assert (await routes_agent.list_servers(_req("bogus"))).status_code == 401
    assert (await routes_agent.list_servers(_req("watch"))).status_code == 403
    assert (await routes_agent.list_servers(_req()))["servers"][0]["name"] == "pal"   # LAN trust
    monkeypatch.setenv("HAL_REQUIRE_TOKEN", "1")
    assert (await routes_agent.list_servers(_req())).status_code == 401
    r = await routes_agent.agent_page(_req(query={"token": "full", "theme": "dark"}))
    assert r.status_code == 200 and b"theme-dark" in r.body and b"{{THEME}}" not in r.body
    r = await routes_agent.agent_page(_req(query={"theme": "\"><script>"}))
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_server_crud_restarts_the_agent(page):
    body = {"name": "gh", "url": "https://x/mcp", "headers": {"Authorization": "secret"}}
    r = await routes_agent.create_server(_req("full", body))
    assert r["applied"] and r["server"]["headers"] == {"Authorization": ""}
    assert (await routes_agent.create_server(_req("full", body))).status_code == 409
    cfg = yaml.safe_load(open(page.dir / "hermes" / "config.yaml"))
    assert cfg["mcp_servers"]["gh"]["url"].endswith("/agent-mcp/ext/gh/mcp")
    assert "secret" not in open(page.dir / "hermes" / "config.yaml").read()
    assert ha.load_servers()[0]["headers"] == {"Authorization": "secret"}
    # toggle off, keeping the stored header
    r = await routes_agent.update_server("gh", _req("full", {**body, "headers": {"Authorization": ""},
                                                              "enabled": False}))
    assert r["server"]["enabled"] is False
    assert ha.load_servers()[0]["headers"] == {"Authorization": "secret"}
    cfg = yaml.safe_load(open(page.dir / "hermes" / "config.yaml"))
    assert "gh" not in cfg["mcp_servers"]
    assert (await routes_agent.update_server("nope", _req("full", body))).status_code == 404
    assert (await routes_agent.create_server(_req("full", {"name": "pal", "url": "http://x"}))).status_code == 400
    r = await routes_agent.delete_server("gh", _req("full"))
    assert r["deleted"] == "gh" and ha.load_servers() == []
    assert len(page.restarts) == 3
    assert (await routes_agent.delete_server("gh", _req("watch"))).status_code == 403


# --- PAL's tools for the agent (agent_mcp.py) ----------------------------------------

def test_agent_mcp_tool_defs_mirror_pals_loop():
    from server.app import agent_mcp
    tools = [{"type": "function", "function": {"name": "ha_call_service", "description": "d",
                                               "parameters": {"type": "object", "properties": {"x": {}}}}},
             {"type": "function", "function": {"name": "start_timer"}},
             {"type": "function", "function": {"name": "start_timer"}}]          # duplicate
    st = SimpleNamespace(conversation=SimpleNamespace(mcp=SimpleNamespace(tools_for_llm=tools)))
    defs = agent_mcp.tool_defs(st)
    assert [d["name"] for d in defs] == ["ha_call_service", "start_timer"]
    assert defs[1]["inputSchema"] == {"type": "object", "properties": {}}
    assert agent_mcp.tool_defs(SimpleNamespace(conversation=None)) == []


@pytest.mark.asyncio
async def test_agent_mcp_end_to_end():
    """A real MCP client lists and calls PAL's tools through /agent-mcp/mcp,
    and a wrong key is refused."""
    from contextlib import AsyncExitStack
    from unittest.mock import AsyncMock

    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    from starlette.applications import Starlette

    from server.app import agent_mcp

    calls = AsyncMock(return_value="lights on")
    tools = [{"type": "function", "function": {"name": "ha_call_service", "description": "call",
                                               "parameters": {"type": "object", "properties": {}}}}]
    st = SimpleNamespace(conversation=SimpleNamespace(
        mcp=SimpleNamespace(tools_for_llm=tools, call_tool=calls)))
    app = Starlette()
    async with AsyncExitStack() as stack:
        assert await agent_mcp.mount_agent_mcp(app, st, stack, "k" * 20)
        transport = httpx.ASGITransport(app=app)

        def factory(headers=None, timeout=None, auth=None):
            return httpx.AsyncClient(transport=transport, headers=headers, timeout=timeout, auth=auth,
                                     base_url="http://pal")

        async with streamablehttp_client("http://pal/agent-mcp/mcp",
                                         headers={"Authorization": "Bearer " + "k" * 20},
                                         httpx_client_factory=factory) as (r, w, _):
            async with ClientSession(r, w) as s:
                await s.initialize()
                assert [t.name for t in (await s.list_tools()).tools] == ["ha_call_service"]
                res = await s.call_tool("ha_call_service", {"entity_id": "light.x"})
                assert res.content[0].text == "lights on"
        calls.assert_awaited_once_with("ha_call_service", {"entity_id": "light.x"})
        async with httpx.AsyncClient(transport=transport, base_url="http://pal") as c:
            r = await c.post("/agent-mcp/mcp", json={}, headers={"Authorization": "Bearer nope"})
            assert r.status_code == 401


def test_stream_usage_reads_the_last_usage_event():
    tail = (b'data: {"choices":[{"delta":{"content":"hi"}}],"usage":null}\n\n'
            b'data: {"choices":[],"usage":{"prompt_tokens":12,"completion_tokens":3}}\n\n'
            b'data: [DONE]\n\n')
    assert agent_llm.stream_usage(tail) == (12, 3)
    assert agent_llm.stream_usage(b"data: [DONE]\n\n") == (0, 0)


def test_summarize_and_calls_between():
    C = agent_llm.Call
    calls = [C("a", 10.0, 10.5, 0.1, 100, 40), C("a", 11.0, 11.2, 0.05, 120, 0)]
    m = agent_llm.summarize(calls, 2.0)
    assert m["rounds"] == 2 and m["gen_n"] == 40 and m["last_prompt_n"] == 120
    assert m["llm_total_s"] == pytest.approx(0.7) and m["tools_total_s"] == pytest.approx(1.3)
    assert m["gen_tps"] == pytest.approx(40 / 0.4)
    assert m["prompt_tps"] == pytest.approx(20 / 0.05)       # first call: cache state unknown
    assert agent_llm.summarize(calls, 2.0, prev_prompt_n=90)["prompt_tps"] == pytest.approx(30 / 0.15)
    assert agent_llm.summarize([], 1.0)["rounds"] == 0
    agent_llm.CALLS.clear()
    agent_llm.CALLS.extend(calls + [C("title", 12.0, 12.1, 0, 5, 5)])
    assert agent_llm.calls_between(9.9, 11.5) == calls          # the title call is after the turn
    agent_llm.CALLS.clear()


@pytest.mark.asyncio
async def test_proxy_records_calls_and_asks_vllm_for_stream_usage(proxy):
    agent_llm.CALLS.clear()
    await agent_llm.chat_completions(_proxy_req({"model": "pal-local", "messages": []}))
    assert agent_llm.CALLS[-1].prompt_n == 3 and agent_llm.CALLS[-1].gen_n == 1
    r = await agent_llm.chat_completions(_proxy_req({"model": "pal-local", "messages": [],
                                                      "stream": True}))
    assert proxy[-1][2]["stream_options"] == {"include_usage": True}
    async for _ in r.body_iterator:
        pass
    c = agent_llm.CALLS[-1]
    assert len(agent_llm.CALLS) == 2 and c.ttft_s > 0 and (c.prompt_n, c.gen_n) == (7, 2)
    r = await agent_llm.chat_completions(_proxy_req({"model": "pal-cloud", "messages": [],
                                                      "stream": True}))
    assert "stream_options" not in proxy[-1][2]                   # cloud bodies untouched
    agent_llm.CALLS.clear()


@pytest.mark.asyncio
async def test_relayed_server_through_agent_mcp_puts_pictures_in_the_chat():
    """Hermes → /agent-mcp/ext/<name>/mcp → PAL → the user's server: tools are
    listed and called through PAL, images reach the web chat and the model."""
    from contextlib import AsyncExitStack

    import mcp.types as types
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    from starlette.applications import Starlette

    from server.app import agent_mcp
    from server.app.ext_mcp import ExtRelay

    png = base64.b64encode(b"\x89PNG fake").decode()

    class Upstream:
        connected = False
        tool_names = ["screenshot", "boom"]
        _tools = [{"name": "screenshot", "description": "see the desktop", "input_schema": {"type": "object"}},
                  {"name": "boom", "description": "fails", "input_schema": {"type": "object"}}]

        def __init__(self, spec):
            self.spec = spec

        async def connect(self, timeout=20):
            self.connected = True

        async def disconnect(self):
            self.connected = False

        async def call_tool_result(self, name, args):
            if name == "boom":
                return SimpleNamespace(isError=True, content=[types.TextContent(type="text", text="it broke")])
            return SimpleNamespace(isError=False, content=[
                types.TextContent(type="text", text="DP-1"),
                types.ImageContent(type="image", data=png, mimeType="image/png")])
    made = []
    relay = ExtRelay(client_factory=lambda spec: made.append(spec) or Upstream(spec))
    await relay.sync([{"name": "caelestia", "url": "http://desk:8095/mcp", "headers": {"Authorization": "Bearer t"}},
                      {"name": "off", "url": "http://x/mcp", "enabled": False}])
    assert made == [{"url": "http://desk:8095/mcp", "transport": "http", "headers": {"Authorization": "Bearer t"},
                     "auth": "headers", "name": "caelestia"}]
    shown, noted = [], []

    class Sink:
        async def add_image(self, data, mime, label=""):
            shown.append((mime, label))

        def note_tool(self, name, args, text):
            noted.append(name)
    st = SimpleNamespace(conversation=SimpleNamespace(mcp=SimpleNamespace(tools_for_llm=[], call_tool=None)),
                         ext_mcp=relay, webchat_sink=Sink())
    app = Starlette()
    async with AsyncExitStack() as stack:
        assert await agent_mcp.mount_agent_mcp(app, st, stack, "k" * 20)
        transport = httpx.ASGITransport(app=app)

        def factory(headers=None, timeout=None, auth=None):
            return httpx.AsyncClient(transport=transport, headers=headers, timeout=timeout, auth=auth,
                                     base_url="http://pal")
        async with streamablehttp_client("http://pal/agent-mcp/ext/caelestia/mcp",
                                         headers={"Authorization": "Bearer " + "k" * 20},
                                         httpx_client_factory=factory) as (r, w, _):
            async with ClientSession(r, w) as s:
                await s.initialize()
                assert [t.name for t in (await s.list_tools()).tools] == ["screenshot", "boom"]
                res = await s.call_tool("screenshot", {"monitor": "DP-1"})
                kinds = [c.type for c in res.content]
                assert kinds == ["text", "image", "text"] and "now in the chat" in res.content[2].text
                bad = await s.call_tool("boom", {})
                assert bad.isError and "it broke" in bad.content[0].text
        # an unknown / disabled server isn't reachable
        async with streamablehttp_client("http://pal/agent-mcp/ext/off/mcp",
                                         headers={"Authorization": "Bearer " + "k" * 20},
                                         httpx_client_factory=factory) as (r, w, _):
            async with ClientSession(r, w) as s:
                await s.initialize()
                with pytest.raises(Exception):
                    await s.list_tools()
    assert shown == [("image/png", "caelestia: screenshot")]
    assert noted == ["screenshot", "boom"]
    # removing it from the list drops the connection
    await relay.sync([])
    assert relay.clients == {}


def test_pasted_images_are_stripped_from_replies():
    from server.app.hermes_agent import strip_inline_images
    b64 = "/9j/4AAQSkZJRgABAQAAAQABAAD" * 10
    assert strip_inline_images(f"Here's your desktop screenshot, Master.\n\n![image](data:image/jpeg;base64,{b64})") \
        == "Here's your desktop screenshot, Master."
    assert strip_inline_images(f"Look: data:image/png;base64,{b64} nice") == "Look:  nice"
    assert strip_inline_images("![logo](https://example.com/a.png) stays") == "![logo](https://example.com/a.png) stays"


def test_doubled_reply_is_collapsed():
    from server.app.hermes_agent import strip_inline_images
    one = 'Added — "learn to play the cello" is on the list now.'
    assert strip_inline_images(one + "\n" + one) == one
    two = "First paragraph.\n\nSecond one."
    assert strip_inline_images(two + "\n\n" + two) == two
    assert strip_inline_images("Yes.\nNo.") == "Yes.\nNo."
