"""Conversation manager: wake word detection, LLM with MCP tool-calling, response generation.

Transcription is always-on and always displayed. The wake word only gates
whether the LLM processes the utterance as a command/question.
"""

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Awaitable


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

import httpx

from .mcp_client import MCPClient, MultiMCPClient
from . import agent_llm
from .engine_choice import CLOUD as CLOUD_MODE, LOCAL as LOCAL_MODE, StickyChoices
from .engine_choice import confirmation as engine_confirmation, parse as parse_engine_choice
from .memory import MemoryClient
from .pairing import demo_mode
from . import people
from .tts import TTSEngine

log = logging.getLogger("hal.conversation")

# Cap on a single tool result fed back into the LLM context. A few tools (e.g.
# ha_get_camera_image) return a base64 image — hundreds of KB — which on its own
# overflows num_ctx, evicting the persona AND the user's request, so the model
# replies with nonsense. The raw bytes are useless to a text model anyway;
# images meant for the user are shown on the orb via show_camera / show_image.
_MAX_TOOL_RESULT_CHARS = 8000

DEFAULT_SYSTEM_PROMPT = """You are PAL, a helpful voice assistant for a smart home. \
You speak naturally and concisely, like a person in a conversation. \
Keep responses brief — 1-2 sentences max — because they will be spoken aloud.

You have access to tools that control a Home Assistant smart home. \
When the user asks you to do something with the home (lights, climate, media, etc.), \
use the appropriate tool. When the request is conversational, just respond naturally.

If you're unsure which entity the user means, ask for clarification."""


ROUTER_SYSTEM_PROMPT = """You are a routing classifier for a smart-home voice \
assistant. Classify the user's command:
- Reply SIMPLE if it is ONLY turning a light or switch on/off, or reading a \
single sensor value (e.g. "turn off the lamp", "what's the bedroom temperature").
- Reply COMPLEX for anything else: questions, general knowledge, scenes, \
automations, media, multi-step requests, or anything ambiguous.
Reply with exactly one word: SIMPLE or COMPLEX."""


# Intent hints — the AI-in-the-loop replacement for the old deterministic
# intercepts. A cheap pattern match recognises tool-shaped commands ("show
# the conversation log", "set a timer for 5 minutes") but instead of
# BYPASSING the LLM it (a) appends a steering note to the engine input so
# the model calls the right tool itself, and (b) arms a post-turn GUARD:
# if the engine finished without invoking the expected tool (agentic models
# occasionally answer such commands in prose), the tool is executed directly
# and its result replaces the spoken reply. The model keeps its agency —
# it can fold in context, name things, ask follow-ups — while the outcome
# stays guaranteed.

@dataclass
class IntentHint:
    tool: str                       # local tool the engine is expected to call
    sentence: str                   # steering note appended to the engine input
    guard_args: dict | None         # args for the guard's direct call; None = hint only


def _timer_start_intent(match: "re.Match[str]", text: str) -> IntentHint | None:
    from .timers import parse_duration_seconds
    secs = parse_duration_seconds(text)
    if secs is None:
        # No parseable duration — steer the model, but nothing to guard.
        return IntentHint(
            tool="start_timer",
            sentence=("The user wants a countdown timer but gave no clear "
                      "duration. Ask for the duration, or call the "
                      "`start_timer` tool once you know it."),
            guard_args=None,
        )
    return IntentHint(
        tool="start_timer",
        sentence=(f"This is a device command: call the `start_timer` tool NOW "
                  f"with duration_s={secs}. Reply only with a one-line "
                  f"confirmation — never answer in prose without calling it."),
        guard_args={"duration_s": secs},
    )


def _timer_cancel_intent(match: "re.Match[str]", text: str) -> IntentHint | None:
    num = re.search(r"\btimer\s*(?:number\s*)?(\d+)\b", text, re.I)
    name = num.group(1) if num else ""
    which = f"name='{name}'" if name else "name='' (cancels all)"
    return IntentHint(
        tool="cancel_timer",
        sentence=(f"This is a device command: call the `cancel_timer` tool NOW "
                  f"with {which}. Reply only with a one-line confirmation."),
        guard_args={"name": name},
    )


def _show_log_intent(match: "re.Match[str]", text: str) -> IntentHint | None:
    return IntentHint(
        tool="show_conversation_log",
        sentence=("This is a device command: call the `show_conversation_log` "
                  "tool NOW to open the view. Reply only with a one-line "
                  "confirmation — do NOT recite or summarize the history."),
        guard_args={},
    )


def _hide_log_intent(match: "re.Match[str]", text: str) -> IntentHint | None:
    return IntentHint(
        tool="hide_conversation_log",
        sentence=("This is a device command: call the `hide_conversation_log` "
                  "tool NOW. Reply only with a one-line confirmation."),
        guard_args={},
    )


def _show_notes_intent(match: "re.Match[str]", text: str) -> IntentHint | None:
    return IntentHint(
        tool="show_notes",
        sentence=("This is a device command: call the `show_notes` tool NOW to "
                  "open the voice notes view. Reply only with a one-line "
                  "confirmation — do NOT read the notes aloud."),
        guard_args={},
    )


def _hide_notes_intent(match: "re.Match[str]", text: str) -> IntentHint | None:
    return IntentHint(
        tool="hide_notes",
        sentence=("This is a device command: call the `hide_notes` tool NOW. "
                  "Reply only with a one-line confirmation."),
        guard_args={},
    )


_CALL_STOPWORDS = {
    "back", "you", "you back", "me back", "off", "it off", "again", "later",
    "out", "in sick", "it a day", "it quits",
}


def _intercom_call_intent(match: "re.Match[str]", text: str) -> IntentHint | None:
    target = (match.group("target") or "").strip()
    target = re.sub(r"^to\s+", "", target, flags=re.I).strip()  # "call to the kitchen"
    # Drop trailing filler so "call me back later" → "me back" (a stopword).
    target = re.sub(r"\s+(later|again|now|please|soon|today|tonight)$", "", target, flags=re.I).strip()
    if not target or target.lower() in _CALL_STOPWORDS:
        return None
    # The target is resolved (fuzzy, online-preferred) inside the intercom_call
    # tool; an unknown name returns a polite "couldn't find" rather than failing.
    return IntentHint(
        tool="intercom_call",
        sentence=(f"This is a device command: the user wants to place an intercom "
                  f"call to '{target}'. Call the `intercom_call` tool NOW with "
                  f"target='{target}'. Reply only with a one-line confirmation."),
        guard_args={"target": target},
    )


def _intercom_hangup_intent(match: "re.Match[str]", text: str) -> IntentHint | None:
    return IntentHint(
        tool="intercom_hangup",
        sentence=("This is a device command: call the `intercom_hangup` tool NOW "
                  "to end the active call. Reply only with a one-line confirmation."),
        guard_args={},
    )


def _pair_phone_intent(match: "re.Match[str]", text: str) -> IntentHint | None:
    return IntentHint(
        tool="pair_phone",
        sentence=("This is a device command: call the `pair_phone` tool NOW. It "
                  "shows a one-time code on the kiosk and returns it; read that "
                  "returned code aloud digit by digit. NEVER invent a code."),
        guard_args={},
    )


# Order matters: cancel before start so "stop the 10 minute timer" never
# creates one. Patterns stay conservative — anything nuanced falls through
# with no hint and the model handles the turn unaided.
def _show_bucket_intent(match: "re.Match[str]", text: str) -> IntentHint | None:
    return IntentHint(
        tool="show_bucket_list",
        sentence=("This is a display command: call the `show_bucket_list` tool NOW. "
                  "Reply with one short line."),
        guard_args={},
    )


def _hide_bucket_intent(match: "re.Match[str]", text: str) -> IntentHint | None:
    return IntentHint(tool="hide_bucket_list",
                      sentence="Call the `hide_bucket_list` tool NOW. Reply with one short line.",
                      guard_args={})


def _add_bucket_intent(match: "re.Match[str]", text: str) -> IntentHint | None:
    wish = " ".join((match.group("wish") or "").split()).strip(" ,.!?\"'")
    wish = re.sub(r"^(?:that\s+)?(?:i|we)\s+(?:want|would like|'d like)\s+to\s+", "", wish, flags=re.I)
    if not wish:
        return IntentHint(tool="add_to_bucket_list",
                          sentence="The user wants to add something to the bucket list: ask what.",
                          guard_args=None)
    if re.fullmatch(r"(?:this|that|it|these|those|this one|that one|them)", wish, re.I):
        # "add this to my bucket list" — about a photo, video or link they sent
        return IntentHint(
            tool="add_to_bucket_list",
            sentence=("Call `add_to_bucket_list` NOW for what the user just shared: put a link in "
                      "url, set attach=true for photos/videos they sent, and give a short text "
                      "describing it if you can tell what it is."),
            guard_args=None)
    return IntentHint(
        tool="add_to_bucket_list",
        sentence=(f"Call the `add_to_bucket_list` tool NOW with text={wish!r}, then "
                  f"answer in one short line. Never say it's added without calling it."),
        guard_args={"text": wish},
    )


def _about_bucket_intent(match: "re.Match[str]", text: str) -> IntentHint | None:
    """Anything else that names the bucket list: use its tools. A question gets
    the guard (the real list) if the model answers without reading it; a change
    ("tick it off", "remove …") is steered only — the model picks the item."""
    change = re.search(r"\b(tick|cross|check|mark|did|done|finished|remove|delete|drop|rename|"
                       r"change|move|priorit)", text, re.I)
    if change:
        return IntentHint(
            tool="update_bucket_item",
            sentence=("This is about the household bucket list: use the bucket list tools "
                      "(update_bucket_item to tick off or change an item, remove_from_bucket_list "
                      "to delete one). Not a Home Assistant to-do list."),
            guard_args=None)
    return IntentHint(
        tool="list_bucket_list",
        sentence=("This is about the household bucket list: call `list_bucket_list` NOW and "
                  "answer only from what it returns. Never make up items."),
        guard_args={"spoken": True})


_BUCKET = r"bucket[\s-]*list"

def _alarm_stop_intent(match: "re.Match[str]", text: str) -> IntentHint | None:
    """Only while an alarm rings: then "stop" / "snooze" mean it (and the guard
    stops it if the model doesn't). Otherwise "turn off the 7:30 alarm" is a
    cancel, handled below."""
    from .alarms import SNOOZE_MIN, ringing_now
    if not ringing_now():
        return None
    snooze = bool(re.search(r"\bsnooze\b|\bin\s+\d+\s*min", text, re.I))
    mins = re.search(r"(\d+)\s*min", text)
    n = int(mins.group(1)) if snooze and mins else (SNOOZE_MIN if snooze else 0)
    return IntentHint(
        tool="stop_alarm",
        sentence=(f"An alarm is ringing. Call `stop_alarm`" + (f" with snooze_minutes={n}" if n else "")
                  + " NOW and reply only with its one-line answer."),
        guard_args={"snooze_minutes": n} if n else {})


def _alarm_set_intent(match: "re.Match[str]", text: str) -> IntentHint | None:
    return IntentHint(
        tool="set_alarm",
        sentence=("The user wants an alarm at a clock time: call `set_alarm` (time HH:MM 24 h; "
                  "repeat for 'every …'; devices only if they named where; 'here' = this device)."),
        guard_args=None)


def _alarm_cancel_intent(match: "re.Match[str]", text: str) -> IntentHint | None:
    return IntentHint(
        tool="cancel_alarm",
        sentence="The user wants an alarm removed (or its next ring skipped): call `cancel_alarm`.",
        guard_args=None)


_ALARM_STOP_RE = re.compile(
    r"\bsnooze\b"
    r"|\b(?:stop|silence|turn\s+off|switch\s+off|shut\s+off|dismiss|kill|end)\b.{0,15}\b(?:the\s+|that\s+|this\s+)?alarms?\b"
    r"|^\s*(?:please\s+)?(?:stop(?:\s+it)?|enough|ok(?:ay)?,?\s+stop|shut\s+up|be\s+quiet|i'?m\s+(?:up|awake))\s*[.!]*\s*$",
    re.I)


_INTENT_HINTS: list = [
    # Alarms first: while one rings, "stop" means the alarm.
    (_ALARM_STOP_RE, _alarm_stop_intent),
    (re.compile(r"\b(?:cancel|delete|remove|clear|turn\s+off|switch\s+off|disable|skip)\b.{0,30}\balarms?\b", re.I),
     _alarm_cancel_intent),
    (re.compile(r"\b(?:set|create|add|make|put|start)\b.{0,30}\balarms?\b"
                r"|\bwake\s+(?:me|us)(?:\s+up)?\b.{0,25}\b(?:at|for|every)\b"
                r"|\balarm\b.{0,12}\b(?:at|for|every)\b", re.I),
     _alarm_set_intent),
    # "add skydiving to my bucket list", "put see Japan on the bucket list"
    (re.compile(r"\b(?:add|put)\s+(?P<wish>.{2,200}?)\s+(?:to|on(?:to)?)\s+(?:my|our|the)\s+" + _BUCKET, re.I),
     _add_bucket_intent),
    (re.compile(r"\b(show|open|display|bring up|pull up)\b.{0,20}\b(my|our|the)\s+" + _BUCKET, re.I),
     _show_bucket_intent),
    (re.compile(r"\b(hide|close|dismiss)\b.{0,20}\b(my|our|the)\s+" + _BUCKET, re.I),
     _hide_bucket_intent),
    (re.compile(r"\b" + _BUCKET + r"\b", re.I), _about_bucket_intent),
    (re.compile(r"\b(show|open|display|bring up|pull up|see)\b.{0,40}\b(conversation|chat) (log|history)\b", re.I),
     _show_log_intent),
    (re.compile(r"\b(hide|close|dismiss)\b.{0,40}\b(conversation|chat) (log|history)\b", re.I),
     _hide_log_intent),
    # "show my notes", "open the voice notes", "bring up my notes".
    (re.compile(r"\b(show|open|display|bring up|pull up|see)\b.{0,20}\b(my|the|voice)\s+notes\b", re.I),
     _show_notes_intent),
    (re.compile(r"\b(hide|close|dismiss)\b.{0,20}\b(my|the|voice)\s+notes\b", re.I),
     _hide_notes_intent),
    (re.compile(
        r"\bpair\b.{0,25}\b(phone|app|companion|mobile|device)\b"          # "pair a phone"
        r"|\b(connect|set\s*up|register)\b.{0,25}\b(phone|companion|mobile app|companion app)\b",  # "set up the companion app"
        re.I),
     _pair_phone_intent),
    # Intercom: hang up before call so "end the call" never starts one.
    (re.compile(r"\b(hang\s*up|end|stop|drop)\b.{0,12}\b(the\s+)?call\b|\bhang\s*up\b", re.I),
     _intercom_hangup_intent),
    # Intercom: "call the kitchen", "video call the iphone", "ring the living room".
    (re.compile(r"^\s*(?:please\s+)?(?:make a |start a )?(?:video[\s-]?)?(?:call|ring)\s+(?P<target>.+?)\s*[.!?]*$", re.I),
     _intercom_call_intent),
    (re.compile(r"\b(cancel|stop|clear|delete|remove)\b.{0,30}\btimers?\b", re.I),
     _timer_cancel_intent),
    (re.compile(
        r"(?:\b(?:set|start|create|begin|put)\b.{0,30}\btimer\b"
        r"|\btimer\b.{0,12}\bfor\b"
        r"|\b\d+\s*(?:hours?|hrs?|minutes?|mins?|seconds?|secs?)\b.{0,16}\btimer\b)", re.I),
     _timer_start_intent),
]


_FORWARD_RE = re.compile(
    r"\b(?:put|patch|transfer|connect|forward|send|pass)\s+(?:me|us|this(?:\s+call)?|the\s+call|it)\s+"
    r"(?:through\s+(?:to\s+)?|(?:over\s+|on\s+)?(?:to|with)\s+)(?P<target>.+?)\s*[.!?]*$"
    r"|^\s*(?:please\s+|can\s+you\s+|could\s+you\s+)?(?:call|ring|dial)\s+(?P<target2>.+?)"
    r"(?:\s+for\s+me)?\s*[.!?]*$", re.I)


def _phone_call_hint(intent: "IntentHint | None", text: str, origin: str | None) -> "IntentHint | None":
    """On a phone call to PAL, "put me through to the kitchen" / "call the office"
    means forward this call (forward_call), never an intercom call."""
    from .phone import is_phone_origin
    if not is_phone_origin(origin):
        return intent
    m = _FORWARD_RE.search(text or "")
    target = ((m.group("target") or m.group("target2") or "") if m else "").strip()
    target = re.sub(r"(?:\s+(?:please|now|for me|later|again|soon|today|tonight))+$", "",
                    target, flags=re.I).strip()
    if target and target.lower() not in _CALL_STOPWORDS and not re.match(
            r"(?:me|you|us|it|him|her|them)\b", target, re.I):
        return IntentHint(
            tool="forward_call",
            sentence=(f"This is a phone call: the caller wants to be put through to "
                      f"'{target}'. Call the `forward_call` tool NOW with to='{target}' and "
                      f"reply only with its one-line answer."),
            guard_args={"to": target})
    if intent is not None and intent.tool in ("intercom_call", "intercom_hangup"):
        return None
    return intent


def _match_intent_hint(text: str) -> IntentHint | None:
    """The IntentHint for a recognised tool-shaped command, or None to run
    the turn unaided."""
    for pattern, builder in _INTENT_HINTS:
        m = pattern.search(text)
        if m:
            hint = builder(m, text)
            if hint is not None:
                return hint
    return None


def _augment_call_hint_with_directory(hint: IntentHint | None, provider) -> IntentHint | None:
    """Enrich the intercom-call hint with the live device list so the LLM maps
    the spoken name to a real device using its own fuzziness — the server-side
    matcher then only has to bind an exact name (and stays the fallback). No-op
    for non-call hints, a missing provider, or an empty directory."""
    if hint is None or hint.tool != "intercom_call" or provider is None:
        return hint
    try:
        devs = provider() or []
    except Exception:
        return hint
    if not devs:
        return hint
    listing = ", ".join(
        f"{d['name']} ({'online' if d.get('online') else 'offline'})" for d in devs)
    hint.sentence += (
        f" The actual callable devices right now are: {listing}. If that target "
        f"isn't an exact device name, map it to the closest one of these and pass "
        f"that device's EXACT name as `target`; if none clearly matches, ask which "
        f"device rather than guessing.")
    return hint


def _with_hint(user_text: str, hint: IntentHint | None) -> str:
    """Engine input for the turn: the user's words plus the steering note.
    History always stores the CLEAN text — the note is per-turn steering,
    not part of the conversation."""
    if hint is None:
        return user_text
    return f"{user_text}\n\n[system note for the assistant: {hint.sentence}]"


def engine_for_model(model: str, ollama_model: str = "") -> str:
    """HA "Conversation Engine" value for a turn's model label."""
    m = str(model or "")
    if m.startswith("hermes:"):
        return "hermes"
    if m == "openclaw":
        return "openclaw"
    if m.startswith("vllm/"):
        return "vllm"
    if not m or m == ollama_model:
        return "ollama"
    return "cloud"


def spoken_now(now) -> str:
    """The current time as the model should say it, e.g. "Thursday 10 December
    2026, 7:38 PM (19:38 CET). Say this time as given; don't convert it."
    Models mis-read a bare "2026-12-10 19:38:07" when speaking (8:38, the 7th…)."""
    twelve = now.strftime("%I:%M %p").lstrip("0")
    return (f"{now.strftime('%A')} {now.day} {now.strftime('%B %Y')}, {twelve} "
            f"({now.strftime('%H:%M')} {now.strftime('%Z')}). "
            "Say this time as given; don't convert it.")


class ConversationManager:
    """Manages the conversation state machine and LLM interactions via MCP."""

    def __init__(
        self,
        wake_word: str,
        ollama_host: str,
        ollama_model: str,
        mcp_client: MCPClient | MultiMCPClient,
        tts_engine: TTSEngine,
        memory_client: MemoryClient | None = None,
        system_prompt: str = "",
        num_ctx: int = 32768,
        num_predict: int = 512,
        fallback_ollama_model: str = "",
        router_enabled: bool = False,
        router_model: str = "",
        event_logger: Callable[..., Awaitable[None]] | None = None,
    ):
        self.wake_word = wake_word.lower().strip() if wake_word else ""
        self.ollama_host = ollama_host.rstrip("/")
        self._system_prompt = system_prompt or DEFAULT_SYSTEM_PROMPT
        self.ollama_model = ollama_model
        # Optional secondary model. Used only when the primary "collapses"
        # — produces a completion of pure whitespace/nothing that fills the
        # generation budget. Empty string = no fallback. See
        # `_is_model_collapsed` for the detection rule.
        self.fallback_ollama_model = (fallback_ollama_model or "").strip()
        self.mcp = mcp_client
        self.tts_engine = tts_engine
        self.memory = memory_client
        # Intent-guard probe: injected by main.py as a closure over the
        # LocalToolsClient's call log — `probe(tool_name, since_monotonic)`
        # answers "did the engine actually invoke this tool during the turn?"
        self.tool_call_probe: Callable[[str, float], bool] | None = None
        # Live intercom device directory provider (injected by main.py as a
        # closure over AppState). Lets the call-intent hint show the model the
        # ACTUAL paired devices each turn, so it maps the spoken name to a real
        # one (instead of forwarding raw words to the server-side matcher).
        self.intercom_directory: Callable[[], list] | None = None
        # Per-device voice: origin token -> that device's own TTS voice (None /
        # "" = the hub voice). Injected by main.py from the pairing store.
        self.voice_resolver: Callable[[str | None], str | None] | None = None
        self.num_ctx = num_ctx
        self.num_predict = num_predict
        # Conversation log sink (injected by main.py; resolves origin tokens to
        # device names at write time). Called as
        # event_logger(kind, text, origin_token=...). None = logging disabled.
        self.event_logger = event_logger

        # Router model: a tiny, fast LLM that decides — per command — whether
        # to use the local Ollama path or the OpenClaw agent. Only consulted
        # when OpenClaw is live (see on_silence). Both are mutated at runtime
        # by the config handlers, like ollama_model.
        self.router_enabled = bool(router_enabled)
        self.router_model = (router_model or "").strip()

        # State: idle, listening, processing, speaking
        self.state = "idle"

        # Conversation history for context. Long-term recall lives in
        # Shodh; raw history just keeps the recent thread coherent, so
        # 20 turns is plenty and keeps per-round prompt eval fast.
        self.history: list[dict] = []
        self.max_history = 20
        # Auto-compaction: once the rolling thread grows past max_history,
        # the older turns are summarized into a durable note, persisted to
        # Shodh long-term memory, and dropped — keeping only `compact_keep`
        # recent messages verbatim. `_context_summary` is the running summary,
        # injected into the system prompt so the live thread stays coherent
        # without depending on a Shodh recall hitting the same content.
        self.compact_keep = 6
        self._context_summary: str = ""
        self._compacting = False
        # Context diagnostics (exposed via MQTT): how many times the rolling
        # thread has been compacted this session, and when last.
        self._compaction_count = 0
        self._last_compaction_iso: str | None = None

        # Text buffer accumulated after wake word
        self._command_buffer: list[str] = []
        # One turn at a time: the per-turn fields (_turn_origin, the buffer
        # claim, history) are single, so overlapping turns would cross-route
        # replies. Created lazily (needs a running loop on older Pythons).
        self._turn_lock: asyncio.Lock | None = None
        self._after_claim = None
        self._wake_detected = False
        self._last_text_time = 0.0
        # Satellite mode: origin of the in-flight turn. `_pending_origin` is set
        # by /api/command (the device token of a connected satellite, or None for
        # voice/kiosk/global); on_silence snapshots it into `_turn_origin` for the
        # duration of the turn so the output callbacks can route to that device.
        self._pending_origin: str | None = None
        self._turn_origin: str | None = None
        # People (people.py): who the turn is for. `caller_resolver(origin,
        # cloud)` → people.Caller, injected by main.py; None = the household.
        self.caller_resolver: Callable | None = None
        self._turn_caller = people.HOUSEHOLD
        # Who the hub heard (voice_id.py): owns what a hub turn adds, nothing more.
        self._pending_voice: str | None = None
        # True while a Push-to-Talk session owns the audio path. Set/cleared
        # exclusively from server/app/ptt.py. The wake-word + on_silence
        # path doesn't actually need this flag (it reuses _wake_detected),
        # but exposing it makes the LLM-side logging and any future
        # ptt-aware behaviour explicit.
        self.ptt_active: bool = False

        # Follow-up: when the LLM asks a question, stay in listening mode
        # so the user can answer without repeating the wake word
        # After PAL asks a question it takes the answer without the wake word
        # for this long (settings page: followup_window_s; 0 = never).
        self.followup_window = 30.0
        self._awaiting_followup = False
        self._followup_since = 0.0
        # Extra reply-length instruction (settings page: reply_length).
        self.reply_hint = ""

        # When the LLM uses speak_verbatim during this turn we suppress the
        # final TTS for the model's text response (otherwise we'd speak twice).
        self._suppress_final_tts = False

        # OpenClaw integration
        self.openclaw_client = None  # OpenClawClient | None
        self.on_openclaw_media: Callable | None = None

        # Cloud LLM override (cloud_llm.CloudLLMClient | None). When set (the
        # "Cloud Override" switch is ON and a model is chosen) the whole tool
        # loop runs against the cloud provider — router + OpenClaw are skipped.
        # `_force_local_turn` is the per-turn fallback flag: a cloud failure
        # retries the turn on local Ollama WITHOUT touching the user's switch.
        self.cloud_llm = None
        self.cloud_llm_model: str = ""
        self._force_local_turn = False
        # PAL Round cloud turns (round_cloud.py): resolver(origin_token) →
        # (client, model) | None, asked once per turn while the global switch
        # is OFF; the answer holds for the whole turn.
        self.turn_cloud_resolver: Callable[[str | None], tuple | None] | None = None
        self._turn_cloud: tuple | None = None
        # Local or cloud, said out loud (engine_choice.py): "ask the cloud ...",
        # "switch to the cloud". `cloud_any_resolver()` → (client, model) | None
        # is the chosen cloud model regardless of budgets; `_turn_force` is
        # this turn's spoken choice ("cloud" | "local" | None).
        self.cloud_any_resolver: Callable[[], tuple | None] | None = None
        self.spoken_choices = StickyChoices()
        self._turn_force: str | None = None

        # Hermes agent (hermes_agent.HermesClient | None). When set, every turn
        # runs on Hermes (router + OpenClaw are skipped); PAL still picks local
        # or cloud and passes it as the model name. Hermes unreachable → the
        # turn falls back to PAL's own tool loop.
        self.hermes = None
        # Standing notes for the agent (fn() -> str), e.g. the bucket list.
        self.prompt_extras: list = []

        # Local backend for the tool loop: "ollama" (default) or "vllm" (set by
        # vllm_backend.LLMBackendManager once pal-llm-control reports vLLM ready;
        # `vllm` is its VLLMClient). A vLLM failure falls back to Ollama for the
        # call, like the cloud override.
        self.llm_backend: str = "ollama"
        self.vllm = None

        # Callbacks
        self.on_response: Callable[[str, bytes | None], Awaitable[None]] | None = None
        self.on_wake_word: Callable[[], Awaitable[None]] | None = None
        self.on_state_change: Callable[[str], Awaitable[None]] | None = None
        # Fired with a timing/metrics dict at the end of every task.
        self.on_metrics: Callable[[dict], Awaitable[None]] | None = None

        # Per-task scratch space for timing collection.
        self._llm_metrics_acc: dict = {}
        self._last_ollama_metrics: dict = {}
        # Real prompt size of the last Hermes model call (tools + system +
        # history), from the agent-llm proxy; 0 = estimate from the history.
        self._last_prompt_tokens = 0

        self._http = httpx.AsyncClient(timeout=120.0)

    def _cloud(self) -> tuple | None:
        """(client, model) when this turn runs on the cloud: a spoken choice
        first ("local, ..." / "ask the cloud ..."), then the global override,
        else this turn's PAL Round cloud budget."""
        if self._turn_force == LOCAL_MODE:
            return None
        if self.cloud_llm is not None and self.cloud_llm_model:
            return self.cloud_llm, self.cloud_llm_model
        return self._turn_cloud

    def _cloud_any(self) -> tuple | None:
        if self.cloud_llm is not None and self.cloud_llm_model:
            return self.cloud_llm, self.cloud_llm_model
        if self.cloud_any_resolver is None:
            return None
        try:
            return self.cloud_any_resolver()
        except Exception as e:
            log.warning(f"cloud_any_resolver failed: {e}")
            return None

    def _turn_voice(self) -> str | None:
        """The TTS voice for this turn: the origin device's own voice, or None
        (hub voice) for kiosk turns / devices that follow the hub."""
        if self._turn_origin is None or self.voice_resolver is None:
            return None
        try:
            return self.voice_resolver(self._turn_origin) or None
        except Exception as e:
            log.debug(f"voice_resolver failed: {e}")
            return None

    async def _set_state(self, new_state: str):
        """Update state and notify listeners."""
        self.state = new_state
        if self.on_state_change:
            await self.on_state_change(new_state)

    def _build_system_prompt(self) -> str:
        from datetime import datetime
        # datetime.now().astimezone() uses the system's /etc/localtime
        # (mounted from host) — automatically handles DST, works on any distro,
        # no timezone name detection needed
        prompt = f"{self._system_prompt}\n\nCurrent date and time: {spoken_now(datetime.now().astimezone())}"
        if self.reply_hint:
            prompt += f"\n\n{self.reply_hint}"
        for extra in self.prompt_extras:
            try:
                line = extra()
            except Exception as e:
                log.debug(f"prompt extra failed: {e}")
                line = ""
            if line:
                prompt += f"\n\n{line}"
        if self._context_summary:
            prompt += (
                "\n\n[Earlier in this conversation (summarized):]\n"
                f"{self._context_summary}"
            )
        return prompt

    @property
    def always_on(self) -> bool:
        """Whether the assistant processes all speech (no wake word configured)."""
        return not self.wake_word

    @property
    def in_conversation(self) -> bool:
        """Whether we're in an active conversation."""
        if self.always_on:
            return True
        if self._wake_detected:
            return True
        if self._awaiting_followup:
            return True
        return False

    async def process_text(self, text: str):
        """
        Process a finalized transcription segment.

        All text is displayed on the UI regardless (handled by main.py).
        This method only decides whether to engage the LLM.
        """
        self._last_text_time = time.monotonic()
        text_lower = text.lower().strip()

        if self.always_on:
            # No wake word — process every line
            self._command_buffer.append(text)
            await self._set_state("listening")
            return

        if (self._awaiting_followup and not self._wake_detected
                and time.monotonic() - self._followup_since > self.followup_window):
            self._awaiting_followup = False
            log.info("Follow-up window passed — the wake word is needed again")

        if not self.in_conversation:
            # Look for wake word to start a conversation
            if self.wake_word in text_lower:
                log.info(f"Wake word detected: '{text}'")
                self._wake_detected = True
                await self._set_state("listening")
                # Notify listeners (chime + UI flash)
                if self.on_wake_word:
                    await self.on_wake_word()
                # Capture text around the wake word (before + after)
                idx = text_lower.index(self.wake_word)
                before = text[:idx].strip()
                after = text[idx + len(self.wake_word):].strip()
                remainder = f"{before} {after}".strip()
                if remainder:
                    self._command_buffer.append(remainder)
                return
            # No wake word, not in conversation — do nothing
            return

        # In active conversation — accumulate text
        self._command_buffer.append(text)
        await self._set_state("listening")

    @property
    def turn_lock(self) -> asyncio.Lock:
        if self._turn_lock is None:
            self._turn_lock = asyncio.Lock()
        return self._turn_lock

    async def on_silence(self):
        """Called when silence is detected after speech. Triggers LLM if in conversation."""
        if not self.in_conversation or not self._command_buffer:
            return
        async with self.turn_lock:
            await self._on_silence_locked()

    async def run_private(self, origin: str | None, text: str) -> None:
        """Run ONE turn for `origin` (a phone, watch, satellite, extra kiosk, or
        None for a hub command) without touching the hub's own listening state:
        the hub's half-heard words, wake and follow-up window are set aside just
        long enough to claim this text, then put straight back, so the hub keeps
        listening normally while this turn runs."""
        text = (text or "").strip()
        if not text:
            return
        async with self.turn_lock:
            saved = (list(self._command_buffer), self._wake_detected,
                     self._awaiting_followup, self._followup_since, self._pending_voice)

            def restore() -> None:
                self._command_buffer.extend(saved[0])
                self._wake_detected = saved[1]
                self._awaiting_followup, self._followup_since = saved[2], saved[3]
                self._pending_voice = saved[4]

            self._command_buffer.clear()
            self._command_buffer.append(text)
            self._pending_origin = origin
            self._pending_voice = None
            self._wake_detected = True
            self._after_claim = restore
            try:
                await self._on_silence_locked()
            finally:
                if self._after_claim is restore:      # never claimed: put it back now
                    self._after_claim = None
                    self._command_buffer.clear()
                    restore()
                self._pending_origin = None

    async def _on_silence_locked(self):
        if not self.in_conversation or not self._command_buffer:
            return

        # Combine buffered text into a single command. Snapshot the turn origin
        # at this atomic point (no await between the guard above and here, so
        # exactly one on_silence claims a non-empty buffer). _turn_origin drives
        # output routing for the whole turn; voice/kiosk turns leave it None.
        full_text = " ".join(self._command_buffer).strip()
        self._command_buffer.clear()
        self._turn_origin = self._pending_origin
        self._pending_origin = None
        self._turn_voice_person = self._pending_voice if self._turn_origin is None else None
        self._pending_voice = None
        self._turn_cloud = None
        self._turn_force = None
        spoken = parse_engine_choice(full_text)
        device = self._turn_origin or "hub"
        mode_reply = None
        if spoken.sticky:
            self.spoken_choices.set(device, spoken.mode)
            self._turn_force = spoken.mode
            mode_reply = engine_confirmation(
                spoken.mode, spoken.mode == LOCAL_MODE or self._cloud_any() is not None)
            log.info(f"[engine] {device}: {spoken.mode} for this conversation (spoken)")
        else:
            if spoken.mode:
                full_text = spoken.text
            self._turn_force = spoken.mode or self.spoken_choices.get(device)
        if self._turn_force == CLOUD_MODE:
            self._turn_cloud = self._cloud_any()
            if self._turn_cloud is None:
                log.info("[engine] cloud asked for, but no cloud model is set up: local")
        elif (self._turn_force is None and self._cloud() is None
              and self.turn_cloud_resolver is not None and self._turn_origin):
            try:
                self._turn_cloud = self.turn_cloud_resolver(self._turn_origin)
            except Exception as e:
                log.warning(f"turn_cloud_resolver failed: {e}")
        if self._turn_force:
            log.info(f"[engine] spoken choice: {self._turn_force}")
        self._wake_detected = False
        self._awaiting_followup = False
        after, self._after_claim = self._after_claim, None
        if after is not None:
            after()            # a private turn: the hub's listening state goes straight back

        if not full_text:
            self._turn_origin = None
            await self._set_state("idle")
            return

        self._turn_caller = self._caller_for_turn()
        n = people.begin_turn(self._turn_caller)
        ctx = people.current.set(self._turn_caller)
        try:
            await self._process_turn(full_text, mode_reply)
        finally:
            people.current.reset(ctx)
            people.end_turn(n)
            self._own_history(self._turn_caller.person)
            self._turn_caller = people.HOUSEHOLD

    def _caller_for_turn(self):
        """Who this turn is for: the person whose device asked (people.py)."""
        if not self._turn_origin:
            voice = getattr(self, "_turn_voice_person", None)
            return people.Caller(writer=voice) if voice else people.HOUSEHOLD
        if self.caller_resolver is None:
            return people.HOUSEHOLD
        try:
            return self.caller_resolver(self._turn_origin, self._cloud() is not None) or people.HOUSEHOLD
        except Exception as e:
            log.warning(f"caller_resolver failed: {e}")
            return people.HOUSEHOLD

    def _own_history(self, person: str | None) -> None:
        """Stamp this turn's history entries with whose they are."""
        for m in self.history:
            m.setdefault("owner", person or "")

    def _visible_history(self) -> list[dict]:
        """The rolling thread as this turn may see it: the household's turns and
        this person's own (entries of the turn in flight aren't stamped yet).
        Returned as clean {role, content} dicts."""
        me = self._turn_caller.person or ""
        return [{"role": m["role"], "content": m.get("content") or ""}
                for m in self.history
                if m.get("role") in ("user", "assistant") and m.get("owner", me) in ("", me)]

    async def _process_turn(self, full_text: str, mode_reply) -> None:
        log.info(f"[task] START processing: '{full_text}'")
        t_task_start = time.monotonic()
        await self._set_state("processing")
        # Conversation log: record the request BEFORE the LLM runs (a crash
        # mid-turn still records what was asked). origin_token resolves to the
        # device name in the injected wrapper — never stored raw.
        if self.event_logger:
            try:
                await self.event_logger("user", full_text, origin_token=self._turn_origin)
            except Exception as e:
                log.debug(f"event_logger(user) failed: {e}")
        self._suppress_final_tts = False
        self._llm_metrics_acc = {}
        self._last_ollama_metrics = {}
        memory_remember_s = 0.0
        tts_s = 0.0

        route_s = 0.0
        try:
            # Cloud override wins over everything: skip the router AND OpenClaw
            # and run the normal tool loop with the cloud transport (the branch
            # lives in _chat_completion). A cloud failure falls back to local
            # Ollama for THIS turn only — never flip the user's switch.
            cloud_handled = False
            use_openclaw = False
            # Intent hint: recognised tool-shaped commands get a steering
            # note appended to the ENGINE input (history keeps the clean
            # text) and arm the post-turn guard below. The LLM stays in the
            # loop for every turn.
            # Demo mode is a pure LLM chat: no intent hints, so the post-turn
            # guard (which calls tools DIRECTLY, bypassing the LLM) never fires.
            intent = None if demo_mode() else _match_intent_hint(full_text)
            if not demo_mode():
                intent = _phone_call_hint(intent, full_text, self._turn_origin)
            intent = _augment_call_hint_with_directory(intent, self.intercom_directory)
            t_intent = time.monotonic()
            if intent is not None:
                log.info(f"[intent] hinting {intent.tool} "
                         f"(guard={'armed' if intent.guard_args is not None else 'off'})")
            if mode_reply is not None:
                cloud_handled = True       # nothing to run: the reply is the confirmation
                response_text = mode_reply
                intent = None
            elif self.hermes is not None and not demo_mode():
                cloud_handled = True
                response_text = await self._run_hermes(full_text, intent=intent)
            elif self._cloud() is not None:
                cloud_handled = True
                try:
                    response_text = await self._run_llm_with_tools(full_text, intent=intent)
                except Exception as e:
                    log.error(f"[cloud] {self._cloud()[1]} failed ({e}); "
                              f"falling back to local Ollama for this turn")
                    # The failed attempt already appended the user msg to
                    # history — pop it so the local retry doesn't double-append.
                    if self.history and self.history[-1].get("role") == "user":
                        self.history.pop()
                    self._force_local_turn = True
                    try:
                        response_text = await self._run_llm_with_tools(full_text, intent=intent)
                    finally:
                        self._force_local_turn = False
            else:
                # Decide engine. OpenClaw is only "live" when its client is set —
                # the OpenClaw Enabled toggle nulls it when off, so this check also
                # covers configured-but-disabled. The router only runs when there's
                # genuinely a choice to make (OpenClaw live) and it's turned on.
                use_openclaw = self.openclaw_client is not None
                if use_openclaw and self.router_enabled and (self.router_model or self._on_vllm()):
                    t_route = time.monotonic()
                    decision = await self._route_decision(full_text)
                    route_s = time.monotonic() - t_route
                    use_openclaw = (decision != "ollama")
                    log.info(f"[router] {self._router_name()} → {decision} in {route_s:.2f}s")

            if cloud_handled:
                pass  # response_text already produced above
            elif use_openclaw:
                try:
                    oc_response = await self._run_openclaw(full_text, intent=intent)
                    response_text = oc_response.text or ""
                    if self.on_openclaw_media and oc_response.media_urls:
                        audio_media_played = await self.on_openclaw_media(oc_response)
                        if audio_media_played:
                            # An attached audio file is the spoken output —
                            # don't also speak the reply text (Option A).
                            self._suppress_final_tts = True
                            log.info("Audio media played — suppressing text TTS")
                except Exception as e:
                    log.error(f"OpenClaw failed ({e}), falling back to Ollama")
                    response_text = await self._run_llm_with_tools(full_text, intent=intent)
            else:
                response_text = await self._run_llm_with_tools(full_text, intent=intent)
            t_after_llm = time.monotonic()

            # Intent guard: the hint asked the engine to call a specific
            # tool — verify it actually did (the probe watches the local
            # tools' single dispatch point). If the model answered in prose
            # instead, execute the tool now and speak ITS result; the prose
            # is exactly the artifact the user must not hear.
            if intent is not None and intent.guard_args is not None:
                called = False
                if self.tool_call_probe is not None:
                    try:
                        called = bool(self.tool_call_probe(intent.tool, t_intent))
                    except Exception as e:
                        log.debug(f"tool_call_probe failed: {e}")
                if not called:
                    log.warning(f"[intent-guard] engine skipped {intent.tool} — "
                                f"executing it directly")
                    result = await self.mcp.call_tool(intent.tool, intent.guard_args)
                    response_text = str(result or "Done.")
                    if self.history and self.history[-1].get("role") == "assistant":
                        self.history[-1] = {"role": "assistant", "content": response_text}
                    else:
                        self.history.append({"role": "assistant", "content": response_text})

            # Store conversation exchange in long-term memory
            if self.memory and self.memory.available:
                memory_text = f"User said: {full_text}\nHAL responded: {response_text}"
                t_remember = time.monotonic()
                await self.memory.remember(memory_text, memory_type="conversation",
                                           person=self._turn_caller.person)
                memory_remember_s = time.monotonic() - t_remember
                log.info(f"[task] memory.remember took {memory_remember_s:.2f}s")

            # Synthesize speech (skip if speak_verbatim already handled audio)
            if self._suppress_final_tts:
                log.info("Final TTS suppressed (speak_verbatim was used)")
                audio_bytes = None
            else:
                await self._set_state("speaking")
                t_tts = time.monotonic()
                audio_bytes = await self.tts_engine.synthesize(
                    response_text, voice=self._turn_voice())
                tts_s = time.monotonic() - t_tts
                log.info(
                    f"[task] tts.synthesize took {tts_s:.2f}s "
                    f"({len(response_text)} chars -> "
                    f"{len(audio_bytes) if audio_bytes else 0} bytes)"
                )

            # Send response back (with audio_bytes=None when suppressed)
            if self.on_response:
                await self.on_response(response_text, audio_bytes)

            # Conversation log: record the answer (skip empty — mirrors the
            # no-empty-history rule; speak_verbatim turns log their spoken text
            # as an announcement at the tool site instead).
            if self.event_logger and response_text.strip():
                try:
                    await self.event_logger(
                        "assistant", response_text, origin_token=self._turn_origin
                    )
                except Exception as e:
                    log.debug(f"event_logger(assistant) failed: {e}")

            # If the LLM asked a question, stay in conversation for a follow-up
            # (Hub turns only: a phone/kiosk/satellite keeps its own follow-up.)
            if (response_text.rstrip().endswith("?") and self.followup_window > 0
                    and self._turn_origin is None):
                self._awaiting_followup = True
                self._followup_since = time.monotonic()
                log.info("LLM asked a question — awaiting follow-up")

            task_total_s = time.monotonic() - t_task_start
            log.info(
                f"[task] END processing in {task_total_s:.2f}s "
                f"(llm+tools {t_after_llm - t_task_start:.2f}s)"
            )

            if self.on_metrics:
                metrics = {
                    "task_total_s": round(task_total_s, 2),
                    "route_s": round(route_s, 2),
                    "llm_total_s": round(self._llm_metrics_acc.get("llm_total_s", 0.0), 2),
                    "tools_total_s": round(self._llm_metrics_acc.get("tools_total_s", 0.0), 2),
                    "memory_recall_s": round(self._llm_metrics_acc.get("memory_recall_s", 0.0), 2),
                    "memory_remember_s": round(memory_remember_s, 2),
                    "tts_s": round(tts_s, 2),
                    "rounds": int(self._llm_metrics_acc.get("rounds", 0)),
                    "model": self._last_ollama_metrics.get("model") or self.ollama_model,
                    "gen_tps": round(self._last_ollama_metrics.get("gen_tps", 0.0), 1),
                    "prompt_tps": round(self._last_ollama_metrics.get("prompt_tps", 0.0), 1),
                    "gen_n": int(self._last_ollama_metrics.get("gen_n", 0)),
                }
                try:
                    await self.on_metrics(metrics)
                except Exception as e:
                    log.debug(f"on_metrics callback failed: {e}")

        except Exception as e:
            log.error(f"Error processing command: {e}", exc_info=True)
            error_msg = "Sorry, I encountered an error processing that."
            if self.on_response:
                audio = await self.tts_engine.synthesize(error_msg, voice=self._turn_voice())
                await self.on_response(error_msg, audio)
            if self.event_logger:  # the apology is what was actually spoken
                try:
                    await self.event_logger(
                        "assistant", error_msg, origin_token=self._turn_origin
                    )
                except Exception as le:
                    log.debug(f"event_logger(error) failed: {le}")

        # Final idle state routes to the turn's origin; clear origin strictly
        # after, so the idle state-change still reaches the right device.
        await self._set_state("idle")
        self._turn_origin = None
        self._turn_cloud = None
        self._turn_force = None

        # Auto-compact the rolling thread once it grows too long (off the
        # response critical path — the user already heard the reply).
        await self._compact_history()

    async def _run_openclaw(self, user_text: str, intent: IntentHint | None = None):
        from .openclaw_client import OpenClawResponse

        self.history.append({"role": "user", "content": user_text})
        if len(self.history) > self.max_history:
            self.history = self.history[-self.max_history:]

        t0 = time.monotonic()
        response: OpenClawResponse = await self.openclaw_client.send_message(
            _with_hint(user_text, intent))
        elapsed = time.monotonic() - t0

        if response.text:
            self.history.append({"role": "assistant", "content": response.text})

        self._llm_metrics_acc = {
            "llm_total_s": elapsed,
            "tools_total_s": 0.0,
            "memory_recall_s": 0.0,
            "rounds": 1,
        }
        self._last_ollama_metrics = {"model": "openclaw"}
        log.info(f"OpenClaw responded in {elapsed:.2f}s: {len(response.text)} chars")
        return response

    async def _system_prompt_with_memories(self, user_text: str) -> tuple[str, float]:
        """The system prompt plus what long-term memory recalls for this turn."""
        system_prompt = self._build_system_prompt()
        memory_recall_s = 0.0
        if self.memory and self.memory.available:
            t_recall = time.monotonic()
            memories = await self.memory.recall(user_text, limit=3, person=self._turn_caller.viewer())
            memory_recall_s = time.monotonic() - t_recall
            log.info(
                f"[llm] memory.recall took {memory_recall_s:.2f}s "
                f"(returned {len(memories) if memories else 0} entries)"
            )
            if memories:
                memory_block = self.memory.format_memories_for_prompt(memories)
                system_prompt = system_prompt + "\n\n" + memory_block
        return system_prompt, memory_recall_s

    def _hermes_model(self) -> str:
        cloud = self._cloud()
        return f"cloud:{cloud[1]}" if cloud is not None else "pal-local"

    async def _run_hermes(self, user_text: str, intent: IntentHint | None = None) -> str:
        """One turn on the Hermes agent. PAL sends its whole context (persona,
        time, memories, history) and the model to run on; Hermes runs the tool
        loop. Hermes down or empty → PAL's own tool loop answers instead."""
        model = self._hermes_model()
        self.history.append({"role": "user", "content": user_text})
        if len(self.history) > self.max_history:
            self.history = self.history[-self.max_history:]
        system_prompt, memory_recall_s = await self._system_prompt_with_memories(user_text)
        messages = [{"role": "system", "content": system_prompt}] + self._visible_history()
        if intent is not None:
            messages[-1] = {"role": "user", "content": _with_hint(user_text, intent)}
        t_chat = time.monotonic()
        try:
            from .action_check import chat_checked
            previous = next((m.get("content") or "" for m in reversed(self._visible_history()[:-1])
                             if m.get("role") == "user"), "")
            reply = await chat_checked(self.hermes, messages, model, user_text, previous)
        except Exception as e:
            log.error(f"[hermes] {model} failed ({e}); answering with PAL's own loop")
            reply = None
        if reply is None or not reply.text:
            if reply is not None:
                log.warning(f"[hermes] {model} returned nothing; answering with PAL's own loop")
            if self.history and self.history[-1].get("role") == "user":
                self.history.pop()
            return await self._run_llm_with_tools(user_text, intent=intent)
        self.history.append({"role": "assistant", "content": reply.text})
        m = agent_llm.summarize(agent_llm.calls_between(t_chat, time.monotonic()),
                                reply.elapsed_s, self._last_prompt_tokens)
        if not m["rounds"]:   # no proxy records (e.g. tests): Hermes' own totals
            m.update(rounds=1, llm_total_s=reply.elapsed_s,
                     gen_n=int(reply.usage.get("completion_tokens") or 0))
        self._llm_metrics_acc = {"llm_total_s": m["llm_total_s"],
                                 "tools_total_s": m["tools_total_s"],
                                 "memory_recall_s": memory_recall_s, "rounds": m["rounds"]}
        self._last_ollama_metrics = {"model": f"hermes:{model}", "gen_n": m["gen_n"],
                                     "gen_tps": m["gen_tps"], "prompt_tps": m["prompt_tps"]}
        self._last_prompt_tokens = m["last_prompt_n"]
        log.info(f"[hermes] {model} answered in {reply.elapsed_s:.2f}s "
                 f"({len(reply.text)} chars)")
        return reply.text

    async def _run_llm_with_tools(self, user_text: str,
                                  intent: IntentHint | None = None) -> str:
        """
        Send user text to Ollama with MCP tools available.

        Implements a tool-calling loop: the LLM can call tools, receive results,
        and then generate a final text response. An IntentHint's steering note
        is appended to THIS turn's model input only — history stays clean.
        """
        self.history.append({"role": "user", "content": user_text})
        if len(self.history) > self.max_history:
            self.history = self.history[-self.max_history:]

        system_prompt, memory_recall_s = await self._system_prompt_with_memories(user_text)
        messages = [{"role": "system", "content": system_prompt}] + self._visible_history()
        if intent is not None:
            # Swap in the hinted variant of the just-appended user message
            # (new dict — the history entry itself must stay clean).
            messages[-1] = {"role": "user", "content": _with_hint(user_text, intent)}

        # Tool-calling loop (max 8 rounds to prevent infinite loops)
        t_llm_total = 0.0
        t_tools_total = 0.0
        rounds = 0
        for _ in range(8):
            rounds += 1
            t_round = time.monotonic()
            response = await self._chat_completion(messages)
            t_llm_total += time.monotonic() - t_round
            self._llm_metrics_acc = {
                "rounds": rounds,
                "llm_total_s": t_llm_total,
                "tools_total_s": t_tools_total,
                "memory_recall_s": memory_recall_s,
            }

            # Collapse detection: if the model burned its generation
            # budget producing nothing, optionally retry the SAME round
            # with the fallback model. We don't touch `self.ollama_model`
            # — next turn starts fresh on the primary.
            if self._is_model_collapsed(response):
                gen_n = (self._last_ollama_metrics or {}).get("gen_n", 0)
                if self.fallback_ollama_model and not self._on_vllm():
                    log.warning(
                        f"[llm] primary model {self.ollama_model!r} collapsed "
                        f"(empty text, no tool calls, gen={gen_n}/{self.num_predict}); "
                        f"retrying with fallback {self.fallback_ollama_model!r}"
                    )
                    t_round_fb = time.monotonic()
                    response = await self._chat_completion(
                        messages, model_override=self.fallback_ollama_model,
                    )
                    t_llm_total += time.monotonic() - t_round_fb
                    self._llm_metrics_acc["llm_total_s"] = t_llm_total
                    if self._is_model_collapsed(response):
                        log.error(
                            f"[llm] fallback model {self.fallback_ollama_model!r} "
                            f"ALSO collapsed; giving up this turn"
                        )
                else:
                    log.warning(
                        f"[llm] primary model {self.ollama_model!r} collapsed "
                        f"(empty text, no tool calls, gen={gen_n}/{self.num_predict}); "
                        f"no fallback model (none configured, or on vLLM) — returning empty"
                    )

            # Check if the LLM wants to call a tool
            tool_calls = response.get("message", {}).get("tool_calls")
            assistant_text = response.get("message", {}).get("content", "")
            log.info(f"Ollama response: tool_calls={bool(tool_calls)}, text={assistant_text[:100] if assistant_text else '(empty)'}")
            if not tool_calls:
                # No tool call — final text response. Only append to
                # history if there's actually content; an empty string
                # would just poison subsequent turns (this is what we
                # saw with the collapsed gemma4:e4b prompts).
                if assistant_text.strip():
                    self.history.append({"role": "assistant", "content": assistant_text})
                log.info(
                    f"[llm] DONE in {rounds} round(s) "
                    f"(llm {t_llm_total:.2f}s, tools {t_tools_total:.2f}s)"
                )
                return assistant_text

            # Execute each tool call
            assistant_msg = response["message"]
            messages.append(assistant_msg)

            for tc in tool_calls:
                fn = tc.get("function", {})
                tool_name = fn.get("name", "")
                tool_args = fn.get("arguments", {})

                log.info(f"LLM calling tool: {tool_name}({json.dumps(tool_args)})")
                t_tool = time.monotonic()
                result = await self.mcp.call_tool(tool_name, tool_args)
                tool_elapsed = time.monotonic() - t_tool
                t_tools_total += tool_elapsed
                self._llm_metrics_acc["tools_total_s"] = t_tools_total
                log.info(f"[llm] tool {tool_name} took {tool_elapsed:.2f}s")

                # Feed tool result back into the conversation — but CAP it so a
                # huge/binary result (e.g. a camera snapshot's base64) can't
                # overflow num_ctx and make the model reply nonsense.
                content = result if isinstance(result, str) else str(result)
                if len(content) > _MAX_TOOL_RESULT_CHARS:
                    omitted = len(content) - _MAX_TOOL_RESULT_CHARS
                    log.warning(f"[llm] tool {tool_name} result {len(content)} chars "
                                f"-> truncated to {_MAX_TOOL_RESULT_CHARS} (kept out of context)")
                    content = (content[:_MAX_TOOL_RESULT_CHARS]
                               + f"\n…[{omitted} chars truncated — large/binary tool result "
                                 f"(e.g. a camera image) omitted; show it on the orb instead]")
                messages.append({
                    "role": "tool",
                    "content": content,
                })

        # If we exhausted the loop, return last assistant message
        log.warning(
            f"[llm] hit 8-round cap "
            f"(llm {t_llm_total:.2f}s, tools {t_tools_total:.2f}s)"
        )
        fallback = "I've completed the action."
        self.history.append({"role": "assistant", "content": fallback})
        return fallback

    # --- context diagnostics + reset ---------------------------------------

    def context_stats(self) -> dict:
        """Snapshot of the rolling LLM context PAL feeds the local model each
        turn: the verbatim history, the running compaction summary, and the
        persona — with a rough token estimate (~chars/4) against num_ctx.

        NOTE: this is PAL's LOCAL context. OpenClaw-routed turns run against the
        gateway agent's own session, which this does not measure or clear."""
        hist_chars = sum(len((m.get("content") or "")) for m in self.history)
        summary_chars = len(self._context_summary)
        persona_chars = len(self._system_prompt)
        est_tokens = (hist_chars + summary_chars + persona_chars) // 4
        if self._last_prompt_tokens and self.history:
            est_tokens = self._last_prompt_tokens
        pct = round(100.0 * est_tokens / self.num_ctx, 1) if self.num_ctx else 0.0
        return {
            "history_messages": len(self.history),
            "history_chars": hist_chars,
            "summary_chars": summary_chars,
            "persona_chars": persona_chars,
            "est_tokens": est_tokens,
            "num_ctx": self.num_ctx,
            "pct_used": pct,
            "compactions": self._compaction_count,
            "last_compaction": self._last_compaction_iso,
        }

    async def clear_context(self) -> dict:
        """Drop the rolling context — verbatim history AND the running summary —
        so the next turn starts fresh. Does NOT touch Shodh long-term memory
        (persistent, separate) or any OpenClaw gateway session. Returns the
        post-clear stats."""
        n = len(self.history)
        self.history = []
        self._last_prompt_tokens = 0
        self._context_summary = ""
        self._awaiting_followup = False
        log.info(f"[context] cleared rolling context ({n} msgs + summary dropped)")
        return self.context_stats()

    async def _compact_history(self) -> None:
        """Auto-compaction (size-triggered).

        Once the rolling thread grows past ``max_history``, summarize the older
        turns into a durable note, fold it into the running ``_context_summary``,
        persist that note to Shodh long-term memory, and keep only the most
        recent ``compact_keep`` messages verbatim. The running summary rides in
        the system prompt (see ``_build_system_prompt``) so continuity holds
        without relying on a Shodh recall surfacing the same content.

        Runs at the end of a turn, off the response critical path. If
        summarization is unavailable it falls back to a hard trim so the prompt
        can never grow unbounded.
        """
        if self._compacting or len(self.history) <= self.max_history:
            return
        self._compacting = True
        try:
            keep = max(0, self.compact_keep)
            older = self.history[:-keep] if keep else list(self.history)
            recent = self.history[-keep:] if keep else []
            # Someone's own turns never go into the shared summary (they're in
            # their own conversation log); only the household's are folded in.
            older = [m for m in older if not m.get("owner")]
            if not older:
                self.history = recent
                return
            summary = await self._summarize_history(older)
            if not summary:
                # Summarization failed/unavailable — hard trim as a safety net.
                self.history = self.history[-self.max_history:]
                log.warning("[compact] summarize unavailable — hard-trimmed history")
                return
            self._context_summary = summary
            if self.memory and self.memory.available:
                try:
                    await self.memory.remember(summary, memory_type="conversation_summary")
                except Exception as e:
                    log.warning(f"[compact] memory.remember failed: {e}")
            self.history = recent
            self._compaction_count += 1
            self._last_compaction_iso = _utcnow_iso()
            log.info(
                f"[compact] folded {len(older)} msgs into summary "
                f"({len(summary)} chars), kept {len(recent)} verbatim "
                f"[#{self._compaction_count}]"
            )
        except Exception as e:
            log.error(f"[compact] error: {e}", exc_info=True)
        finally:
            self._compacting = False

    async def _summarize_history(self, msgs: list[dict]) -> str:
        """Summarize a slice of history into a concise third-person memory note.

        Tool-free, single-shot. Folds in the prior running summary so successive
        compactions accumulate rather than forget."""
        convo = "\n".join(
            f"{m.get('role', 'user')}: {m['content']}"
            for m in msgs
            if (m.get("content") or "").strip()
        )
        if not convo.strip():
            return ""
        prior = (
            f"Summary of the conversation so far:\n{self._context_summary}\n\n"
            if self._context_summary else ""
        )
        instructions = (
            "Summarize the conversation below between a user and HAL (a home "
            "assistant) into a concise third-person memory note. Capture durable "
            "facts, preferences, decisions, and any unresolved threads; drop "
            "pleasantries and tool mechanics. If a prior summary is given, merge "
            "the new exchanges into it. 2-4 sentences, no preamble."
        )
        messages = [
            {"role": "system", "content": "You compress conversations into durable memory notes."},
            {"role": "user", "content": f"{instructions}\n\n{prior}New exchanges:\n{convo}"},
        ]
        try:
            resp = await self._chat_completion(messages, with_tools=False)
            return (resp.get("message", {}).get("content", "") or "").strip()
        except Exception as e:
            log.warning(f"[compact] summarize failed: {e}")
            return ""

    def _on_vllm(self) -> bool:
        return self.llm_backend == "vllm" and self.vllm is not None

    def _router_name(self) -> str:
        return f"vllm/{self.vllm.model}" if self._on_vllm() else self.router_model

    async def _route_decision(self, user_text: str) -> str:
        """Ask the small router model which engine should handle this command.

        Returns "ollama" for simple commands (light/switch on-off, single
        sensor read) or "openclaw" for everything else. Self-contained,
        tool-free, tiny context. Any error or unexpected output → "openclaw"
        so we never silently lose the agent's capability.
        """
        payload = {
            "model": self.router_model,
            "messages": [
                {"role": "system", "content": ROUTER_SYSTEM_PROMPT},
                {"role": "user", "content": user_text},
            ],
            "stream": False,
            "keep_alive": -1,
            # Disable the model's chain-of-thought: thinking-capable models
            # (e.g. gemma4:e2b) otherwise burn the tiny num_predict budget on
            # reasoning tokens and return empty content. We just want the label.
            "think": False,
            "options": {"temperature": 0, "num_predict": 16, "num_ctx": 2048},
        }
        try:
            if self._on_vllm():
                # On vLLM there is no small router model: the served model
                # decides (thinking off, a handful of tokens).
                resp, _usage = await self.vllm.chat(
                    payload["messages"], None, max_tokens=16, temperature=0)
                out = (resp.get("message", {}).get("content") or "").strip().lower()
            else:
                resp = await self._http.post(
                    f"{self.ollama_host}/api/chat",
                    json=payload,
                )
                resp.raise_for_status()
                out = (resp.json().get("message", {}).get("content") or "").strip().lower()
        except Exception as e:
            log.warning(f"[router] decision failed ({e}) → openclaw")
            return "openclaw"
        return "ollama" if ("ollama" in out or "simple" in out) else "openclaw"

    async def _chat_completion(
        self,
        messages: list[dict],
        model_override: str | None = None,
        with_tools: bool = True,
    ) -> dict:
        """Call Ollama chat API with tool definitions.

        `model_override` is used for one-shot fallback retries when the
        primary model collapses (see `_is_model_collapsed`). When set, it
        replaces `self.ollama_model` for this single call ONLY — the
        instance attribute is untouched so subsequent rounds/turns go
        back to the primary.
        """
        # Cloud override transport: tool-loop calls go to the cloud provider.
        # Utility calls (with_tools=False — e.g. history compaction) stay on
        # local Ollama so background work never burns cloud tokens, and
        # `_force_local_turn` routes the per-turn failure fallback locally.
        # Exceptions propagate (no fake-response swallow like the Ollama path)
        # so on_silence can retry the turn on Ollama.
        cloud = self._cloud()
        if cloud is not None and with_tools and not self._force_local_turn:
            cloud_client, cloud_model = cloud
            t0 = time.monotonic()
            response = await cloud_client.chat(
                cloud_model,
                messages,
                None if demo_mode() else (self.mcp.tools_for_llm or None),
                temperature=0.7,
                # Reasoning models (gpt-5 family) spend completion budget on
                # hidden reasoning tokens — the local num_predict (512) leaves
                # zero room for the visible answer. Give cloud real headroom;
                # replies stay short via the system prompt.
                max_tokens=max(4096, self.num_predict),
            )
            wall = time.monotonic() - t0
            self._last_ollama_metrics = {
                "model": cloud_model,
                "gen_n": 0, "gen_tps": 0.0, "prompt_tps": 0.0,
            }
            log.info(f"[cloud] {cloud_model} wall={wall:.2f}s msgs={len(messages)}")
            return response

        # vLLM backend (local, OpenAI-compatible). model_override is an Ollama
        # model (the collapse fallback), so that retry stays on Ollama.
        if self.llm_backend == "vllm" and self.vllm is not None and not model_override:
            tools = None if demo_mode() else (self.mcp.tools_for_llm if with_tools else None)
            t0 = time.monotonic()
            try:
                response, usage = await self.vllm.chat(
                    messages, tools or None, max_tokens=self.num_predict, temperature=0.7)
            except Exception as e:
                log.error(f"[vllm] {self.vllm.model} failed after {time.monotonic() - t0:.2f}s "
                          f"({type(e).__name__}: {e}); falling back to Ollama for this call")
            else:
                wall = time.monotonic() - t0
                gen_n = int(usage.get("completion_tokens") or 0)
                prompt_n = int(usage.get("prompt_tokens") or 0)
                self._last_ollama_metrics = {
                    "model": f"vllm/{self.vllm.model}", "wall_s": wall,
                    "prompt_n": prompt_n, "gen_n": gen_n,
                    "gen_tps": (gen_n / wall) if wall else 0.0, "prompt_tps": 0.0,
                }
                log.info(f"[vllm] {self.vllm.model} wall={wall:.2f}s prompt={prompt_n}t "
                         f"gen={gen_n}t msgs={len(messages)}")
                return response

        active_model = (model_override or self.ollama_model)
        payload = {
            "model": active_model,
            "messages": messages,
            "stream": False,
            "keep_alive": -1,
            "options": {
                "temperature": 0.7,
                "num_predict": self.num_predict,
                "num_ctx": self.num_ctx,
            },
        }

        # Include tools if available (skipped for utility calls like
        # summarization that must produce plain text, never a tool call).
        tools = None if demo_mode() else (self.mcp.tools_for_llm if with_tools else None)
        if tools:
            payload["tools"] = tools
            log.debug(f"Sending {len(tools)} tools to Ollama")

        t0 = time.monotonic()
        try:
            resp = await self._http.post(
                f"{self.ollama_host}/api/chat",
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            log.error(f"Ollama error after {time.monotonic() - t0:.2f}s: {e}")
            return {"message": {"content": "I'm having trouble thinking right now. Could you try again?"}}

        # Wall clock from our side, plus Ollama's own breakdown if present.
        # Ollama returns durations in nanoseconds; we convert to seconds and
        # surface a tokens/sec figure so it's easy to spot a slow GPU vs slow
        # network/HTTP.
        wall = time.monotonic() - t0
        load_s = data.get("load_duration", 0) / 1e9
        prompt_n = data.get("prompt_eval_count", 0)
        prompt_s = data.get("prompt_eval_duration", 0) / 1e9
        gen_n = data.get("eval_count", 0)
        gen_s = data.get("eval_duration", 0) / 1e9
        prompt_tps = (prompt_n / prompt_s) if prompt_s else 0
        gen_tps = (gen_n / gen_s) if gen_s else 0
        msg_count = len(messages)
        # Rough char count of the inbound context for sizing intuition.
        ctx_chars = sum(
            len(m.get("content") or "")
            + sum(len(str(tc)) for tc in (m.get("tool_calls") or []))
            for m in messages
        )
        log.info(
            f"[ollama] {active_model} wall={wall:.2f}s "
            f"load={load_s:.2f}s "
            f"prompt={prompt_n}t/{prompt_s:.2f}s ({prompt_tps:.0f} t/s) "
            f"gen={gen_n}t/{gen_s:.2f}s ({gen_tps:.0f} t/s) "
            f"msgs={msg_count} ctx≈{ctx_chars}c"
        )
        self._last_ollama_metrics = {
            "model": active_model,
            "wall_s": wall,
            "load_s": load_s,
            "prompt_n": prompt_n,
            "prompt_s": prompt_s,
            "gen_n": gen_n,
            "gen_s": gen_s,
            "prompt_tps": prompt_tps,
            "gen_tps": gen_tps,
        }
        return data

    def _is_model_collapsed(self, response: dict) -> bool:
        """Heuristic: did the model burn its generation budget on nothing?

        Three signals must all hold:
          - text is empty (or pure whitespace)
          - no tool calls were emitted
          - eval_count from Ollama is at the num_predict cap (>=95 %)

        Signal #3 is what distinguishes a *collapsed* model from one
        that thoughtfully decided to say nothing — a healthy "I have
        nothing more" stops well before the cap. Ollama not returning
        eval_count yields 0, which fails the ratio check, so we never
        false-positive in that case.
        """
        if not isinstance(response, dict):
            return False
        msg = response.get("message") or {}
        text = (msg.get("content") or "").strip()
        if text:
            return False
        if msg.get("tool_calls"):
            return False
        gen_n = (self._last_ollama_metrics or {}).get("gen_n", 0)
        try:
            cap = int(self.num_predict)
        except (TypeError, ValueError):
            return False
        if cap <= 0:
            return False
        return gen_n >= int(cap * 0.95)
