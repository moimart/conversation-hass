"""Entity cards in the web chat (server/app/webchat_cards.py)."""
import asyncio

import pytest

from server.app import webchat_cards as wcc


def test_ids_in_finds_card_domains_only():
    args = {"domain": "light", "entity_id": ["light.office", "sensor.temp"],
            "data": {"target": {"entity_id": "media_player.living_room"}}, "x": "switch.fan and climate.hall"}
    assert wcc.ids_in(args) == ["light.office", "media_player.living_room", "switch.fan", "climate.hall"]
    assert wcc.ids_in({"entity_id": "camera.door"}) == []


def test_tracker_and_pick():
    t = wcc.Tracker()
    t.note("ha_search", {"query": "office"}, "light.office_lights, light.office_desk, switch.office_fan")
    assert t.touched == [] and not t.acted
    t.note("ha_call_service", {"domain": "light", "service": "turn_on", "entity_id": "light.office_lights"}, "ok")
    assert t.touched == ["light.office_lights"] and t.acted
    names = {"light.office_desk": "Office Desk", "switch.office_fan": "Office Fan"}
    # touched always; seen only when the reply names it
    assert wcc.pick(t, "Office lights are on and the office desk is off.", names) == \
        ["light.office_lights", "light.office_desk"]
    t2 = wcc.Tracker()
    t2.note("ha_get_state", {"entity_id": "climate.office"}, "{}")
    assert not t2.acted and t2.touched == ["climate.office"]


def test_pick_caps_cards():
    t = wcc.Tracker()
    t.note("ha_bulk_control", {"entity_ids": [f"light.l{i}" for i in range(10)]}, "")
    assert len(wcc.pick(t, "", {})) == wcc.MAX_CARDS


def test_light_card_colour_and_brightness():
    c = wcc.card_for({"entity_id": "light.office", "state": "on", "attributes": {
        "friendly_name": "Office", "brightness": 177, "rgb_color": [253, 255, 21], "color_mode": "hs"}})
    assert c["on"] and c["brightness"] == 69 and c["color"] == "#fdff15"
    warm = wcc.card_for({"entity_id": "light.k", "state": "on", "attributes": {
        "brightness": 255, "color_mode": "color_temp", "color_temp_kelvin": 2700, "rgb_color": [255, 167, 87]}})
    assert warm["kelvin"] == 2700 and warm["brightness"] == 100 and warm["color"].startswith("#ff")
    plain = wcc.card_for({"entity_id": "light.p", "state": "on", "attributes": {"brightness": 3}})
    assert plain["color"] == "#ffd6a0" and plain["brightness"] == 1
    off = wcc.card_for({"entity_id": "light.o", "state": "off", "attributes": {"friendly_name": "O"}})
    assert off["on"] is False and "color" not in off and off["available"]
    gone = wcc.card_for({"entity_id": "switch.s", "state": "unavailable", "attributes": {}})
    assert gone["available"] is False


def test_colours_are_built_not_passed_through():
    c = wcc.card_for({"entity_id": "light.x", "state": "on", "attributes": {
        "rgb_color": ["url(javascript:1)", 2, 3]}})
    assert c["color"] == "#ffd6a0"
    c = wcc.card_for({"entity_id": "light.x", "state": "on", "attributes": {"rgb_color": [999, -5, 12.6]}})
    assert c["color"] == "#ff000d"


def test_kelvin_rgb_runs_warm_to_cool():
    warm, cool = wcc.kelvin_rgb(2000), wcc.kelvin_rgb(6500)
    assert warm[0] == 255 and warm[2] < cool[2]


def test_climate_and_media_cards():
    c = wcc.card_for({"entity_id": "climate.office", "state": "heat", "attributes": {
        "friendly_name": "Office Thermostat", "current_temperature": 24.5, "temperature": 23.5,
        "hvac_action": "heating", "min_temp": 7, "max_temp": 35}})
    assert (c["mode"], c["action"], c["current"], c["target"], c["min"]) == ("heat", "heating", 24.5, 23.5, 7)
    m = wcc.card_for({"entity_id": "media_player.white", "state": "playing", "attributes": {
        "media_title": "Swans Migrating", "media_artist": "GSO", "volume_level": 0.47}})
    assert m["title"] == "Swans Migrating" and m["volume"] == 47
    idle = wcc.card_for({"entity_id": "media_player.white", "state": "idle", "attributes": {
        "media_title": "Old track", "volume_level": 0.2}})
    assert idle["title"] == "" and idle["volume"] == 20
    assert wcc.card_for({"entity_id": "sensor.x", "state": "1"}) is None


class _Resp:
    def __init__(self, code, data=None, content=b""):
        self.status_code, self._d, self.content = code, data, content

    def json(self):
        return self._d


@pytest.mark.asyncio
async def test_collect_fetches_state_and_art(tmp_path, monkeypatch):
    states = {
        "light.office": {"entity_id": "light.office", "state": "on",
                         "attributes": {"friendly_name": "Office", "brightness": 255, "rgb_color": [255, 0, 0]}},
        "media_player.den": {"entity_id": "media_player.den", "state": "playing",
                             "attributes": {"friendly_name": "Den", "media_title": "Song",
                                            "entity_picture": "/api/media_player_proxy/media_player.den?token=x"}},
    }
    calls = []

    class Client:
        def __init__(self, **kw):
            assert kw["headers"]["Authorization"] == "Bearer tok"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            calls.append(url)
            if "/api/states/" in url:
                e = url.rsplit("/", 1)[1]
                return _Resp(200, states[e]) if e in states else _Resp(404)
            return _Resp(200, content=b"img")

    import httpx
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setenv("HA_URL", "http://ha:8123/")
    monkeypatch.setenv("HA_TOKEN", "tok")

    async def fake_make_image(src, dst, edge=1600):
        open(dst, "wb").write(b"jpg")
        return True
    from server.app import webchat
    monkeypatch.setattr(webchat, "make_image", fake_make_image)

    t = wcc.Tracker()
    t.note("ha_get_state", {"entity_id": "light.office"}, "")
    t.note("ha_search", {"q": "den"}, "media_player.den light.missing")
    cards = await wcc.collect(t, "The Den is playing Song.", str(tmp_path), lambda ext: "out-0123456789ab.jpg")
    assert [c["entity_id"] for c in cards] == ["light.office", "media_player.den"]
    assert cards[0]["color"] == "#ff0000"
    assert cards[1]["art"] == "out-0123456789ab.jpg" and (tmp_path / "out-0123456789ab.jpg").exists()
    assert "http://ha:8123/api/media_player_proxy/media_player.den?token=x" in calls


@pytest.mark.asyncio
async def test_collect_without_ha_or_entities(monkeypatch, tmp_path):
    monkeypatch.delenv("HA_URL", raising=False)
    t = wcc.Tracker()
    assert await wcc.collect(t, "", str(tmp_path), None) == []
    t.note("x", {"entity_id": "light.a"}, "")
    assert await wcc.collect(t, "", str(tmp_path), None) == []


@pytest.mark.asyncio
async def test_agent_mcp_notes_tools_during_a_web_turn():
    from types import SimpleNamespace
    from server.app import agent_mcp
    import mcp.types as types

    class MCP:
        _tool_to_server = {"ha_call_service": "home-assistant"}
        tools_for_llm = []

        async def call_tool(self, name, args):
            return "done"
    noted = []
    sink = SimpleNamespace(note_tool=lambda *a: noted.append(a))
    state = SimpleNamespace(conversation=SimpleNamespace(mcp=MCP()), webchat_sink=sink)
    server = agent_mcp.build_server(state)
    handler = server.request_handlers[types.CallToolRequest]
    req = types.CallToolRequest(method="tools/call", params=types.CallToolRequestParams(
        name="ha_call_service", arguments={"entity_id": "light.office"}))
    await handler(req)
    assert noted == [("ha_call_service", {"entity_id": "light.office"}, "done")]


def test_calendar_card_keeps_house_time_and_sanitises():
    data = {"view": "week", "title": "Dec 7 – 13", "source_label": "All calendars",
            "range_start": "2026-12-07", "range_days": 7,
            "events": [
                {"summary": "Dentist", "start": "2026-12-09T15:30:00+01:00", "end": "2026-12-09T16:15:00+01:00",
                 "all_day": False, "calendar_friendly_name": "Family", "color_idx": 7},
                {"summary": "Trip", "start": "2026-12-11", "end": "2026-12-14", "all_day": True,
                 "calendar_friendly_name": "Work", "color_idx": "x"},
                {"summary": "broken", "start": "<script>", "all_day": False},
                {"summary": "", "start": "2026-12-12T09:00:00Z", "end": "", "all_day": False},
            ]}
    c = wcc.calendar_card(data)
    assert (c["domain"], c["view"], c["start"], c["days"]) == ("calendar", "week", "2026-12-07", 7)
    d, t, x = c["events"][0], c["events"][1], c["events"][2]
    assert (d["date"], d["time"], d["end_time"], d["c"]) == ("2026-12-09", "15:30", "16:15", 1)
    assert (t["date"], t["end_date"], t["time"], t["all_day"], t["c"]) == ("2026-12-11", "2026-12-14", "", True, 0)
    assert len(c["events"]) == 3 and x["summary"] == "(untitled)" and x["end_date"] == "2026-12-12"
    assert wcc.calendar_card({"range_start": "nope"}) is None
    big = wcc.calendar_card({"range_start": "2026-12-01", "range_days": 999, "view": "evil",
                             "events": [{"start": "2026-12-01"}] * 130})
    assert big["days"] == 42 and big["view"] == "month" and len(big["events"]) == wcc.MAX_EVENTS and big["more"] == 10


@pytest.mark.asyncio
async def test_calendar_events_reports_its_range(monkeypatch):
    from types import SimpleNamespace
    from server.app import calendar_ha

    async def cals():
        return []

    async def evs(ids, start, end):
        return []
    monkeypatch.setattr(calendar_ha, "list_calendars", cals)
    monkeypatch.setattr(calendar_ha, "fetch_calendar_events", evs)
    st = SimpleNamespace(runtime_config={})
    out = await calendar_ha.calendar_events(st, "week", "", "2026-12-10")
    assert out["range_start"] == "2026-12-07" and out["range_days"] == 7


# ---- cards as controls ------------------------------------------------------------------

def _st(eid, state="on", **attrs):
    return {"entity_id": eid, "state": state, "attributes": {"friendly_name": "X", **attrs}}


def test_light_and_switch_controls():
    assert wcc.service_for(_st("light.a", "on", brightness=100), "toggle") == ("light", "turn_off", {"entity_id": "light.a"})
    assert wcc.service_for(_st("switch.f", "off"), "toggle") == ("switch", "turn_on", {"entity_id": "switch.f"})
    assert wcc.service_for(_st("light.a", "on"), "brightness", 250)[2]["brightness_pct"] == 100
    assert wcc.service_for(_st("light.a", "on"), "brightness", "-3")[2]["brightness_pct"] == 1
    with pytest.raises(wcc.BadAction):
        wcc.service_for(_st("light.a"), "brightness", "lots")
    with pytest.raises(wcc.BadAction):
        wcc.service_for(_st("switch.f"), "brightness", 50)        # switches don't dim
    with pytest.raises(wcc.BadAction):
        wcc.service_for(_st("light.a", "unavailable"), "toggle")
    with pytest.raises(wcc.BadAction):
        wcc.service_for(_st("lock.door", "locked"), "toggle")      # never a lock


def test_thermostat_controls_stay_in_range():
    st = _st("climate.hall", "heat", temperature=20, min_temp=7, max_temp=30, target_temp_step=0.5,
             hvac_modes=["off", "heat", "auto", "Bad Mode!"])
    assert wcc.card_for(st)["modes"] == ["off", "heat", "auto"]
    assert wcc.service_for(st, "target", 21.3) == ("climate", "set_temperature", {"entity_id": "climate.hall", "temperature": 21.5})
    assert wcc.service_for(st, "target", 99)[2]["temperature"] == 30
    assert wcc.service_for(st, "mode", "off") == ("climate", "set_hvac_mode", {"entity_id": "climate.hall", "hvac_mode": "off"})
    with pytest.raises(wcc.BadAction):
        wcc.service_for(st, "mode", "cool")
    dual = _st("climate.hall", "heat_cool", target_temp_low=19, target_temp_high=24)
    with pytest.raises(wcc.BadAction):
        wcc.service_for(dual, "target", 21)


def test_player_controls_follow_its_features():
    assert wcc.media_controls(0) == []
    assert wcc.media_controls(1 | 4 | 8 | 16 | 32) == ["previous", "play_pause", "next", "volume", "mute"]
    st = _st("media_player.lr", "playing", supported_features=1 | 4 | 8, volume_level=0.3, is_volume_muted=True)
    assert wcc.card_for(st)["controls"] == ["play_pause", "volume", "mute"]
    assert wcc.service_for(st, "play_pause")[1] == "media_play_pause"
    assert wcc.service_for(st, "volume", 45)[2]["volume_level"] == 0.45
    assert wcc.service_for(st, "mute")[2]["is_volume_muted"] is False
    with pytest.raises(wcc.BadAction):
        wcc.service_for(st, "next")                               # not supported by this player
