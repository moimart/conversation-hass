"""Optional tools that call an HTTPS webhook (off unless configured).

Defined in runtime/webhook_tools.json (private, not in the repo):

    {"tools": [{
        "name": "lookup_thing",              # tool name the agent sees
        "description": "What it does …",     # what the agent is told
        "url": "https://…",                  # POSTed {<field>: <text>}
        "key": "…",                          # sent in <header>
        "header": "x-api-key",               # default x-api-key
        "field": "prompt",                   # default prompt
        "param_description": "…",            # description of the text argument
        "trusted_only": true,                # web chat / paired phone turns only (default true)
        "timeout": 110                       # seconds (default 110, max 300)
    }]}

The answer may be JSON {ok, reply, error} or plain text. The file is read
when PAL's tools are registered (boot).
"""
from __future__ import annotations

import json
import logging
import os
import re

log = logging.getLogger("hal.webhook_tools")

NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
HEADER_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
MAX_TEXT = 20000


def path() -> str:
    from .hermes_agent import runtime_dir
    return os.path.join(runtime_dir(), "webhook_tools.json")


def clean(raw: dict) -> dict | None:
    """One validated tool definition, or None (pure)."""
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or "")
    url = str(raw.get("url") or "")
    key = str(raw.get("key") or "")
    header = str(raw.get("header") or "x-api-key")
    field = str(raw.get("field") or "prompt")
    if not NAME_RE.match(name) or not url.startswith("https://") or not key \
            or not HEADER_RE.match(header) or not re.match(r"^[a-z_]{1,32}$", field):
        return None
    try:
        timeout = max(5, min(300, int(raw.get("timeout") or 110)))
    except (TypeError, ValueError):
        timeout = 110
    return {"name": name, "description": str(raw.get("description") or "")[:2000] or name,
            "url": url, "key": key, "header": header, "field": field,
            "param_description": str(raw.get("param_description") or "The request, self-contained.")[:500],
            "trusted_only": raw.get("trusted_only", True) is not False, "timeout": timeout}


def load(p: str | None = None) -> list[dict]:
    try:
        with open(p or path()) as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except Exception as e:
        log.warning(f"webhook_tools.json unreadable: {e}")
        return []
    out, seen = [], set()
    for raw in data.get("tools", []) if isinstance(data, dict) else []:
        t = clean(raw)
        if t is None:
            log.warning("webhook_tools.json: skipping an invalid tool")
        elif t["name"] not in seen:
            seen.add(t["name"])
            out.append(t)
    return out


def refusal(state) -> str | None:
    from .pal_browser import refusal as trusted_refusal
    if trusted_refusal(state) is None:
        return None
    return ("This only works from the web chat or the PAL app on a paired phone, not by "
            "voice at home or from a house phone or watch. Tell the user that.")


async def call(state, tool: dict, text: str, client=None) -> str:
    if tool["trusted_only"]:
        why = refusal(state)
        if why:
            return why
    text = (text or "").strip()
    if not text:
        return "Nothing to send."
    if len(text) > MAX_TEXT:
        return f"That's too long ({len(text)} characters; at most {MAX_TEXT})."
    import httpx
    log.info(f"[webhook-tool] {tool['name']}: {len(text)} chars")
    body, headers = {tool["field"]: text}, {tool["header"]: tool["key"]}
    try:
        if client is None:
            async with httpx.AsyncClient(timeout=tool["timeout"]) as c:
                r = await c.post(tool["url"], json=body, headers=headers)
        else:
            r = await client.post(tool["url"], json=body, headers=headers)
    except httpx.TimeoutException:
        return "No answer in time; the work may still finish on the other side."
    except Exception as e:
        log.warning(f"[webhook-tool] {tool['name']} unreachable: {e}")
        return "Couldn't reach it right now."
    if r.status_code in (401, 403):
        return "The endpoint refused PAL's key."
    if r.status_code >= 500:
        return "The endpoint failed or timed out; the work may still finish on the other side."
    try:
        data = r.json()
    except Exception:
        return (r.text or "").strip()[:8000] or "No answer."
    if isinstance(data, dict) and ("ok" in data or "reply" in data):
        if data.get("ok", True):
            return str(data.get("reply") or "").strip() or "Done, with nothing to report."
        return f"It failed: {str(data.get('error') or 'unknown error')[:500]}"
    return json.dumps(data)[:8000]


def register(tools, state) -> int:
    """Register every configured webhook tool on PAL's local tools."""
    n = 0
    for t in load():
        async def handler(args: dict, _t=t) -> str:
            return await call(state, _t, args.get("text") or args.get(_t["field"]) or "")
        tools.register(t["name"], t["description"],
                       {"type": "object",
                        "properties": {"text": {"type": "string", "description": t["param_description"]}},
                        "required": ["text"]},
                       handler)
        n += 1
    return n
