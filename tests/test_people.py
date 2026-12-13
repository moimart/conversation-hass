"""The household's people and their devices (server/app/people.py)."""
import json
import os
import time

import pytest

from server.app import people as pp

DEV_A = "0123456789abcdef"
DEV_B = "fedcba9876543210"


@pytest.fixture
def store(tmp_path):
    return pp.People(str(tmp_path / "people.json"))


def test_add_people_and_names_are_unique(store, tmp_path):
    papa = store.add("Papa", admin=True)
    mama = store.add("  Mama ")
    assert store.name(mama) == "Mama" and store.is_admin(papa) and not store.is_admin(mama)
    with pytest.raises(pp.PeopleError):
        store.add("papa")
    with pytest.raises(pp.PeopleError):
        store.add("   ")
    assert oct(os.stat(tmp_path / "people.json").st_mode & 0o777) == "0o600"
    again = pp.People(str(tmp_path / "people.json"))
    assert [p["name"] for p in again.summary()] == ["Papa", "Mama"]


def test_the_last_admin_stays(store):
    papa = store.add("Papa", admin=True)
    store.add("Mama")
    with pytest.raises(pp.PeopleError):
        store.update(papa, admin=False)
    with pytest.raises(pp.PeopleError):
        store.remove(papa)


def test_devices_and_setup_mode(store):
    papa = store.add("Papa", admin=True)
    ernesto = store.add("Ernesto")
    assert store.setup_open()
    store.assign(DEV_B, ernesto)
    assert store.setup_open()                 # a non-admin's device doesn't close setup
    store.assign(DEV_A, papa)
    assert not store.setup_open()
    assert store.person_for(DEV_A) == papa and store.person_for(DEV_B) == ernesto
    assert store.person_for("ffffffffffffffff") is None
    store.assign(DEV_B, None)
    assert store.person_for(DEV_B) is None
    with pytest.raises(pp.PeopleError):
        store.assign("not-a-device", papa)
    store.remove(ernesto)
    assert ernesto not in store.people


def test_claims_need_an_admin_or_the_person(store):
    papa = store.add("Papa", admin=True)
    mama = store.add("Mama")
    ernesto = store.add("Ernesto")
    cid = store.claim(DEV_A, mama, "Pixel")
    assert store.may_decide(cid, papa) and store.may_decide(cid, mama)
    assert not store.may_decide(cid, ernesto) and not store.may_decide(cid, None)
    store.decide(cid, True)
    assert store.person_for(DEV_A) == mama
    with pytest.raises(pp.PeopleError):
        store.claim(DEV_A, ernesto)          # already someone's
    cid = store.claim(DEV_B, ernesto)
    store.decide(cid, False)
    assert store.person_for(DEV_B) is None
    with pytest.raises(pp.PeopleError):
        store.decide(cid, True)


def test_lending_a_shared_device(store, monkeypatch):
    mama = store.add("Mama")
    papa = store.add("Papa", admin=True)
    store.lend(DEV_A, mama, 10)
    assert store.person_for(DEV_A) == mama and store.owner_of(DEV_A) is None
    now = time.time()
    monkeypatch.setattr(pp.time, "time", lambda: now + 11 * 60)
    assert store.person_for(DEV_A) is None    # the lend lapsed
    monkeypatch.setattr(pp.time, "time", lambda: now)
    store.assign(DEV_B, papa)
    with pytest.raises(pp.PeopleError):
        store.lend(DEV_B, mama, 10)            # someone else's phone


def test_invites_are_single_use(store):
    mama = store.add("Mama")
    store.invite("123456", mama)
    assert store.redeem_invite("123456") == mama
    assert store.redeem_invite("123456") is None


def test_visibility():
    assert pp.visible({"owner": "p1", "private": False}, None)
    assert pp.visible({"owner": "p1", "private": True}, "p1")
    assert not pp.visible({"owner": "p1", "private": True}, "p2")
    assert not pp.visible({"owner": "p1", "private": True}, None)
    assert pp.visible({}, None)


def test_forget_unpaired_devices(store):
    mama = store.add("Mama")
    store.assign(DEV_A, mama)
    store.assign(DEV_B, mama)
    store.forget_devices([DEV_A])
    assert store.devices_of(mama) == [DEV_A]
