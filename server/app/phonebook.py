"""The house phonebook: names for the phones in the house, learned in conversation.

PAL learns entries little by little ("the kitchen phone is 102", "this is the
office phone"), and uses them to put a call through ("put me through to the
kitchen"). It holds the house's own extensions (short numbers the PBX dials
itself) and outside numbers, which go out over the house's outside line:
national ("030 …") or international ("0049 …" / "+49 …", stored as "00…").
Premium-rate and directory numbers are refused, as the PBX blocks them too.

Store: `runtime/phonebook.json` — {"entries": [{id, name, number, aliases,
note, added_by, added_at, updated_at}]}. Shared by the household.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import threading
import time
from pathlib import Path

log = logging.getLogger("hal.phonebook")

DEFAULT_PATH = Path(os.environ.get(
    "PAL_PHONEBOOK_PATH",
    str(Path(__file__).resolve().parent.parent / "runtime" / "phonebook.json")))
MAX_ENTRIES = 200
MAX_NAME = 60
MAX_NOTE = 200
MAX_ALIASES = 8
_INTERNAL = re.compile(r"^[1-9]\d{0,5}$")     # 0… is the outside line
# Outside numbers as the PBX dials them: national 0…, international 00….
_OUTSIDE = re.compile(r"^(0[1-9]\d{4,14}|00[1-9]\d{5,14})$")
# Premium-rate and directory prefixes (the PBX's dialplan blocks them too).
_BLOCKED = ("0900", "0137", "0138", "0190", "118")
_FILLER = re.compile(r"\b(the|a|an|my|our|phone|telephone|handset|line|extension|ext)\b", re.I)


class PhonebookError(ValueError):
    pass


def clean_number(number) -> str:
    """Digits of an extension ("1 0 2", "ext. 102" → "102"); "" if none."""
    s = str(number or "").strip()
    s = re.sub(r"(?i)^\s*(ext(ension)?\.?|x)\s*", "", s)
    s = re.sub(r"[\s\-./()]", "", s)
    if s.startswith("+") and s[1:].isdigit():
        s = "00" + s[1:]                    # +49 … is dialled as 0049 …
    return s


def is_internal(number: str) -> bool:
    return bool(_INTERNAL.match(number or ""))


def is_outside(number: str) -> bool:
    return bool(_OUTSIDE.match(number or ""))


def spoken(number: str) -> str:
    """How a reply names a number: "extension 102", or an outside number
    digit by digit ("0 0 4 9 …") so the voice reads it like a phone number."""
    if is_internal(number):
        return f"extension {number}"
    return " ".join(number)


def check_number(number) -> str:
    """The cleaned extension or outside number, or PhonebookError with a
    sentence to say."""
    n = clean_number(number)
    if not n:
        raise PhonebookError("Which number? Say the phone's extension or number.")
    if n.startswith(_BLOCKED):
        raise PhonebookError("Premium-rate and directory numbers can't be called from here.")
    if is_internal(n):
        return n
    if is_outside(n):
        return n
    if n.isdigit() and len(n) >= 7:
        raise PhonebookError(f"'{number}' isn't a number the outside line can call: "
                             "it needs the area code (0…) or the country code (00… or +…).")
    raise PhonebookError(f"'{number}' isn't a phone number.")


def key(name: str) -> str:
    """Comparable form of a name: "The Kitchen phone" → "kitchen"."""
    s = _FILLER.sub(" ", str(name or "").lower())
    s = re.sub(r"[^\w\s]", " ", s)
    return " ".join(s.split())


def _tidy(name) -> str:
    return " ".join(str(name or "").split())[:MAX_NAME]


class Phonebook:
    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path else DEFAULT_PATH
        self._lock = threading.Lock()
        self.entries: list[dict] = []
        self._load()

    # ---- storage ------------------------------------------------------------
    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text())
            self.entries = [e for e in data.get("entries", []) if isinstance(e, dict)
                            and e.get("name") and e.get("number")]
        except FileNotFoundError:
            self.entries = []
        except Exception as e:
            log.warning(f"[phonebook] unreadable, starting empty: {e}")
            self.entries = []

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"entries": self.entries}, indent=2, ensure_ascii=False))
        os.replace(tmp, self.path)

    # ---- lookups ------------------------------------------------------------
    def all(self) -> list[dict]:
        with self._lock:
            return [dict(e) for e in sorted(self.entries, key=lambda e: e["name"].lower())]

    def _names(self, e: dict) -> list[str]:
        return [key(e["name"])] + [key(a) for a in e.get("aliases", [])]

    def _by_name(self, name: str) -> dict | None:
        k = key(name)
        if not k:
            return None
        for e in self.entries:
            if k in self._names(e):
                return e
        return None

    def _by_number(self, number: str) -> dict | None:
        for e in self.entries:
            if e["number"] == number:
                return e
        return None

    def name_for(self, number: str) -> str:
        with self._lock:
            e = self._by_number(clean_number(number))
            return e["name"] if e else ""

    def find(self, query: str) -> list[dict]:
        """Entries for a spoken name or a number: exact name/alias first, then
        the number, then names sharing a word with the query."""
        with self._lock:
            e = self._by_name(query)
            if e:
                return [dict(e)]
            e = self._by_number(clean_number(query))
            if e:
                return [dict(e)]
            words = set(key(query).split())
            if not words:
                return []
            hits = [x for x in self.entries
                    if any(words & set(n.split()) for n in self._names(x))]
            return [dict(x) for x in hits]

    # ---- changes ------------------------------------------------------------
    def save(self, name, number, *, aliases=None, note=None, by: str = "") -> tuple[dict, str]:
        """Add or update an entry; (entry, what happened: added|updated|alias)."""
        name = _tidy(name)
        if not key(name):
            raise PhonebookError("What should the phone be called?")
        number = check_number(number)
        aliases = [_tidy(a) for a in (aliases or []) if key(a)]
        now = int(time.time())
        with self._lock:
            e = self._by_name(name)
            what = "updated"
            if e is None:
                same = self._by_number(number)
                if same is not None:
                    e, what = same, "alias"     # another name for a known phone
                    aliases = [name] + aliases
                else:
                    if len(self.entries) >= MAX_ENTRIES:
                        raise PhonebookError("The phonebook is full.")
                    e = {"id": secrets.token_hex(4), "name": name, "number": number,
                         "aliases": [], "note": "", "added_by": by, "added_at": now}
                    self.entries.append(e)
                    what = "added"
            else:
                clash = self._by_number(number)
                if clash is not None and clash is not e:
                    raise PhonebookError(f"{number} is already {clash['name']}.")
                e["number"] = number
            have = set(self._names(e))
            for a in aliases:
                if key(a) not in have and len(e["aliases"]) < MAX_ALIASES:
                    other = self._by_name(a)
                    if other is not None and other is not e:
                        continue
                    e["aliases"].append(a)
                    have.add(key(a))
            if note is not None:
                e["note"] = " ".join(str(note).split())[:MAX_NOTE]
            e["updated_at"] = now
            self._save()
            return dict(e), what

    def remove(self, query: str) -> dict:
        with self._lock:
            e = self._by_name(query) or self._by_number(clean_number(query))
            if e is None:
                raise PhonebookError(f"There's no '{query}' in the phonebook.")
            self.entries.remove(e)
            self._save()
            return dict(e)

    def remove_id(self, entry_id: str) -> bool:
        with self._lock:
            for e in self.entries:
                if e["id"] == entry_id:
                    self.entries.remove(e)
                    self._save()
                    return True
            return False

    # ---- prompt ---------------------------------------------------------------
    def prompt_line(self, origin: str | None = None) -> str:
        """The standing note, on a phone call only (the phonebook is a phone
        thing): the house's phones, and which one is calling."""
        from .phone import PHONE_PREFIX, active_call, is_phone_origin
        if not (is_phone_origin(origin) and active_call(origin) is not None):
            return ""
        entries = self.all()
        parts = ["This is a phone call."]
        if entries:
            listing = ", ".join(
                f"{e['name']} {e['number']}" + (f" (also {', '.join(e['aliases'])})" if e.get("aliases") else "")
                for e in entries)
            parts.append(f"House phonebook (house extensions and outside numbers): {listing}.")
        ext = origin[len(PHONE_PREFIX):]
        known = self.name_for(ext)
        if known:
            parts.append(f"The caller is on extension {ext} ({known}).")
        else:
            parts.append(f"The caller is on extension {ext}, which isn't in the phonebook "
                         "yet: if they say which phone this is, save it with `phonebook_save` "
                         "(this_phone=true).")
        parts.append("To put the caller through to another phone use `forward_call`.")
        return " ".join(parts)
