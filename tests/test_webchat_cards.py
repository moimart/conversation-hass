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


def test_collect_fetches_state_and_art(tmp_path, monkeypatch):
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
    cards = asyncio.run(wcc.collect(t, "The Den is playing Song.", str(tmp_path), lambda ext: "out-0123456789ab.jpg"))
    assert [c["entity_id"] for c in cards] == ["light.office", "media_player.den"]
    assert cards[0]["color"] == "#ff0000"
    assert cards[1]["art"] == "out-0123456789ab.jpg" and (tmp_path / "out-0123456789ab.jpg").exists()
    assert "http://ha:8123/api/media_player_proxy/media_player.den?token=x" in calls


def test_collect_without_ha_or_entities(monkeypatch, tmp_path):
    monkeypatch.delenv("HA_URL", raising=False)
    t = wcc.Tracker()
    assert asyncio.run(wcc.collect(t, "", str(tmp_path), None)) == []
    t.note("x", {"entity_id": "light.a"}, "")
    assert asyncio.run(wcc.collect(t, "", str(tmp_path), None)) == []


def test_agent_mcp_notes_tools_during_a_web_turn():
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
    asyncio.run(handler(req))
    assert noted == [("ha_call_service", {"entity_id": "light.office"}, "done")]
