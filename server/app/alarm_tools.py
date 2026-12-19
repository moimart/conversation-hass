"""Alarms as agent tools (voice, the apps' chat, the web chat, MCP): set, list,
cancel / skip, stop / snooze. See alarms.py."""
from __future__ import annotations

import logging
from datetime import datetime

from .alarms import SNOOZE_MIN, parse_date, parse_days, parse_time

log = logging.getLogger("hal.alarms")

HERE_WORDS = {"here", "this", "this device", "this one", "this phone", "me", "my phone"}
HUB_WORDS = {"hub", "the hub", "kiosk", "main screen", "home screen", "the kiosk"}


def device_directory(state) -> list[tuple[str, str]]:
    """[(target key, name)] for every place an alarm can ring."""
    out = [("hub", "Hub")]
    pairing = getattr(state, "pairing", None)
    if pairing is not None:
        for d in pairing.list_devices():
            if d.get("public_id") and d.get("device_name"):
                out.append(("dev:" + d["public_id"], d["device_name"]))
    from . import kiosks
    reg = kiosks.registry(state)
    if reg is not None:
        for k in reg.kiosks.values():
            out.append((kiosks.origin_of(k.id), k.name))
    return out


def origin_target(state, origin) -> tuple[str, str] | None:
    """The asking device as a target (None = the hub / unknown)."""
    from . import kiosks
    if origin is None:
        return ("hub", "Hub")
    if kiosks.is_kiosk_origin(origin):
        reg = kiosks.registry(state)
        k = reg.get(kiosks.id_of(origin)) if reg is not None else None
        return (origin, k.name if k else "Kiosk")
    pairing = getattr(state, "pairing", None)
    if pairing is not None and isinstance(origin, str):
        pid = pairing.public_id(origin)
        if pid:
            return ("dev:" + pid, pairing.device_name(origin) or "this device")
    return None


def resolve_devices(state, names, origin) -> tuple[list, list, str | None]:
    """(keys, names, error) for the spoken device names; [] = everywhere."""
    if not names:
        return [], [], None
    if isinstance(names, str):
        names = [n for n in names.replace(" and ", ",").split(",")]
    wanted = [str(n).strip() for n in names if str(n).strip()]
    if any(w.lower() in ("everywhere", "all", "all devices", "every device") for w in wanted):
        return [], [], None
    directory = device_directory(state)
    keys, shown = [], []
    for w in wanted:
        lw = w.lower()
        if lw in HERE_WORDS:
            t = origin_target(state, origin)
            if t is None:
                return [], [], "I can't tell which device this is. Name it instead."
        elif lw in HUB_WORDS:
            t = ("hub", "Hub")
        else:
            exact = [d for d in directory if d[1].lower() == lw]
            part = exact or [d for d in directory if lw in d[1].lower()]
            if len(part) != 1:
                names_list = ", ".join(n for _, n in directory)
                what = "More than one device matches" if part else "I don't know a device called"
                return [], [], f"{what} '{w}'. Devices: {names_list}."
            t = part[0]
        if t[0] not in keys:
            keys.append(t[0])
            shown.append(t[1])
    return keys, shown, None


def describe(a, now: datetime) -> str:
    label = f" '{a.label}'" if a.label else ""
    return f"[{a.id}] {a.when_text(now)}{label}, {a.where_text()}"


def register(tools, state) -> None:
    def mgr():
        return getattr(state, "alarms", None)

    def origin():
        conv = getattr(state, "conversation", None)
        return getattr(conv, "_turn_origin", None) if conv is not None else None

    def who() -> str:
        t = origin_target(state, origin())
        return t[1] if t else "someone"

    NOT_READY = "Alarms aren't available right now."

    async def set_alarm(args: dict) -> str:
        m = mgr()
        if m is None:
            return NOT_READY
        hhmm = parse_time(args.get("time", ""))
        if not hhmm:
            return "What time? Give it as HH:MM (24 h), e.g. 07:30."
        days = parse_days(args.get("repeat", ""))
        on = None
        if not days and args.get("date"):
            on = parse_date(args.get("date"), m.clock().date())
            if on is None:
                return "I didn't get the day. Say today, tomorrow, a weekday or a date."
        keys, names, err = resolve_devices(state, args.get("devices"), origin())
        if err:
            return err
        try:
            a = m.add(time_hhmm=hhmm, on=on, days=days, label=args.get("label", ""),
                      targets=keys, target_names=names, created_by=who())
        except ValueError as e:
            return str(e)
        return f"Alarm set: {describe(a, m.clock()).split('] ', 1)[1]}."

    async def list_alarms(args: dict) -> str:
        m = mgr()
        if m is None:
            return NOT_READY
        now = m.clock()
        items = m.store.ordered(now)
        ring = [f"ringing now: {r.alarm.label or r.alarm.time}" for r in m.ringing.values()]
        if not items and not ring:
            return "No alarms are set."
        lines = [describe(a, now) for a in items]
        return "; ".join(ring + lines)

    async def cancel_alarm(args: dict) -> str:
        m = mgr()
        if m is None:
            return NOT_READY
        which = str(args.get("which", "")).strip()
        now = m.clock()
        if which.lower() in ("all", "every alarm", "all alarms"):
            n = len(m.store.alarms)
            for a in list(m.store.alarms):
                m.remove(a)
            return f"Removed all {n} alarms." if n else "No alarms are set."
        found = m.find(which)
        if not found:
            return f"No alarm matches '{which}'." + (
                f" Alarms: {'; '.join(describe(a, now) for a in m.store.ordered(now))}." if m.store.alarms else "")
        if len(found) > 1:
            return "More than one alarm matches: " + "; ".join(describe(a, now) for a in found) + ". Which one?"
        a = found[0]
        if args.get("next_only") and a.days:
            m.skip_next(a.id)
            return f"Skipping the next one: {describe(a, now).split('] ', 1)[1]}."
        m.remove(a.id)
        return f"Removed the alarm {describe(a, now).split('] ', 1)[1]}."

    async def stop_alarm(args: dict) -> str:
        m = mgr()
        if m is None:
            return NOT_READY
        if not m.ringing:
            return "No alarm is ringing."
        try:
            snooze = int(args.get("snooze_minutes") or 0)
        except (TypeError, ValueError):
            snooze = 0
        snooze = max(0, min(snooze, 60))
        stopped = await m.stop(None, snooze)
        if snooze:
            return f"Snoozed for {snooze} minutes."
        return "Alarm stopped." if len(stopped) == 1 else f"Stopped {len(stopped)} alarms."

    tools.register(
        "set_alarm",
        "Set an alarm for a clock time (not a countdown: use start_timer for 'in 10 minutes'). "
        "time is HH:MM 24 h. For a one-off give date (today, tomorrow, a weekday or "
        "YYYY-MM-DD; without one it is the next time that clock time comes round). For a "
        "repeating alarm give repeat: daily, weekdays, weekends or day names ('monday, "
        "thursday'). devices: where it rings, as the user named them ('here' = the device "
        "being talked to, 'hub'); leave it out to ring everywhere. label: what it's for, if said.",
        {
            "type": "object",
            "properties": {
                "time": {"type": "string", "description": "HH:MM, 24 h"},
                "date": {"type": "string", "description": "one-off day: today, tomorrow, weekday, YYYY-MM-DD"},
                "repeat": {"type": "string", "description": "daily, weekdays, weekends or day names"},
                "label": {"type": "string"},
                "devices": {"type": "array", "items": {"type": "string"},
                            "description": "device names, 'here', 'hub'; empty = everywhere"},
            },
            "required": ["time"],
        },
        set_alarm)
    tools.register(
        "list_alarms",
        "List the alarms (when, what for, where they ring) and any ringing now.",
        {"type": "object", "properties": {}},
        list_alarms)
    tools.register(
        "cancel_alarm",
        "Remove an alarm (which: its time like 07:30, its label, a day, its id, or 'all'). "
        "With next_only=true a repeating alarm only skips its next ring.",
        {"type": "object",
         "properties": {"which": {"type": "string"}, "next_only": {"type": "boolean"}},
         "required": ["which"]},
        cancel_alarm)
    tools.register(
        "stop_alarm",
        f"Stop the alarm that is ringing now ('stop', 'turn it off'), or snooze it "
        f"(snooze_minutes, usually {SNOOZE_MIN}).",
        {"type": "object", "properties": {"snooze_minutes": {"type": "integer", "minimum": 0, "maximum": 60}}},
        stop_alarm)
