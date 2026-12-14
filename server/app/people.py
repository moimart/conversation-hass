"""The people in the household, and which paired devices are theirs.

PAL has no accounts or passwords. A person is a name; the proof of who is
asking is the paired device (its pairing token). Every device belongs to one
person or to the household (unassigned). What a request may see follows from
that:

  * a person's device sees their own private things plus everything shared;
  * a household device (the hub, the house phones, an unassigned phone) and
    any caller PAL can't tie to a device (the home-network MCP, a script) sees
    shared things only.

Admins (people with `admin: true`) add and remove people and decide which
device is whose. A person can also approve their own new device from a device
that is already theirs. Before any admin has a device, the household can be set
up from the settings page on the home network (first-run setup).

A shared device can be lent to a person for a while ("use the kitchen tablet as
me for 10 minutes"), approved from that person's own device.

Stored in runtime/people.json (0600). Devices are keyed by their public id
(sha256 of the token, see PairingManager.public_id) — never the token itself.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import tempfile
import time

log = logging.getLogger("hal.people")

MAX_PEOPLE = 20
MAX_NAME = 32
CLAIM_TTL_S = 24 * 3600
INVITE_TTL_S = 15 * 60
MAX_LEND_MIN = 12 * 60
_PID = re.compile(r"^p[0-9a-f]{8}$")
_PUBLIC_ID = re.compile(r"^[0-9a-f]{16}$")


def default_path() -> str:
    from .hermes_agent import runtime_dir
    return os.path.join(runtime_dir(), "people.json")


def clean_name(name) -> str:
    return " ".join(str(name or "").split())[:MAX_NAME]


def visible(item: dict, person: str | None) -> bool:
    """Whether `person` (None = household / unknown caller) may see an item
    that carries `owner` + `private`. Shared items are visible to everyone."""
    if not item.get("private"):
        return True
    return bool(person) and item.get("owner") == person


class PeopleError(ValueError):
    pass


class People:
    def __init__(self, path: str | None = None):
        self.path = path or default_path()
        self.data = self._load()
        self.invites: dict[str, tuple[str, float]] = {}   # pairing code → (person, expiry)
        self.listeners: list = []                          # fn(event: str) on any change

    # ---- storage ---------------------------------------------------------------------
    def _load(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            data = {}
        except Exception as e:
            log.warning(f"people: could not read {self.path}: {e}")
            data = {}
        for key in ("people", "devices", "claims", "lends"):
            if not isinstance(data.get(key), dict):
                data[key] = {}
        return data

    def save(self) -> None:
        d = os.path.dirname(self.path) or "."
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".people.", dir=d)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=1)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        for fn in list(self.listeners):
            try:
                fn("people")
            except Exception as e:
                log.warning(f"people listener failed: {e}")

    # ---- people ----------------------------------------------------------------------
    @property
    def people(self) -> dict:
        return self.data["people"]

    def get(self, pid: str | None) -> dict | None:
        return self.people.get(pid) if pid else None

    def name(self, pid: str | None) -> str:
        p = self.get(pid)
        return p["name"] if p else ""

    def by_name(self, name: str) -> str | None:
        n = clean_name(name).lower()
        for pid, p in self.people.items():
            if p["name"].lower() == n:
                return pid
        return None

    def add(self, name: str, admin: bool = False) -> str:
        name = clean_name(name)
        if not name:
            raise PeopleError("A name is needed.")
        if self.by_name(name):
            raise PeopleError(f"{name} is already in the household.")
        if len(self.people) >= MAX_PEOPLE:
            raise PeopleError("That's as many people as PAL keeps.")
        pid = "p" + secrets.token_hex(4)
        self.people[pid] = {"name": name, "admin": bool(admin), "created_at": time.time()}
        self.save()
        log.info(f"people: added {name!r}{' (admin)' if admin else ''}")
        return pid

    def update(self, pid: str, *, name: str | None = None, admin: bool | None = None,
               calendar: str | None = None) -> dict:
        p = self.get(pid)
        if p is None:
            raise PeopleError("No such person.")
        if name is not None:
            name = clean_name(name)
            if not name:
                raise PeopleError("A name is needed.")
            other = self.by_name(name)
            if other and other != pid:
                raise PeopleError(f"{name} is already in the household.")
            p["name"] = name
        if admin is not None:
            if not admin and p.get("admin") and self._admin_count() == 1:
                raise PeopleError("The household needs at least one admin.")
            p["admin"] = bool(admin)
        if calendar is not None:
            calendar = str(calendar).strip()
            if calendar and calendar != "off" and not re.match(r"^calendar\.[a-z0-9_]{1,100}$", calendar):
                raise PeopleError("That isn't a calendar.")
            p["calendar"] = calendar
        self.save()
        return p

    def remove(self, pid: str) -> None:
        p = self.get(pid)
        if p is None:
            raise PeopleError("No such person.")
        if p.get("admin") and self._admin_count() == 1 and len(self.people) > 1:
            raise PeopleError("Make someone else an admin first.")
        del self.people[pid]
        self.data["devices"] = {d: o for d, o in self.data["devices"].items() if o != pid}
        self.data["claims"] = {c: v for c, v in self.data["claims"].items() if v.get("person") != pid}
        self.data["lends"] = {d: v for d, v in self.data["lends"].items() if v.get("person") != pid}
        self.save()
        log.info(f"people: removed {p['name']!r}")

    def _admin_count(self) -> int:
        return sum(1 for p in self.people.values() if p.get("admin"))

    def is_admin(self, pid: str | None) -> bool:
        p = self.get(pid)
        return bool(p and p.get("admin"))

    def setup_open(self) -> bool:
        """First-run setup: until an admin has a device of their own, the
        household can be managed from the home network without signing in."""
        admins = {pid for pid, p in self.people.items() if p.get("admin")}
        return not any(o in admins for o in self.data["devices"].values())

    # ---- devices ---------------------------------------------------------------------
    def owner_of(self, public_id: str | None) -> str | None:
        """The person a device belongs to (its own owner, not a lend)."""
        if not public_id:
            return None
        pid = self.data["devices"].get(public_id)
        return pid if pid in self.people else None

    def person_for(self, public_id: str | None) -> str | None:
        """Who is using a device right now: a current lend, else its owner."""
        if not public_id:
            return None
        lend = self.data["lends"].get(public_id)
        if lend and lend.get("until", 0) > time.time() and lend.get("person") in self.people:
            return lend["person"]
        return self.owner_of(public_id)

    def assign(self, public_id: str, pid: str | None) -> None:
        if not _PUBLIC_ID.match(public_id or ""):
            raise PeopleError("No such device.")
        if pid is not None and pid not in self.people:
            raise PeopleError("No such person.")
        if pid is None:
            self.data["devices"].pop(public_id, None)
        else:
            self.data["devices"][public_id] = pid
        self.data["lends"].pop(public_id, None)
        self.data["claims"] = {c: v for c, v in self.data["claims"].items() if v.get("device") != public_id}
        self.save()

    def carry_over(self, old_public_ids, new_public_id: str) -> str | None:
        """A device paired again (same app install, new token): the new pairing
        takes the old one's person, and the old pairing goes back to the
        household. Nothing changes when the new one already belongs to someone.
        Returns the person moved over, if any."""
        if self.data["devices"].get(new_public_id):
            return None
        pid = next((self.data["devices"][o] for o in old_public_ids if self.data["devices"].get(o)), None)
        if pid is None or pid not in self.people:
            return None
        for o in old_public_ids:
            self.data["devices"].pop(o, None)
            self.data["lends"].pop(o, None)
        self.data["devices"][new_public_id] = pid
        self.save()
        log.info(f"people: a re-paired device stays {self.name(pid)!r}'s")
        return pid

    def forget_devices(self, live_public_ids) -> None:
        """Drop assignments of devices that are no longer paired."""
        live = set(live_public_ids)
        before = (len(self.data["devices"]), len(self.data["lends"]), len(self.data["claims"]))
        self.data["devices"] = {d: o for d, o in self.data["devices"].items() if d in live}
        self.data["lends"] = {d: v for d, v in self.data["lends"].items() if d in live}
        self.data["claims"] = {c: v for c, v in self.data["claims"].items() if v.get("device") in live}
        if before != (len(self.data["devices"]), len(self.data["lends"]), len(self.data["claims"])):
            self.save()

    def devices_of(self, pid: str) -> list[str]:
        return [d for d, o in self.data["devices"].items() if o == pid]

    # ---- claims: "this phone is mine" -----------------------------------------------
    def _prune_claims(self) -> None:
        now = time.time()
        self.data["claims"] = {c: v for c, v in self.data["claims"].items() if v.get("expires", 0) > now}

    def claim(self, public_id: str, pid: str, device_name: str = "", minutes: int | None = None) -> str:
        """An unassigned device asks to be `pid`'s (waits for an admin, or one
        of that person's own devices, to allow it) — or, with `minutes`, to be
        used as them for a while (only that person can allow it)."""
        if not _PUBLIC_ID.match(public_id or ""):
            raise PeopleError("No such device.")
        if pid not in self.people:
            raise PeopleError("No such person.")
        owner = self.owner_of(public_id)
        if minutes is None and owner:
            raise PeopleError("This device already belongs to someone. An admin can change that.")
        if minutes is not None and owner:
            raise PeopleError("This device belongs to someone; only shared devices can be lent.")
        self._prune_claims()
        for cid, v in list(self.data["claims"].items()):
            if v.get("device") == public_id:
                del self.data["claims"][cid]
        cid = "c" + secrets.token_hex(6)
        ttl = CLAIM_TTL_S if minutes is None else 10 * 60
        self.data["claims"][cid] = {"device": public_id, "person": pid,
                                    "device_name": str(device_name or "")[:64],
                                    "created_at": time.time(), "expires": time.time() + ttl}
        if minutes is not None:
            self.data["claims"][cid]["minutes"] = max(1, min(MAX_LEND_MIN, int(minutes)))
        self.save()
        return cid

    def claims(self) -> dict:
        self._prune_claims()
        return self.data["claims"]

    def may_decide(self, cid: str, decider: str | None) -> bool:
        c = self.claims().get(cid)
        if c is None or not decider:
            return False
        if c.get("minutes"):                 # being used as someone: only them
            return c.get("person") == decider
        return self.is_admin(decider) or c.get("person") == decider

    def decide(self, cid: str, allow: bool) -> dict:
        c = self.claims().pop(cid, None)
        if c is None:
            raise PeopleError("That request has expired.")
        if allow and c.get("minutes"):
            self.data["lends"][c["device"]] = {"person": c["person"],
                                               "until": time.time() + c["minutes"] * 60}
            log.info(f"people: {c.get('device_name')!r} is used as {self.name(c['person'])!r} "
                     f"for {c['minutes']} min")
        elif allow:
            self.data["devices"][c["device"]] = c["person"]
            log.info(f"people: device {c.get('device_name')!r} is now {self.name(c['person'])!r}'s")
        self.save()
        return c

    # ---- lending a shared device ----------------------------------------------------
    def lend(self, public_id: str, pid: str, minutes: int) -> float:
        if not _PUBLIC_ID.match(public_id or ""):
            raise PeopleError("No such device.")
        if pid not in self.people:
            raise PeopleError("No such person.")
        owner = self.owner_of(public_id)
        if owner and owner != pid:
            raise PeopleError("That device belongs to someone else.")
        minutes = max(1, min(MAX_LEND_MIN, int(minutes)))
        until = time.time() + minutes * 60
        self.data["lends"][public_id] = {"person": pid, "until": until}
        self.save()
        return until

    def end_lend(self, public_id: str) -> None:
        if self.data["lends"].pop(public_id, None) is not None:
            self.save()

    # ---- invites: pair a new phone straight to a person ---------------------------
    def invite(self, code: str, pid: str) -> None:
        if pid not in self.people:
            raise PeopleError("No such person.")
        now = time.time()
        self.invites = {c: v for c, v in self.invites.items() if v[1] > now}
        self.invites[code] = (pid, now + INVITE_TTL_S)

    def redeem_invite(self, code: str) -> str | None:
        v = self.invites.pop(code, None)
        if v is None or v[1] < time.time() or v[0] not in self.people:
            return None
        return v[0]

    # ---- views -----------------------------------------------------------------------
    def summary(self) -> list[dict]:
        return [{"id": pid, "name": p["name"], "admin": bool(p.get("admin")), "calendar": p.get("calendar", "")}
                for pid, p in sorted(self.people.items(), key=lambda kv: kv[1].get("created_at", 0))]


# ---- who is asking, right now --------------------------------------------------------------
#
# Every entry point says who the caller is by setting `current` (a contextvar,
# so it follows the request / turn task and nothing else):
#   * a voice / app turn (conversation.on_silence) — the turn's device;
#   * a web chat turn — the browser session's person;
#   * the remote MCP — the person the connection was approved for;
#   * Hermes' tool calls (agent_mcp) — the one turn in flight. Hermes' calls
#     can't be tied to a turn, so with two turns running at once nobody is
#     assumed (household).
# Nothing set = the household (the home-network MCP, scripts, the hub).

import contextvars
import itertools
from dataclasses import dataclass


@dataclass(frozen=True)
class Caller:
    person: str | None = None        # whose private things it may see and own
    hide_private: bool = False       # a cloud turn while personal things stay home
    writer: str | None = None        # recognised by voice on a shared device: owns what it adds

    def viewer(self) -> str | None:
        return None if self.hide_private else self.person

    def owner(self) -> str | None:
        return self.person or self.writer


HOUSEHOLD = Caller()
current: contextvars.ContextVar[Caller] = contextvars.ContextVar("pal_caller", default=HOUSEHOLD)
_turns: dict[int, Caller] = {}
_ids = itertools.count(1)


def viewer() -> str | None:
    """The person whose private things the current call may see (None = household)."""
    return current.get().viewer()


def owner() -> str | None:
    """Who owns what the current call adds (None = the household)."""
    return current.get().owner()


def begin_turn(caller: Caller) -> int:
    n = next(_ids)
    _turns[n] = caller
    return n


def end_turn(n: int) -> None:
    _turns.pop(n, None)


def turn_caller() -> Caller:
    """The caller of the one turn in flight; the household when none or several."""
    if len(_turns) == 1:
        return next(iter(_turns.values()))
    return HOUSEHOLD


class turn:
    """`with people.turn(caller):` — a turn: sets `current` and registers it
    as in flight for Hermes' tool calls."""

    def __init__(self, caller: Caller):
        self.caller = caller

    def __enter__(self):
        self._n = begin_turn(self.caller)
        self._tok = current.set(self.caller)
        return self.caller

    def __exit__(self, *exc):
        current.reset(self._tok)
        end_turn(self._n)
        return False


def caller_for_token(state, token: str | None, *, cloud: bool = False) -> Caller:
    """The Caller for a pairing token (a phone, a watch, a PAL Round)."""
    store = getattr(state, "people", None)
    pairing = getattr(state, "pairing", None)
    if store is None or pairing is None or not token or not pairing.is_valid_token(token):
        return HOUSEHOLD
    person = store.person_for(pairing.public_id(token))
    if person is None:
        return HOUSEHOLD
    return Caller(person=person, hide_private=bool(cloud and private_stays_home(state)))


def private_stays_home(state) -> bool:
    """Settings page: personal things never go to a cloud model (default on)."""
    cfg = getattr(state, "runtime_config", None)
    try:
        return bool(cfg.get("people_private_local", True)) if cfg is not None else True
    except Exception:
        return True


def person_for_request(state, request) -> str | None:
    """The person behind an HTTP request: its Bearer (or ?token=) device.
    No token, an unknown one, or an unassigned device → None (household)."""
    from .pairing import extract_bearer
    token = extract_bearer(request) or request.query_params.get("token") or None
    return caller_for_token(state, token).person


def tokens_of(state, pid: str) -> list[str]:
    """The pairing tokens of a person's own devices (to reach them directly)."""
    store = getattr(state, "people", None)
    pairing = getattr(state, "pairing", None)
    if store is None or pairing is None or not pid:
        return []
    mine = set(store.devices_of(pid))
    return [t for t in pairing.tokens() if pairing.public_id(t) in mine]
