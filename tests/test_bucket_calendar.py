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
                    {"entity_id": "calendar.papa", "name": "Papa"},
                    {"entity_id": "calendar.moises_martinez", "name": "Moises martinez"},
                    {"entity_id": "calendar.garbage", "name": "Garbage"}]
        self.asked = []

        async def ask(state, messages):
            self.asked.append(json.loads(messages[1]["content"]))
            return self.answer
        self.answer = '{"calendar": "calendar.family", "why": "a household appointment"}'
        monkeypatch.setattr(calendar_ha, "create_event", create_event)
        monkeypatch.setattr(calendar_ha, "fetch_calendar_events", fetch)
        monkeypatch.setattr(calendar_ha, "list_calendars", cals)
        monkeypatch.setattr(calendar_ha, "writable_calendars", cals)
        monkeypatch.setattr(bc, "ask_model", ask)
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
    state.people.update(papa, calendar="off")
    item_id, att_id = await _share_picture(store, tmp_path, owner=papa, private=True)
    assert ha.created == []                         # Papa said no: never the family one either
    state.people.update(papa, calendar="calendar.moises_martinez")
    assert await bc.sync_all(state, store) == 1
    assert ha.created[0]["entity"] == "calendar.moises_martinez"


@pytest.mark.asyncio
async def test_off_means_nothing_is_added(setup, tmp_path, monkeypatch):
    state, store, _ = setup
    state.runtime_config["bucket_calendar"] = "off"
    ha = FakeHA().install(monkeypatch)
    item_id, _ = await _share_picture(store, tmp_path)
    assert ha.created == [] and ha.asked == []
    assert store.get(item_id)["attachments"][0]["calendar"]["status"] == "none"
    assert store.get(item_id)["attachments"][0]["seen"]["event"]["date"] == "2027-04-27"
    state.runtime_config["bucket_calendar"] = ""            # switched to automatic later → goes in
    assert await bc.sync_all(state, store) == 1


@pytest.mark.asyncio
async def test_automatic_lets_the_model_pick_among_writable_calendars(setup, tmp_path, monkeypatch):
    state, store, _ = setup
    state.runtime_config["bucket_calendar"] = ""
    ha = FakeHA().install(monkeypatch)
    item_id, _ = await _share_picture(store, tmp_path)
    assert ha.created[0]["entity"] == "calendar.family"
    asked = ha.asked[0]
    assert asked["event"]["title"].startswith("Zahnarzt") and asked["household"] == ["Papa"]
    assert {c["id"] for c in asked["calendars"]} >= {"calendar.family", "calendar.garbage"}
    rec = store.get(item_id)["attachments"][0]["calendar"]
    assert rec["status"] == "added" and rec["why"] == "a household appointment" and rec["setting"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ['{"calendar": null, "why": "nothing fits"}',
                                    '{"calendar": "calendar.made_up"}', "no idea"])
async def test_automatic_adds_nothing_when_the_model_finds_no_fit(setup, tmp_path, monkeypatch, answer):
    state, store, _ = setup
    state.runtime_config["bucket_calendar"] = ""
    ha = FakeHA().install(monkeypatch)
    ha.answer = answer
    item_id, _ = await _share_picture(store, tmp_path)
    assert ha.created == [] and store.get(item_id)["attachments"][0]["calendar"]["status"] == "none"
    await bc.sync_all(state, store)                          # not asked again until the setting changes
    assert len(ha.asked) == 1


@pytest.mark.asyncio
async def test_automatic_private_items_only_go_to_a_calendar_with_the_owners_name(setup, tmp_path, monkeypatch):
    state, store, papa = setup
    ha = FakeHA().install(monkeypatch)
    item_id, _ = await _share_picture(store, tmp_path, owner=papa, private=True)
    assert ha.created[0]["entity"] == "calendar.papa" and ha.asked == []   # never the model, never Family
    mama = state.people.add("Moises")
    item2, _ = await _share_picture(store, tmp_path, owner=mama, private=True)
    assert ha.created[1]["entity"] == "calendar.moises_martinez"
    abuela = state.people.add("Abuela")
    item3, _ = await _share_picture(store, tmp_path, owner=abuela, private=True)
    assert len(ha.created) == 2
    assert store.get(item3)["attachments"][0]["calendar"]["status"] == "none"


def test_own_calendar():
    cals = [{"entity_id": "calendar.family", "name": "Family"},
            {"entity_id": "calendar.ernesto_s_stundenplan", "name": "Ernesto's stundenplan"},
            {"entity_id": "calendar.anna_work", "name": "Anna work"},
            {"entity_id": "calendar.anna", "name": "Anna"}]
    assert bc.own_calendar("Ernesto", cals) == "calendar.ernesto_s_stundenplan"
    assert bc.own_calendar("Anna", cals) == ""              # two of hers: don't guess
    assert bc.own_calendar("Papa", cals) == ""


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
    state.runtime_config["bucket_calendar"] = "calendar.moises_martinez"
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
    assert st.validate("bucket_calendar", "off") == "off"
    with pytest.raises(st.SettingError):
        st.validate("bucket_calendar", "light.kitchen")
    ppl = People(str(tmp_path / "p.json"))
    pid = ppl.add("Mama")
    with pytest.raises(PeopleError):
        ppl.update(pid, calendar="switch.x")
    assert ppl.update(pid, calendar="calendar.mama")["calendar"] == "calendar.mama"
    assert ppl.summary()[0]["calendar"] == "calendar.mama"


@pytest.mark.asyncio
async def test_a_house_without_calendars_catches_up_when_it_gets_one(setup, tmp_path, monkeypatch):
    state, store, _ = setup
    state.runtime_config["bucket_calendar"] = ""
    ha = FakeHA().install(monkeypatch)
    house = []

    async def cals(**_):
        return list(house)
    monkeypatch.setattr(calendar_ha, "writable_calendars", cals)
    item_id, _ = await _share_picture(store, tmp_path)
    rec = store.get(item_id)["attachments"][0]["calendar"]
    assert rec["status"] == "none" and "no calendar" in rec["why"] and ha.created == [] and ha.asked == []
    assert store.get(item_id)["attachments"][0]["seen"]["description"]       # the rest still works
    await bc.sync_all(state, store)
    assert ha.created == []
    house.append({"entity_id": "calendar.family", "name": "Family"})          # first calendar added
    assert await bc.sync_all(state, store) == 1
    assert ha.created[0]["entity"] == "calendar.family"


# ---- an event in the item's own words -----------------------------------------------------

def test_worth_reading_only_with_a_time_or_a_calendar_ask():
    assert bc.worth_reading("Go to the furniture shop tomorrow at 11am with Sam")
    assert bc.worth_reading("Dentist next Friday, put it in the calendar")
    assert bc.worth_reading("Pick up Alex at 2:30")
    assert not bc.worth_reading("Tomorrow buy bread")
    assert not bc.worth_reading("See the northern lights")


@pytest.mark.asyncio
async def test_a_dated_plan_in_the_text_goes_into_the_calendar(setup, monkeypatch):
    """"Go to the furniture shop tomorrow in the morning at 11am with Sam and Kim.
    Add it to the calendar" was only a list item."""
    state, store, _ = setup
    ha = FakeHA().install(monkeypatch)
    ha.answer = json.dumps({"event": {"title": "Furniture shop with Sam and Kim", "date": "2026-12-15",
                                      "time": "11:00", "end_time": "", "location": "Furniture shop"}})
    item = await store.add("Go to the furniture shop tomorrow in the morning at 11am with Sam and Kim. Add it to the calendar")
    assert await bc.sync_item_text(state, store, item["id"]) == "added"
    assert ha.asked[0]["text"].startswith("Go to the furniture shop") and "written_on" in ha.asked[0]
    ev = ha.created[0]
    assert ev["entity"] == "calendar.family" and ev["summary"] == "Furniture shop with Sam and Kim"
    assert ev["start"] == datetime(2026, 12, 15, 11, 0) and not ev["all_day"]
    rec = store.get(item["id"])["calendar"]
    assert rec["status"] == "added"
    assert bl.attachment_summary(store.get(item["id"]))[0].startswith("in the calendar Family: Furniture shop")
    # read once: no second event, no second model call
    assert await bc.sync_item_text(state, store, item["id"]) == ""
    assert len(ha.created) == 1 and len(ha.asked) == 1


@pytest.mark.asyncio
async def test_no_event_or_a_day_without_time_stays_a_list_item(setup, monkeypatch):
    state, store, _ = setup
    ha = FakeHA().install(monkeypatch)
    ha.answer = json.dumps({"event": {"title": "Pick up Alex", "date": "2026-12-15", "time": "",
                                      "end_time": "", "location": ""}})
    item = await store.add("Pick up Alex tomorrow at school 2:30 or so")   # model gave no time
    assert await bc.sync_item_text(state, store, item["id"]) == ""
    assert store.get(item["id"])["calendar"]["status"] == "no-event" and ha.created == []
    bread = await store.add("Tomorrow buy bread")         # never even asked
    assert await bc.sync_item_text(state, store, bread["id"]) == ""
    assert len(ha.asked) == 1 and "calendar" not in store.get(bread["id"])
