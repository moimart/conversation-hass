"""The household bucket list: everyday to-dos and things to do, see, learn or try one day.

Items come in from anywhere (voice, the apps, the web chat, MCP) exactly as
said. Every morning PAL hands the open items to its local model, which tidies
them up: a clean title, a category, a short helpful detail, a priority, and
duplicates merged. The organizer never loses anything — the words as added are
kept on each item, merged items keep the other wordings, and nothing is
deleted or marked done by the model.

Stored in runtime/bucket_list.json (small; rewritten atomically).

Item: {id, text, title, category, details, priority (1 high … 3 low | None),
       status "open"|"done", added_by, added_at, done_at, updated_at,
       merged [texts], new (added since the last organize),
       owner (a person id, "" = the household), private (only the owner sees it)}

Who sees what (people.py): a private item only reaches its owner's devices;
everything else is shared. Reads and writes take `person` — the asker (None =
the household / an unknown caller) — and leave out what that person can't see.
`ALL` is the store's own view (the organizer, internal bookkeeping).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import tempfile
import time
from datetime import datetime, timedelta, timezone

log = logging.getLogger("hal.bucket")

ALL = object()          # "every item" (internal use), as opposed to a person's view

MAX_ITEMS = 500
MAX_TEXT = 300
MAX_DETAILS = 300
MAX_CATEGORY = 40
MAX_ATTACHMENTS = 12
MEDIA_NAME = re.compile(r"^[0-9a-f]{24}(-t)?\.(jpg|mp4|dat)$")   # .dat = any other file
DEFAULT_TIME = "07:00"
ORGANIZE_MIN_GAP_S = 60          # "organize now" can't be hammered


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _clean(text, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit]


def default_path() -> str:
    from .hermes_agent import runtime_dir
    return os.path.join(runtime_dir(), "bucket_list.json")


class BucketList:
    def __init__(self, path: str | None = None):
        self.path = path or default_path()
        self._lock = asyncio.Lock()
        self.data = self._load()
        self.listeners: list = []       # async fn(change: dict) — live updates
        self.looker = None              # async fn(jpeg_path) -> text: the local model looking at a photo
        self.on_seen = None             # async fn(item_id, att_id): a picture was understood (calendar)
        self.after_looking = None       # async fn(): before the tidy-up, once pictures were looked at

    # ---- storage ------------------------------------------------------------------
    def _load(self) -> dict:
        try:
            with open(self.path) as f:
                d = json.load(f)
            if isinstance(d, dict) and isinstance(d.get("items"), list):
                d.setdefault("categories", [])
                d.setdefault("organized_at", None)
                d.setdefault("summary", "")
                d.setdefault("last_run_date", "")
                if not isinstance(d.get("summaries"), dict):
                    d["summaries"] = {"": d.get("summary", "")}
                return d
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning(f"[bucket] {self.path} unreadable ({e}); starting empty")
        return {"items": [], "categories": [], "organized_at": None, "summary": "", "last_run_date": "",
                "summaries": {}}

    def _save(self) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.path) or ".", suffix=".tmp")
        with os.fdopen(fd, "w") as f:
            json.dump(self.data, f, indent=1, ensure_ascii=False)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    async def _changed(self, change: dict) -> None:
        for fn in list(self.listeners):
            try:
                await fn(change)
            except Exception as e:
                log.debug(f"[bucket] listener failed: {e}")

    # ---- reads --------------------------------------------------------------------
    @staticmethod
    def _sees(item: dict, person) -> bool:
        if person is ALL:
            return True
        from .people import visible
        return visible(item, person)

    def _visible(self, person) -> list[dict]:
        return [i for i in self.data["items"] if self._sees(i, person)]

    def items(self, status: str | None = None, person=ALL) -> list[dict]:
        return [dict(i) for i in self._visible(person) if status is None or i["status"] == status]

    def get(self, item_id: str, person=ALL) -> dict | None:
        for i in self.data["items"]:
            if i["id"] == item_id:
                return i if self._sees(i, person) else None
        return None

    def find(self, words: str, person=ALL) -> list[dict]:
        """Items matching an id, or whose title/text/merged wording contains the
        words (best matches first). For "tick off the Japan one"."""
        w = _clean(words, MAX_TEXT).lower()
        if not w:
            return []
        exact = self.get(w, person)
        if exact:
            return [exact]
        tokens = [t for t in re.findall(r"[\w']+", w) if len(t) > 2] or [w]
        scored = []
        for i in self._visible(person):
            hay = " ".join([i["title"], i["text"], *i.get("merged", [])]).lower()
            if w in hay:
                scored.append((100, i))
                continue
            hits = sum(1 for t in tokens if t in hay)
            if hits:
                scored.append((hits * 100 // len(tokens), i))
        scored.sort(key=lambda s: (-s[0], s[1]["status"] != "open"))
        best = scored[0][0] if scored else 0
        return [i for s, i in scored if s == best and s >= 50]

    def prompt_line(self, limit: int = 40, person=None) -> str:
        """A short standing note for the agent: the list exists, what's on it
        (what this person may see), and that it is not a Home Assistant to-do list."""
        open_ = [i for i in self.ordered(person) if i["status"] == "open"]
        if not open_:
            titles = "nothing open yet"
        else:
            titles = "; ".join(i["title"] for i in open_[:limit])
            if len(open_) > limit:
                titles += f"; and {len(open_) - limit} more"
        return ("[The household bucket list lives in PAL (tools list_bucket_list, "
                "add_to_bucket_list, update_bucket_item, remove_from_bucket_list, "
                "show_bucket_list). It is NOT a Home Assistant to-do list. Use these tools for "
                "anything about it and never answer about it from memory. Open items: "
                f"{titles}.]")

    def summary_for(self, person) -> str:
        sums = self.data.get("summaries") or {}
        parts = [sums.get("", "")]
        if person is not ALL and person:
            parts.append(sums.get(person, ""))
        return " ".join(p for p in parts if p)

    def snapshot(self, person=None) -> dict:
        """What a view gets: the items this person may see in the organized
        order, categories, and the morning notes (shared + their own)."""
        return {"items": self.ordered(person), "categories": list(self.data["categories"]),
                "organized_at": self.data["organized_at"], "summary": self.summary_for(person)}

    def ordered(self, person=ALL) -> list[dict]:
        cats = {c: n for n, c in enumerate(self.data["categories"])}
        def key(i):
            # open before done; new (not yet organized) first; then the
            # organizer's category order, priority and position
            return (i["status"] != "open", i["category"] != "",
                    cats.get(i["category"], len(cats)), i.get("priority") or 9, i.get("order", 0),
                    i["added_at"])
        return [dict(i) for i in sorted(self._visible(person), key=key)]

    def attachment_with_media(self, name: str) -> dict | None:
        for i in self.data["items"]:
            for a in i.get("attachments", []):
                if name == a.get("file"):
                    return a
        return None

    def item_with_media(self, name: str) -> dict | None:
        """The item a media file belongs to (to check who may see it)."""
        for i in self.data["items"]:
            for a in i.get("attachments", []):
                if name in (a.get("file"), a.get("thumb"), a.get("image")):
                    return i
        return None

    # ---- writes -------------------------------------------------------------------
    @property
    def media_dir(self) -> str:
        return os.path.join(os.path.dirname(self.path) or ".", "bucket_media")

    def media_path(self, name: str) -> str | None:
        if not MEDIA_NAME.match(name or ""):
            return None
        p = os.path.join(self.media_dir, name)
        return p if os.path.isfile(p) else None

    async def add(self, text: str, added_by: str = "", *, shared: bool = False,
                  owner: str | None = None, private: bool = False) -> dict:
        """`shared` = a link or media follows, so the text may be empty (the item
        is titled from the link, or "Shared by …" until someone renames it).
        `owner` = the person adding it (None = the household); `private` keeps
        it to them (only possible with an owner)."""
        text = _clean(text, MAX_TEXT)
        if not text and not shared:
            raise ValueError("Say what to add to the bucket list.")
        placeholder = not text
        async with self._lock:
            for i in self._visible(owner):     # the same words again → that item
                if text and not shared and i["status"] == "open" and i["text"].lower() == text.lower():
                    return dict(i)
            if len(self.data["items"]) >= MAX_ITEMS:
                raise ValueError("The bucket list is full (500 items). Tick some off first.")
            title = text or f"Shared by {_clean(added_by, 60) or 'someone'}"
            item = {"id": "b" + secrets.token_hex(4), "text": text, "title": title,
                    "category": "", "details": "", "priority": None, "status": "open",
                    "added_by": _clean(added_by, 60), "added_at": _now(), "done_at": None,
                    "updated_at": _now(), "merged": [], "new": True, "order": 0,
                    "attachments": [], "placeholder_title": placeholder,
                    "owner": owner or "", "private": bool(private and owner)}
            self.data["items"].append(item)
            self._save()
        await self._changed({"op": "add", "id": item["id"]})
        return dict(item)

    async def update(self, item_id: str, person=ALL, **fields) -> dict | None:
        """Change an item `person` can see (None when they can't). Only its
        owner can make it private or shared; making a household item private
        makes it theirs."""
        async with self._lock:
            item = self.get(item_id, person)
            if item is None:
                return None
            if fields.get("private") is not None and person is not ALL:
                if not person or item.get("owner") not in ("", person):
                    raise PermissionError("Only the person it belongs to can change who sees it.")
                if fields["private"]:
                    item["owner"] = person
                item["private"] = bool(fields["private"])
            if "title" in fields and fields["title"] is not None:
                t = _clean(fields["title"], MAX_TEXT)
                if t:
                    item["title"] = t
                    item["placeholder_title"] = False
            if "details" in fields and fields["details"] is not None:
                item["details"] = _clean(fields["details"], MAX_DETAILS)
            if "category" in fields and fields["category"] is not None:
                item["category"] = _clean(fields["category"], MAX_CATEGORY)
                if item["category"] and item["category"] not in self.data["categories"]:
                    self.data["categories"].append(item["category"])
            if "priority" in fields:
                p = fields["priority"]
                item["priority"] = p if p in (1, 2, 3) else None
            if "status" in fields and fields["status"] in ("open", "done"):
                if fields["status"] != item["status"]:
                    item["status"] = fields["status"]
                    item["done_at"] = _now() if item["status"] == "done" else None
            item["updated_at"] = _now()
            self._save()
            out = dict(item)
        await self._changed({"op": "update", "id": item_id})
        return out

    async def set_calendar(self, item_id: str, record: dict) -> None:
        """What happened with the event in the item's own words (bucket_calendar)."""
        async with self._lock:
            item = self.get(item_id)
            if item is None:
                return
            item["calendar"] = record
            self._save()
        await self._changed({"op": "update", "id": item_id})

    async def remove(self, item_id: str, person=ALL) -> bool:
        async with self._lock:
            item = self.get(item_id, person)
            gone = item is not None
            if gone:
                self.data["items"] = [i for i in self.data["items"] if i["id"] != item_id]
                self._save()
                self._delete_files(item.get("attachments", []))
        if gone:
            await self._changed({"op": "remove", "id": item_id})
        return gone

    # ---- attachments -------------------------------------------------------------------
    def _delete_files(self, atts: list[dict]) -> None:
        for a in atts:
            for k in ("file", "thumb", "image"):
                p = self.media_path(a.get(k) or "")
                if p:
                    try:
                        os.remove(p)
                    except OSError:
                        pass

    async def add_attachment(self, item_id: str, att: dict) -> dict | None:
        """Append an attachment ({kind, …}); returns it with its id, or None."""
        async with self._lock:
            item = self.get(item_id)
            if item is None:
                return None
            atts = item.setdefault("attachments", [])
            if len(atts) >= MAX_ATTACHMENTS:
                raise ValueError(f"An item can hold {MAX_ATTACHMENTS} attachments.")
            att = dict(att, id="a" + secrets.token_hex(4))
            atts.append(att)
            self._retitle(item)
            item["updated_at"] = _now()
            self._save()
            out = dict(att)
        await self._changed({"op": "attach", "id": item_id})
        return out

    async def update_attachment(self, item_id: str, att_id: str, quiet: bool = False,
                                **fields) -> dict | None:
        """`quiet` = bookkeeping only (no retitle, no live update)."""
        async with self._lock:
            item = self.get(item_id)
            att = next((a for a in (item or {}).get("attachments", []) if a["id"] == att_id), None)
            if att is None:
                return None
            att.update(fields)
            if not quiet:
                self._retitle(item)
                item["updated_at"] = _now()
            self._save()
            out = dict(att)
        if not quiet:
            await self._changed({"op": "attach", "id": item_id})
        return out

    async def remove_attachment(self, item_id: str, att_id: str) -> bool:
        async with self._lock:
            item = self.get(item_id)
            atts = (item or {}).get("attachments", [])
            att = next((a for a in atts if a["id"] == att_id), None)
            if att is None:
                return False
            item["attachments"] = [a for a in atts if a["id"] != att_id]
            item["updated_at"] = _now()
            self._save()
            self._delete_files([att])
        await self._changed({"op": "attach", "id": item_id})
        return True

    @staticmethod
    def _retitle(item: dict) -> None:
        """An item added with no words takes its link's title (or "Photo/Video
        shared by …") until someone or the morning tidy-up names it."""
        if not item.get("placeholder_title"):
            return
        atts = item.get("attachments", [])
        who = item.get("added_by") or "someone"
        link = next((a for a in atts if a["kind"] == "link" and a.get("title")), None)
        any_link = next((a for a in atts if a["kind"] == "link"), None)
        media = [a for a in atts if a["kind"] in ("image", "video")]
        wish = next(((a.get("seen") or {}).get("wish") for a in media if (a.get("seen") or {}).get("wish")), "")
        if link:
            item["title"] = _clean(link["title"], MAX_TEXT)
        elif any_link:
            item["title"] = title_from_url(any_link.get("url", ""), any_link.get("site", ""))
        elif wish:
            item["title"] = _clean(wish, MAX_TEXT)
        elif media:
            photos = sum(1 for a in media if a["kind"] == "image")
            videos = len(media) - photos
            parts = ([("Photo" if photos == 1 else "Photos")] if photos else []) + \
                    ([("Video" if videos == 1 else "Videos")] if videos else [])
            noun = " and ".join(parts)
            noun = noun[0] + noun[1:].lower()
            item["title"] = f"{noun} shared by {who}"

    # ---- the morning tidy-up --------------------------------------------------------
    async def organize(self, llm) -> dict:
        """Ask the model to organize the open items; apply what it returns.
        `llm(messages) -> str` (the model's reply text). Returns a short report.

        Shared items and each person's private items are organized separately
        (merges never cross them, and each gets its own morning note).
        Pictures the local model hasn't looked at yet are looked at first."""
        if self.looker is not None:
            from .bucket_media import look_missing
            try:
                n = await look_missing(self)
                if n:
                    log.info(f"[bucket] looked at {n} picture(s) before organizing")
            except Exception as e:
                log.warning(f"[bucket] looking at pictures failed: {e}")
        if self.after_looking is not None:
            try:
                await self.after_looking()
            except Exception as e:
                log.warning(f"[bucket] before organizing: {e}")
        groups: dict[str, list[dict]] = {"": []}
        for i in self.data["items"]:
            key = i.get("owner", "") if i.get("private") else ""
            groups.setdefault(key, [])
            if i["status"] == "open":
                groups[key].append(i)
        total = {"organized": 0, "merged": 0}
        summaries: dict[str, str] = {}
        for key, open_items in groups.items():
            if not open_items:
                continue
            report = await self._organize_group(llm, key, open_items)
            total["organized"] += report["organized"]
            total["merged"] += report["merged"]
            if report.get("summary"):
                summaries[key] = report["summary"]
        async with self._lock:
            used = {i["category"] for i in self.data["items"] if i["category"]}
            self.data["categories"] = [c for c in self.data["categories"] if c in used]
            self.data["summaries"] = summaries
            self.data["summary"] = summaries.get("", "")
            self.data["organized_at"] = _now()
            self._save()
        await self._changed({"op": "organize"})
        return total

    async def _organize_group(self, llm, key: str, open_items: list[dict]) -> dict:
        payload = [{"id": i["id"], "text": i["text"], "title": i["title"],
                    "category": i["category"], "details": i["details"],
                    "priority": i["priority"], "also_said": i.get("merged", []),
                    **({"attachments": attachment_summary(i)} if i.get("attachments") else {})}
                   for i in open_items]
        done = [i["title"] for i in self.data["items"] if i["status"] == "done"
                and (i.get("owner", "") if i.get("private") else "") == key][-30:]
        messages = [{"role": "system", "content": ORGANIZER_PROMPT},
                    {"role": "user", "content": json.dumps(
                        {"items": payload, "already_done": done,
                         "current_categories": self.data["categories"],
                         "today": datetime.now().strftime("%A %d %B %Y")}, ensure_ascii=False)}]
        raw = await llm(messages)
        plan = parse_plan(raw)
        if plan is None:
            raise RuntimeError("the model's answer wasn't a usable plan")
        async with self._lock:
            report = apply_plan(self.data, plan, {i["id"] for i in open_items})
            self._save()
        return report


ORGANIZER_PROMPT = """You organize a household's bucket list: everyday things to do (errands, chores,
shopping, calls, fixes) and things they want to do, see, learn or try one day. You get the open items as JSON. Return ONLY a JSON object:

{"categories": ["Travel", "Adventures", ...],      // the categories you used, best first
 "items": [{"id": "...", "title": "...", "category": "...", "details": "...",
            "priority": 1|2|3, "order": 1, "merge_into": null}],
 "summary": "..."}

Rules:
- Return every id you were given, exactly once.
- title: short and clear, in the user's language, keeps their meaning (fix typos,
  drop filler like "I want to"). Never invent a different goal.
- category: 3 to 8 broad categories overall (e.g. Travel, Adventures, Learning,
  Food & drink, Experiences, Home & making, Health, People, Errands, Chores). Reuse the current
  ones when they fit.
- details: one short helpful line (best season, how to start, rough effort) or "".
  No prices you aren't sure of, no links.
- priority: 1 = soon / time-sensitive / easy win, 2 = normal, 3 = someday.
- order: position inside its category (1 = first).
- attachments: links (with their page title/description), photos and videos the
  user shared. A photo or video comes with what was seen in it (what it shows, the
  place if recognized, the activity, keywords, readable text). When the text is empty
  or just a link or a picture, title the item from that (a recipe page → "Cook
  <dish>", a place → "Visit <place>", a concert poster → "See <band> live"), and use
  it for the category and the details too. The user's own words always win over
  what a picture seems to show. A picture whose date is already in a calendar is
  still a list item: keep it, and say in the details that it's in the calendar.
- merge_into: when an item is the same wish as another, the id of the item to
  keep; otherwise null. Only merge true duplicates.
- summary: at most two short, friendly sentences (under 40 words): what stands out, e.g. a good pick for
  this season or an easy one to do this week. Mention the today date only if useful.
"""


def parse_plan_object(raw: str):
    """The JSON object in a model's reply (tolerates code fences / prose), or None."""
    if not raw:
        return None
    s = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.M).strip()
    start, end = s.find("{"), s.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(s[start:end + 1])
    except json.JSONDecodeError:
        return None


def parse_plan(raw: str) -> dict | None:
    """The organizer's plan in the model's reply, or None."""
    plan = parse_plan_object(raw)
    if not isinstance(plan, dict) or not isinstance(plan.get("items"), list):
        return None
    return plan


def apply_plan(data: dict, plan: dict, ids: set | None = None) -> dict:
    """Apply an organizer plan to the stored data. Unknown ids are ignored, items
    the plan skipped stay as they were, nothing is deleted except merged
    duplicates — whose wording moves onto the item they merge into. `ids`
    limits it to the items the model was given (one audience's)."""
    by_id = {i["id"]: i for i in data["items"] if i["status"] == "open" and (ids is None or i["id"] in ids)}
    organized = merged = 0
    cats: list[str] = []
    for c in plan.get("categories") or []:
        c = _clean(c, MAX_CATEGORY)
        if c and c not in cats:
            cats.append(c)
    merges: list[tuple[dict, dict]] = []
    for p in plan["items"]:
        if not isinstance(p, dict):
            continue
        item = by_id.get(str(p.get("id", "")))
        if item is None:
            continue
        target = by_id.get(str(p.get("merge_into") or ""))
        if target is not None and target is not item:
            merges.append((item, target))
            continue
        title = _clean(p.get("title"), MAX_TEXT)
        if title:
            item["title"] = title
            item["placeholder_title"] = False
        cat = _clean(p.get("category"), MAX_CATEGORY)
        if cat:
            item["category"] = cat
            if cat not in cats:
                cats.append(cat)
        item["details"] = _clean(p.get("details"), MAX_DETAILS)
        pr = p.get("priority")
        item["priority"] = pr if pr in (1, 2, 3) else item.get("priority")
        try:
            item["order"] = int(p.get("order") or 0)
        except (TypeError, ValueError):
            item["order"] = 0
        item["new"] = False
        item["updated_at"] = _now()
        organized += 1
    gone = set()
    for item, target in merges:
        if target["id"] in gone or item["id"] in gone:
            continue
        for t in [item["text"], *item.get("merged", [])]:
            if t and t not in target["merged"] and t != target["text"]:
                target["merged"].append(t)
        room = MAX_ATTACHMENTS - len(target.setdefault("attachments", []))
        target["attachments"].extend(item.get("attachments", [])[:max(0, room)])
        if not target["details"] and item["details"]:
            target["details"] = item["details"]
        gone.add(item["id"])
        merged += 1
    if gone:
        data["items"] = [i for i in data["items"] if i["id"] not in gone]
    used = {i["category"] for i in data["items"] if i["category"]}
    data["categories"] = [c for c in cats if c in used] + \
        [c for c in data["categories"] if c in used and c not in cats]
    summary = _clean(plan.get("summary"), 400)
    if ids is None:
        data["summary"] = summary
    return {"organized": organized, "merged": merged, "summary": summary}


# ---- formatting for the agent ---------------------------------------------------------

def title_from_url(url: str, site: str = "") -> str:
    """'https://en.wikipedia.org/wiki/Northern_lights' → 'Northern lights · en.wikipedia.org'."""
    from urllib.parse import unquote, urlsplit
    p = urlsplit(url or "")
    site = site or (p.hostname or "").removeprefix("www.")
    segs = [x for x in p.path.split("/") if x]
    words = ""
    for seg in reversed(segs):
        w = re.sub(r"\.(html?|php|aspx?)$", "", unquote(seg), flags=re.I)
        w = " ".join(re.sub(r"[-_+]+", " ", w).split())
        if re.search(r"[A-Za-z]{3,}", w) and not re.fullmatch(r"[0-9a-f]{8,}", w, re.I):
            words = w[:80]
            break
    if words:
        return f"{words[0].upper()}{words[1:]} · {site}" if site else words
    return f"Link from {site}" if site else "Shared link"


def attachment_summary(item: dict) -> list[str]:
    out = []
    cal = item.get("calendar") or {}
    if cal.get("status") in ("added", "exists"):
        from .bucket_calendar import describe
        out.append(describe(cal))
    for a in item.get("attachments", []):
        if a["kind"] == "link":
            bits = [a.get("title") or "", a.get("site") or "", a.get("description") or ""]
            out.append("link: " + " — ".join(b for b in bits if b) + f" <{a.get('url', '')}>")
        elif a["kind"] in ("image", "video"):
            d = int(a.get("duration") or 0)
            what = "photo" if a["kind"] == "image" else (f"video {d // 60}:{d % 60:02d}" if d else "video")
            seen = a.get("seen") or {}
            bits = [seen.get("description", "")]
            for k, label in (("place", "place"), ("activity", "activity"), ("text", "text")):
                if seen.get(k):
                    bits.append(f"{label}: {seen[k]}")
            if seen.get("tags"):
                bits.append("tags: " + ", ".join(seen["tags"]))
            cal = a.get("calendar")
            if cal:
                from .bucket_calendar import describe
                bits.append(describe(cal))
            elif seen.get("event"):
                ev = seen["event"]
                bits.append(f"date on it: {ev['title']} {ev['date']} {ev.get('time', '')}".strip())
            bits = [b for b in bits if b]
            out.append(f"{what}: " + "; ".join(bits) if bits else what)
        elif a["kind"] == "file":
            out.append(f"file: {a.get('name') or 'a file'} ({file_size(a.get('size') or 0)})")
    return out


def file_size(n: int) -> str:
    n = int(n or 0)
    if n >= 1024 * 1024:
        return f"{n / 1024 / 1024:.1f} MB"
    if n >= 1024:
        return f"{n // 1024} KB"
    return f"{n} bytes"


def format_list(snap: dict, include_done: bool = False) -> str:
    items = [i for i in snap["items"] if include_done or i["status"] == "open"]
    if not items:
        return "The bucket list is empty." if include_done else "Nothing open on the bucket list."
    lines, cat = [], None
    for i in items:
        c = i["category"] or ("Done" if i["status"] == "done" else "New")
        if i["status"] == "done":
            c = "Done"
        if c != cat:
            lines.append(f"{c}:")
            cat = c
        extra = f" — {i['details']}" if i["details"] else ""
        pr = {1: " [soon]", 3: " [someday]"}.get(i.get("priority"), "")
        att = attachment_summary(i)
        att_txt = f" [{'; '.join(att)}]" if att else ""
        lines.append(f"  - {i['title']}{pr}{extra}{att_txt} (id {i['id']})")
    open_n = sum(1 for i in snap["items"] if i["status"] == "open")
    done_n = sum(1 for i in snap["items"] if i["status"] == "done")
    head = f"Bucket list: {open_n} open, {done_n} done."
    if snap.get("summary"):
        head += f" This morning's note: {snap['summary']}"
    return head + "\n" + "\n".join(lines)


def spoken_list(snap: dict, chat: bool = False) -> str:
    """A plain answer (no ids) for when PAL answers without the model."""
    open_ = [i for i in snap["items"] if i["status"] == "open"]
    if not open_:
        return "Your bucket list is empty for now."
    if chat:
        return f"Here's your bucket list: {len(open_)} open."
    groups: dict[str, list[str]] = {}
    for i in open_:
        groups.setdefault(i["category"] or "new", []).append(i["title"])
    parts = [f"{name}: {', '.join(t)}" for name, t in groups.items()]
    return f"Your bucket list has {len(open_)} open item{'s' if len(open_) != 1 else ''}. " + ". ".join(parts) + "."


def card(snap: dict, touched: list[str] | None = None) -> dict:
    """The web chat card: categories with their items (done ones last)."""
    groups: dict[str, list] = {}
    order: list[str] = []
    for i in snap["items"]:
        name = "Done" if i["status"] == "done" else (i["category"] or "New")
        if name not in groups:
            groups[name] = []
            order.append(name)
        groups[name].append({"id": i["id"], "title": i["title"], "details": i["details"],
                             "priority": i.get("priority"), "status": i["status"],
                             "new": bool(i.get("new")), "private": bool(i.get("private")),
                             "owner": i.get("owner", ""),
                             "attachments": [dict(a) for a in i.get("attachments", [])]})
    return {"domain": "bucket", "title": "Bucket list",
            "summary": snap.get("summary", ""), "organized_at": snap.get("organized_at"),
            "open": sum(1 for i in snap["items"] if i["status"] == "open"),
            "done": sum(1 for i in snap["items"] if i["status"] == "done"),
            "categories": [{"name": n, "items": groups[n]} for n in order],
            "touched": list(touched or [])}


# ---- the schedule -------------------------------------------------------------------

_TIME = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def valid_time(s: str) -> bool:
    return bool(_TIME.match(s or ""))


def due(now: datetime, at: str, last_run_date: str) -> bool:
    """True when today's run (local time `at`) has come and hasn't happened yet."""
    m = _TIME.match(at or "") or _TIME.match(DEFAULT_TIME)
    target = now.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
    return now >= target and last_run_date != now.date().isoformat()


async def run_daily(state, bucket: BucketList, llm, *, tick_s: float = 60.0) -> None:
    """Every morning at the settings page's time: organize the list once."""
    while True:
        try:
            cfg = getattr(state, "runtime_config", None)
            enabled = bool(cfg.get("bucket_organize_enabled", True)) if cfg is not None else True
            at = str(cfg.get("bucket_organize_time", DEFAULT_TIME) or DEFAULT_TIME) if cfg is not None else DEFAULT_TIME
            now = datetime.now()
            if enabled and due(now, at, bucket.data.get("last_run_date", "")):
                bucket.data["last_run_date"] = now.date().isoformat()
                try:
                    report = await bucket.organize(llm)
                    log.info(f"[bucket] morning organize: {report}")
                except Exception as e:
                    log.warning(f"[bucket] morning organize failed: {e}")
                    bucket.data["last_run_date"] = ""     # try again next tick…
                    await asyncio.sleep(max(tick_s, 15 * 60))   # …but not in a tight loop
                    continue
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning(f"[bucket] scheduler: {e}")
        await asyncio.sleep(tick_s)


def model_caller(state):
    """llm(messages) -> text on PAL's local model (thinking off, JSON-sized answer)."""
    async def llm(messages: list[dict]) -> str:
        conv = getattr(state, "conversation", None)
        vllm = getattr(conv, "vllm", None) if conv is not None else None
        if vllm is None:
            raise RuntimeError("the local model isn't available")
        resp, _usage = await vllm.chat(messages, None, max_tokens=8000, temperature=0.2)
        return (resp.get("message", {}) or {}).get("content") or ""
    return llm


class OrganizeGate:
    """'Organize it now' at most once a minute."""
    def __init__(self):
        self.last = 0.0

    def allow(self) -> bool:
        if time.monotonic() - self.last < ORGANIZE_MIN_GAP_S:
            return False
        self.last = time.monotonic()
        return True
