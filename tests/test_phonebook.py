"""The house phonebook, its tools, and putting a phone call through."""
import asyncio
import json
import pathlib
from types import SimpleNamespace

import pytest

from server.app import phone
from server.app.phonebook import Phonebook, PhonebookError, clean_number, key
from server.app import phonebook_tools


# ---- the store --------------------------------------------------------------------

def test_names_and_numbers_are_normalised():
    assert key("The Kitchen phone") == "kitchen"
    assert key("Mama's phone") == "mama s"
    assert clean_number("1 0 2") == "102"
    assert clean_number("ext. 103") == "103"


def test_save_find_update_and_remove(tmp_path):
    b = Phonebook(tmp_path / "pb.json")
    e, what = b.save("Kitchen", "102", by="Papa")
    assert what == "added" and e["number"] == "102" and e["added_by"] == "Papa"
    assert b.find("the kitchen phone")[0]["number"] == "102"
    assert b.find("102")[0]["name"] == "Kitchen"
    assert b.name_for("102") == "Kitchen"
    _, what = b.save("kitchen", "103")
    assert what == "updated" and b.find("kitchen")[0]["number"] == "103"
    # It survives a restart.
    assert Phonebook(tmp_path / "pb.json").find("kitchen")[0]["number"] == "103"
    b.remove("Kitchen")
    assert b.all() == []
    with pytest.raises(PhonebookError):
        b.remove("Kitchen")


def test_a_new_name_for_a_known_number_becomes_an_alias(tmp_path):
    b = Phonebook(tmp_path / "pb.json")
    b.save("Kitchen", "102")
    e, what = b.save("Mama's phone", "102")
    assert what == "alias" and e["name"] == "Kitchen" and e["aliases"] == ["Mama's phone"]
    assert b.find("mama's phone")[0]["number"] == "102"
    assert len(b.all()) == 1


def test_renumbering_onto_another_phones_number_is_refused(tmp_path):
    b = Phonebook(tmp_path / "pb.json")
    b.save("Kitchen", "102")
    b.save("Office", "103")
    with pytest.raises(PhonebookError, match="already Office"):
        b.save("Kitchen", "103")


@pytest.mark.parametrize("number,stored", [
    ("+49 30 1234567", "0049301234567"),
    ("0049 151 2345 6789", "00491512345678" + "9"),
    ("030 1234 5678", "03012345678"),
])
def test_outside_numbers_are_saved_as_dialled(tmp_path, number, stored):
    b = Phonebook(tmp_path / "pb.json")
    e, what = b.save("Grandma", number)
    assert what == "added" and e["number"] == stored
    assert b.find("grandma")[0]["number"] == stored
    assert b.find(number)[0]["name"] == "Grandma"


@pytest.mark.parametrize("number,why", [
    ("0900 123456", "Premium"), ("0190 123456", "Premium"), ("11833", "Premium"),
    ("1234567", "area code"), ("12ab", "isn't a phone number"), ("+49 12", "isn't"),
])
def test_premium_and_incomplete_outside_numbers_are_refused(tmp_path, number, why):
    b = Phonebook(tmp_path / "pb.json")
    with pytest.raises(PhonebookError, match=why):
        b.save("Shop", number)
    assert b.all() == []


def test_garbage_is_refused(tmp_path):
    b = Phonebook(tmp_path / "pb.json")
    with pytest.raises(PhonebookError):
        b.save("Kitchen", "abc")
    with pytest.raises(PhonebookError):
        b.save("the phone", "102")          # no name left


def test_prompt_line_only_on_a_phone_call(tmp_path, monkeypatch):
    b = Phonebook(tmp_path / "pb.json")
    b.save("Kitchen", "102")
    assert b.prompt_line(None) == ""                      # hub, apps, web chat: nothing
    assert b.prompt_line("hub") == ""
    call = SimpleNamespace(origin="phone:101", closed=False)
    monkeypatch.setattr(phone, "_active", {"phone:101": call})
    line = b.prompt_line("phone:101")
    assert "Kitchen 102" in line and "extension 101" in line and "phonebook_save" in line
    b.save("Living room", "101")
    assert "(Living room)" in b.prompt_line("phone:101")
    # A finished call (stale origin) adds nothing.
    monkeypatch.setattr(phone, "_active", {})
    assert b.prompt_line("phone:101") == ""


# ---- tools --------------------------------------------------------------------------

class Tools:
    def __init__(self):
        self.fns = {}

    def register(self, name, desc, schema, fn):
        self.fns[name] = fn


def make_state(tmp_path, origin=None):
    conv = SimpleNamespace(_turn_origin=origin)
    state = SimpleNamespace(phonebook=Phonebook(tmp_path / "pb.json"), conversation=conv,
                            people=None, webchat_sink=None, pairing=None)
    tools = Tools()
    phonebook_tools.register(tools, state)
    return state, tools.fns


def run(coro):
    loop = asyncio.new_event_loop()       # not asyncio.run: it unsets the loop for later tests
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


@pytest.fixture(autouse=True)
def clean_calls(monkeypatch):
    monkeypatch.setattr(phone, "_active", {})
    monkeypatch.setattr(phone, "_forwards", {})


def test_tools_learn_this_phone_during_a_call(tmp_path):
    state, fns = make_state(tmp_path, origin="phone:101")
    phone.register_call(fake_call())
    out = run(fns["phonebook_save"]({"name": "Living room", "this_phone": True}))
    assert "101" in out
    assert state.phonebook.name_for("101") == "Living room"
    assert "Living room: 101" in run(fns["phonebook_lookup"]({}))
    assert state.phonebook.all()[0]["added_by"] == "Phone 101"


@pytest.mark.parametrize("origin", [None, "hub", "phone:101"])   # phone:101 = call over
def test_the_phonebook_is_for_phone_calls_only(tmp_path, origin):
    state, fns = make_state(tmp_path, origin=origin)
    assert "only used on phone calls" in run(fns["phonebook_save"]({"name": "Kitchen", "number": "102"}))
    assert "only used on phone calls" in run(fns["phonebook_lookup"]({}))
    assert "only used on phone calls" in run(fns["phonebook_remove"]({"name": "Kitchen"}))
    assert state.phonebook.all() == []


def test_not_from_the_web_chat_even_during_a_call(tmp_path):
    state, fns = make_state(tmp_path, origin="phone:101")
    phone.register_call(fake_call())
    state.webchat_sink = object()
    assert "only used on phone calls" in run(fns["phonebook_lookup"]({}))
    assert "only works during a phone call" in run(fns["forward_call"]({"to": "102"}))


def fake_call(origin="phone:101", call_id="1700000000.42"):
    return SimpleNamespace(origin=origin, call_id=call_id, closed=False, forward_to="")


def test_forward_by_name(tmp_path):
    state, fns = make_state(tmp_path, origin="phone:101")
    state.phonebook.save("Kitchen", "102")
    call = fake_call()
    phone.register_call(call)
    out = run(fns["forward_call"]({"to": "the kitchen phone"}))
    assert out == "Putting you through to Kitchen."
    assert call.forward_to == "102"
    assert phone.take_forward("1700000000.42") == "102"
    assert phone.take_forward("1700000000.42") == ""        # once


def test_forward_by_extension_and_refusals(tmp_path):
    state, fns = make_state(tmp_path, origin="phone:101")
    call = fake_call()
    phone.register_call(call)
    assert "extension 103" in run(fns["forward_call"]({"to": "103"}))
    assert "calling from" in run(fns["forward_call"]({"to": "101"}))
    assert "0 0 4 9 3 0 1 2 3 4 5 6 7" in run(fns["forward_call"]({"to": "+49 30 1234567"}))
    assert "Premium" in run(fns["forward_call"]({"to": "0900 123456"}))
    assert "don't know" in run(fns["forward_call"]({"to": "the garage"}))


def test_forward_needs_a_phone_call_with_an_id(tmp_path):
    _, fns = make_state(tmp_path, origin="hub")
    assert "only works during a phone call" in run(fns["forward_call"]({"to": "102"}))
    _, fns = make_state(tmp_path, origin="phone:101")
    assert "already ended" in run(fns["forward_call"]({"to": "102"}))
    phone.register_call(fake_call(call_id=""))
    assert "dialplan" in run(fns["forward_call"]({"to": "102"}))


def test_forwards_expire(monkeypatch):
    call = fake_call()
    phone.request_forward(call, "102")
    monkeypatch.setattr(phone, "FORWARD_TTL_S", -1)
    phone._forwards[call.call_id] = ("102", phone.time.monotonic() - 1)
    assert phone.take_forward(call.call_id) == ""


# ---- the call hangs up after its reply -----------------------------------------------

@pytest.mark.asyncio
async def test_call_hangs_up_after_the_forward_reply():
    from tests.test_phone import FakeLine, _settle, loud, quiet, make_wav
    line = FakeLine()
    turns = []

    async def transcribe(pcm):
        return "put me through to the kitchen"

    async def run_turn(origin, text):
        turns.append(text)
        phone.request_forward(call, "102")              # what forward_call does
        return "Putting you through to Kitchen.", make_wav(0.2)

    async def synthesize(text, origin):
        return make_wav(0.1)

    call = phone.PhoneCall(send_text=line.send_text, send_bytes=line.send_bytes,
                           receive=line.receive, transcribe=transcribe, run_turn=run_turn,
                           synthesize=synthesize, speech_prob=lambda c: 1.0 if any(c) else 0.0,
                           caller="101", call_id="c-1", greeting="")
    call.endpointer = phone.Endpointer(lambda c: 1.0 if any(c) else 0.0, end_s=0.2)
    phone.register_call(call)
    task = asyncio.create_task(call.run())
    await line.inbox.put(("text", json.dumps({"event": "MEDIA_START", "optimal_frame_size": 640})))
    await line.inbox.put(("bytes", loud(20) + quiet(10)))
    await asyncio.wait_for(task, 5)
    assert turns == ["put me through to the kitchen"]
    assert line.audio                                     # the reply was played first
    assert line.commands()[-1] == "HANGUP"
    assert phone.take_forward("c-1") == "102"


def _call_with(transcript, reply, forward_in_tool=False, missed="", put_through=None):
    from tests.test_phone import FakeLine, make_wav
    line = FakeLine()
    turns = []

    async def transcribe(pcm):
        return transcript

    async def run_turn(origin, text):
        turns.append(text)
        if forward_in_tool:
            phone.request_forward(call, "102")
        return reply, make_wav(0.2)

    async def synthesize(text, origin):
        turns.append(("said", text))
        return make_wav(0.1)

    call = phone.PhoneCall(send_text=line.send_text, send_bytes=line.send_bytes,
                           receive=line.receive, transcribe=transcribe, run_turn=run_turn,
                           synthesize=synthesize, speech_prob=lambda c: 1.0 if any(c) else 0.0,
                           caller="101", call_id="c-2", greeting="", missed=missed,
                           put_through=put_through)
    call.endpointer = phone.Endpointer(lambda c: 1.0 if any(c) else 0.0, end_s=0.2)
    return line, call, turns


async def _one_turn(line, call, hangs_up=True):
    from tests.test_phone import loud, quiet
    phone.register_call(call)
    task = asyncio.create_task(call.run())
    await line.inbox.put(("text", json.dumps({"event": "MEDIA_START", "optimal_frame_size": 640})))
    await line.inbox.put(("bytes", loud(20) + quiet(10)))
    if not hangs_up:
        for _ in range(100):
            if call.turns and call._turn_task is not None and call._turn_task.done():
                break
            await asyncio.sleep(0.02)
        await line.inbox.put(("close", None))
    await asyncio.wait_for(task, 5)


def test_claimed_forward():
    assert phone.claimed_forward("Putting you through to 102 now.") == "102"
    assert phone.claimed_forward("Putting you through to extension 103.") == "103"
    assert phone.claimed_forward("Connecting you to the kitchen, one moment.") == "the kitchen"
    assert phone.claimed_forward("I'll put you on hold.") == ""
    assert phone.claimed_forward("Sure.") == ""


@pytest.mark.asyncio
async def test_a_claimed_forward_without_the_tool_still_forwards(tmp_path):
    """Live bug (Dec 15): the model said "Putting you through to 102 now." without
    calling forward_call, so the call just ended."""
    from server.app.phonebook_tools import put_through
    state = SimpleNamespace(phonebook=None)
    line, call, _ = _call_with("put me through 102", "Putting you through to 102 now.",
                               put_through=lambda o, t: put_through(state, o, t))
    await _one_turn(line, call)
    assert call.forward_to == "102"
    assert line.commands()[-1] == "HANGUP"
    assert phone.take_forward("c-2") == "102"


@pytest.mark.asyncio
async def test_a_claim_that_cannot_be_done_is_corrected():
    line, call, turns = _call_with("put me through to the garage",
                                   "Putting you through to the garage.",
                                   put_through=lambda o, t: "I don't know the 'garage' phone yet.")
    await _one_turn(line, call, hangs_up=False)
    assert call.forward_to == ""
    assert ("said", "I don't know the 'garage' phone yet.") in turns


@pytest.mark.asyncio
async def test_try_again_after_nobody_answered_names_the_phone():
    line, call, turns = _call_with("Call it again.", "Putting you through to extension 102.",
                                   forward_in_tool=True, missed="102")
    await _one_turn(line, call)
    assert turns[0] == "Put me through to 102 again."
    assert phone.take_forward("c-2") == "102"


# ---- the dialplan's question ---------------------------------------------------------

def test_forward_route(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from server.app import routes_phone
    monkeypatch.setenv("PAL_PHONE_KEY", "s3cret")
    app = FastAPI()
    app.include_router(routes_phone.router)
    c = TestClient(app)
    phone.request_forward(fake_call(call_id="99.1"), "102")
    form = {"content-type": "application/x-www-form-urlencoded"}
    assert c.post("/api/phone/forward", content="call=99.1&key=nope", headers=form).status_code == 403
    assert c.post("/api/phone/forward", content="call=99.1", headers=form).status_code == 403
    r = c.post("/api/phone/forward", content="call=99.1&key=s3cret", headers=form)
    assert r.status_code == 200 and r.text == "102"
    r = c.post("/api/phone/forward", content="call=99.1&key=s3cret", headers=form)
    assert r.text == ""                                   # used up → the dialplan hangs up


def test_missed_greeting_names_the_phone(tmp_path):
    from server.app.routes_phone import missed_greeting
    state = SimpleNamespace(phonebook=Phonebook(tmp_path / "pb.json"))
    assert missed_greeting(state, "102") == "Nobody answered at extension 102. Anything else?"
    state.phonebook.save("Kitchen", "102")
    assert missed_greeting(state, "102") == "Nobody answered at Kitchen. Anything else?"
    assert missed_greeting(state, "0049301234567") == "Nobody answered at 0 0 4 9 3 0 1 2 3 4 5 6 7. Anything else?"
    state.phonebook.save("Grandma", "+49 30 1234567")
    assert missed_greeting(state, "0049301234567") == "Nobody answered at Grandma. Anything else?"


def test_gateway_does_not_proxy_the_forward_route():
    src = pathlib.Path(__file__).resolve().parents[1].joinpath("gateway", "gateway.py").read_text()
    assert "/api/phone" not in src


# ---- the steering hint ------------------------------------------------------------

@pytest.mark.parametrize("text,target", [
    ("Put me through to the kitchen", "the kitchen"),
    ("could you call the office for me please", "the office"),
    ("connect me to 103.", "103"),
    ("Put me through 102.", "102"),                 # no "to" (missed live, Dec 15)
    ("Can you put me through 102?", "102"),
    ("ring Mama's phone", "Mama's phone"),
])
def test_phone_turns_forward_instead_of_intercom(text, target):
    from server.app.conversation import _match_intent_hint, _phone_call_hint
    hint = _phone_call_hint(_match_intent_hint(text), text, "phone:101")
    assert hint.tool == "forward_call" and hint.guard_args == {"to": target}


def test_other_turns_keep_their_hints():
    from server.app.conversation import _match_intent_hint, _phone_call_hint
    text = "call the kitchen"
    assert _phone_call_hint(_match_intent_hint(text), text, "hub").tool == "intercom_call"
    assert _phone_call_hint(_match_intent_hint("call me back later"), "call me back later",
                            "phone:101") is None
    assert _phone_call_hint(_match_intent_hint("end the call"), "end the call", "phone:101") is None
