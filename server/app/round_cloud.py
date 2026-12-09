"""PAL Round cloud turns: a Round's first turns of a conversation go to the
cloud model even while the global "Cloud Override" switch is OFF.

Per-Round setting `cloud_turns` on its pairing entry (set from the phone app):
    -1  always cloud
     0  never (follows the global switch like every other device)
     N  the first N turns of each conversation, then local
Absent = DEFAULT_TURNS. A conversation ends after CONVERSATION_GAP_S without
a turn from that Round; the count then starts again.

The cloud model is the one chosen in HA's "Cloud Model" select; with none
chosen, or no provider configured, the Round stays local. The global switch
ON still sends every turn (Rounds included) to the cloud.
"""

from __future__ import annotations

import logging
import os
import time

log = logging.getLogger("hal.round_cloud")

DEFAULT_TURNS = 5
MAX_TURNS = 50
ALWAYS = -1
CONVERSATION_GAP_S = 300.0
SETTING = "cloud_turns"


def clean_turns(raw) -> int:
    """Validate the app's value: -1 (always), 0 (off) or 1..MAX_TURNS."""
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError("cloud_turns must be a whole number")
    if raw < ALWAYS or raw > MAX_TURNS:
        raise ValueError(f"cloud_turns must be -1 (always), 0 (off) or 1..{MAX_TURNS}")
    return raw


def turns_setting(pairing, token) -> int:
    get = getattr(pairing, "device_setting", None)
    v = get(token, SETTING) if get is not None else None
    try:
        return clean_turns(v)
    except ValueError:
        return DEFAULT_TURNS


class TurnBudget:
    """Counts each Round's turns per conversation."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._seen: dict[str, tuple[int, float]] = {}   # token → (turns, last turn)

    def take(self, token: str, limit: int) -> bool:
        """Record a turn; True if it may use the cloud."""
        now = self._clock()
        n, last = self._seen.get(token, (0, 0.0))
        if now - last > CONVERSATION_GAP_S:
            n = 0
        self._seen[token] = (n + 1, now)
        if limit == ALWAYS:
            return True
        return n < limit

    def used(self, token: str) -> int:
        n, last = self._seen.get(token, (0, 0.0))
        return n if self._clock() - last <= CONVERSATION_GAP_S else 0


def _is_round(pairing, token) -> bool:
    from .routes_device import _is_round as is_round
    try:
        return is_round(pairing, token)
    except Exception:
        return False


def _client(state):
    if state.cloud_llm_client is None:
        from .cloud_llm import CloudLLMClient, DEFAULT_PROVIDERS_PATH, ProviderRegistry
        reg = ProviderRegistry(os.environ.get("CLOUD_PROVIDERS_PATH", DEFAULT_PROVIDERS_PATH))
        if not reg.providers():
            return None
        state.cloud_llm_client = CloudLLMClient(reg)
    return state.cloud_llm_client


def cloud_for_turn(state, token) -> tuple[object, str] | None:
    """(client, model) when this turn from `token` should go to the cloud
    under the Round budget, else None. Called once per turn."""
    pairing = getattr(state, "pairing", None)
    model = getattr(state, "cloud_llm_model", "") or ""
    if not token or pairing is None or not _is_round(pairing, token):
        return None
    limit = turns_setting(pairing, token)
    if limit == 0 or not model:
        return None
    budget = getattr(state, "round_cloud_budget", None)
    if budget is None:
        budget = state.round_cloud_budget = TurnBudget()
    if not budget.take(token, limit):
        log.info(f"{pairing.device_name(token)!r}: cloud turns used up ({limit}), local")
        return None
    try:
        client = _client(state)
    except Exception as e:
        log.warning(f"cloud client unavailable: {type(e).__name__}")
        return None
    if client is None:
        return None
    log.info(f"{pairing.device_name(token)!r}: cloud turn {budget.used(token)}"
             f"/{'∞' if limit == ALWAYS else limit} ({model})")
    return client, model


def cloud_any(state) -> tuple[object, str] | None:
    """(client, model) for the chosen cloud model, ignoring every budget — for
    a spoken "ask the cloud". None when no model is chosen or no provider is
    configured."""
    model = getattr(state, "cloud_llm_model", "") or ""
    if not model:
        return None
    try:
        client = _client(state)
    except Exception as e:
        log.warning(f"cloud client unavailable: {type(e).__name__}")
        return None
    return (client, model) if client is not None else None
