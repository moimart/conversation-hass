"""Optional webhook tools (runtime/webhook_tools.json)."""
import json
from types import SimpleNamespace

import httpx
import pytest

from server.app import webhook_tools as wt


class Pairing:
    def token_scope(self, t):
        return {"phone": "full", "watch": "watch"}.get(t)


def _state(origin=None, web=False):
    return SimpleNamespace(conversation=SimpleNamespace(_turn_origin=origin, history=[]),
                           webchat_sink=object() if web else None, pairing=Pairing())


class Client:
    def __init__(self, resp=None, exc=None):
        self.resp, self.exc, self.calls = resp, exc, []

    async def post(self, url, json=None, headers=None):
        self.calls.append((url, json, headers))
        if self.exc:
            raise self.exc
        return self.resp


TOOL = wt.clean({"name": "do_thing", "description": "Does a thing.", "url": "https://x.example/hook", "key": "k"})


def test_clean_and_load(tmp_path):
    assert TOOL["header"] == "x-api-key" and TOOL["field"] == "prompt" and TOOL["trusted_only"] is True
    assert wt.clean({"name": "x", "url": "https://a", "key": "k"}) is None            # name too short
    assert wt.clean({"name": "ok_name", "url": "http://a", "key": "k"}) is None       # https only
    assert wt.clean({"name": "ok_name", "url": "https://a", "key": ""}) is None
    assert wt.clean({"name": "ok_name", "url": "https://a", "key": "k", "header": "bad header"}) is None
    p = tmp_path / "webhook_tools.json"
    p.write_text(json.dumps({"tools": [{"name": "do_thing", "url": "https://a", "key": "k"},
                                       {"name": "do_thing", "url": "https://b", "key": "k"},
                                       {"name": "Bad", "url": "https://a", "key": "k"}]}))
    assert [t["url"] for t in wt.load(str(p))] == ["https://a"]
    assert wt.load(str(tmp_path / "missing.json")) == []


@pytest.mark.asyncio
async def test_call_returns_the_reply():
    c = Client(httpx.Response(200, json={"ok": True, "reply": " done. "}))
    assert await wt.call(_state(web=True), TOOL, "  hello  ", client=c) == "done."
    assert c.calls == [("https://x.example/hook", {"prompt": "hello"}, {"x-api-key": "k"})]
    assert await wt.call(_state(origin="phone"), TOOL, "x", client=c) == "done."
    plain = Client(httpx.Response(200, text="plain answer"))
    assert await wt.call(_state(web=True), TOOL, "x", client=plain) == "plain answer"


@pytest.mark.asyncio
async def test_trusted_only_by_default():
    c = Client(httpx.Response(200, json={"ok": True, "reply": "x"}))
    for st in (_state(), _state(origin="watch"), _state(origin="phone:101")):
        assert "only works from the web chat" in await wt.call(st, TOOL, "x", client=c)
    assert c.calls == []
    open_tool = {**TOOL, "trusted_only": False}
    assert await wt.call(_state(), open_tool, "x", client=c) == "x"


@pytest.mark.asyncio
async def test_errors():
    st = _state(web=True)
    assert "refused" in await wt.call(st, TOOL, "x", client=Client(httpx.Response(403)))
    assert "may still finish" in await wt.call(st, TOOL, "x", client=Client(httpx.Response(524)))
    assert "failed: nope" in await wt.call(st, TOOL, "x", client=Client(httpx.Response(200, json={"ok": False, "error": "nope"})))
    assert "may still finish" in await wt.call(st, TOOL, "x", client=Client(exc=httpx.ReadTimeout("t")))
    assert await wt.call(st, TOOL, "  ", client=Client()) == "Nothing to send."


def test_register(monkeypatch, tmp_path):
    p = tmp_path / "webhook_tools.json"
    p.write_text(json.dumps({"tools": [{"name": "do_thing", "description": "D", "url": "https://a", "key": "k"}]}))
    monkeypatch.setattr(wt, "path", lambda: str(p))
    got = []
    tools = SimpleNamespace(register=lambda name, desc, params, handler: got.append((name, desc, params["required"])))
    assert wt.register(tools, _state()) == 1
    assert got == [("do_thing", "D", ["text"])]
