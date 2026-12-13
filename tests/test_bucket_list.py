"""The bucket list: store, morning organizer, schedule, tools, routes, MCP tiers."""
import json
import os
from datetime import datetime
from types import SimpleNamespace

import pytest

from server.app import bucket_list as bl


@pytest.fixture
def store(tmp_path):
    return bl.BucketList(str(tmp_path / "bucket.json"))


# ---- store ------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_add_persists_and_keeps_the_words(store, tmp_path):
    item = await store.add("  see the   northern lights ", added_by="Pixel")
    assert item["text"] == item["title"] == "see the northern lights"
    assert item["status"] == "open" and item["new"] and item["added_by"] == "Pixel"
    again = bl.BucketList(store.path)
    assert again.get(item["id"])["text"] == "see the northern lights"
    assert oct(os.stat(store.path).st_mode & 0o777) == "0o600"


@pytest.mark.asyncio
async def test_same_words_again_is_the_same_item(store):
    a = await store.add("Learn to surf")
    b = await store.add("learn to surf")
    assert a["id"] == b["id"] and len(store.items()) == 1


@pytest.mark.asyncio
async def test_empty_add_is_refused(store):
    with pytest.raises(ValueError):
        await store.add("   ")


@pytest.mark.asyncio
async def test_update_done_and_back(store):
    item = await store.add("Run a marathon")
    done = await store.update(item["id"], status="done")
    assert done["status"] == "done" and done["done_at"]
    back = await store.update(item["id"], status="open")
    assert back["status"] == "open" and back["done_at"] is None
    assert await store.update("bffffffff", status="done") is None


@pytest.mark.asyncio
async def test_find_by_words_and_ambiguity(store):
    a = await store.add("Visit Japan in cherry blossom season")
    await store.add("Visit Iceland")
    assert [i["id"] for i in store.find("japan")] == [a["id"]]
    assert len(store.find("visit")) == 2
    assert store.find(a["id"])[0]["id"] == a["id"]
    assert store.find("kayak") == []


@pytest.mark.asyncio
async def test_listeners_hear_every_change(store):
    seen = []

    async def listen(change):
        seen.append(change["op"])
    store.listeners.append(listen)
    item = await store.add("Fly a glider")
    await store.update(item["id"], title="Glider flight")
    await store.remove(item["id"])
    assert seen == ["add", "update", "remove"]


# ---- organizer -----------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_organize_applies_titles_categories_and_merges(store):
    a = await store.add("i want to see the northern lights")
    b = await store.add("northern lights!!")
    c = await store.add("learn pottery")
    done = await store.add("swim with dolphins")
    await store.update(done["id"], status="done")
    sent = {}

    async def llm(messages):
        sent["msg"] = json.loads(messages[1]["content"])
        return "```json\n" + json.dumps({
            "categories": ["Travel", "Learning"],
            "items": [
                {"id": a["id"], "title": "See the northern lights", "category": "Travel",
                 "details": "Best Sep–Mar in Lapland", "priority": 1, "order": 1},
                {"id": b["id"], "merge_into": a["id"]},
                {"id": c["id"], "title": "Learn pottery", "category": "Learning", "priority": 3, "order": 1},
                {"id": "bdeadbeef", "title": "invented", "category": "X"},
            ],
            "summary": "Aurora season is on: a good time for the northern lights."}) + "\n```"

    report = await store.organize(llm)
    assert report == {"organized": 2, "merged": 1}
    assert {i["id"] for i in sent["msg"]["items"]} == {a["id"], b["id"], c["id"]}   # open only
    assert sent["msg"]["already_done"] == ["swim with dolphins"]
    lights = store.get(a["id"])
    assert lights["title"] == "See the northern lights" and lights["category"] == "Travel"
    assert lights["text"] == "i want to see the northern lights"          # own words kept
    assert lights["merged"] == ["northern lights!!"] and lights["new"] is False
    assert store.get(b["id"]) is None
    assert store.get(done["id"])["status"] == "done"                       # untouched
    snap = store.snapshot()
    assert snap["categories"] == ["Travel", "Learning"] and snap["summary"].startswith("Aurora")
    assert [i["id"] for i in snap["items"]] == [a["id"], c["id"], done["id"]]
    assert snap["organized_at"]


@pytest.mark.asyncio
async def test_new_items_lead_until_organized(store):
    a = await store.add("Old one")

    async def llm(_m):
        return json.dumps({"categories": ["Experiences"], "items": [
            {"id": a["id"], "title": "Old one", "category": "Experiences", "priority": 2}]})
    await store.organize(llm)
    b = await store.add("Brand new wish")
    assert [i["id"] for i in store.ordered()] == [b["id"], a["id"]]


@pytest.mark.asyncio
async def test_a_bad_answer_changes_nothing(store):
    a = await store.add("Learn the cello")

    async def llm(_m):
        return "Sure! Here are some ideas…"
    with pytest.raises(RuntimeError):
        await store.organize(llm)
    assert store.get(a["id"])["title"] == "Learn the cello" and store.get(a["id"])["new"]


def test_parse_plan_variants():
    assert bl.parse_plan('{"items": []}') == {"items": []}
    assert bl.parse_plan('Here:\n```json\n{"items": [], "summary": "x"}\n```')["summary"] == "x"
    assert bl.parse_plan("no json") is None
    assert bl.parse_plan('{"categories": []}') is None


@pytest.mark.asyncio
async def test_organize_empty_list_needs_no_model(store):
    async def llm(_m):
        raise AssertionError("not called")
    assert await store.organize(llm) == {"organized": 0, "merged": 0}


# ---- schedule ------------------------------------------------------------------------------

def test_due():
    now = datetime(2026, 12, 12, 7, 30)
    assert bl.due(now, "07:00", "")
    assert not bl.due(now, "07:00", "2026-12-12")
    assert bl.due(now, "07:00", "2026-12-11")
    assert not bl.due(now, "08:00", "")
    assert bl.due(now, "garbage", "")          # falls back to 07:00


def test_valid_time_and_setting():
    from server.app.settings import SettingError, validate
    assert bl.valid_time("7:05") and not bl.valid_time("25:00")
    assert validate("bucket_organize_time", "7:05") == "07:05"
    with pytest.raises(SettingError):
        validate("bucket_organize_time", "noon")
    assert validate("bucket_organize_enabled", False) is False


# ---- formatting ------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_format_and_card(store):
    a = await store.add("Learn pottery")
    b = await store.add("Hike the GR20")
    await store.update(b["id"], status="done")
    text = bl.format_list(store.snapshot())
    assert "1 open, 1 done" in text and "Learn pottery" in text and "GR20" not in text
    assert "GR20" in bl.format_list(store.snapshot(), include_done=True)
    c = bl.card(store.snapshot(), [a["id"]])
    assert c["domain"] == "bucket" and c["open"] == 1 and c["done"] == 1
    assert [g["name"] for g in c["categories"]] == ["New", "Done"] and c["touched"] == [a["id"]]


# ---- tools -----------------------------------------------------------------------------------

class _Tools:
    def __init__(self):
        self.t = {}

    def register(self, name, desc, params, fn):
        self.t[name] = fn


class _Sink:
    def __init__(self):
        self.extra_cards = []

    def add_card(self, c):
        self.extra_cards.append(c)


def _tool_state(store, sink=None, origin=None):
    pairing = SimpleNamespace(device_name=lambda tok: {"tok": "Kitchen tablet"}.get(tok))
    return SimpleNamespace(bucket=store, bucket_gate=bl.OrganizeGate(), webchat_sink=sink,
                           conversation=SimpleNamespace(_turn_origin=origin), pairing=pairing)


@pytest.mark.asyncio
async def test_tools_add_update_remove(store):
    from server.app import bucket_tools
    tools, shown = _Tools(), []

    async def targets(msg):
        shown.append(msg)
        return "kiosk"
    bucket_tools.register(tools, _tool_state(store, origin="tok"), targets)
    out = await tools.t["add_to_bucket_list"]({"text": "Visit Japan"})
    assert "Added" in out and store.items()[0]["added_by"] == "Kitchen tablet"
    assert "Ticked off" in await tools.t["update_bucket_item"]({"item": "japan", "done": True})
    assert store.items()[0]["status"] == "done"
    assert "Nothing" in await tools.t["update_bucket_item"]({"item": "mars"})
    assert "kiosk" in await tools.t["show_bucket_list"]({})
    assert shown == [{"type": "show_bucket_list", "duration_s": 45}]
    assert "Removed" in await tools.t["remove_from_bucket_list"]({"item": "japan"})
    assert store.items() == []


@pytest.mark.asyncio
async def test_tools_ask_when_ambiguous(store):
    from server.app import bucket_tools
    tools = _Tools()
    bucket_tools.register(tools, _tool_state(store), None)
    await store.add("Visit Japan")
    await store.add("Visit Peru")
    out = await tools.t["update_bucket_item"]({"item": "visit", "done": True})
    assert "More than one" in out and all(i["status"] == "open" for i in store.items())


@pytest.mark.asyncio
async def test_web_chat_turn_gets_one_card(store):
    from server.app import bucket_tools
    tools, sink = _Tools(), _Sink()
    bucket_tools.register(tools, _tool_state(store, sink=sink), None)
    await tools.t["add_to_bucket_list"]({"text": "Learn pottery"})
    await tools.t["add_to_bucket_list"]({"text": "Learn to sail"})
    out = await tools.t["show_bucket_list"]({})
    assert "card" in out
    cards = [c for c in sink.extra_cards if c["domain"] == "bucket"]
    assert len(cards) == 1 and len(cards[0]["touched"]) == 2
    assert all(i["added_by"] == "Web chat" for i in store.items())


@pytest.mark.asyncio
async def test_organize_tool_is_rate_limited(store, monkeypatch):
    from server.app import bucket_tools
    tools = _Tools()
    st = _tool_state(store)
    bucket_tools.register(tools, st, None)
    await store.add("Learn pottery")

    async def fake_llm(messages):
        item = json.loads(messages[1]["content"])["items"][0]
        return json.dumps({"categories": ["Learning"], "items": [
            {"id": item["id"], "title": "Learn pottery", "category": "Learning"}], "summary": "Try a class."})
    monkeypatch.setattr(bl, "model_caller", lambda state: fake_llm)
    assert "1 items sorted" in await tools.t["organize_bucket_list"]({})
    assert "moment ago" in await tools.t["organize_bucket_list"]({})


# ---- voice hints -------------------------------------------------------------------------------

@pytest.mark.parametrize("text,tool,args", [
    ("add see the northern lights to my bucket list", "add_to_bucket_list", {"text": "see the northern lights"}),
    ("put I want to learn to surf on our bucket list", "add_to_bucket_list", {"text": "learn to surf"}),
    ("show me my bucket list", "show_bucket_list", {}),
    ("what travel things are on our bucket list?", "list_bucket_list", {"spoken": True}),
    ("cross the pasta class off the bucket list", "update_bucket_item", None),
    ("close the bucket-list", "hide_bucket_list", {}),
])
def test_voice_hints(text, tool, args):
    from server.app.conversation import _match_intent_hint
    h = _match_intent_hint(text)
    assert h.tool == tool and h.guard_args == args


def test_unrelated_question_is_not_a_hint():
    from server.app.conversation import _match_intent_hint
    assert _match_intent_hint("what is a bucket?") is None


# ---- remote MCP ------------------------------------------------------------------------------------

def test_remote_tiers():
    from server.app import oauth_mcp as om
    assert "list_bucket_list" in om.TIER_TOOLS["read"]
    assert "add_to_bucket_list" not in om.TIER_TOOLS["read"]
    assert {"add_to_bucket_list", "update_bucket_item", "organize_bucket_list"} <= om.TIER_TOOLS["control"]


# ---- routes ------------------------------------------------------------------------------------

@pytest.fixture
def routes(store, monkeypatch):
    import sys
    from server.app import routes_bucket as rb
    st = SimpleNamespace(
        bucket=store, bucket_gate=bl.OrganizeGate(),
        pairing=SimpleNamespace(is_valid_token=lambda t: t in ("full", "watch"),
                                scope_allows=lambda t, p: t == "full",
                                device_name=lambda t: "Pixel" if t == "full" else "Watch"))
    monkeypatch.setitem(sys.modules, "server.app.main", SimpleNamespace(_get_state=lambda app: st))
    monkeypatch.delenv("HAL_REQUIRE_TOKEN", raising=False)
    return rb, st


def _req(token=None, body=None):
    headers = {"authorization": f"Bearer {token}"} if token else {}

    async def json_():
        return body or {}
    return SimpleNamespace(app=None, headers=headers, json=json_, query_params={}, cookies={})


@pytest.mark.asyncio
async def test_routes_add_patch_delete(routes):
    rb, st = routes
    r = await rb.post_bucket(_req("full", {"text": "Learn to sail"}))
    item = json.loads(r.body)
    assert r.status_code == 201 and item["added_by"] == "Pixel"
    r = await rb.patch_bucket(item["id"], _req("full", {"status": "done", "priority": 7}))
    assert json.loads(r.body)["status"] == "done" and json.loads(r.body)["priority"] is None
    snap = json.loads((await rb.get_bucket(_req("full"))).body)
    assert snap["items"][0]["id"] == item["id"]
    assert (await rb.delete_bucket(item["id"], _req("full"))).status_code == 204
    assert (await rb.delete_bucket(item["id"], _req("full"))).status_code == 404
    assert (await rb.patch_bucket("../x", _req("full", {}))).status_code == 404
    assert (await rb.post_bucket(_req("full", {"text": " "}))).status_code == 400


@pytest.mark.asyncio
async def test_routes_watch_is_refused_lan_is_open(routes):
    rb, _st = routes
    assert (await rb.get_bucket(_req("watch"))).status_code == 403
    r = await rb.post_bucket(_req(None, {"text": "Visit Rome"}))
    assert r.status_code == 201 and json.loads(r.body)["added_by"] == "Home network"


@pytest.mark.asyncio
async def test_routes_require_token_when_configured(routes, monkeypatch):
    rb, _st = routes
    monkeypatch.setenv("HAL_REQUIRE_TOKEN", "1")
    assert (await rb.get_bucket(_req(None))).status_code == 401
    assert (await rb.get_bucket(_req("full"))).status_code == 200


@pytest.mark.asyncio
async def test_route_organize_rate_limited_and_errors(routes, monkeypatch):
    rb, st = routes
    await st.bucket.add("Learn pottery")

    async def bad(_m):
        return "nope"
    monkeypatch.setattr(bl, "model_caller", lambda state: bad)
    assert (await rb.organize_bucket(_req("full"))).status_code == 503
    assert (await rb.organize_bucket(_req("full"))).status_code == 429


def test_hub_forwards_bucket_messages_and_proxies_the_list():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    src = (root / "rpi" / "audio_streamer" / "main.py").read_text()
    for t in ('"show_bucket_list"', '"hide_bucket_list"', '"bucket_updated"'):
        assert t in src
    assert 'add_get("/api/bucket", self._proxy_to_ai_server)' in src
    app = (root / "rpi" / "web" / "app.js").read_text()
    assert 'case "show_bucket_list"' in app and "window.HALBucket" in app


@pytest.mark.asyncio
async def test_prompt_line_and_spoken_list(store):
    assert "nothing open yet" in store.prompt_line()
    a = await store.add("Learn pottery")
    await store.add("Visit Rome")
    line = store.prompt_line()
    assert "Learn pottery; Visit Rome" in line and "NOT a Home Assistant to-do list" in line
    spoken = bl.spoken_list(store.snapshot())
    assert "2 open items" in spoken and a["id"] not in spoken
    assert bl.spoken_list(store.snapshot(), chat=True) == "Here's your bucket list: 2 open."


def test_prompt_extras_reach_the_voice_prompt():
    from server.app.conversation import ConversationManager
    cm = ConversationManager.__new__(ConversationManager)
    cm._system_prompt, cm.reply_hint, cm._context_summary = "persona", "", ""
    cm.prompt_extras = [lambda: "[bucket note]", lambda: 1 / 0]
    assert "[bucket note]" in cm._build_system_prompt()


@pytest.mark.asyncio
async def test_organize_with_nothing_open_clears_the_old_note(store):
    store.data.update(categories=["Travel"], summary="old note")
    async def llm(_m):
        raise AssertionError("not called")
    await store.organize(llm)
    assert store.data["categories"] == [] and store.data["summary"] == ""


def test_add_this_is_hint_only():
    from server.app.conversation import _match_intent_hint
    h = _match_intent_hint("add this to my bucket list")
    assert h.tool == "add_to_bucket_list" and h.guard_args is None and "attach=true" in h.sentence


# ---- who sees what ------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_private_items_reach_only_their_owner(tmp_path):
    from server.app.bucket_list import BucketList
    b = BucketList(str(tmp_path / "b.json"))
    shared = await b.add("See the northern lights", "Papa", owner="pP")
    secret = await b.add("Surprise trip for Mama", "Papa", owner="pP", private=True)
    house = await b.add("Learn to sail", "Kitchen")
    assert house["owner"] == "" and not house["private"] and not shared["private"]
    ids = lambda snap: [i["id"] for i in snap["items"]]
    assert set(ids(b.snapshot("pP"))) == {shared["id"], secret["id"], house["id"]}
    assert secret["id"] not in ids(b.snapshot("pM"))
    assert secret["id"] not in ids(b.snapshot(None))
    assert "Surprise" not in b.prompt_line(person="pM") and "Surprise" in b.prompt_line(person="pP")
    assert b.find("surprise", person="pM") == [] and b.find("surprise", person="pP")
    # someone else can't change or remove it, and can't see it to try
    assert await b.update(secret["id"], person="pM", status="done") is None
    assert not await b.remove(secret["id"], person="pM")
    # private without an owner is impossible
    anon = await b.add("Something", private=True)
    assert not anon["private"]
    # the same words from someone who can't see the private one make a new item
    again = await b.add("Surprise trip for Mama", "Mama", owner="pM")
    assert again["id"] != secret["id"]


@pytest.mark.asyncio
async def test_only_the_owner_changes_who_sees_it(tmp_path):
    from server.app.bucket_list import BucketList
    b = BucketList(str(tmp_path / "b.json"))
    mine = await b.add("Run a marathon", owner="pP")
    with pytest.raises(PermissionError):
        await b.update(mine["id"], person="pM", private=True)
    with pytest.raises(PermissionError):
        await b.update(mine["id"], person=None, private=True)
    assert (await b.update(mine["id"], person="pP", private=True))["private"]
    house = await b.add("Paint the fence")
    got = await b.update(house["id"], person="pM", private=True)   # a household item becomes Mama's
    assert got["owner"] == "pM" and got["private"]


@pytest.mark.asyncio
async def test_each_audience_is_organized_apart(tmp_path):
    import json as _json
    from server.app.bucket_list import BucketList
    b = BucketList(str(tmp_path / "b.json"))
    await b.add("Visit Japan")
    await b.add("Secret: propose in Kyoto", owner="pP", private=True)
    seen = []

    async def llm(messages):
        given = _json.loads(messages[-1]["content"])["items"]
        seen.append([i["text"] for i in given])
        return _json.dumps({"categories": ["Travel"], "summary": "note for " + given[0]["text"],
                            "items": [{"id": i["id"], "title": i["text"], "category": "Travel",
                                       "priority": 2, "order": 1} for i in given]})
    await b.organize(llm)
    assert sorted(map(len, seen)) == [1, 1]            # never mixed in one request
    assert "Kyoto" not in b.snapshot("pM")["summary"]
    assert "Kyoto" in b.snapshot("pP")["summary"] and "Japan" in b.snapshot("pP")["summary"]
