"""Recognising who speaks to the hub (server/app/voice_id.py)."""
import time

import numpy as np
import pytest

from server.app import voice_id as vi


def vec(*xs):
    v = np.zeros(8, dtype=np.float32)
    v[:len(xs)] = xs
    return v


class FakeEncoder:
    """Embeds by the first sample's value: 1.0 → Papa-like, 2.0 → Mama-like."""
    table = {1.0: vec(1, 0.1), 2.0: vec(0.1, 1), 3.0: vec(0.7, 0.7)}

    def __call__(self, audio):
        return self.table.get(float(audio[0]), vec(0, 0, 1))


def clip(kind, seconds):
    a = np.full(int(16000 * seconds), kind, dtype=np.float32)
    return a


@pytest.fixture
def voices(tmp_path):
    return vi.Voices(str(tmp_path / "v.json"), encoder=FakeEncoder())


def test_nothing_to_compare_with_means_nobody(voices):
    assert voices.hear(clip(1.0, 3)) == (None, False)


def test_a_lesson_learns_and_is_not_a_request(voices, tmp_path):
    voices.start("pP")
    assert voices.hear(clip(1.0, 12)) == (None, True)
    assert not voices.ready("pP")
    assert voices.hear(clip(1.0, 0.5)) == (None, True)            # too short, still a lesson
    voices.hear(clip(1.0, 12))
    assert voices.ready("pP") and voices.status("pP")["learning"]
    voices.stop()
    voices.start("pM")
    voices.hear(clip(2.0, 25))
    voices.stop()
    assert voices.hear(clip(1.0, 3)) == ("pP", False)
    assert voices.hear(clip(2.0, 3)) == ("pM", False)
    assert voices.hear(clip(9.0, 3)) == (None, False)            # a stranger
    again = vi.Voices(str(tmp_path / "v.json"), encoder=FakeEncoder())
    assert again.ready("pP") and again.ready("pM")


def test_too_close_to_call_is_nobody(voices):
    voices.profiles = {"pA": {"emb": (vec(1, 0.6) / np.linalg.norm(vec(1, 0.6))).tolist(), "seconds": 30},
                       "pB": {"emb": (vec(0.6, 1) / np.linalg.norm(vec(0.6, 1))).tolist(), "seconds": 30}}
    assert voices.hear(clip(3.0, 3)) == (None, False)


def test_lessons_lapse_and_profiles_go_with_their_person(voices, monkeypatch):
    voices.start("pP", window_s=10)
    now = time.time()
    monkeypatch.setattr(vi.time, "time", lambda: now + 11)
    assert voices.hear(clip(1.0, 3)) == (None, False)
    assert voices.enrolling is None
    voices.profiles = {"pP": {"emb": vec(1).tolist(), "seconds": 30}}
    voices.forget_missing(["pM"])
    assert voices.profiles == {}


@pytest.mark.asyncio
async def test_hub_turn_owner_comes_from_the_voice():
    """A recognised voice owns what a hub turn adds, but sees nothing private."""
    from server.app import people
    from server.app.conversation import ConversationManager
    cm = ConversationManager.__new__(ConversationManager)
    cm._turn_origin = None
    cm._turn_voice_person = "pP"
    cm.caller_resolver = None
    c = cm._caller_for_turn()
    assert c.owner() == "pP" and c.viewer() is None and c.person is None
    cm._turn_voice_person = None
    assert cm._caller_for_turn() is people.HOUSEHOLD


@pytest.mark.asyncio
async def test_pipeline_asks_who_spoke_only_for_people():
    from server.app.audio_pipeline import AudioPipeline
    p = AudioPipeline.__new__(AudioPipeline)
    p.voice_hook = None
    assert await p._voice(clip(1.0, 2), "human") == {}
    p.voice_hook = lambda audio: ("pP", False)
    assert await p._voice(clip(1.0, 2), "human") == {"voice": "pP", "lesson": False}
    assert await p._voice(clip(1.0, 2), "ai") == {}               # PAL's own voice
