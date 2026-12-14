"""The household API (server/app/routes_people.py): who may manage people,
claims ("this is me"), lending a shared device, invites, removing someone."""
import sys
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.app import people as pp
from server.app import routes_people


class FakePairing:
    def __init__(self):
        self.devices = {"papa_tok": "Papa's Pixel", "mama_tok": "Fold", "kid_tok": "iPad",
                        "kitchen_tok": "Kitchen tablet"}

    def is_valid_token(self, t):
        return t in self.devices

    def scope_allows(self, t, perm):
        return True

    def device_name(self, t):
        return self.devices.get(t)

    @staticmethod
    def public_id(t):
        import hashlib
        return hashlib.sha256(t.encode()).hexdigest()[:16] if t else None

    def tokens(self):
        return list(self.devices)

    def throttled(self):
        self.tries = getattr(self, "tries", 0) + 1
        return self.tries > 5

    def expire_code(self, code):
        self.expired = getattr(self, "expired", []) + [code]

    def list_devices(self):
        return [{"device_name": n, "public_id": self.public_id(t), "scope": "full"}
                for t, n in self.devices.items()]


@pytest.fixture
def env(tmp_path, monkeypatch):
    for k in ("HAL_REQUIRE_TOKEN",):
        monkeypatch.delenv(k, raising=False)
    people = pp.People(str(tmp_path / "people.json"))
    pushed = []

    async def dispatch(state, kind, text, **kw):
        pushed.append((text, kw.get("tokens")))
    state = SimpleNamespace(people=people, pairing=FakePairing(), bucket=None, conversation_log=None, audio_websocket=None,
                            push=SimpleNamespace(dispatch=dispatch), runtime_config=None)
    codes = []

    async def begin_pairing(st):
        codes.append("424242")
        return "424242", 120

    async def noop(*a, **k):
        return True
    fake_main = SimpleNamespace(_get_state=lambda app: state, broadcast_force_action=noop, _push_to_rpi=noop,
                                broadcast_to_ui=noop)
    monkeypatch.setitem(sys.modules, "server.app.main", fake_main)
    import server.app.pairing as pairing_mod
    monkeypatch.setattr(pairing_mod, "begin_pairing", begin_pairing)
    app = FastAPI()
    app.include_router(routes_people.router)
    with TestClient(app) as client:
        yield SimpleNamespace(c=client, state=state, people=people, pushed=pushed, codes=codes)


def H(tok):
    return {"Authorization": f"Bearer {tok}"}


def pid_of(env, name):
    return env.people.by_name(name)


def setup_household(env):
    """First run from the home network: add Papa (admin), Mama, Ernesto; give
    Papa his phone (which closes setup)."""
    c = env.c
    for name, admin in (("Papa", True), ("Mama", False), ("Ernesto", False)):
        assert c.post("/api/people", json={"name": name, "admin": admin}).status_code == 201
    papa_dev = FakePairing.public_id("papa_tok")
    assert c.post(f"/api/people/devices/{papa_dev}", json={"person": pid_of(env, "Papa")}).status_code == 200
    assert not env.people.setup_open()


def test_first_run_then_only_admins_manage(env):
    c = env.c
    d = c.get("/api/people").json()
    assert d["setup"] and d["can_manage"]
    setup_household(env)
    # the home network (no token) and non-admin devices can't manage any more
    assert c.post("/api/people", json={"name": "Abuela"}).status_code == 403
    env.people.assign(FakePairing.public_id("mama_tok"), pid_of(env, "Mama"))
    assert c.post("/api/people", json={"name": "Abuela"}, headers=H("mama_tok")).status_code == 403
    kitchen = FakePairing.public_id("kitchen_tok")
    assert c.post(f"/api/people/devices/{kitchen}", json={"person": pid_of(env, "Mama")},
                  headers=H("mama_tok")).status_code == 403
    # Papa can
    assert c.post("/api/people", json={"name": "Abuela"}, headers=H("papa_tok")).status_code == 201
    d = c.get("/api/people", headers=H("papa_tok")).json()
    assert d["can_manage"] and d["me"]["admin"] and {x["name"] for x in d["people"]} >= {"Papa", "Mama", "Ernesto"}
    assert any(x["this"] for x in d["devices"])
    # a non-admin sees people but not the device list
    d = c.get("/api/people", headers=H("mama_tok")).json()
    assert not d["can_manage"] and "devices" not in d and d["me"]["person"] == pid_of(env, "Mama")


def test_this_is_me_needs_someone_else_to_allow(env):
    setup_household(env)
    c = env.c
    ernesto = pid_of(env, "Ernesto")
    cid = c.post("/api/people/claim", json={"person": ernesto}, headers=H("kid_tok")).json()["id"]
    assert env.pushed and "iPad says it's Ernesto's" in env.pushed[-1][0]
    # the device itself can't allow its own request
    assert c.post(f"/api/people/claims/{cid}", json={"allow": True}, headers=H("kid_tok")).status_code == 403
    # Mama (not admin, not Ernesto) can't either
    env.people.assign(FakePairing.public_id("mama_tok"), pid_of(env, "Mama"))
    assert c.post(f"/api/people/claims/{cid}", json={"allow": True}, headers=H("mama_tok")).status_code == 403
    d = c.get("/api/people", headers=H("papa_tok")).json()
    assert d["claims"][0]["can_decide"]
    assert c.post(f"/api/people/claims/{cid}", json={"allow": True}, headers=H("papa_tok")).status_code == 200
    assert env.people.person_for(FakePairing.public_id("kid_tok")) == ernesto


def test_lending_a_shared_device_only_by_that_person(env):
    setup_household(env)
    c = env.c
    mama = pid_of(env, "Mama")
    env.people.assign(FakePairing.public_id("mama_tok"), mama)
    cid = c.post("/api/people/claim", json={"person": mama, "minutes": 15},
                 headers=H("kitchen_tok")).json()["id"]
    # even the admin can't lend Mama's identity
    assert c.post(f"/api/people/claims/{cid}", json={"allow": True}, headers=H("papa_tok")).status_code == 403
    assert c.post(f"/api/people/claims/{cid}", json={"allow": True}, headers=H("mama_tok")).status_code == 200
    kitchen = FakePairing.public_id("kitchen_tok")
    assert env.people.person_for(kitchen) == mama and env.people.owner_of(kitchen) is None
    assert c.post("/api/people/lend/end", headers=H("kitchen_tok")).status_code == 200
    assert env.people.person_for(kitchen) is None
    # someone's own phone can't be lent
    assert c.post("/api/people/claim", json={"person": mama, "minutes": 5},
                  headers=H("papa_tok")).status_code == 400


def test_invite_pairs_a_new_device_to_a_person(env):
    setup_household(env)
    r = env.c.post("/api/people/invite", json={"person": pid_of(env, "Ernesto")}, headers=H("papa_tok"))
    assert r.status_code == 200 and r.json()["code"] == "424242"
    assert env.people.redeem_invite("424242") == pid_of(env, "Ernesto")
    assert env.c.post("/api/people/invite", json={"person": pid_of(env, "Ernesto")}).status_code == 403


def test_an_already_paired_device_joins_with_the_invite_code(env):
    setup_household(env)
    ernesto = pid_of(env, "Ernesto")
    kid = FakePairing.public_id("kid_tok")
    assert env.c.post("/api/people/invite", json={"person": ernesto}, headers=H("papa_tok")).status_code == 200
    # a wrong code changes nothing
    r = env.c.post("/api/people/join", json={"code": "111111"}, headers=H("kid_tok"))
    assert r.status_code == 400 and env.people.person_for(kid) is None
    # no device token → nothing to join
    assert env.c.post("/api/people/join", json={"code": "424242"}).status_code == 400
    r = env.c.post("/api/people/join", json={"code": "424 242"}, headers=H("kid_tok"))
    assert r.status_code == 200 and r.json()["name"] == "Ernesto"
    assert env.people.person_for(kid) == ernesto
    assert "424242" in env.state.pairing.expired          # can't pair a new device any more
    # single use
    assert env.c.post("/api/people/join", json={"code": "424242"}, headers=H("kitchen_tok")).status_code == 400


def test_join_is_rate_limited(env):
    setup_household(env)
    codes = [env.c.post("/api/people/join", json={"code": "000000"}, headers=H("kid_tok")).status_code
             for _ in range(7)]
    assert codes[:5] == [400] * 5 and codes[5:] == [429, 429]


@pytest.mark.asyncio
async def test_removing_someone_hands_over_or_deletes_their_things(env, tmp_path):
    from server.app.bucket_list import BucketList
    setup_household(env)
    env.state.bucket = BucketList(str(tmp_path / "b.json"))
    mama = pid_of(env, "Mama")
    secret = await env.state.bucket.add("Surprise party", owner=mama, private=True)
    shared = await env.state.bucket.add("Visit Rome", owner=mama)
    assert env.c.request("DELETE", f"/api/people/{mama}", json={"items": "delete"},
                         headers=H("papa_tok")).status_code == 200
    ids = {i["id"]: i for i in env.state.bucket.items()}
    assert secret["id"] not in ids and ids[shared["id"]]["owner"] == ""
    # Papa can't remove himself
    assert env.c.request("DELETE", f"/api/people/{pid_of(env, 'Papa')}",
                         headers=H("papa_tok")).status_code == 400


def test_each_person_picks_their_own_calendar(env, monkeypatch):
    from server.app import calendar_ha

    async def cals(**_):
        return [{"entity_id": "calendar.mama", "name": "Mama"}]
    monkeypatch.setattr(calendar_ha, "writable_calendars", cals)
    c = env.c
    setup_household(env)
    env.people.assign(FakePairing.public_id("mama_tok"), pid_of(env, "Mama"))
    mama, ernesto = pid_of(env, "Mama"), pid_of(env, "Ernesto")
    assert c.get("/api/people", headers=H("mama_tok")).json()["calendars"][0]["entity_id"] == "calendar.mama"
    # Mama sets her own, but nobody else's, and nothing else about herself
    assert c.patch(f"/api/people/{mama}", json={"calendar": "calendar.mama"}, headers=H("mama_tok")).status_code == 200
    assert c.patch(f"/api/people/{ernesto}", json={"calendar": "calendar.mama"}, headers=H("mama_tok")).status_code == 403
    assert c.patch(f"/api/people/{mama}", json={"calendar": "calendar.mama", "admin": True},
                   headers=H("mama_tok")).status_code == 403
    assert c.patch(f"/api/people/{mama}", json={"calendar": "light.x"}, headers=H("mama_tok")).status_code == 400
    assert c.patch(f"/api/people/{mama}", json={"calendar": "off"}, headers=H("mama_tok")).status_code == 200
    assert c.patch(f"/api/people/{mama}", json={"calendar": "calendar.mama"}, headers=H("mama_tok")).status_code == 200
    # an admin can set anyone's
    assert c.patch(f"/api/people/{ernesto}", json={"calendar": "calendar.mama"}, headers=H("papa_tok")).status_code == 200
    assert env.people.get(mama)["calendar"] == "calendar.mama" == env.people.get(ernesto)["calendar"]
