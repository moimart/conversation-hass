"""Alarms: parsing, scheduling, ringing on the right devices, stop / snooze, tools, hints."""
import asyncio
import json
import os
import sys
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from server.app import alarms as al


# ---- parsing --------------------------------------------------------------------------

@pytest.mark.parametrize("s,want", [
    ("7", "07:00"), ("7:30", "07:30"), ("07.30", "07:30"), ("7am", "07:00"),
    ("7:30 pm", "19:30"), ("12am", "00:00"), ("12 pm", "12:00"), ("19:00", "19:00"),
    ("25:00", None), ("13pm", None), ("soon", None),
])
def test_parse_time(s, want):
    assert al.parse_time(s) == want


def test_parse_days_and_dates():
    assert al.parse_days("weekdays") == [0, 1, 2, 3, 4]
    assert al.parse_days("every day") == list(range(7))
    assert al.parse_days("Monday, Thursday") == [0, 3]
    assert al.parse_days(["sat", "sun"]) == [5, 6]
    assert al.parse_days("") is None and al.parse_days("once") is None
    sat = date(2026, 12, 19)                     # a Saturday
    assert al.parse_date("tomorrow", sat) == date(2026, 12, 20)
    assert al.parse_date("monday", sat) == date(2026, 12, 21)
    assert al.parse_date("saturday", sat) == date(2026, 12, 26)   # the next one, not today
    assert al.parse_date("24.12.", sat) == date(2026, 12, 24)
    assert al.parse_date("2027-01-05", sat) == date(2027, 1, 5)


# ---- the manager ------------------------------------------------------------------------

class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def manager(tmp_path, t=datetime(2026, 12, 19, 8, 0)):
    clock = Clock(t)
    m = al.AlarmManager(SimpleNamespace(), path=str(tmp_path / "alarms.json"), clock=clock)
    return m, clock


def test_one_off_goes_to_tomorrow_once_the_time_passed(tmp_path):
    m, _ = manager(tmp_path)
    a = m.add(time_hhmm="07:30")
    assert a.date == "2026-12-20"
    b = m.add(time_hhmm="09:15")
    assert b.date == "2026-12-19"
    with pytest.raises(ValueError):
        m.add(time_hhmm="07:00", on=date(2026, 12, 19))


def test_repeating_next_fire_and_skip(tmp_path):
    m, clock = manager(tmp_path)                       # Saturday 08:00
    a = m.add(time_hhmm="07:00", days=[0, 1, 2, 3, 4])
    assert a.next_fire(clock()) == datetime(2026, 12, 21, 7, 0)
    m.skip_next(a.id)
    assert a.next_fire(clock()) == datetime(2026, 12, 22, 7, 0)
    assert "skipping" in a.when_text(clock())


def test_persisted_0600_and_reloaded(tmp_path):
    m, _ = manager(tmp_path)
    a = m.add(time_hhmm="06:45", days=[5], label="Gym", targets=["hub"], target_names=["Hub"])
    assert oct(os.stat(m.store.path).st_mode & 0o777) == "0o600"
    again = al.AlarmStore(m.store.path)
    b = again.alarms[a.id]
    assert (b.time, b.days, b.label, b.targets) == ("06:45", [5], "Gym", ["hub"])


@pytest.mark.asyncio
async def test_tick_rings_once_and_drops_a_one_off(tmp_path, monkeypatch):
    m, clock = manager(tmp_path)
    rung = []

    async def ring(a):
        rung.append(a.id)
    monkeypatch.setattr(m, "ring", ring)
    a = m.add(time_hhmm="08:01")
    r = m.add(time_hhmm="08:01", days=list(range(7)))
    await m.tick()
    assert rung == []
    clock.t = datetime(2026, 12, 19, 8, 1, 5)
    await m.tick()
    await m.tick()                                     # same minute: never twice
    assert sorted(rung) == sorted([a.id, r.id])
    assert a.id not in m.store.alarms and r.id in m.store.alarms
    clock.t = datetime(2026, 12, 20, 8, 1, 0)          # the repeating one, next day
    await m.tick()
    assert rung.count(r.id) == 2


@pytest.mark.asyncio
async def test_a_long_missed_alarm_does_not_ring_late(tmp_path, monkeypatch):
    m, clock = manager(tmp_path)
    rung = []

    async def ring(a):
        rung.append(a)
    monkeypatch.setattr(m, "ring", ring)
    m.add(time_hhmm="08:10")
    clock.t = datetime(2026, 12, 19, 8, 30)            # the server was down at 08:10
    await m.tick()
    assert rung == [] and not m.store.alarms


# ---- delivery ------------------------------------------------------------------------------

def fake_main(monkeypatch, calls):
    async def rec(name, *a, **k):
        calls.append((name, a, k))

    def mk(name):
        async def f(*a, **k):
            await rec(name, *a, **k)
            return True
        return f
    mod = SimpleNamespace(
        _push_to_rpi=mk("rpi"), broadcast_to_ui=mk("ui"), send_to_device=mk("dev"),
        announce_on_hub=mk("hub_say"), speak_to_satellites=mk("sat_say"),
        push_announcement=mk("push"))
    monkeypatch.setitem(sys.modules, "server.app.main", mod)
    kio = SimpleNamespace(broadcast=mk("kiosk_all"), send=mk("kiosk_one"),
                          id_of=lambda o: o.split(":", 1)[1])
    monkeypatch.setattr("server.app.kiosks.broadcast", kio.broadcast)
    monkeypatch.setattr("server.app.kiosks.send", kio.send)


def alarm_state(tokens=("tokA", "tokB")):
    ids = {t: "pid" + t[-1] for t in tokens}
    return SimpleNamespace(
        satellite_ws={t: object() for t in tokens}, tts_engine=None,
        pairing=SimpleNamespace(token_for_public_id=lambda p: {v: k for k, v in ids.items()}.get(p)),
        conversation_event_logger=None)


@pytest.mark.asyncio
async def test_everywhere_alarm_reaches_everything(monkeypatch):
    calls = []
    fake_main(monkeypatch, calls)
    a = al.Alarm(id="a1", time="07:00", label="Wake up")
    await al.deliver(alarm_state(), a, first=True)
    names = [c[0] for c in calls]
    assert "hub_say" in names and "kiosk_all" in names
    sat = [c for c in calls if c[0] == "sat_say"][0]
    assert sat[2]["only"] is None and sat[2]["alarm"] is True and sat[1][1] == "Alarm: Wake up."
    push = [c for c in calls if c[0] == "push"][0]
    assert push[2]["tokens"] is None
    screens = [c for c in calls if c[0] == "dev"]
    assert {c[1][1] for c in screens} == {"tokA", "tokB"}
    assert screens[0][1][2]["type"] == "alarm_ringing"


@pytest.mark.asyncio
async def test_targeted_alarm_only_rings_and_pushes_its_device(monkeypatch):
    calls = []
    fake_main(monkeypatch, calls)
    a = al.Alarm(id="a2", time="07:00", targets=["dev:pidB"], target_names=["Fold"])
    await al.deliver(alarm_state(), a, first=True)
    names = [c[0] for c in calls]
    assert "hub_say" not in names and "rpi" not in names and "kiosk_all" not in names
    assert [c[1][1] for c in calls if c[0] == "dev"] == ["tokB"]
    assert [c for c in calls if c[0] == "sat_say"][0][2]["only"] == {"tokB"}
    assert [c for c in calls if c[0] == "push"][0][2]["tokens"] == ["tokB"]
    calls.clear()
    await al.deliver(alarm_state(), a, first=False)    # later rings: no second push
    assert "push" not in [c[0] for c in calls]


@pytest.mark.asyncio
async def test_stop_and_snooze(tmp_path, monkeypatch):
    calls = []
    fake_main(monkeypatch, calls)
    m, clock = manager(tmp_path)
    m.state = alarm_state()
    monkeypatch.setattr(al, "RING_EVERY_S", 0.01)
    a = al.Alarm(id="a3", time="08:00", label="Pills", targets=["hub"])
    await m.ring(a)
    await asyncio.sleep(0.05)
    assert al.ringing_now()
    stopped = await m.stop(None, snooze_min=9)
    assert [x.id for x in stopped] == ["a3"] and not m.ringing
    assert any(c[0] == "rpi" and c[1][1]["type"] == "alarm_stopped" for c in calls)
    snoozed = [x for x in m.store.alarms.values() if x.snooze_at]
    assert len(snoozed) == 1 and snoozed[0].label == "Pills" and snoozed[0].targets == ["hub"]
    assert await m.stop() == []


@pytest.mark.asyncio
async def test_unanswered_alarm_gives_up(tmp_path, monkeypatch):
    calls = []
    fake_main(monkeypatch, calls)
    m, _ = manager(tmp_path)
    m.state = alarm_state()
    monkeypatch.setattr(al, "RING_EVERY_S", 0.01)
    monkeypatch.setattr(al, "RING_FOR_S", 0.035)
    await m.ring(al.Alarm(id="a4", time="08:00"))
    await asyncio.sleep(0.15)
    assert not m.ringing
    rings = [c for c in calls if c[0] == "sat_say"]
    assert 2 <= len(rings) <= 5
    assert any(c[0] == "rpi" and c[1][1]["type"] == "alarm_stopped" for c in calls)


# ---- tools -----------------------------------------------------------------------------------

def tool_state(tmp_path, origin="tokA"):
    st = SimpleNamespace(
        pairing=SimpleNamespace(
            list_devices=lambda: [{"device_name": "Fold", "public_id": "pidA"},
                                  {"device_name": "PAL Round 9D74", "public_id": "pidR"},
                                  {"device_name": "PAL Round 0274", "public_id": "pidQ"}],
            public_id=lambda t: {"tokA": "pidA"}.get(t), device_name=lambda t: {"tokA": "Fold"}.get(t)),
        kiosks=None, conversation=SimpleNamespace(_turn_origin=origin))
    st.alarms = al.AlarmManager(st, path=str(tmp_path / "a.json"),
                                clock=Clock(datetime(2026, 12, 19, 8, 0)))
    tools = {}
    from server.app import alarm_tools
    alarm_tools.register(SimpleNamespace(register=lambda n, d, s, f: tools.__setitem__(n, f)), st)
    return st, tools


def run(c):
    return asyncio.new_event_loop().run_until_complete(c)


def test_tools_set_list_cancel(tmp_path):
    st, t = tool_state(tmp_path)
    out = run(t["set_alarm"]({"time": "7:30", "repeat": "weekdays", "label": "work",
                              "devices": ["here", "round 9d74"]}))
    assert "weekdays at 07:30" in out and "Fold, PAL Round 9D74" in out
    a = list(st.alarms.store.alarms.values())[0]
    assert a.targets == ["dev:pidA", "dev:pidR"]
    assert "More than one device" in run(t["set_alarm"]({"time": "8", "devices": ["round"]}))
    assert "don't know" in run(t["set_alarm"]({"time": "8", "devices": ["garage"]}))
    run(t["set_alarm"]({"time": "21:00", "date": "tomorrow"}))
    listed = run(t["list_alarms"]({}))
    assert "07:30" in listed and "tomorrow at 21:00" in listed and "everywhere" in listed
    assert "Skipping" in run(t["cancel_alarm"]({"which": "7:30", "next_only": True}))
    assert "Removed" in run(t["cancel_alarm"]({"which": "work"}))
    assert "No alarm is ringing" in run(t["stop_alarm"]({}))
    assert "Removed all 1" in run(t["cancel_alarm"]({"which": "all"}))


def test_hints_stop_only_while_ringing(monkeypatch):
    from server.app.conversation import _match_intent_hint
    monkeypatch.setattr(al, "_MANAGER", None)
    assert _match_intent_hint("stop") is None
    h = _match_intent_hint("set an alarm for 7 tomorrow")
    assert h.tool == "set_alarm" and h.guard_args is None
    assert _match_intent_hint("cancel the 7:30 alarm").tool == "cancel_alarm"
    monkeypatch.setattr(al, "_MANAGER", SimpleNamespace(ringing={"a": 1}))
    assert _match_intent_hint("Stop.").guard_args == {}
    assert _match_intent_hint("snooze").guard_args == {"snooze_minutes": al.SNOOZE_MIN}
    assert _match_intent_hint("turn off the alarm").tool == "stop_alarm"
    assert _match_intent_hint("set a timer for 5 minutes").tool == "start_timer"
