"""Local or cloud, said out loud.

Each turn runs either on the local model (vLLM) or on the cloud model chosen in
HA's "Cloud Model" select. The device settings decide by default (the global
"Cloud Override" switch, a PAL Round's "first N turns in the cloud"). The user
can also say it:

  for one question — a lead-in or a tail:
      "cloud, what's the best way to descale a kettle"
      "ask the cloud how far away is Saturn"
      "how far away is Saturn? Ask the cloud."
      "local: turn off the kitchen lights" / "locally, ..." / "ask the local model ..."

  for the rest of the conversation (until 5 quiet minutes, per device):
      "switch to the cloud" / "use the cloud from now on" / "cloud mode"
      "switch to local" / "go back to local" / "local mode"

A spoken choice beats the device settings. parse() is pure; StickyChoices keeps
the per-device conversation choice.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

CLOUD = "cloud"
LOCAL = "local"
CONVERSATION_GAP_S = 300.0

_CLOUD_WORD = r"(?:the\s+)?cloud"
_LOCAL_WORD = r"(?:local(?:ly)?|on[\s-]device|offline|(?:the\s+)?local\s+model)"
_SEP = r"\s*[,:;.!?-]?\s*"
_FILLER = r"(?:(?:hey|ok(?:ay)?|please)\s*,?\s+)?"

# Whole-utterance commands that change the mode for the conversation.
_STICKY = [
    (CLOUD, re.compile(
        rf"^{_FILLER}(?:(?:switch|go|change|move|swap)\s+(?:over\s+|back\s+)?to\s+{_CLOUD_WORD}"
        rf"(?:\s+mode)?|use\s+{_CLOUD_WORD}\s+from\s+now\s+on|{_CLOUD_WORD}\s+mode(?:\s+on)?)"
        rf"(?:\s+(?:please|now))?\s*[.!]?$", re.I)),
    (LOCAL, re.compile(
        rf"^{_FILLER}(?:(?:switch|go|change|move|swap)\s+(?:over\s+|back\s+)?to\s+{_LOCAL_WORD}"
        rf"(?:\s+mode)?|use\s+{_LOCAL_WORD}\s+from\s+now\s+on|(?:local|cloud)\s+mode\s+off|"
        rf"local\s+mode(?:\s+on)?|stay\s+local)(?:\s+(?:please|now))?\s*[.!]?$", re.I)),
]

# One-turn lead-ins and tails. A bare "cloud" / "local" lead needs a pause
# mark after it ("cloud, ..."), so "local news today" stays a question; the
# verb forms ("ask the cloud ...") don't.
_PAUSE = r"\s*[,:;.!?-]\s*"
_LEAD = [
    (CLOUD, re.compile(
        rf"^{_FILLER}(?:(?:ask|use|try|using)\s+{_CLOUD_WORD}(?:\s+to\b)?{_SEP}"
        rf"|cloud{_PAUSE})(?P<rest>\S.*)$", re.I)),
    (LOCAL, re.compile(
        rf"^{_FILLER}(?:(?:ask|use|try|using)\s+(?:the\s+)?local\s+model(?:\s+to\b)?{_SEP}"
        rf"|{_LOCAL_WORD}{_PAUSE})(?P<rest>\S.*)$", re.I)),
]
_TAIL = [
    (CLOUD, re.compile(
        rf"^(?P<rest>.*\S){_PAUSE}(?:(?:ask|use|using)\s+{_CLOUD_WORD})(?:\s+please)?\s*[.!?]?$", re.I)),
    (LOCAL, re.compile(
        rf"^(?P<rest>.*\S){_PAUSE}(?:(?:ask|use|using)\s+(?:the\s+)?local\s+model)(?:\s+please)?\s*[.!?]?$", re.I)),
]


@dataclass(frozen=True)
class Choice:
    mode: str | None        # CLOUD | LOCAL | None (no spoken choice)
    sticky: bool            # a mode command for the conversation (no question)
    text: str               # the question with the cue removed


def parse(text: str) -> Choice:
    t = (text or "").strip()
    for mode, rx in _STICKY:
        if rx.match(t):
            return Choice(mode, True, "")
    for mode, rx in _LEAD:
        m = rx.match(t)
        if m and len(m.group("rest").split()) >= 2:
            return Choice(mode, False, _tidy(m.group("rest")))
    for mode, rx in _TAIL:
        m = rx.match(t)
        if m and len(m.group("rest").split()) >= 2:
            return Choice(mode, False, _tidy(m.group("rest")))
    return Choice(None, False, t)


def _tidy(s: str) -> str:
    s = s.strip().strip(",;:-").strip()
    return s[:1].upper() + s[1:] if s else s


class StickyChoices:
    """The spoken mode per device, kept until CONVERSATION_GAP_S without a turn
    from that device (or until changed)."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._by_dev: dict[str, tuple[str, float]] = {}

    def set(self, device: str, mode: str) -> None:
        self._by_dev[device] = (mode, self._clock())

    def get(self, device: str) -> str | None:
        """The mode for this device's turn now (and keep it alive), or None."""
        v = self._by_dev.get(device)
        if v is None:
            return None
        mode, last = v
        now = self._clock()
        if now - last > CONVERSATION_GAP_S:
            del self._by_dev[device]
            return None
        self._by_dev[device] = (mode, now)
        return mode

    def clear(self, device: str) -> None:
        self._by_dev.pop(device, None)


def confirmation(mode: str, cloud_ready: bool) -> str:
    if mode == CLOUD:
        return ("Okay, I'll use the cloud model for this conversation."
                if cloud_ready else
                "There's no cloud model set up, so I'll stay local.")
    return "Okay, staying local for this conversation."
