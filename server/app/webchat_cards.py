"""Entity cards for the web chat.

When a web turn acts on or reads a light, switch, thermostat or media player,
the reply gets a small card per entity showing its state *after* the turn:
a light's colour and brightness, a thermostat's temperatures and mode, what a
player is playing (with its artwork), a switch's on/off.

Which entities: the ones PAL's Home Assistant tools were called with during
the turn (`MediaSink.note_tool`, fed by agent_mcp), plus entities a tool merely
returned (a search, a list) when the reply names them — so "is the office
light on?" answered from a search still gets its card.

Cards are plain data in the thread message (`cards`); the page draws them with
DOM nodes only. Colours are built here from numbers, never passed through.

Cards are also controls (`act`): a light or switch toggles, a light dims, a
thermostat's target and mode change, a player plays/pauses/skips/sets volume.
Only entities already shown in that browser's thread can be controlled, and
`service_for` is the whole list of services a card may call.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import tempfile

log = logging.getLogger("hal.webchat")

DOMAINS = ("light", "switch", "climate", "media_player")
MAX_CARDS = 6
_ID = re.compile(r"\b(?:light|switch|climate|media_player)\.[a-z0-9_]+\b")
_ACTION_TOOL = re.compile(r"(call_service|bulk|control|turn_|set_|toggle|play|pause|volume)", re.I)


def ids_in(value, out: list[str] | None = None, depth: int = 0) -> list[str]:
    """Entity ids (card domains only) in a tool's arguments, in order."""
    out = [] if out is None else out
    if depth > 6:
        return out
    if isinstance(value, str):
        for m in _ID.finditer(value):
            if m.group(0) not in out:
                out.append(m.group(0))
    elif isinstance(value, dict):
        for v in value.values():
            ids_in(v, out, depth + 1)
    elif isinstance(value, (list, tuple)):
        for v in value:
            ids_in(v, out, depth + 1)
    return out


class Tracker:
    """What a web turn's tools touched (lives on the MediaSink)."""

    def __init__(self):
        self.touched: list[str] = []     # named in a tool's arguments
        self.seen: list[str] = []        # only in a tool's result
        self.acted = False

    def note(self, name: str, arguments, result) -> None:
        for e in ids_in(arguments):
            if e not in self.touched:
                self.touched.append(e)
                if _ACTION_TOOL.search(name or ""):
                    self.acted = True
        if isinstance(result, str) and len(self.seen) < 80:
            for e in ids_in(result[:200_000]):
                if e not in self.seen and len(self.seen) < 80:
                    self.seen.append(e)


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def pick(tracker: Tracker, reply: str, names: dict[str, str]) -> list[str]:
    """Touched entities first, then seen ones the reply mentions by name or id."""
    out = list(tracker.touched)
    said = f" {_norm(reply)} "
    for e in tracker.seen:
        if e in out:
            continue
        name = _norm(names.get(e, ""))
        if (name and len(name) >= 3 and f" {name} " in said) or e in (reply or ""):
            out.append(e)
    return out[:MAX_CARDS]


# ---- state → card -----------------------------------------------------------------------

def _hex(rgb) -> str | None:
    try:
        r, g, b = (max(0, min(255, int(round(float(c))))) for c in list(rgb)[:3])
    except (TypeError, ValueError):
        return None
    return f"#{r:02x}{g:02x}{b:02x}"


def kelvin_rgb(k: float) -> tuple[int, int, int]:
    """Approximate colour of a white light at k kelvin (Tanner Helland)."""
    import math
    t = max(1000.0, min(40000.0, float(k))) / 100.0
    r = 255.0 if t <= 66 else 329.698727446 * ((t - 60) ** -0.1332047592)
    g = (99.4708025861 * math.log(t) - 161.1195681661) if t <= 66 else 288.1221695283 * ((t - 60) ** -0.0755148492)
    b = 255.0 if t >= 66 else (0.0 if t <= 19 else 138.5177312231 * math.log(t - 10) - 305.0447927307)
    return tuple(int(max(0, min(255, v))) for v in (r, g, b))


def _num(v, nd: int = 1):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return round(f, nd) if f == f else None


def _txt(v, n: int = 120) -> str:
    return str(v)[:n] if v not in (None, "") else ""


_MODE = re.compile(r"^[a-z_]{1,20}$")
# media_player supported_features bits
_MP_PAUSE, _MP_VOLUME_SET, _MP_MUTE, _MP_PREV, _MP_NEXT, _MP_PLAY = 1, 4, 8, 16, 32, 16384


def media_controls(features) -> list[str]:
    """What a player's card may offer, from its supported_features (pure)."""
    try:
        f = int(features or 0)
    except (TypeError, ValueError):
        return []
    out = []
    if f & _MP_PREV:
        out.append("previous")
    if f & (_MP_PAUSE | _MP_PLAY):
        out.append("play_pause")
    if f & _MP_NEXT:
        out.append("next")
    if f & _MP_VOLUME_SET:
        out.append("volume")
    if f & _MP_MUTE:
        out.append("mute")
    return out


def card_for(st: dict) -> dict | None:
    """A card from a Home Assistant state object (pure)."""
    eid = st.get("entity_id", "")
    domain = eid.split(".", 1)[0]
    if domain not in DOMAINS:
        return None
    a = st.get("attributes") or {}
    state = _txt(st.get("state"), 40)
    card = {"domain": domain, "entity_id": eid,
            "name": _txt(a.get("friendly_name") or eid, 80), "state": state,
            "available": state not in ("unavailable", "unknown", "")}
    if domain in ("light", "switch"):
        card["on"] = state == "on"
    if domain == "light" and card["on"]:
        b = _num(a.get("brightness"), 0)
        card["brightness"] = None if b is None else max(1, min(100, round(b / 2.55)))
        color = None
        if a.get("color_mode") in ("color_temp",) or (a.get("rgb_color") is None and a.get("color_temp_kelvin")):
            k = _num(a.get("color_temp_kelvin"), 0)
            if k:
                color = _hex(kelvin_rgb(k))
                card["kelvin"] = int(k)
        if color is None and a.get("rgb_color") is not None:
            color = _hex(a.get("rgb_color"))
        card["color"] = color or "#ffd6a0"          # a plain dimmable bulb: warm white
    elif domain == "climate":
        card.update({
            "mode": state, "action": _txt(a.get("hvac_action"), 30),
            "current": _num(a.get("current_temperature")),
            "target": _num(a.get("temperature")),
            "target_low": _num(a.get("target_temp_low")),
            "target_high": _num(a.get("target_temp_high")),
            "humidity": _num(a.get("current_humidity"), 0),
            "min": _num(a.get("min_temp")), "max": _num(a.get("max_temp")),
            "preset": _txt(a.get("preset_mode"), 30),
            "modes": [m for m in (a.get("hvac_modes") or []) if isinstance(m, str) and _MODE.match(m)][:8],
            "step": _num(a.get("target_temp_step")) or 0.5,
        })
    elif domain == "media_player":
        vol = _num(a.get("volume_level"), 2)
        if state not in ("playing", "paused", "buffering"):
            a = {k: v for k, v in a.items() if not k.startswith("media_")}
        card.update({
            "title": _txt(a.get("media_title")), "artist": _txt(a.get("media_artist")),
            "album": _txt(a.get("media_album_name")), "app": _txt(a.get("app_name"), 40),
            "source": _txt(a.get("source"), 60),
            "volume": None if vol is None else max(0, min(100, round(vol * 100))),
            "muted": bool(a.get("is_volume_muted")),
            "controls": media_controls(a.get("supported_features")),
        })
    return card


# ---- acting from a card -----------------------------------------------------------------

class BadAction(ValueError):
    pass


def service_for(st: dict, action: str, value=None) -> tuple[str, str, dict]:
    """The one Home Assistant service a card control may call (pure).

    Only these actions exist, and values are clamped to what the entity takes;
    the entity itself comes from `st` (its current state)."""
    eid = st.get("entity_id", "")
    domain = eid.split(".", 1)[0]
    card = card_for(st)
    if card is None:
        raise BadAction("not a card entity")
    if not card["available"]:
        raise BadAction("That device is unavailable.")
    a = st.get("attributes") or {}
    data = {"entity_id": eid}

    def number(lo, hi):
        try:
            v = float(value)
        except (TypeError, ValueError):
            raise BadAction("a number is needed")
        if v != v:
            raise BadAction("a number is needed")
        return max(lo, min(hi, v))

    if domain in ("light", "switch") and action == "toggle":
        return domain, ("turn_off" if card["on"] else "turn_on"), data
    if domain == "light" and action == "brightness":
        return "light", "turn_on", {**data, "brightness_pct": int(round(number(1, 100)))}
    if domain == "climate" and action == "target":
        if card.get("target") is None:
            raise BadAction("This thermostat has no single target temperature.")
        lo = card.get("min") if card.get("min") is not None else 5
        hi = card.get("max") if card.get("max") is not None else 35
        step = card.get("step") or 0.5
        v = round(number(lo, hi) / step) * step
        return "climate", "set_temperature", {**data, "temperature": round(v, 2)}
    if domain == "climate" and action == "mode":
        if value not in card.get("modes", []):
            raise BadAction("unknown mode")
        return "climate", "set_hvac_mode", {**data, "hvac_mode": value}
    if domain == "media_player" and action in card.get("controls", []):
        if action == "play_pause":
            return "media_player", "media_play_pause", data
        if action == "next":
            return "media_player", "media_next_track", data
        if action == "previous":
            return "media_player", "media_previous_track", data
        if action == "volume":
            return "media_player", "volume_set", {**data, "volume_level": round(number(0, 100) / 100, 2)}
        if action == "mute":
            return "media_player", "volume_mute", {**data, "is_volume_muted": not bool(a.get("is_volume_muted"))}
    raise BadAction("That control isn't available here.")


# ---- calendar preview ------------------------------------------------------------------

_DATE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}):(\d{2}))?")
MAX_EVENTS = 120


def calendar_card(data: dict) -> dict | None:
    """A calendar preview from calendar_ha.calendar_events (pure).

    Dates and times are kept as Home Assistant gives them (the house's local
    time), as plain YYYY-MM-DD / HH:MM strings; nothing else passes through."""
    m = _DATE.match(str(data.get("range_start") or ""))
    if not m:
        return None
    try:
        days = max(1, min(42, int(data.get("range_days") or 1)))
    except (TypeError, ValueError):
        days = 1
    events = []
    for e in list(data.get("events") or [])[:MAX_EVENTS]:
        s, en = _DATE.match(str(e.get("start") or "")), _DATE.match(str(e.get("end") or ""))
        if not s:
            continue
        all_day = bool(e.get("all_day"))
        try:
            c = int(e.get("color_idx") or 0) % 6
        except (TypeError, ValueError):
            c = 0
        events.append({
            "summary": _txt(e.get("summary"), 140) or "(untitled)",
            "date": s.group(1),
            "end_date": en.group(1) if en else s.group(1),
            "time": "" if all_day or not s.group(2) else f"{s.group(2)}:{s.group(3)}",
            "end_time": "" if all_day or not en or not en.group(2) else f"{en.group(2)}:{en.group(3)}",
            "all_day": all_day,
            "calendar": _txt(e.get("calendar_friendly_name"), 60),
            "location": _txt(e.get("location"), 160),
            "description": _txt(e.get("description"), 400),
            "c": c,
        })
    view = data.get("view") if data.get("view") in ("day", "week", "month") else "month"
    return {"domain": "calendar", "view": view, "title": _txt(data.get("title"), 60),
            "source": _txt(data.get("source_label"), 60), "start": m.group(1), "days": days,
            "events": events, "more": max(0, len(data.get("events") or []) - MAX_EVENTS)}


# ---- a calendar card from whatever calendar tool the agent used ---------------------------

_CAL_ID = re.compile(r"\bcalendar\.[a-z0-9_]+\b")
_WHEN = re.compile(r"\b(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}):(\d{2}))?")


class CalendarReads:
    """Calendars and dates any calendar tool of a web turn was called with
    (Home Assistant's, or anything else with "calendar" in its name)."""

    def __init__(self):
        self.ids: list[str] = []
        self.days: list[str] = []          # YYYY-MM-DD
        self.end_days: list[str] = []      # from keys that look like an end
        self.used = False

    def note(self, name: str, arguments) -> None:
        n = (name or "").lower()
        if "calendar" not in n or n in ("show_calendar", "hide_calendar"):
            return
        self.used = True

        def walk(v, key="", depth=0):
            if depth > 5:
                return
            if isinstance(v, dict):
                for k, x in v.items():
                    walk(x, str(k).lower(), depth + 1)
            elif isinstance(v, (list, tuple)):
                for x in v:
                    walk(x, key, depth + 1)
            elif isinstance(v, str):
                for m in _CAL_ID.finditer(v):
                    if m.group(0) not in self.ids:
                        self.ids.append(m.group(0))
                for m in _WHEN.finditer(v):
                    day = m.group(1)
                    if "end" in key:
                        # an end at midnight is exclusive: the day before is the last one
                        if m.group(2) == "00" and m.group(3) == "00":
                            import datetime as _dt
                            day = (_dt.date.fromisoformat(day) - _dt.timedelta(days=1)).isoformat()
                        self.end_days.append(day)
                    else:
                        self.days.append(day)
        walk(arguments or {})

    def window(self, today=None) -> tuple[str, int, str]:
        """(first day, number of days, view) the card should cover (pure)."""
        import datetime as _dt
        today = today or _dt.date.today()
        all_days = sorted(set(self.days + self.end_days))
        try:
            first = _dt.date.fromisoformat(min(self.days or all_days)) if all_days else today
            last = _dt.date.fromisoformat(max(all_days)) if all_days else first
        except ValueError:
            first = last = today
        if last < first:
            last = first
        if not all_days:                       # no dates: this month
            first = today.replace(day=1)
            last = (first + _dt.timedelta(days=32)).replace(day=1) - _dt.timedelta(days=1)
        n = min(42, (last - first).days + 1)
        view = "day" if n == 1 else ("week" if n <= 14 else "month")
        return first.isoformat(), n, view


def _range_title(first: str, days: int, view: str) -> str:
    import datetime as _dt
    a = _dt.date.fromisoformat(first)
    b = a + _dt.timedelta(days=days - 1)
    if view == "day":
        return f"{a:%A}, {a:%B} {a.day}"
    if view == "month" and a.day == 1 and (b + _dt.timedelta(days=1)).day == 1:
        return f"{a:%B %Y}"
    if a.month == b.month:
        return f"{a:%b} {a.day} – {b.day}, {b.year}"
    if a.year == b.year:
        return f"{a:%b} {a.day} – {b:%b} {b.day}, {b.year}"
    return f"{a:%b} {a.day}, {a.year} – {b:%b} {b.day}, {b.year}"


async def calendar_from_reads(reads: CalendarReads) -> dict | None:
    """The calendar card for what the agent read (or changed): the same
    calendars and dates, fetched fresh, every event."""
    import datetime as _dt
    from . import calendar_ha
    if not reads.used:
        return None
    first, days, view = reads.window()
    available = await calendar_ha.list_calendars()
    names = {c["entity_id"]: c.get("name") or c["entity_id"] for c in available}
    ids = [i for i in reads.ids if i in names] or list(names)
    if not ids:
        return None
    tz = _dt.datetime.now().astimezone().tzinfo
    start = _dt.datetime.combine(_dt.date.fromisoformat(first), _dt.time(), tz)
    events = await calendar_ha.fetch_calendar_events(ids, start, start + _dt.timedelta(days=days))
    source = ("All calendars" if len(ids) == len(names) else ", ".join(names[i] for i in ids))
    return calendar_card({"view": view, "title": _range_title(first, days, view), "source_label": source,
                          "range_start": first, "range_days": days, "events": events})


# ---- fetching ---------------------------------------------------------------------------

def _ha():
    url = os.environ.get("HA_URL", "").strip().rstrip("/")
    token = os.environ.get("HA_TOKEN", "").strip()
    return (url, token) if url and token else (None, None)


async def _art(client, ha_url: str, picture: str, thread_dir: str, name: str) -> bool:
    """A player's artwork, fetched from Home Assistant (relative paths only)."""
    from .webchat import make_image
    if not picture.startswith("/api/"):
        return False
    r = await client.get(ha_url + picture)
    if r.status_code != 200 or not r.content or len(r.content) > 8 << 20:
        return False
    fd, raw = tempfile.mkstemp(dir=thread_dir, suffix=".in")
    with os.fdopen(fd, "wb") as f:
        f.write(r.content)
    try:
        return await make_image(raw, os.path.join(thread_dir, name), edge=480)
    finally:
        os.remove(raw)


async def _with_art(client, ha_url: str, st: dict, thread_dir: str, new_name) -> dict | None:
    card = card_for(st)
    if card is None:
        return None
    pic = (st.get("attributes") or {}).get("entity_picture") or ""
    if card["domain"] == "media_player" and card["state"] in ("playing", "paused", "buffering") and pic:
        name = new_name("jpg")
        try:
            if await _art(client, ha_url, pic, thread_dir, name):
                card["art"] = name
        except Exception as ex:
            log.info(f"[webchat] artwork for {st.get('entity_id')} unavailable: {ex}")
    return card


async def act(entity_id: str, action: str, value, thread_dir: str, new_name) -> dict:
    """Run one card control, then return the entity's card as it is now."""
    ha_url, token = _ha()
    if ha_url is None:
        raise BadAction("Home Assistant isn't set up.")
    import httpx
    async with httpx.AsyncClient(timeout=8, headers={"Authorization": f"Bearer {token}"}) as client:
        r = await client.get(f"{ha_url}/api/states/{entity_id}")
        if r.status_code != 200:
            raise BadAction("Home Assistant doesn't know that device any more.")
        domain, service, data = service_for(r.json(), action, value)
        log.info(f"[webchat] card control {domain}.{service} {data}")
        r = await client.post(f"{ha_url}/api/services/{domain}/{service}", json=data)
        if r.status_code >= 400:
            raise BadAction("Home Assistant refused that.")
        await asyncio.sleep(0.7)        # let the device report its new state
        r = await client.get(f"{ha_url}/api/states/{entity_id}")
        if r.status_code != 200:
            raise BadAction("Home Assistant didn't answer.")
        return await _with_art(client, ha_url, r.json(), thread_dir, new_name)


async def refresh(entity_ids: list[str], thread_dir: str, new_name) -> list[dict]:
    """Current cards for entities already shown in the thread."""
    ha_url, token = _ha()
    if ha_url is None or not entity_ids:
        return []
    import httpx
    async with httpx.AsyncClient(timeout=6, headers={"Authorization": f"Bearer {token}"}) as client:
        async def one(e):
            try:
                r = await client.get(f"{ha_url}/api/states/{e}")
                return await _with_art(client, ha_url, r.json(), thread_dir, new_name) if r.status_code == 200 else None
            except Exception:
                return None
        return [c for c in await asyncio.gather(*(one(e) for e in entity_ids[:12])) if c]


async def collect(tracker: Tracker, reply: str, thread_dir: str, new_name) -> list[dict]:
    """Cards for what this turn touched (state as it is now)."""
    if not tracker.touched and not tracker.seen:
        return []
    ha_url, token = _ha()
    if ha_url is None:
        return []
    import httpx
    if tracker.acted:
        await asyncio.sleep(0.8)        # let the devices report their new state
    async with httpx.AsyncClient(timeout=6, headers={"Authorization": f"Bearer {token}"}) as client:
        wanted = list(dict.fromkeys(tracker.touched + tracker.seen))[:40]

        async def get(e):
            try:
                r = await client.get(f"{ha_url}/api/states/{e}")
                return r.json() if r.status_code == 200 else None
            except Exception:
                return None
        states = {e: s for e, s in zip(wanted, await asyncio.gather(*(get(e) for e in wanted))) if s}
        names = {e: (s.get("attributes") or {}).get("friendly_name", "") for e, s in states.items()}
        cards = []
        for e in pick(tracker, reply, names):
            st = states.get(e)
            card = await _with_art(client, ha_url, st, thread_dir, new_name) if st else None
            if card is not None:
                cards.append(card)
        return cards
