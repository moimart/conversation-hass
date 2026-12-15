"""Settings that live only on PAL's settings page (/agent), not in HA or the apps.

Each setting is a runtime-config key (runtime_config.py seeds it from its old
env var on first boot), validated here and applied live — no restart:

  listening  end_of_speech_s, followup_window_s, reply_length
  phone      phone_greeting, phone_barge_in, phone_idle_s, phone_voice
  kiosk      kiosk_snapshot_s, sendspin_pause_during_tts, sendspin_player_entity
  webchat    webchat_enabled, webchat_theme
  bucket     bucket_organize_enabled, bucket_organize_time, bucket_calendar, notes_to_bucket
  people     people_private_local (only an admin may change it)

Plus the persona (PAL's system prompt): an edited copy is kept in
runtime/persona.txt; resetting deletes it and the shipped prompt comes back.

The page talks about behaviour only — no hosts, ports, models or services.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("hal.settings")

REPLY_HINTS = {
    "short": "Keep every reply to one or two short sentences.",
    "normal": "",
    "detailed": "When a question deserves it, give a fuller, more detailed answer.",
}
PERSONA_MAX = 20000
_ENTITY_RE = re.compile(r"^media_player\.[a-z0-9_]{1,80}$")
_CALENDAR_RE = re.compile(r"^calendar\.[a-z0-9_]{1,100}$")


@dataclass(frozen=True)
class Setting:
    key: str
    group: str
    kind: str                      # number | bool | text | choice | voice | entity
    label: str
    help: str = ""
    min: float | None = None
    max: float | None = None
    step: float | None = None
    unit: str = ""
    choices: tuple = field(default_factory=tuple)   # ((value, label), ...)
    max_len: int = 200


SETTINGS: tuple[Setting, ...] = (
    Setting("end_of_speech_s", "listening", "number", "Pause that ends a sentence",
            "How long you can pause before PAL treats what you said as finished. "
            "Longer suits slow speakers; shorter answers sooner.",
            min=0.6, max=4.0, step=0.1, unit="s"),
    Setting("followup_window_s", "listening", "number", "Answer a question without the wake word",
            "After PAL asks you something, how long it listens for your answer "
            "without the wake word. 0 = always say the wake word.",
            min=0, max=120, step=5, unit="s"),
    Setting("reply_length", "listening", "choice", "Reply length",
            "How much PAL says when it answers.",
            choices=(("short", "Short"), ("normal", "Normal"), ("detailed", "Detailed"))),
    Setting("phone_greeting", "phone", "text", "Greeting",
            "What PAL says when it picks up. Empty = say nothing and just listen."),
    Setting("phone_barge_in", "phone", "bool", "Callers can interrupt",
            "Speaking while PAL talks stops it and it listens instead."),
    Setting("phone_idle_s", "phone", "number", "Hang up after silence",
            "PAL hangs up when nobody says anything for this long.",
            min=15, max=600, step=5, unit="s"),
    Setting("phone_voice", "phone", "voice", "Voice on the phone",
            "Empty = the same voice as the hub."),
    Setting("kiosk_snapshot_s", "kiosk", "number", "Screen snapshot every",
            "How often the hub screen picture (shown in Home Assistant) is refreshed. 0 = off.",
            min=0, max=3600, step=5, unit="s"),
    Setting("sendspin_pause_during_tts", "kiosk", "bool", "Pause music while PAL speaks",
            "Music on the hub speaker pauses while PAL talks and resumes afterwards."),
    Setting("webchat_enabled", "webchat", "bool", "Web chat",
            "Chat with PAL from a browser, with photos and videos. A browser signs in "
            "by scanning its QR code with a paired PAL app."),
    Setting("webchat_theme", "webchat", "theme", "Chat theme",
            "The colours of the web chat. Same as the hub follows whatever theme the "
            "hub shows (including its day / night switch). Reload the chat to see a change."),
    Setting("bucket_organize_enabled", "bucket", "bool", "Tidy up the bucket list every morning",
            "Each morning PAL sorts the bucket list into categories, cleans up the wording, "
            "merges duplicates and picks out what stands out. Your own words are always kept."),
    Setting("bucket_organize_time", "bucket", "text", "Tidy-up time",
            "When the morning tidy-up runs, as HH:MM (24 hours), e.g. 07:00.", max_len=5),
    Setting("bucket_calendar", "bucket", "calendar", "Calendar for dates in pictures",
            "When a picture added to the bucket list shows a date (an appointment card, a ticket, "
            "an invitation), PAL puts it in a calendar by itself. Automatic picks the calendar the "
            "event belongs in. Private items only go to their owner's own calendar (Household).",
            max_len=120),
    Setting("notes_to_bucket", "bucket", "bool", "Add to-dos from voice notes",
            "When a voice note mentions things to do, everyday ones (an errand, a call, "
            "something to fix) or someday wishes (a trip, a skill), PAL also puts them on the "
            "bucket list. A private note adds private items."),
    Setting("people_private_local", "people", "bool", "Keep personal things away from cloud AI",
            "When PAL answers with a cloud model, or a Claude connection asks, it sees only what "
            "the household shares, never anyone's private notes, list items or conversations."),
    Setting("sendspin_player_entity", "kiosk", "entity", "Music player to pause",
            "The Home Assistant media player for the hub speaker, e.g. media_player.hub_speaker."),
)
BY_KEY = {s.key: s for s in SETTINGS}


class SettingError(ValueError):
    pass


def validate(key: str, value: Any, voices: list[str] | None = None,
             themes: list[str] | None = None) -> Any:
    """Return the value to store, or raise SettingError with a readable message."""
    s = BY_KEY.get(key)
    if s is None:
        raise SettingError(f"unknown setting: {key}")
    if s.kind == "number":
        if isinstance(value, bool):
            raise SettingError(f"{s.label}: expected a number")
        try:
            v = float(value)
        except (TypeError, ValueError):
            raise SettingError(f"{s.label}: expected a number") from None
        if v != v or (s.min is not None and v < s.min) or (s.max is not None and v > s.max):
            raise SettingError(f"{s.label}: must be between {s.min:g} and {s.max:g}{s.unit}")
        if key == "kiosk_snapshot_s" and 0 < v < 5:
            raise SettingError(f"{s.label}: 0 (off) or at least 5s")
        return int(v) if s.step is not None and float(s.step).is_integer() else round(v, 2)
    if s.kind == "bool":
        if not isinstance(value, bool):
            raise SettingError(f"{s.label}: expected on or off")
        return value
    if s.kind == "choice":
        if value not in [c[0] for c in s.choices]:
            raise SettingError(f"{s.label}: not one of the choices")
        return value
    if not isinstance(value, str):
        raise SettingError(f"{s.label}: expected text")
    v = " ".join(value.split())
    if len(v) > s.max_len:
        raise SettingError(f"{s.label}: at most {s.max_len} characters")
    if s.kind == "theme" and v and themes is not None and v not in themes:
        raise SettingError(f"{s.label}: unknown theme")
    if s.kind == "voice" and v and voices and v not in voices:
        raise SettingError(f"{s.label}: unknown voice")
    if key == "bucket_organize_time":
        from .bucket_list import valid_time
        if not valid_time(v):
            raise SettingError(f"{s.label}: a time like 07:00")
        h, m = v.split(":")
        v = f"{int(h):02d}:{m}"
    if s.kind == "calendar" and v and v != "off" and not _CALENDAR_RE.match(v):
        raise SettingError(f"{s.label}: not a calendar")
    if s.kind == "entity" and v and not _ENTITY_RE.match(v):
        raise SettingError(f"{s.label}: expected media_player.<name>")
    return v


def values(cfg) -> dict:
    return {s.key: cfg.get(s.key) for s in SETTINGS}


def schema() -> list[dict]:
    out = []
    for s in SETTINGS:
        d = {"key": s.key, "group": s.group, "kind": s.kind, "label": s.label, "help": s.help}
        if s.kind == "number":
            d.update(min=s.min, max=s.max, step=s.step, unit=s.unit)
        if s.choices:
            d["choices"] = [{"value": v, "label": lab} for v, lab in s.choices]
        out.append(d)
    return out


# ---- applying ------------------------------------------------------------------

def kiosk_message(cfg) -> dict:
    return {"type": "kiosk_settings",
            "snapshot_interval_s": int(cfg.get("kiosk_snapshot_s", 60) or 0)}


def apply_local(state, key: str, value: Any) -> None:
    """Put one setting into effect on the server objects (no I/O)."""
    if key == "end_of_speech_s" and getattr(state, "pipeline", None) is not None:
        state.pipeline.silence_threshold = float(value)
        for k in getattr(getattr(state, "kiosks", None), "kiosks", {}).values():
            if k.pipeline is not None:
                k.pipeline.silence_threshold = float(value)
    elif key == "followup_window_s" and getattr(state, "conversation", None) is not None:
        state.conversation.followup_window = float(value)
    elif key == "reply_length" and getattr(state, "conversation", None) is not None:
        state.conversation.reply_hint = REPLY_HINTS.get(value, "")
    elif key == "sendspin_pause_during_tts":
        state.sendspin_pause_during_tts = bool(value)
    elif key == "sendspin_player_entity":
        state.sendspin_player_entity = str(value or "")


def apply_all(state) -> None:
    cfg = state.runtime_config
    for s in SETTINGS:
        apply_local(state, s.key, cfg.get(s.key))


async def update(state, changes: dict) -> dict:
    """Validate every change first (all-or-nothing), then store and apply."""
    from .main import _push_to_rpi
    if not isinstance(changes, dict) or not changes:
        raise SettingError("nothing to change")
    voices = list(getattr(state, "voice_options", None) or [])
    registry = getattr(state, "themes", None)
    names = getattr(registry, "names", None)
    themes = list(names()) if callable(names) else None
    clean = {k: validate(k, v, voices, themes) for k, v in changes.items()}
    state.runtime_config.update(**clean)
    for k, v in clean.items():
        apply_local(state, k, v)
    log.info(f"[settings] changed: {', '.join(sorted(clean))}")
    if "bucket_calendar" in clean and getattr(state, "bucket", None) is not None:
        import asyncio
        from .bucket_calendar import sync_all
        asyncio.create_task(sync_all(state, state.bucket))     # dates already seen go in now
    if "kiosk_snapshot_s" in clean:
        await _push_to_rpi(state, kiosk_message(state.runtime_config))
        from .kiosks import broadcast
        await broadcast(state, kiosk_message(state.runtime_config))
    return values(state.runtime_config)


# ---- persona ---------------------------------------------------------------------

def persona_override_path(state) -> str:
    cfg = getattr(state, "runtime_config", None)
    base = os.path.dirname(getattr(cfg, "path", "") or "") or os.environ.get("HAL_RUNTIME_DIR", "/app/runtime")
    return os.path.join(base, "persona.txt")


def shipped_persona() -> str:
    path = os.environ.get("SYSTEM_PROMPT_FILE", "/app/system_prompt.txt")
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def load_persona(state) -> tuple[str, bool]:
    """(text, edited). The edited copy wins over the shipped prompt."""
    try:
        with open(persona_override_path(state), encoding="utf-8") as f:
            text = f.read().strip()
        if text:
            return text, True
    except OSError:
        pass
    return shipped_persona(), False


def _apply_persona(state, text: str) -> None:
    conv = getattr(state, "conversation", None)
    if conv is not None:
        from .conversation import DEFAULT_SYSTEM_PROMPT
        conv._system_prompt = text or DEFAULT_SYSTEM_PROMPT


def save_persona(state, text: Any) -> str:
    if not isinstance(text, str):
        raise SettingError("expected text")
    text = text.replace("\r\n", "\n").strip()
    if not text:
        raise SettingError("the persona can't be empty — use Reset to go back to the original")
    if len(text) > PERSONA_MAX:
        raise SettingError(f"at most {PERSONA_MAX} characters")
    path = persona_override_path(state)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    os.replace(tmp, path)
    _apply_persona(state, text)
    log.info(f"[settings] persona edited ({len(text)} chars)")
    return text


def reset_persona(state) -> str:
    try:
        os.remove(persona_override_path(state))
    except FileNotFoundError:
        pass
    text = shipped_persona()
    _apply_persona(state, text)
    log.info("[settings] persona reset to the original")
    return text
