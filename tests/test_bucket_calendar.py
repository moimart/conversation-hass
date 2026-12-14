"""Dates found in bucket-list pictures → a Home Assistant calendar."""
import asyncio
import io
import json
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from server.app import bucket_calendar as bc
from server.app import bucket_list as bl
from server.app import bucket_media as bm
from server.app import calendar_ha
from server.app.people import People

TODAY = date(2026, 12, 14)

CARD = {"description": "A dental appointment card.", "place": "", "activity": "", "tags": ["dentist"],
        "text": "Ihr nächster Zahnarzttermin 27.4. 9:30", "wish": "Go to the dentist",
        "event": {"title": "Zahnarzt (Dr. Pakzad)", "date": "2027-04-27", "time": "9:30",
                  "end_time": "", "location": "Albulaweg 31, Berlin"}}


def _png() -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (600, 400), (240, 240, 240)).save(buf, "PNG")
    return buf.getvalue()


class FakeHA:
    def __init__(self, existing=None, error=None):
        self.created, self.existing, self.error = [], existing or [], error

    def install(self, monkeypatch):
        async def create_event(entity, summary, start, end, *, all_day, description="", location=""):
            self.created.append(dict(entity=entity, summary=summary, start=start, end=end,
                                     all_day=all_day, location=location))
            return self.error

        async def fetch(entities, lo, hi):
            return [e for e in self.existing if e["calendar_entity"] in entities]

        async def cals(**_):
            return [{"entity_id": "calendar.family", "name": "Family"},
                    {"entity_id": "calendar.papa", "name": "Papa"}]
        monkeypatch.setattr(calendar_ha, "create_event", create_event)
        monkeypatch.setattr(calendar_ha, "fetch_calendar_events", fetch)
        monkeypatch.setattr(calendar_ha, "list_calendars", cals)
        monkeypatch.setattr(bc, "date", SimpleNamespace(today=lambda: TODAY, fromisoformat=date.fromisoformat))
        return self


@pytest.fixture
def setup(tmp_path):
    store = bl.BucketList(str(tmp_path / "bucket.json"))
    people = People(str(tmp_path / "people.json"))
    papa = people.add("Papa", admin=True)
    state = SimpleNamespace(runtime_config={"bucket_calendar": "calendar.family"}, people=people, bucket=store)

    async def looker(path):
        return json.dumps(CARD)
    store.looker = looker

    async def seen(item_id, att_id):
        await bc.sync_attachment(state, store, item_id, att_id)
    store.on_seen = seen
    return state, store, papa


async def _drain():
    for _ in range(200):
        if not bm._tasks:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("background work didn't finish")


async def _share_picture(store, tmp_path, **kw):
    item = await store.add("", added_by="Pixel", shared=True, **kw)
    raw = tmp_path / "card.in"
    raw.write_bytes(_png())
    att = await bm.attach_file(store, item["id"], str(raw), "image/png")
    await _drain()
    return item["id"], att["id"]


@pytest.mark.asyncio
async def test_a_dated_picture_lands_in_the_household_calendar(setup, tmp_path, monkeypatch):
    state, store, _ = setup
    ha = FakeHA().install(monkeypatch)
    item_id, att_id = await _share_picture(store, tmp_path)
    assert len(ha.created) == 1
    ev = ha.created[0]
    assert ev["entity"] == "calendar.family" and ev["summary"] == "Zahnarzt (Dr. Pakzad)"
    assert ev["start"] == datetime(2027, 4, 27, 9, 30) and ev["end"] == datetime(2027, 4, 27, 10, 30)
    assert not ev["all_day"] and ev["location"] == "Albulaweg 31, Berlin"
    cal = store.get(item_id)["attachments"][0]["calendar"]
    assert cal["status"] == "added" and cal["name"] == "Family"
    assert "in the calendar Family: Zahnarzt" in bl.attachment_summary(store.get(item_id))[0]
    # looking again / syncing again never adds it twice
    assert await bc.sync_attachment(state, store, item_id, att_id) == ""
    await bc.sync_all(state, store)
    assert len(ha.created) == 1


@pytest.mark.asyncio
async def test_private_items_only_go_to_the_owners_calendar(setup, tmp_path, monkeypatch):
    state, store, papa = setup
    ha = FakeHA().install(monkeypatch)
    item_id, att_id = await _share_picture(store, tmp_path, owner=papa, private=True)
    assert ha.created == []                         # Papa has no calendar: never the family one
    state.people.update(papa, calendar="calendar.papa")
    assert await bc.sync_all(state, store) == 1
    assert ha.created[0]["entity"] == "calendar.papa"


@pytest.mark.asyncio
async def test_no_calendar_chosen_means_nothing_happens(setup, tmp_path, monkeypatch):
    state, store, _ = setup
    state.runtime_config["bucket_calendar"] = ""
    ha = FakeHA().install(monkeypatch)
    item_id, _ = await _share_picture(store, tmp_path)
    assert ha.created == [] and "calendar" not in store.get(item_id)["attachments"][0]
    assert store.get(item_id)["attachments"][0]["seen"]["event"]["date"] == "2027-04-27"


@pytest.mark.asyncio
async def test_an_event_already_there_is_not_added(setup, tmp_path, monkeypatch):
    state, store, _ = setup
    ha = FakeHA(existing=[{"calendar_entity": "calendar.family", "summary": "Zahnarzt Pakzad"}]).install(monkeypatch)
    item_id, _ = await _share_picture(store, tmp_path)
    assert ha.created == [] and store.get(item_id)["attachments"][0]["calendar"]["status"] == "exists"


@pytest.mark.asyncio
async def test_a_failure_is_kept_and_retried_only_on_another_calendar(setup, tmp_path, monkeypatch):
    state, store, _ = setup
    ha = FakeHA(error="that calendar doesn't take new events").install(monkeypatch)
    item_id, att_id = await _share_picture(store, tmp_path)
    cal = store.get(item_id)["attachments"][0]["calendar"]
    assert cal["status"] == "failed" and "doesn't take" in bl.attachment_summary(store.get(item_id))[0]
    await bc.sync_all(state, store)
    assert len(ha.created) == 1
    ha.error = None
    state.runtime_config["bucket_calendar"] = "calendar.papa"
    await bc.sync_all(state, store)
    assert len(ha.created) == 2 and store.get(item_id)["attachments"][0]["calendar"]["status"] == "added"


def test_when():
    ev = bc.clean_event({"title": "Concert", "date": "2027-01-10", "time": "", "end_time": ""})
    assert bc.when(ev, TODAY) == (date(2027, 1, 10), date(2027, 1, 11), True)
    assert bc.when(dict(ev, date="2026-12-01"), TODAY) is None          # past
    assert bc.when(dict(ev, date="2030-01-01"), TODAY) is None          # too far out
    timed = bc.clean_event({"title": "Gig", "date": "2027-01-10", "time": "20:00", "end_time": "23:15"})
    assert bc.when(timed, TODAY)[1] == datetime(2027, 1, 10, 23, 15)
    assert bc.clean_event({"title": "x", "date": "27.4."}) is None
    assert bc.clean_event({"title": "", "date": "2027-04-27"}) is None
    assert bc.clean_event(None) is None


def test_pictures_seen_by_the_old_prompt_are_looked_at_again():
    att = {"kind": "image", "status": "ready", "seen": {"description": "x"}}
    assert bm.needs_look(att)
    assert not bm.needs_look(dict(att, seen={"description": "x", "v": bm.SEEN_VERSION}))


def test_settings_and_people_accept_only_calendars(tmp_path):
    from server.app import settings as st
    from server.app.people import PeopleError
    assert st.validate("bucket_calendar", "calendar.family") == "calendar.family"
    assert st.validate("bucket_calendar", "") == ""
    with pytest.raises(st.SettingError):
        st.validate("bucket_calendar", "light.kitchen")
    ppl = People(str(tmp_path / "p.json"))
    pid = ppl.add("Mama")
    with pytest.raises(PeopleError):
        ppl.update(pid, calendar="switch.x")
    assert ppl.update(pid, calendar="calendar.mama")["calendar"] == "calendar.mama"
    assert ppl.summary()[0]["calendar"] == "calendar.mama"
