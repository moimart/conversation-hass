"""Catch an agent turn that says it changed something without doing it.

The local model sometimes answers "turn on the office lights" with "The
lights are on" in half a second without calling a single tool. PAL can see
that: every tool the agent uses goes through PAL's agent MCP server
(agent_mcp.py records each call). So after a turn that asked for a change,
answered as if it was done, and called no tool, PAL asks once more with a
plain note; if the model still claims it without acting, PAL says nothing
was changed instead of passing the claim on.
"""
from __future__ import annotations

import logging
import re
import time
from collections import deque

log = logging.getLogger("hal.action_check")

# monotonic times of the agent's tool calls (agent_mcp.call_tool records them)
TOOL_CALLS: deque[float] = deque(maxlen=512)


def record_tool_call() -> None:
    TOOL_CALLS.append(time.monotonic())


def tools_called_between(t0: float, t1: float) -> int:
    return sum(1 for t in TOOL_CALLS if t0 <= t <= t1)


# ---- does the message ask for a change? -------------------------------------------

_QUESTION = re.compile(
    r"^\s*(what|why|how|when|where|who|which|whose|is|are|was|were|do|does|did|"
    r"should|tell me|explain|remind me how)\b", re.I)
_VERB = re.compile(
    r"\b(turn|switch|flip|toggle|dim|brighten|lock|unlock|open|close|shut|pause|resume|"
    r"mute|unmute|arm|disarm|activate|deactivate|set|raise|lower|increase|decrease|"
    r"start|stop|play|skip|heat|cool|tick|cross|mark|add|remove|delete|rename)\b", re.I)
_ON_OFF = re.compile(r"\b(get|put|turn|switch|back|leave|make|keep)\b[^.?!]{0,40}\b(on|off|up|down)\b", re.I)
# "they are not (off)", "still on", "nothing happened" right after a request
_NOT_DONE = re.compile(
    r"\b(not|isn'?t|aren'?t|didn'?t|did not|still|nothing happened|no change|doesn'?t work)\b", re.I)


def asks_for_action(text: str, previous: str = "") -> bool:
    """A request to change something in the house (not a question about it).
    A short "they're still on" after such a request counts too."""
    t = (text or "").strip()
    if not t:
        return False
    if not _QUESTION.search(t) and (_VERB.search(t) or _ON_OFF.search(t)):
        return True
    return bool(previous and len(t) <= 60 and _NOT_DONE.search(t)
                and asks_for_action(previous))


# ---- does the reply say it's done? -------------------------------------------------

_CLAIM = re.compile(
    r"\b(done|all set|"
    r"(is|are|'re|'s)\s+(now\s+)?(on|off|open|closed|locked|unlocked|playing|paused|set|up|down|dark|lit)|"
    r"(on|off) now|now (on|off)|"
    r"turned|switched|dimmed|brightened|locked|unlocked|opened|closed|started|stopped|"
    r"paused|resumed|muted|unmuted|armed|disarmed|activated|deactivated|"
    r"i'?ve|i have|i'?ll leave|ticked|crossed|marked|added|removed|deleted|renamed)\b", re.I)


def claims_done(reply: str) -> bool:
    return bool(_CLAIM.search(reply or ""))


RETRY_NOTE = (
    "[system note for the assistant: this is a request to change something. You "
    "answered without calling any tool, so nothing changed. Do it now with the "
    "right tool (for the house: find the entity with a search tool if needed, then "
    "call the service; for the bucket list: its own tools) and answer only from the "
    "tool results. If the tools can't do it, or you need "
    "to ask which device, say so. Never say something is done unless a tool did it.]")

NOT_DONE_REPLY = "Sorry, I didn't actually manage to do that, so nothing was changed. Please try asking again."


def _with_note(messages: list[dict]) -> list[dict]:
    out = list(messages)
    last = dict(out[-1])
    content = last.get("content")
    if isinstance(content, list):
        content = list(content)
        content.append({"type": "text", "text": RETRY_NOTE})
    else:
        content = f"{content or ''}\n\n{RETRY_NOTE}"
    last["content"] = content
    out[-1] = last
    return out


async def chat_checked(client, messages: list[dict], model: str, text: str,
                       previous: str = "", **kw):
    """client.chat(), plus the check above. Returns the reply object (its text
    replaced when the model kept claiming an action it never took)."""
    t0 = time.monotonic()
    reply = await client.chat(messages, model, **kw)
    if not asks_for_action(text, previous):
        return reply
    if tools_called_between(t0, time.monotonic()) or not claims_done(reply.text):
        return reply
    log.warning(f"[action-check] {model} claimed an action without calling a tool; asking again")
    t1 = time.monotonic()
    again = await client.chat(_with_note(messages), model, **kw)
    if tools_called_between(t1, time.monotonic()) or not claims_done(again.text):
        return again
    log.warning(f"[action-check] {model} claimed it again without a tool; telling the user")
    again.text = NOT_DONE_REPLY
    return again
