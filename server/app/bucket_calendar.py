"""Dates found in bucket-list pictures go into a Home Assistant calendar.

When the local model looks at a picture (bucket_media.look_at) it also says
whether the picture shows one specific dated event: an appointment card, a
ticket, an invitation, a booking. If it does, PAL adds that event to a
calendar on its own. Which one is a setting, "" = automatic (the default):

  * a shared item → settings page `bucket_calendar`. Automatic: the local
    model picks, among the calendars that take new events, the one the event
    belongs in (a family/household calendar for an appointment, a birthdays
    calendar for a birthday invitation, …), or none.
  * a private item → its owner's `calendar` (Household card). Automatic:
    only a calendar named after that person; nobody else's, never a shared
    one. No such calendar = not added.
  * "off" = never; a calendar id = always that one.

Only future dates are added, at most two years ahead. Each picture adds one
event at most: the outcome is kept on the attachment (`calendar`), and an
event already in that calendar at the same time with a similar name isn't
added again. A failure or "no calendar fits" is kept too, and looked at again
once that setting changes, or (automatic) once the house's calendars change:
a house with no calendar at all just records that, and its pictures' dates go
in when it adds its first one.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, timedelta

log = logging.getLogger("hal.bucket")

MAX_AHEAD_DAYS = 2 * 366
DEFAULT_MINUTES = 60
_TIME = re.compile(r"^([01]?\d|2[0-3])[:.h]([0-5]\d)$")


def _clip(v, n: int) -> str:
    return " ".join(str(v or "").split())[:n]


def clean_event(raw) -> dict | None:
    """The model's `event` → {title, date, time, end_time, location}, or None."""
    if not isinstance(raw, dict):
        return None
    title = _clip(raw.get("title"), 120)
    d = _clip(raw.get("date"), 10)
    try:
        date.fromisoformat(d)
    except ValueError:
        return None
    if not title:
        return None
    t = _clip(raw.get("time"), 5)
    e = _clip(raw.get("end_time"), 5)
    return {"title": title, "date": d, "time": t if _TIME.match(t) else "",
            "end_time": e if _TIME.match(e) and _TIME.match(t) else "",
            "location": _clip(raw.get("location"), 200)}


def when(ev: dict, today: date) -> tuple | None:
    """(start, end, all_day) for an event, or None when it's past or too far out."""
    d = date.fromisoformat(ev["date"])
    if d < today or d > today + timedelta(days=MAX_AHEAD_DAYS):
        return None
    if not ev.get("time"):
        return d, d + timedelta(days=1), True
    h, m = (int(x) for x in _TIME.match(ev["time"]).groups())
    start = datetime(d.year, d.month, d.day, h, m)
    end = start + timedelta(minutes=DEFAULT_MINUTES)
    if ev.get("end_time"):
        eh, em = (int(x) for x in _TIME.match(ev["end_time"]).groups())
        e = start.replace(hour=eh, minute=em)
        if e > start:
            end = e
    return start, end, False


OFF = "off"


def setting_for(state, item: dict) -> str:
    """The configured choice for this item: "" (automatic), "off" or a calendar id."""
    if item.get("private"):
        ppl = getattr(state, "people", None)
        p = ppl.get(item.get("owner")) if ppl is not None else None
        return str((p or {}).get("calendar", "") or "")
    cfg = getattr(state, "runtime_config", None)
    return str(cfg.get("bucket_calendar", "") or "") if cfg is not None else ""


def own_calendar(person_name: str, calendars: list[dict]) -> str:
    """The one calendar named after this person ("" when none or several)."""
    me = _words(person_name)
    if not me:
        return ""
    hits = [c["entity_id"] for c in calendars
            if me <= _words(c["name"]) | _words(c["entity_id"].split(".", 1)[-1].replace("_", " "))]
    return hits[0] if len(hits) == 1 else ""


CHOOSER_PROMPT = """You file a household's events into their calendars. Given one event
(found on a picture someone added to the household's shared list), the household's
members and the calendars that take new events, pick where it belongs. Return ONLY
{"calendar": "<one of the ids>" or null, "why": "a few words"}.

- A general appointment or plan for the household → the shared family/household calendar.
- A topical calendar when the event clearly is that topic (a birthday invitation → a
  birthdays calendar; a school event → that child's school calendar).
- Someone's personal calendar only when the event clearly is theirs (their name is on it).
- Never a calendar that's for something else (e.g. waste collection for a dentist visit).
- null when nothing fits."""


async def ask_model(state, messages: list[dict]) -> str:
    from .bucket_list import model_caller
    return await model_caller(state)(messages)


async def choose_calendar(state, item: dict, ev: dict) -> tuple[str, str]:
    """(calendar id or "", why) for this item's event."""
    from . import calendar_ha
    setting = setting_for(state, item)
    if setting == OFF:
        return "", "turned off"
    if setting:
        return setting, "chosen in settings"
    cals = await calendar_ha.writable_calendars()
    if not cals:
        return "", "no calendar takes new events"
    if item.get("private"):
        ppl = getattr(state, "people", None)
        name = ppl.name(item.get("owner")) if ppl is not None else ""
        eid = own_calendar(name, cals)
        return (eid, f"{name}'s own calendar") if eid else ("", f"no calendar of {name}'s")
    ppl = getattr(state, "people", None)
    members = [p["name"] for p in ppl.summary()] if ppl is not None else []
    from .bucket_list import parse_plan_object
    raw = await ask_model(state, [
        {"role": "system", "content": CHOOSER_PROMPT},
        {"role": "user", "content": json.dumps({
            "event": ev, "list_item": item.get("title", ""), "household": members,
            "calendars": [{"id": c["entity_id"], "name": c["name"]} for c in cals]}, ensure_ascii=False)}])
    d = parse_plan_object(raw) or {}
    eid = str(d.get("calendar") or "")
    why = _clip(d.get("why"), 120)
    if eid not in {c["entity_id"] for c in cals}:
        return "", why or "no calendar fits"
    return eid, why


def _words(s: str) -> set[str]:
    return {w for w in re.findall(r"\w+", (s or "").casefold()) if len(w) > 2}


def _same(a: str, b: str) -> bool:
    wa, wb = _words(a), _words(b)
    return bool(wa and wb) and len(wa & wb) / min(len(wa), len(wb)) >= 0.5


async def _exists(entity: str, title: str, start, all_day: bool) -> bool:
    from .calendar_ha import fetch_calendar_events
    if all_day:
        lo = datetime(start.year, start.month, start.day)
        hi = lo + timedelta(days=1)
    else:
        lo, hi = start - timedelta(hours=2), start + timedelta(hours=2)
    events = await fetch_calendar_events([entity], lo.astimezone(), hi.astimezone())
    return any(_same(e.get("summary", ""), title) for e in events)


async def _calendar_ids() -> list[str]:
    from . import calendar_ha
    return sorted(c["entity_id"] for c in await calendar_ha.writable_calendars())


async def sync_attachment(state, bucket, item_id: str, att_id: str, *, today: date | None = None) -> str:
    """Put this picture's event in the right calendar if it isn't there yet.
    Returns what happened ("added", "exists", "failed", or "" = nothing to do)."""
    from . import calendar_ha
    item = bucket.get(item_id)
    att = next((a for a in (item or {}).get("attachments", []) if a["id"] == att_id), None)
    if item is None or att is None or item.get("status") != "open":
        return ""
    ev = clean_event((att.get("seen") or {}).get("event"))
    if ev is None:
        return ""
    setting = setting_for(state, item)
    done = att.get("calendar") or {}
    if done.get("status") in ("added", "exists"):
        return ""
    if done and done.get("setting") == setting:
        # Same setting as last time: only "automatic, nothing fit" is worth another look,
        # and only once the house's calendars changed (e.g. its first calendar was added).
        if not (setting == "" and done.get("status") == "none"
                and done.get("calendars") != await _calendar_ids()):
            return ""
    span = when(ev, today or date.today())
    if span is None:
        return ""
    start, end, all_day = span
    entity, why = await choose_calendar(state, item, ev)
    if not entity:
        await bucket.update_attachment(item_id, att_id, quiet=True,
                                       calendar={"status": "none", "setting": setting, "why": why,
                                                 "calendars": await _calendar_ids()})
        log.info(f"[bucket] calendar: none for {ev['title']} ({why})")
        return "none"
    names = {c["entity_id"]: c["name"] for c in await calendar_ha.list_calendars()}
    record = {"entity": entity, "name": names.get(entity, entity.split(".", 1)[-1]),
              "title": ev["title"], "start": start.isoformat(), "all_day": all_day,
              "setting": setting, "why": why}
    if await _exists(entity, ev["title"], start, all_day):
        record["status"] = "exists"
    else:
        desc = f"From the bucket list: {item.get('title', '')}".strip()
        err = await calendar_ha.create_event(entity, ev["title"], start, end, all_day=all_day,
                                             description=desc, location=ev["location"])
        record["status"] = "failed" if err else "added"
        if err:
            record["error"] = err
    log.info(f"[bucket] calendar {record['status']}: {ev['title']} on {ev['date']} → {entity}")
    await bucket.update_attachment(item_id, att_id, calendar=record)
    return record["status"]


async def sync_all(state, bucket) -> int:
    """Every open picture with a date (e.g. after a calendar was chosen)."""
    n = 0
    for item in bucket.items(status="open"):
        if (item.get("calendar") or {}).get("status") in ("none", "failed"):
            try:
                if await sync_item_text(state, bucket, item["id"]) == "added":
                    n += 1
            except Exception as e:
                log.warning(f"[bucket] calendar (text) failed: {e}")
        for a in item.get("attachments", []):
            if (a.get("seen") or {}).get("event"):
                try:
                    if await sync_attachment(state, bucket, item["id"], a["id"]) == "added":
                        n += 1
                except Exception as e:
                    log.warning(f"[bucket] calendar sync failed: {e}")
    return n


# ---- an event in the item's own words ------------------------------------------------------
# "Furniture shop tomorrow at 11 with Sam. Add it to the calendar." The same
# calendar choice as for pictures. Only a specific plan goes in: the words must
# ask for the calendar, or give a day AND a time ("buy bread tomorrow" stays a
# list item). Read once, when the item is added.

_ASKS = re.compile(r"\b(calendar|calender|kalender|calendario|agenda|schedule it|put it in my diary)\b", re.I)
_CLOCK = re.compile(r"\b(\d{1,2}([:.h]\d{2})?\s*(am|pm|a\.m\.|p\.m\.|uhr|h)\b|\d{1,2}[:.]\d{2}\b|noon|midday|mittag)", re.I)

TEXT_PROMPT = """Someone added this to their household list. Find the ONE specific dated plan
in it, if any: an appointment, a meeting, an outing on a given day. Dates are relative to
"written_on". Return ONLY
{"event": {"title": "...", "date": "YYYY-MM-DD", "time": "HH:MM" or "", "end_time": "HH:MM" or "",
           "location": "..."}} or {"event": null}.
- title: short, in the text's language, with who it's with if said ("Dentist with Sam and
  Kim"); never the instruction itself ("add it to the calendar").
- "in the morning" without a clock time → time ""; "at 11am" → "11:00".
- No specific day → {"event": null}. Never invent a date."""


def worth_reading(text: str) -> bool:
    return bool(_ASKS.search(text or "") or _CLOCK.search(text or ""))


async def text_event(state, item: dict) -> dict | None:
    from .bucket_list import parse_plan_object
    written = item.get("added_at") or ""
    try:
        wd = datetime.fromisoformat(written).astimezone()
    except ValueError:
        wd = datetime.now().astimezone()
    raw = await ask_model(state, [
        {"role": "system", "content": TEXT_PROMPT},
        {"role": "user", "content": json.dumps({"text": item.get("text", ""),
                                                "written_on": wd.strftime("%A %Y-%m-%d %H:%M")},
                                               ensure_ascii=False)}])
    ev = clean_event((parse_plan_object(raw) or {}).get("event"))
    if ev and not ev["time"] and not _ASKS.search(item.get("text", "")):
        return None           # a day but no time, and no one asked: it stays a list item
    return ev


async def sync_item_text(state, bucket, item_id: str, *, today: date | None = None) -> str:
    """Put the event in the item's own words into the right calendar, once."""
    from . import calendar_ha
    item = bucket.get(item_id)
    if item is None or item.get("status") != "open" or not worth_reading(item.get("text", "")):
        return ""
    setting = setting_for(state, item)
    done = item.get("calendar") or {}
    if done.get("status") in ("added", "exists", "no-event"):
        return ""
    if done and done.get("setting") == setting and not (
            setting == "" and done.get("status") == "none" and done.get("calendars") != await _calendar_ids()):
        return ""
    ev = done.get("event") or await text_event(state, item)
    if ev is None:
        await bucket.set_calendar(item_id, {"status": "no-event", "setting": setting})
        return ""
    span = when(ev, today or date.today())
    if span is None:
        await bucket.set_calendar(item_id, {"status": "no-event", "setting": setting, "event": ev})
        return ""
    start, end, all_day = span
    entity, why = await choose_calendar(state, item, ev)
    if not entity:
        await bucket.set_calendar(item_id, {"status": "none", "setting": setting, "why": why, "event": ev,
                                            "calendars": await _calendar_ids()})
        log.info(f"[bucket] calendar: none for {ev['title']} ({why})")
        return "none"
    names = {c["entity_id"]: c["name"] for c in await calendar_ha.list_calendars()}
    record = {"entity": entity, "name": names.get(entity, entity.split(".", 1)[-1]),
              "title": ev["title"], "start": start.isoformat(), "all_day": all_day,
              "setting": setting, "why": why, "event": ev}
    if await _exists(entity, ev["title"], start, all_day):
        record["status"] = "exists"
    else:
        err = await calendar_ha.create_event(entity, ev["title"], start, end, all_day=all_day,
                                             description=f"From the bucket list: {item.get('text', '')}"[:500],
                                             location=ev["location"])
        record["status"] = "failed" if err else "added"
        if err:
            record["error"] = err
    log.info(f"[bucket] calendar {record['status']} (text): {ev['title']} on {ev['date']} → {entity}")
    await bucket.set_calendar(item_id, record)
    return record["status"]


async def sync_recent_text(state, bucket, days: int = 2) -> None:
    """At start: items added lately that were never read (e.g. added while PAL was restarting).
    Waits (up to 15 min) for the local model, which comes up after the server."""
    import asyncio
    for _ in range(90):
        conv = getattr(state, "conversation", None)
        if conv is not None and getattr(conv, "vllm", None) is not None:
            break
        await asyncio.sleep(10)
    cutoff = datetime.now().astimezone() - timedelta(days=days)
    for item in bucket.items(status="open"):
        try:
            added = datetime.fromisoformat(item.get("added_at") or "")
        except ValueError:
            continue
        if added >= cutoff and "calendar" not in item:
            try:
                await sync_item_text(state, bucket, item["id"])
            except Exception as e:
                log.warning(f"[bucket] calendar (text) failed: {e}")


def describe(record: dict) -> str:
    """'in Papa's calendar: Mon 27 Apr 09:30' for the agent and the organizer."""
    try:
        s = datetime.fromisoformat(record["start"])
        at = s.strftime("%a %d %b %Y") + ("" if record.get("all_day") else s.strftime(" %H:%M"))
    except (KeyError, ValueError):
        at = ""
    name = record.get("name") or record.get("entity", "")
    if record.get("status") in ("added", "exists"):
        return f"in the calendar {name}: {record.get('title', '')} {at}".strip()
    if record.get("status") == "failed":
        return f"couldn't add to the calendar {name} ({record.get('error', '')})"
    return ""
