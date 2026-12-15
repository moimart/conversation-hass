"""Voice notes → bucket list.

After a voice note is stored, the local model reads it and picks out any
wishes in it ("one day I'd love to see the northern lights") — things to do,
see, learn or try someday. Each one is added to the bucket list with the
note's privacy: a person's private note gives private items for that person;
a household note gives shared items. Errands, reminders and to-dos are not
bucket-list items and are left alone.

Runs in the background (the note is answered first) and is switched with the
settings page's `notes_to_bucket`. The morning tidy-up refines the wording.
"""
from __future__ import annotations

import asyncio
import json
import logging

from .bucket_list import MAX_TEXT, parse_plan_object

log = logging.getLogger("hal.notes")

MAX_WISHES = 5
MAX_NOTE_CHARS = 6000

PROMPT = """You read a voice note someone recorded and decide whether it contains wishes for
their bucket list: things they want to do, see, visit, learn, try or experience one day
(a trip, an adventure, a skill, a restaurant, a concert, a project for fun).

NOT bucket-list items: errands, chores, shopping, appointments, reminders, work tasks,
plain facts, feelings, or things that already happened.

Return ONLY a JSON object: {"wishes": ["...", ...]}
- Each wish: a short title in the note's language that keeps their meaning
  (e.g. "See the northern lights in Norway"). Never invent a wish that isn't in the note.
- Leave out wishes already on the list (given as "already_on_list").
- Most notes have none: then return {"wishes": []}.
- At most 5."""


def enabled(state) -> bool:
    cfg = getattr(state, "runtime_config", None)
    return bool(cfg.get("notes_to_bucket", True)) if cfg is not None else True


def parse_wishes(raw: str) -> list[str]:
    """The wishes in the model's answer (tolerates fences/prose); [] if none or unusable."""
    obj = parse_plan_object(raw)
    if not isinstance(obj, dict) or not isinstance(obj.get("wishes"), list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for w in obj["wishes"]:
        if not isinstance(w, str):
            continue
        w = " ".join(w.split())[:MAX_TEXT].strip()
        if w and w.lower() not in seen:
            seen.add(w.lower())
            out.append(w)
    return out[:MAX_WISHES]


async def wishes_in(llm, text: str, already: list[str]) -> list[str]:
    messages = [{"role": "system", "content": PROMPT},
                {"role": "user", "content": json.dumps(
                    {"note": text[:MAX_NOTE_CHARS], "already_on_list": already[:80]},
                    ensure_ascii=False)}]
    return parse_wishes(await llm(messages))


async def from_note(state, note: dict, llm=None) -> list[dict]:
    """Add the note's wishes to the bucket list; returns the items added."""
    bucket = getattr(state, "bucket", None)
    text = (note or {}).get("text") or ""
    if bucket is None or not text.strip() or not enabled(state):
        return []
    if llm is None:
        from .bucket_list import model_caller
        llm = model_caller(state)
    owner = note.get("owner") or None
    private = bool(note.get("private") and owner)
    # What this note's audience already sees on the list (avoid duplicates).
    already = [i["title"] for i in bucket.items("open", person=owner)]
    wishes = await wishes_in(llm, text, already)
    added: list[dict] = []
    for w in wishes:
        try:
            item = await bucket.add(w, added_by=note.get("origin") or "voice note",
                                    owner=owner, private=private)
        except ValueError as e:
            log.info(f"[notes] bucket add skipped: {e}")
            break
        added.append(item)
    if added:
        log.info(f"[notes] note #{note.get('id')} → {len(added)} bucket item(s)")
    return added


def schedule(state, note: dict) -> asyncio.Task | None:
    """Fire-and-forget from the note route; never fails the note."""
    if not enabled(state) or getattr(state, "bucket", None) is None:
        return None

    async def run():
        try:
            await from_note(state, note)
        except Exception as e:
            log.warning(f"[notes] bucket check failed: {type(e).__name__}: {e}")
    return asyncio.create_task(run())
