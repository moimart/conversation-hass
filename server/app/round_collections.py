"""Named collections of PAL Round device controls ("Home", "Gym", "On the go").

A collection is up to device_api.MAX_CONTROLS controls ([{entity, name?}]).
The library is shared by every Round; each Round set to show device controls
("@controls") shows ONE collection, kept as `collection` on its pairing entry
(round_pages). The phone app manages the library; the agent switches a Round
between collections with the show_round_collection tool.

Stored as JSON under the runtime dir (ROUND_COLLECTIONS_FILE).
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import tempfile

from . import device_api

log = logging.getLogger("hal.round_collections")

MAX_COLLECTIONS = 12
MAX_NAME = 32
ID_RE = re.compile(r"^[0-9a-f]{8}$")


def _path() -> str:
    return os.environ.get("ROUND_COLLECTIONS_FILE", "/app/runtime/round_collections.json")


def clean_name(raw) -> str:
    name = " ".join(str(raw or "").split())
    if not name:
        raise ValueError("a collection needs a name")
    if len(name) > MAX_NAME:
        raise ValueError(f"names are at most {MAX_NAME} characters")
    return name


class CollectionStore:
    def __init__(self, path: str | None = None):
        self.path = path or _path()
        self.existed = os.path.isfile(self.path)
        self._items: list[dict] = []
        if self.existed:
            try:
                with open(self.path) as f:
                    data = json.load(f)
                self._items = [c for c in data.get("collections", [])
                               if isinstance(c, dict) and ID_RE.match(str(c.get("id", "")))]
            except Exception as e:
                log.warning(f"could not read {self.path}: {e}")

    def _save(self) -> None:
        d = os.path.dirname(self.path) or "."
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".rc-")
        with os.fdopen(fd, "w") as f:
            json.dump({"collections": self._items}, f, indent=1)
        os.replace(tmp, self.path)
        self.existed = True

    def list(self) -> list[dict]:
        return [{"id": c["id"], "name": c["name"], "controls": list(c.get("controls") or [])}
                for c in self._items]

    def get(self, cid) -> dict | None:
        return next((c for c in self.list() if c["id"] == cid), None)

    def find(self, name_or_id) -> dict | None:
        """By id, else by name (case-insensitive, then unique prefix)."""
        q = " ".join(str(name_or_id or "").split()).lower()
        if not q:
            return None
        items = self.list()
        for c in items:
            if c["id"] == q or c["name"].lower() == q:
                return c
        hits = [c for c in items if c["name"].lower().startswith(q)]
        return hits[0] if len(hits) == 1 else None

    def _check_name(self, name: str, own_id: str | None = None) -> None:
        if any(c["name"].lower() == name.lower() and c["id"] != own_id for c in self._items):
            raise ValueError(f"there is already a collection called {name}")

    def create(self, name, controls) -> dict:
        name = clean_name(name)
        controls = device_api.clean_controls(controls)
        self._check_name(name)
        if len(self._items) >= MAX_COLLECTIONS:
            raise ValueError(f"at most {MAX_COLLECTIONS} collections")
        cid = secrets.token_hex(4)
        while any(c["id"] == cid for c in self._items):
            cid = secrets.token_hex(4)
        self._items.append({"id": cid, "name": name, "controls": controls})
        self._save()
        return self.get(cid)

    def update(self, cid, name=None, controls=None) -> dict | None:
        c = next((c for c in self._items if c["id"] == cid), None)
        if c is None:
            return None
        if name is not None:
            name = clean_name(name)
            self._check_name(name, cid)
        if controls is not None:
            controls = device_api.clean_controls(controls)
        if name is not None:
            c["name"] = name
        if controls is not None:
            c["controls"] = controls
        self._save()
        return self.get(cid)

    def delete(self, cid) -> bool:
        n = len(self._items)
        self._items = [c for c in self._items if c["id"] != cid]
        if len(self._items) == n:
            return False
        self._save()
        return True
