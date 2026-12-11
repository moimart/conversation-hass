"""PAL settings page: settings.py (validation, live apply, persona) + its routes."""
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from server.app import routes_agent, settings as st
from server.app.audio_pipeline import AudioPipeline
from server.app.conversation import ConversationManager
from server.app.phone import phone_settings
from server.app.runtime_config import RuntimeConfig


@pytest.fixture
def env(monkeypatch, tmp_path):
    for k in ("END_OF_SPEECH_S", "FOLLOWUP_WINDOW_S", "REPLY_LENGTH", "PAL_PHONE_GREETING",
              "PAL_PHONE_BARGE_IN", "PAL_PHONE_IDLE_S", "PAL_PHONE_VOICE", "SNAPSHOT_INTERVAL_S",
              "SENDSPIN_PAUSE_DURING_TTS", "SENDSPIN_PLAYER_ENTITY", "HAL_REQUIRE_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    shipped = tmp_path / "system_prompt.txt"
    shipped.write_text("You are PAL.\n")
    monkeypatch.setenv("SYSTEM_PROMPT_FILE", str(shipped))
    cfg = RuntimeConfig(str(tmp_path / "runtime" / "config.json"))
    cfg.load()
    pushed = []

    async def push(state, msg):
        pushed.append(msg)
        return state.audio_websocket is not None

    monkeypatch.setitem(sys.modules, "server.app.main",
                        SimpleNamespace(_get_state=lambda app: state, _push_to_rpi=push))
    state = SimpleNamespace(
        runtime_config=cfg, voice_options=["ibm_10k", "amy"], audio_websocket=object(),
        pipeline=SimpleNamespace(silence_threshold=1.5),
        conversation=SimpleNamespace(followup_window=30.0, reply_hint="", _system_prompt="x"),
        sendspin_pause_during_tts=False, sendspin_player_entity="",
        pairing=SimpleNamespace(is_valid_token=lambda t: t in ("full", "watch"),
                                scope_allows=lambda t, p: t == "full"),
        current_theme="dark", themes=SimpleNamespace(themes=[]))
    return SimpleNamespace(state=state, cfg=cfg, pushed=pushed, dir=tmp_path)


def _req(token=None, body=None):
    async def _json():
        return body
    return SimpleNamespace(app=SimpleNamespace(), json=_json, query_params={},
                           headers={"authorization": f"Bearer {token}"} if token else {})


# --- defaults + validation ---------------------------------------------------------

def test_defaults_seed_from_old_env(monkeypatch, tmp_path):
    monkeypatch.setenv("PAL_PHONE_GREETING", "Hello there")
    monkeypatch.setenv("PAL_PHONE_BARGE_IN", "0")
    monkeypatch.setenv("SENDSPIN_PAUSE_DURING_TTS", "true")
    monkeypatch.setenv("END_OF_SPEECH_S", "2.5")
    cfg = RuntimeConfig(str(tmp_path / "c.json"))
    cfg.load()
    assert cfg.get("phone_greeting") == "Hello there"
    assert cfg.get("phone_barge_in") is False
    assert cfg.get("sendspin_pause_during_tts") is True
    assert cfg.get("end_of_speech_s") == 2.5                     # floats coerce now
    assert cfg.get("followup_window_s") == 30 and cfg.get("reply_length") == "normal"


@pytest.mark.parametrize("key,value", [
    ("end_of_speech_s", 0.2), ("end_of_speech_s", 9), ("end_of_speech_s", "abc"),
    ("end_of_speech_s", True), ("followup_window_s", -5), ("phone_idle_s", 5),
    ("kiosk_snapshot_s", 3), ("phone_barge_in", "yes"), ("reply_length", "huge"),
    ("phone_voice", "nobody"), ("sendspin_player_entity", "light.kitchen"),
    ("phone_greeting", "x" * 300), ("phone_greeting", 5), ("hal_secret", 1),
])
def test_rejects_bad_values(key, value):
    with pytest.raises(st.SettingError):
        st.validate(key, value, voices=["ibm_10k"])


def test_accepts_and_normalises():
    assert st.validate("end_of_speech_s", "1.25") == 1.25
    assert st.validate("followup_window_s", 45.0) == 45
    assert st.validate("kiosk_snapshot_s", 0) == 0                # off
    assert st.validate("phone_greeting", "  How   can I help?  ") == "How can I help?"
    assert st.validate("phone_greeting", "") == ""                 # no greeting
    assert st.validate("phone_voice", "") == ""                    # same as the hub
    assert st.validate("sendspin_player_entity", "media_player.hub_speaker") == "media_player.hub_speaker"


def test_schema_talks_behaviour_not_architecture():
    text = " ".join(f"{s['label']} {s['help']}" for s in st.schema()).lower()
    for word in ("vllm", "hermes", "ollama", "wyoming", "8765", "container", "mqtt", "asterisk", "cdp"):
        assert word not in text


# --- applying ------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_update_applies_live_and_persists(env):
    vals = await st.update(env.state, {"end_of_speech_s": 2.0, "followup_window_s": 10,
                                       "reply_length": "short", "sendspin_pause_during_tts": True,
                                       "sendspin_player_entity": "media_player.hub",
                                       "kiosk_snapshot_s": 0})
    s = env.state
    assert s.pipeline.silence_threshold == 2.0
    assert s.conversation.followup_window == 10
    assert s.conversation.reply_hint == st.REPLY_HINTS["short"]
    assert s.sendspin_pause_during_tts is True and s.sendspin_player_entity == "media_player.hub"
    assert env.pushed == [{"type": "kiosk_settings", "snapshot_interval_s": 0}]
    again = RuntimeConfig(env.cfg.path)
    again.load()
    assert again.get("end_of_speech_s") == 2.0 and vals["reply_length"] == "short"


@pytest.mark.asyncio
async def test_update_is_all_or_nothing(env):
    with pytest.raises(st.SettingError):
        await st.update(env.state, {"end_of_speech_s": 2.0, "reply_length": "huge"})
    assert env.cfg.get("end_of_speech_s") == 1.5
    assert env.state.pipeline.silence_threshold == 1.5
    assert env.pushed == []


def test_apply_all_at_boot(env):
    env.cfg.update(end_of_speech_s=0.9, reply_length="detailed")
    st.apply_all(env.state)
    assert env.state.pipeline.silence_threshold == 0.9
    assert env.state.conversation.reply_hint == st.REPLY_HINTS["detailed"]


def test_phone_reads_live_settings(env):
    env.cfg.update(phone_greeting="", phone_barge_in=False, phone_idle_s=60)
    assert phone_settings(env.cfg) == {"greeting": "", "barge_in": False, "idle_timeout_s": 60.0}


# --- persona -------------------------------------------------------------------------

def test_persona_edit_and_reset(env):
    assert st.load_persona(env.state) == ("You are PAL.", False)
    st.save_persona(env.state, "You are Steve.\r\nBe brief.")
    assert st.load_persona(env.state) == ("You are Steve.\nBe brief.", True)
    assert env.state.conversation._system_prompt == "You are Steve.\nBe brief."
    assert (env.dir / "runtime" / "persona.txt").exists()
    assert st.reset_persona(env.state) == "You are PAL."
    assert env.state.conversation._system_prompt == "You are PAL."
    assert st.load_persona(env.state) == ("You are PAL.", False)
    with pytest.raises(st.SettingError):
        st.save_persona(env.state, "   ")
    with pytest.raises(st.SettingError):
        st.save_persona(env.state, "x" * (st.PERSONA_MAX + 1))


# --- conversation + pipeline hooks -----------------------------------------------------

def _conv():
    return ConversationManager(wake_word="steve", ollama_host="http://x", ollama_model="m",
                               mcp_client=None, tts_engine=None, system_prompt="You are PAL.")


def test_reply_hint_reaches_the_system_prompt():
    c = _conv()
    assert st.REPLY_HINTS["short"] not in c._build_system_prompt()
    c.reply_hint = st.REPLY_HINTS["short"]
    assert c._build_system_prompt().rstrip().endswith(st.REPLY_HINTS["short"])


@pytest.mark.asyncio
async def test_followup_window_expires():
    import time
    c = _conv()
    c.followup_window = 10
    c._awaiting_followup, c._followup_since = True, time.monotonic() - 5
    await c.process_text("yes please")                      # inside the window
    assert c._command_buffer == ["yes please"]
    c._command_buffer.clear()
    c._followup_since = time.monotonic() - 20
    await c.process_text("unrelated chatter")               # window passed
    assert c._command_buffer == [] and not c._awaiting_followup


def test_pipeline_end_of_speech_is_per_instance():
    p = AudioPipeline.__new__(AudioPipeline)
    AudioPipeline.__init__(p, sample_rate=16000, stt_engine="remote", stt_model="")
    assert p.silence_threshold == 1.5


# --- routes ------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_routes(env):
    assert (await routes_agent.get_settings(_req("bogus"))).status_code == 401
    assert (await routes_agent.get_settings(_req("watch"))).status_code == 403
    got = await routes_agent.get_settings(_req("full"))
    assert got["values"]["phone_greeting"] == "How can I help you?"
    assert got["voices"] == ["ibm_10k", "amy"] and got["persona"]["edited"] is False
    assert got["kiosk"]["connected"] is True and "line_password" in got["phone"]
    r = await routes_agent.put_settings(_req("full", {"phone_idle_s": 90}))
    assert r["values"]["phone_idle_s"] == 90
    r = await routes_agent.put_settings(_req("full", {"phone_idle_s": 1}))
    assert r.status_code == 400
    assert (await routes_agent.put_settings(_req("full", {}))).status_code == 400
    r = await routes_agent.put_persona(_req("full", {"text": "Be Steve."}))
    assert r == {"text": "Be Steve.", "edited": True}
    assert (await routes_agent.delete_persona(_req("full")))["edited"] is False
    assert (await routes_agent.reload_kiosk(_req("full"))) == {"ok": True}
    assert env.pushed[-1] == {"type": "kiosk_reload"}
    env.state.audio_websocket = None
    assert (await routes_agent.reload_kiosk(_req("full"))).status_code == 503


# --- the hub ----------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_hub_applies_kiosk_settings(monkeypatch):
    from tests.test_audio_manager import AudioManager
    import rpi.audio_streamer.main as rpi_main
    m = AudioManager(ai_server_host="10.0.0.1", sample_rate=16000, channels=1, chunk_size=4096)
    m.broadcast_to_ui = MagicMock()
    await m.handle_server_message("kiosk_settings", {"type": "kiosk_settings", "snapshot_interval_s": 0}, None)
    assert m.snapshot_interval == 0 and m._snapshot_changed.is_set()
    await m.handle_server_message("kiosk_settings", {"snapshot_interval_s": 2}, None)
    assert m.snapshot_interval == 5                         # floor
    m.broadcast_to_ui.assert_not_called()                   # not forwarded to the page
    reloads = []

    async def fake_reload():
        reloads.append(1)
    monkeypatch.setattr(m, "_reload_kiosk", fake_reload)
    await m.handle_server_message("kiosk_reload", {}, None)
    import asyncio
    await asyncio.sleep(0)
    assert reloads == [1]
