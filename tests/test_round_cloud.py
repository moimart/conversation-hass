from types import SimpleNamespace

import pytest

from server.app import round_cloud as rc


class _Pairing:
    def __init__(self, e):
        self.e = e

    def device_setting(self, t, k, default=None):
        return self.e.get(t, {}).get(k, default)

    def device_name(self, t):
        return self.e.get(t, {}).get("device_name")


def test_clean_turns():
    assert rc.clean_turns(-1) == -1 and rc.clean_turns(0) == 0 and rc.clean_turns(7) == 7
    for bad in (-2, rc.MAX_TURNS + 1, "5", 2.5, True, None):
        with pytest.raises(ValueError):
            rc.clean_turns(bad)


def test_budget_per_conversation():
    now = [1000.0]
    b = rc.TurnBudget(clock=lambda: now[0])
    assert [b.take("r", 2) for _ in range(3)] == [True, True, False]
    now[0] += 60
    assert b.take("r", 2) is False                         # same conversation
    now[0] += rc.CONVERSATION_GAP_S + 1
    assert b.take("r", 2) is True and b.used("r") == 1     # a new conversation
    assert all(b.take("a", rc.ALWAYS) for _ in range(30))
    assert b.take("z", 0) is False


def test_cloud_for_turn(monkeypatch):
    client = object()
    st = SimpleNamespace(
        pairing=_Pairing({"rnd": {"device_name": "PAL Round 0274", "round": True},
                          "off": {"device_name": "PAL Round 1", "round": True, "cloud_turns": 0},
                          "phone": {"device_name": "Pixel"}}),
        cloud_llm_model="openai/gpt-test", cloud_llm_client=client)
    for _ in range(rc.DEFAULT_TURNS):                       # default 5
        assert rc.cloud_for_turn(st, "rnd") == (client, "openai/gpt-test")
    assert rc.cloud_for_turn(st, "rnd") is None             # then local
    assert rc.cloud_for_turn(st, "off") is None
    assert rc.cloud_for_turn(st, "phone") is None
    assert rc.cloud_for_turn(st, None) is None
    st.pairing.e["off"]["cloud_turns"] = -1
    assert all(rc.cloud_for_turn(st, "off") for _ in range(20))
    st.cloud_llm_model = ""                                 # no cloud model chosen
    assert rc.cloud_for_turn(st, "off") is None
    # no client yet and no provider configured → local
    st.cloud_llm_model, st.cloud_llm_client = "m", None
    monkeypatch.setenv("CLOUD_PROVIDERS_PATH", "/nonexistent/x.json")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert rc.cloud_for_turn(st, "off") is None
