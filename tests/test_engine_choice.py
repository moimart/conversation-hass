import asyncio
"""Spoken local/cloud choice (engine_choice.py) and its use in a turn."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from server.app import engine_choice as ec
from server.app.conversation import ConversationManager
from server.app.hermes_agent import HermesReply


@pytest.mark.parametrize("text,mode,rest", [
    ("Cloud, what is the best way to descale a kettle?", "cloud",
     "What is the best way to descale a kettle?"),
    ("Ask the cloud how far away is Saturn", "cloud", "How far away is Saturn"),
    ("Hey, ask the cloud to write a haiku", "cloud", "Write a haiku"),
    ("How far away is Saturn? Ask the cloud.", "cloud", "How far away is Saturn"),
    ("what is the weather, use the cloud please", "cloud", "What is the weather"),
    ("Local: turn off the kitchen lights.", "local", "Turn off the kitchen lights."),
    ("Locally, what time is it", "local", "What time is it"),
    ("ask the local model what time it is", "local", "What time it is"),
])
def test_one_turn_cues(text, mode, rest):
    c = ec.parse(text)
    assert (c.mode, c.sticky, c.text) == (mode, False, rest)


@pytest.mark.parametrize("text", [
    "local news today", "what is stored in the cloud", "turn on the lights",
    "the cloud is grey", "cloud", "Cloud, hi",           # too short to be a question
])
def test_no_cue(text):
    c = ec.parse(text)
    assert c.mode is None and c.text == text.strip()


@pytest.mark.parametrize("text,mode", [
    ("Switch to the cloud.", "cloud"), ("Use the cloud from now on", "cloud"),
    ("cloud mode", "cloud"), ("Okay, go to the cloud please", "cloud"),
    ("Go back to local.", "local"), ("switch to local mode", "local"),
    ("cloud mode off", "local"), ("stay local", "local"),
])
def test_conversation_commands(text, mode):
    c = ec.parse(text)
    assert c.mode == mode and c.sticky and c.text == ""


def test_sticky_lasts_the_conversation_per_device():
    now = [0.0]
    s = ec.StickyChoices(clock=lambda: now[0])
    s.set("round", "cloud")
    now[0] += 200
    assert s.get("round") == "cloud" and s.get("phone") is None
    now[0] += 200                                  # each turn keeps it alive
    assert s.get("round") == "cloud"
    now[0] += ec.CONVERSATION_GAP_S + 1
    assert s.get("round") is None


def test_confirmation():
    assert "cloud" in ec.confirmation("cloud", True)
    assert "no cloud model" in ec.confirmation("cloud", False)
    assert "local" in ec.confirmation("local", True)


# --- in a turn ----------------------------------------------------------------

@pytest.fixture
def conv(mock_mcp_client, mock_tts):
    cm = ConversationManager(wake_word="hey homie", ollama_host="http://x",
                             ollama_model="m", mcp_client=mock_mcp_client, tts_engine=mock_tts)
    cm.on_response = AsyncMock()
    cm.hermes = MagicMock()
    cm.hermes.chat = AsyncMock(return_value=HermesReply("ok", "m", 0.1, {}))
    cm.cloud_any_resolver = lambda: (object(), "openai/gpt-test")
    return cm


async def _turn(cm, text, origin="tok"):
    cm._command_buffer.append(text)
    cm._pending_origin = origin
    cm._wake_detected = True
    await cm.on_silence()


@pytest.mark.asyncio
async def test_turn_runs_on_hermes_local_by_default(conv):
    await _turn(conv, "turn on the lights")
    messages, model = conv.hermes.chat.call_args[0]
    assert model == "pal-local"
    assert messages[0]["role"] == "system" and messages[-1] == {"role": "user", "content": "turn on the lights"}
    assert conv.on_response.call_args[0][0] == "ok"
    assert conv.history[-1] == {"role": "assistant", "content": "ok", "owner": ""}


@pytest.mark.asyncio
async def test_spoken_cloud_for_one_turn_strips_the_cue(conv):
    await _turn(conv, "Ask the cloud how far away is Saturn")
    messages, model = conv.hermes.chat.call_args[0]
    assert model == "cloud:openai/gpt-test"
    assert messages[-1]["content"] == "How far away is Saturn"
    await _turn(conv, "and Jupiter")
    assert conv.hermes.chat.call_args[0][1] == "pal-local"      # one turn only


@pytest.mark.asyncio
async def test_switch_to_cloud_answers_without_the_llm_and_sticks(conv):
    conv.turn_cloud_resolver = MagicMock(return_value=None)
    await _turn(conv, "Switch to the cloud.")
    conv.hermes.chat.assert_not_awaited()
    assert "cloud" in conv.on_response.call_args[0][0]
    await _turn(conv, "what's new in astronomy")
    assert conv.hermes.chat.call_args[0][1] == "cloud:openai/gpt-test"
    conv.turn_cloud_resolver.assert_not_called()                 # no Round budget used
    await _turn(conv, "what's new in astronomy", origin="other")  # another device
    assert conv.hermes.chat.call_args[0][1] == "pal-local"
    await _turn(conv, "go back to local")
    await _turn(conv, "and now?")
    assert conv.hermes.chat.call_args[0][1] == "pal-local"


@pytest.mark.asyncio
async def test_spoken_local_beats_the_global_cloud_switch(conv):
    conv.cloud_llm, conv.cloud_llm_model = MagicMock(), "openai/gpt-test"
    await _turn(conv, "hello")
    assert conv.hermes.chat.call_args[0][1] == "cloud:openai/gpt-test"
    await _turn(conv, "Local, what time is it")
    assert conv.hermes.chat.call_args[0][1] == "pal-local"


@pytest.mark.asyncio
async def test_round_budget_still_routes_to_cloud(conv):
    conv.turn_cloud_resolver = lambda tok: (object(), "openai/gpt-round") if tok == "rnd" else None
    await _turn(conv, "hello", origin="rnd")
    assert conv.hermes.chat.call_args[0][1] == "cloud:openai/gpt-round"


@pytest.mark.asyncio
async def test_cloud_asked_but_none_set_up_stays_local(conv):
    conv.cloud_any_resolver = lambda: None
    await _turn(conv, "Cloud, tell me a joke please")
    assert conv.hermes.chat.call_args[0][1] == "pal-local"


@pytest.mark.asyncio
async def test_hermes_down_falls_back_to_pals_own_loop(conv):
    conv.hermes.chat = AsyncMock(side_effect=RuntimeError("Hermes 502"))
    conv._run_llm_with_tools = AsyncMock(return_value="own loop")
    await _turn(conv, "hello")
    conv._run_llm_with_tools.assert_awaited_once()
    assert conv.on_response.call_args[0][0] == "own loop"
    assert not any(m.get("content") == "hello" for m in conv.history)   # no double user msg


@pytest.mark.asyncio
async def test_intent_hint_rides_on_the_hermes_turn(conv):
    await _turn(conv, "set a timer for 5 minutes")
    messages = conv.hermes.chat.call_args[0][0]
    assert "system note" in messages[-1]["content"]
    assert conv.history[0]["content"] == "set a timer for 5 minutes"     # history stays clean


@pytest.mark.asyncio
async def test_hermes_turn_metrics_come_from_the_proxy_calls(conv, monkeypatch):
    """HA diagnostics: rounds, model vs tool time, tokens and speeds of a Hermes
    turn come from the model calls PAL's agent-llm proxy recorded."""
    from server.app import agent_llm
    from server.app.conversation import engine_for_model
    seen = []
    conv.on_metrics = AsyncMock(side_effect=lambda m: seen.append(m))
    calls = [agent_llm.Call("vllm:q", 10.0, 10.5, 0.1, 4000, 40),
             agent_llm.Call("vllm:q", 10.9, 11.2, 0.1, 4100, 20)]
    window = []
    monkeypatch.setattr(agent_llm, "calls_between", lambda t0, t1: window.append((t0, t1)) or calls)
    conv.hermes.chat = AsyncMock(return_value=HermesReply("ok", "m", 1.5, {"completion_tokens": 60}))
    await _turn(conv, "turn on the lights")
    m = seen[-1]
    assert window and window[0][0] <= window[0][1]
    assert m["model"] == "hermes:pal-local" and m["rounds"] == 2
    assert m["gen_n"] == 60
    assert m["llm_total_s"] == 0.8 and m["tools_total_s"] == 0.7
    assert m["gen_tps"] == pytest.approx(60 / 0.6, abs=0.1)
    assert m["prompt_tps"] == pytest.approx(100 / 0.1, abs=0.1)   # only the new 100 tokens
    assert conv.context_stats()["est_tokens"] == 4100            # the real prompt size
    assert engine_for_model(m["model"], "m") == "hermes"


def test_engine_for_model():
    from server.app.conversation import engine_for_model
    assert engine_for_model("hermes:cloud:openai/x") == "hermes"
    assert engine_for_model("openclaw") == "openclaw"
    assert engine_for_model("vllm/qwen4-35b-a3b") == "vllm"
    assert engine_for_model("gemma", "gemma") == "ollama"
    assert engine_for_model("anthropic/claude-opus-5-5", "gemma") == "cloud"
