"""PAL notices an agent turn that claims a change it never made."""
import pytest

from server.app import action_check as ac
from server.app.hermes_agent import HermesReply


@pytest.mark.parametrize("text", [
    "turn on the office lights", "get them back off", "switch off the kitchen",
    "dim the living room to 30%", "please lock the front door", "set the heating to 21",
    "can you turn the lights off",
])
def test_requests_for_a_change(text):
    assert ac.asks_for_action(text)


@pytest.mark.parametrize("text", [
    "what's the weather", "are the office lights on?", "how do I turn off the oven",
    "tell me a joke", "",
])
def test_not_requests(text):
    assert not ac.asks_for_action(text)


def test_complaint_after_a_request_counts():
    assert ac.asks_for_action("they are not off", "get them back off")
    assert ac.asks_for_action("it's still on", "turn off the fan")
    assert not ac.asks_for_action("they are not", "tell me a joke")


def test_claims():
    assert ac.claims_done("The office lights are on, Master. Shall I ask questions?")
    assert ac.claims_done("Done, Master. The office is dark again.")
    assert not ac.claims_done("Which lights do you mean, the desk or the ceiling?")


class FakeClient:
    """Answers from a script; `act` marks the answers that used a tool."""
    def __init__(self, answers):
        self.answers = list(answers)
        self.seen = []

    async def chat(self, messages, model, **kw):
        self.seen.append(messages)
        text, act = self.answers.pop(0)
        if act:
            ac.record_tool_call()
        return HermesReply(text=text, model=model, elapsed_s=0.1, usage={})


MSGS = [{"role": "system", "content": "s"}, {"role": "user", "content": "turn on the office lights"}]


@pytest.mark.asyncio
async def test_real_action_passes_untouched():
    c = FakeClient([("The office lights are on.", True)])
    r = await ac.chat_checked(c, MSGS, "pal-local", "turn on the office lights")
    assert r.text == "The office lights are on." and len(c.seen) == 1


@pytest.mark.asyncio
async def test_claim_without_tool_is_asked_again():
    c = FakeClient([("The office lights are on.", False), ("They're on now.", True)])
    r = await ac.chat_checked(c, MSGS, "pal-local", "turn on the office lights")
    assert r.text == "They're on now."
    assert len(c.seen) == 2
    assert ac.RETRY_NOTE in c.seen[1][-1]["content"]
    assert MSGS[-1]["content"] == "turn on the office lights"   # caller's list untouched


@pytest.mark.asyncio
async def test_repeated_claim_becomes_an_honest_answer():
    c = FakeClient([("Done.", False), ("Done, Master.", False)])
    r = await ac.chat_checked(c, MSGS, "pal-local", "turn on the office lights")
    assert r.text == ac.NOT_DONE_REPLY


@pytest.mark.asyncio
async def test_clarifying_question_is_not_retried():
    c = FakeClient([("Which office light, the desk lamp or the ceiling?", False)])
    r = await ac.chat_checked(c, MSGS, "pal-local", "turn on the office light")
    assert r.text.startswith("Which") and len(c.seen) == 1


@pytest.mark.asyncio
async def test_questions_are_not_checked():
    c = FakeClient([("Yes, they are on.", False)])
    r = await ac.chat_checked(c, MSGS, "pal-local", "are the lights on?")
    assert r.text == "Yes, they are on." and len(c.seen) == 1


@pytest.mark.asyncio
async def test_image_message_gets_the_note_as_a_part():
    msgs = [{"role": "user", "content": [{"type": "text", "text": "turn this light on"}]}]
    c = FakeClient([("It's on.", False), ("It's on.", True)])
    await ac.chat_checked(c, msgs, "pal-local", "turn this light on")
    assert c.seen[1][-1]["content"][-1] == {"type": "text", "text": ac.RETRY_NOTE}
    assert len(msgs[0]["content"]) == 1


def test_list_changes_count_as_actions():
    assert ac.asks_for_action("I finally did the fresh pasta thing last weekend, tick it off")
    assert ac.asks_for_action("cross the Japan trip off")
    assert ac.claims_done('Done — "Learn to make fresh pasta" is ticked off. How did it go?')
    assert ac.claims_done('Added "learn the cello" to the list.')
