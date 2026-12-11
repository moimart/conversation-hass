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
        })
    return card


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
            card = card_for(st) if st else None
            if card is None:
                continue
            pic = (st.get("attributes") or {}).get("entity_picture") or ""
            if card["domain"] == "media_player" and card["state"] in ("playing", "paused", "buffering") and pic:
                name = new_name("jpg")
                try:
                    if await _art(client, ha_url, pic, thread_dir, name):
                        card["art"] = name
                except Exception as ex:
                    log.info(f"[webchat] artwork for {e} unavailable: {ex}")
            cards.append(card)
        return cards
