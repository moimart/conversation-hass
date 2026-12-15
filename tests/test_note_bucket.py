"""Voice notes → bucket list: the local model picks wishes out of a note."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from server.app import bucket_list as bl
from server.app import note_bucket as nb


def _llm(answer, seen=None):
    async def llm(messages):
        if seen is not None:
            seen.append(messages)
        return answer
    return llm


@pytest.fixture
def state(tmp_path):
    return SimpleNamespace(bucket=bl.BucketList(str(tmp_path / "b.json")),
                           runtime_config={})


def test_parse_wishes_tolerates_fences_and_junk():
    raw = '```json\n{"wishes": ["See the  northern lights", "see the northern lights", 3, ""]}\n```'
    assert nb.parse_wishes(raw) == ["See the northern lights"]
    assert nb.parse_wishes("no idea") == []
    assert nb.parse_wishes('{"wishes": "x"}') == []
    many = json.dumps({"wishes": [f"wish {i}" for i in range(15)]})
    assert len(nb.parse_wishes(many)) == nb.MAX_WISHES


@pytest.mark.asyncio
async def test_wish_in_a_household_note_becomes_a_shared_item(state):
    await state.bucket.add("Learn to surf")
    seen = []
    note = {"id": 4, "text": "buy milk, and one day I want to see the northern lights",
            "origin": "Kitchen Phone", "owner": "", "private": False}
    added = await nb.from_note(state, note, _llm('{"wishes": ["See the northern lights"]}', seen))
    assert [i["title"] for i in added] == ["See the northern lights"]
    assert added[0]["added_by"] == "Kitchen Phone" and not added[0]["private"]
    payload = json.loads(seen[0][1]["content"])
    assert payload["note"].startswith("buy milk") and payload["already_on_list"] == ["Learn to surf"]


@pytest.mark.asyncio
async def test_private_note_gives_private_items_for_its_owner(state):
    note = {"id": 5, "text": "I'd love to learn Japanese", "origin": "Pixel",
            "owner": "p1", "private": True}
    added = await nb.from_note(state, note, _llm('{"wishes": ["Learn Japanese"]}'))
    assert added[0]["owner"] == "p1" and added[0]["private"] is True


@pytest.mark.asyncio
async def test_nothing_to_do_adds_nothing(state):
    note = {"id": 6, "text": "the weather was lovely today", "origin": "x"}
    assert await nb.from_note(state, note, _llm('{"wishes": []}')) == []
    assert state.bucket.items() == []


@pytest.mark.asyncio
async def test_switched_off_skips_the_model(state):
    state.runtime_config = {"notes_to_bucket": False}
    called = []
    assert await nb.from_note(state, {"text": "see Rome"}, _llm('{"wishes": ["See Rome"]}', called)) == []
    assert called == [] and nb.schedule(state, {"text": "see Rome"}) is None


@pytest.mark.asyncio
async def test_schedule_never_raises(state, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("model down")
    monkeypatch.setattr(nb, "from_note", boom)
    task = nb.schedule(state, {"text": "see Rome"})
    await task                                   # swallowed + logged
    assert task.exception() is None


def test_setting_is_on_the_page_and_talks_behaviour():
    from server.app import runtime_config, settings
    assert runtime_config.DEFAULT_KEYS["notes_to_bucket"][1] is True
    s = {x["key"]: x for x in settings.schema()}
    assert "notes_to_bucket" in s
