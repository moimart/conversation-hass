"""The household: people, whose devices are whose, and lending a shared device.

Served to the settings page (/settings, opened from the app with its token,
or on the home network). Who may do what:

  * anyone with the page sees the people and what this device is;
  * admins (and anyone, during first-run setup — see People.setup_open) add,
    rename and remove people, assign devices and make invites;
  * a device that belongs to nobody can ask to be someone's ("this is me");
    an admin, or one of that person's own devices, allows it;
  * a shared device can ask to be used as someone for a while; only that
    person, from their own device, allows it.

Routes (all behind the settings page's own check, routes_agent._authorize):
  GET    /api/people
  POST   /api/people                     {name, admin?}
  PATCH  /api/people/{pid}               {name?, admin?, calendar?}  (calendar: also the person themselves)
  DELETE /api/people/{pid}               {items: "delete" | "household"}
  POST   /api/people/devices/{public_id} {person: pid | null}
  POST   /api/people/invite              {person}  → pairing code (shown on the hub)
  POST   /api/people/join                {code}    this already-paired device takes that invite
  POST   /api/people/claim               {person, minutes?}  (this device: "this is me" / "use as")
  POST   /api/people/claims/{cid}        {allow}
  POST   /api/people/lend/end            (this device: stop being used as someone)
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from .people import PeopleError

log = logging.getLogger("hal.people")
router = APIRouter()


def _err(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def _ctx(request: Request):
    """(state, token, this device's public id, its person) or an error Response."""
    from .routes_agent import _authorize, _token
    state = _authorize(request)
    if isinstance(state, Response):
        return state
    if getattr(state, "people", None) is None:
        return _err(503, "not ready")
    token = _token(request)
    pub = state.pairing.public_id(token) if (token and state.pairing) else None
    return state, token, pub, state.people.person_for(pub)


def _can_manage(state, me: str | None) -> bool:
    return state.people.setup_open() or state.people.is_admin(me)


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
    except Exception:
        return {}
    return b if isinstance(b, dict) else {}


def _changed(state) -> None:
    """Everything a person may see can change with who is who: tell the views."""
    import asyncio

    from .main import broadcast_force_action, _push_to_rpi
    msg = {"type": "bucket_updated", "op": "people"}

    async def go():
        try:
            await broadcast_force_action(state, msg)
            await _push_to_rpi(state, msg)
        except Exception:
            pass
    try:
        asyncio.get_running_loop().create_task(go())
    except RuntimeError:
        pass


@router.get("/api/people")
async def list_people(request: Request):
    got = _ctx(request)
    if isinstance(got, Response):
        return got
    state, token, pub, me = got
    ppl = state.people
    manage = _can_manage(state, me)
    out = {
        "people": [dict(p, devices=len(ppl.devices_of(p["id"]))) for p in ppl.summary()],
        "setup": ppl.setup_open(),
        "can_manage": manage,
        "me": {"device": state.pairing.device_name(token) if token else "",
               "paired": bool(pub), "owner": ppl.owner_of(pub) or "", "person": me or "",
               "admin": ppl.is_admin(me), "lend_until": (ppl.data["lends"].get(pub) or {}).get("until") if pub else None},
        "private_local": _private_local(state),
        "calendars": await _calendars(),
    }
    claims = []
    for cid, c in ppl.claims().items():
        if manage or (me and c.get("person") == me) or c.get("device") == pub:
            claims.append({"id": cid, "person": c["person"], "name": ppl.name(c["person"]),
                           "device_name": c.get("device_name", ""), "minutes": c.get("minutes"),
                           "mine": c.get("device") == pub,
                           "can_decide": c.get("device") != pub and ppl.may_decide(cid, me)
                           if not c.get("minutes") else (c.get("device") != pub and me == c["person"])})
    out["claims"] = claims
    if manage:
        out["devices"] = [{"id": d["public_id"], "name": d.get("device_name") or "device",
                           "kind": "watch" if d.get("scope") == "watch" else "device",
                           "owner": ppl.owner_of(d["public_id"]) or "",
                           "paired": d.get("created_at"), "push": bool(d.get("has_push")),
                           "seen": d.get("last_seen"),
                           "this": d["public_id"] == pub}
                          for d in state.pairing.list_devices()]
    return out


async def _calendars() -> list[dict]:
    from .calendar_ha import writable_calendars
    try:
        return await writable_calendars()
    except Exception:
        return []


def _private_local(state) -> bool:
    from .people import private_stays_home
    return private_stays_home(state)


@router.post("/api/people")
async def add_person(request: Request):
    got = _ctx(request)
    if isinstance(got, Response):
        return got
    state, _token, _pub, me = got
    if not _can_manage(state, me):
        return _err(403, "Only an admin can add people.")
    b = await _body(request)
    try:
        pid = state.people.add(str(b.get("name") or ""), admin=bool(b.get("admin")))
    except PeopleError as e:
        return _err(400, str(e))
    return JSONResponse({"id": pid}, status_code=201)


@router.patch("/api/people/{pid}")
async def edit_person(pid: str, request: Request):
    got = _ctx(request)
    if isinstance(got, Response):
        return got
    state, _token, _pub, me = got
    b = await _body(request)
    only_calendar = set(b) == {"calendar"}
    if not _can_manage(state, me) and not (only_calendar and me and me == pid):
        return _err(403, "Only an admin can change people.")
    try:
        state.people.update(pid, name=b.get("name") if "name" in b else None,
                            admin=bool(b["admin"]) if "admin" in b else None,
                            calendar=str(b.get("calendar") or "") if "calendar" in b else None)
    except PeopleError as e:
        return _err(400, str(e))
    if "calendar" in b and getattr(state, "bucket", None) is not None:
        import asyncio
        from .bucket_calendar import sync_all
        asyncio.create_task(sync_all(state, state.bucket))
    return {"ok": True}


@router.delete("/api/people/{pid}")
async def remove_person(pid: str, request: Request):
    """Remove someone. Their private things are deleted, or handed to the
    household (`items: "household"`). Their devices become household devices."""
    got = _ctx(request)
    if isinstance(got, Response):
        return got
    state, _token, _pub, me = got
    if not _can_manage(state, me):
        return _err(403, "Only an admin can remove people.")
    if state.people.get(pid) is None:
        return _err(404, "No such person.")
    if pid == me and not state.people.setup_open():
        return _err(400, "You can't remove yourself. Ask another admin.")
    b = await _body(request)
    keep = b.get("items") == "household"
    try:
        state.people.remove(pid)
    except PeopleError as e:
        return _err(400, str(e))
    if getattr(state, "voices", None) is not None:
        state.voices.forget(pid)
    await hand_over(state, pid, keep)
    _changed(state)
    return {"ok": True}


async def hand_over(state, pid: str, keep: bool) -> None:
    """A removed person's things: deleted, or given to the household."""
    bucket = getattr(state, "bucket", None)
    if bucket is not None:
        for item in bucket.items():
            if item.get("owner") != pid:
                continue
            if item.get("private") and not keep:
                await bucket.remove(item["id"])
            else:
                async with bucket._lock:
                    live = bucket.get(item["id"])
                    if live is not None:
                        live["owner"], live["private"] = "", False
                        bucket._save()
    clog = getattr(state, "conversation_log", None)
    if clog is not None and getattr(clog, "enabled", False):
        try:
            await clog.hand_over(pid, keep)
        except Exception as e:
            log.warning(f"people: handing over {pid}'s notes/log failed: {e}")
    log.info(f"people: {pid}'s things {'given to the household' if keep else 'deleted'}")


@router.post("/api/people/devices/{public_id}")
async def assign_device(public_id: str, request: Request):
    got = _ctx(request)
    if isinstance(got, Response):
        return got
    state, _token, _pub, me = got
    if not _can_manage(state, me):
        return _err(403, "Only an admin can decide whose a device is.")
    if public_id not in {d["public_id"] for d in state.pairing.list_devices()}:
        return _err(404, "No such device.")
    b = await _body(request)
    try:
        state.people.assign(public_id, b.get("person") or None)
    except PeopleError as e:
        return _err(400, str(e))
    _changed(state)
    return {"ok": True}


@router.post("/api/people/invite")
async def invite(request: Request):
    """A pairing code (on the hub, like any pairing) that makes the new device
    this person's as it pairs."""
    from .pairing import begin_pairing
    got = _ctx(request)
    if isinstance(got, Response):
        return got
    state, _token, _pub, me = got
    if not _can_manage(state, me):
        return _err(403, "Only an admin can invite a device.")
    b = await _body(request)
    pid = str(b.get("person") or "")
    if state.people.get(pid) is None:
        return _err(404, "No such person.")
    code, ttl = await begin_pairing(state)
    state.people.invite(code, pid)
    return {"code": code, "expires_in": ttl, "name": state.people.name(pid)}


@router.post("/api/people/join")
async def join(request: Request):
    """From a device that's already paired: the code from "Pair a device" makes
    this device that person's, without pairing again. The code is used up (it
    can't pair a new device afterwards). Wrong codes count against the same
    limit as pairing."""
    from .pairing import _push_pairing
    got = _ctx(request)
    if isinstance(got, Response):
        return got
    state, _token, pub, _me = got
    if not pub:
        return _err(400, "Open this page from the PAL app on the device.")
    if state.pairing.throttled():
        return _err(429, "Too many tries. Wait a few minutes and try again.")
    b = await _body(request)
    code = "".join(ch for ch in str(b.get("code") or "") if ch.isdigit())
    pid = state.people.redeem_invite(code) if code else None
    if not pid:
        return _err(400, "That code isn't right or has run out. Make a new one with Pair a device.")
    state.pairing.expire_code(code)
    state.people.assign(pub, pid)
    await _push_pairing(state, {"type": "hide_pairing_code"})
    log.info(f"people: a paired device joined as {state.people.name(pid)!r}'s")
    _changed(state)
    return {"ok": True, "person": pid, "name": state.people.name(pid)}


@router.post("/api/people/claim")
async def claim(request: Request):
    """From this device: "this is me" (no minutes), or "use this shared device
    as me for a while" (minutes)."""
    got = _ctx(request)
    if isinstance(got, Response):
        return got
    state, token, pub, _me = got
    if not pub:
        return _err(400, "Open this page from the PAL app on the device.")
    b = await _body(request)
    pid = str(b.get("person") or "")
    ppl = state.people
    if ppl.get(pid) is None:
        return _err(404, "No such person.")
    minutes = b.get("minutes")
    device_name = state.pairing.device_name(token) or "a device"
    try:
        if minutes:
            cid = ppl.claim(pub, pid, device_name, minutes=int(minutes))
            notify = _tokens_of(state, [pid])
            text = f"{device_name} asks to be used as you for {int(minutes)} minutes. Open PAL's settings to allow it."
        else:
            cid = ppl.claim(pub, pid, device_name)
            admins = [x["id"] for x in ppl.summary() if x["admin"]]
            notify = _tokens_of(state, admins + [pid])
            text = f"{device_name} says it's {ppl.name(pid)}'s. Open PAL's settings → Household to allow it."
    except (PeopleError, ValueError) as e:
        return _err(400, str(e))
    if getattr(state, "push", None) is not None and notify:
        try:
            await state.push.dispatch(state, "people", text, category="people", tokens=notify)
        except Exception as e:
            log.debug(f"people: claim push failed: {e}")
    return {"id": cid}


def _tokens_of(state, pids: list[str]) -> list[str]:
    from .people import tokens_of
    out = []
    for pid in dict.fromkeys(pids):
        out += tokens_of(state, pid)
    return out


@router.post("/api/people/claims/{cid}")
async def decide(cid: str, request: Request):
    got = _ctx(request)
    if isinstance(got, Response):
        return got
    state, _token, pub, me = got
    ppl = state.people
    c = ppl.claims().get(cid)
    if c is None:
        return _err(404, "That request has expired.")
    b = await _body(request)
    allow = bool(b.get("allow"))
    if c.get("device") == pub and allow:
        return _err(403, "A device can't allow its own request.")
    if c.get("minutes"):
        # Being used as someone: only that person, from their own device.
        if me != c["person"] and not (c.get("device") == pub and not allow):
            return _err(403, f"Only {ppl.name(c['person'])} can allow that, from their own device.")
    elif not (ppl.may_decide(cid, me) or (c.get("device") == pub and not allow)):
        return _err(403, f"Only an admin or {ppl.name(c['person'])} can allow that.")
    try:
        ppl.decide(cid, allow)
    except PeopleError as e:
        return _err(404, str(e))
    _changed(state)
    return {"ok": True, "allowed": allow}


@router.post("/api/people/lend/end")
async def end_lend(request: Request):
    got = _ctx(request)
    if isinstance(got, Response):
        return got
    state, _token, pub, _me = got
    if pub:
        state.people.end_lend(pub)
        _changed(state)
    return {"ok": True}


# ---- the hub learns a voice (voice_id.py) ------------------------------------------------

def _owner_ctx(request: Request):
    got = _ctx(request)
    if isinstance(got, Response):
        return got
    state, token, pub, _me = got
    owner = state.people.owner_of(pub)          # their own device, not a lent one
    if not owner:
        return _err(403, "Only from your own device: this one belongs to the household.")
    if getattr(state, "voices", None) is None:
        return _err(503, "Voice recognition isn't available.")
    return state, owner


@router.get("/api/people/voice")
async def voice_status(request: Request):
    got = _owner_ctx(request)
    if isinstance(got, Response):
        return got
    state, me = got
    return {**state.voices.status(me), "hub": getattr(state, "audio_websocket", None) is not None}


@router.post("/api/people/voice/learn")
async def voice_learn(request: Request):
    """Start a voice lesson at the hub: for the next minute or so, what is said
    there trains this person's voice (and isn't taken as a request)."""
    from .main import speak_on_hub
    got = _owner_ctx(request)
    if isinstance(got, Response):
        return got
    state, me = got
    if getattr(state, "audio_websocket", None) is None:
        return _err(503, "The hub isn't connected right now.")
    state.voices.start(me)
    name = state.people.name(me)
    await speak_on_hub(state, f"Hi {name}. Talk to me for about half a minute, about anything at all: "
                              f"your day, a trip, a book. I'm listening.")
    log.info(f"voice lesson started for {name!r}")
    return state.voices.status(me)


@router.post("/api/people/voice/stop")
async def voice_stop(request: Request):
    from .main import speak_on_hub
    got = _owner_ctx(request)
    if isinstance(got, Response):
        return got
    state, me = got
    if state.voices.enrolling and state.voices.enrolling["person"] == me:
        state.voices.stop()
        ok = state.voices.ready(me)
        await speak_on_hub(state, "Thanks, I've got it." if ok else
                           "Thanks. I need a little more to be sure, so we can try again later.")
    return state.voices.status(me)


@router.delete("/api/people/voice")
async def voice_forget(request: Request):
    got = _owner_ctx(request)
    if isinstance(got, Response):
        return got
    state, me = got
    state.voices.forget(me)
    return state.voices.status(me)
