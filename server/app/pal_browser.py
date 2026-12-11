"""PAL's own browser (the pal-browser container: Chromium + Playwright MCP).

PAL relays it like the settings page's MCP servers (ext_mcp / agent_mcp), as
the built-in server "pal_browser", with house rules on top:

* **Who**: only the web chat and the PAL app on a paired phone (a "full"
  token). Not voices at home, not house phones, not watches: the browser acts
  as the user on the sites it is signed in to.
* **No passwords through the model**: logins, 2FA and captchas are done by
  the user in the live view (web chat → Browser); the tool descriptions say
  so and the risky Playwright tools (run JavaScript, upload files) are gone.
* **Confirm consequential actions**: a click (or a submit) whose target looks
  like buying, paying, sending, posting, deleting, booking… is refused until
  the user's NEXT message says yes; then the same action goes through.
* **Signed-in sites**: the settings page lists the sites with cookies in the
  browser profile and can forget one (Chrome DevTools Protocol on :9223).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import socket
import time

log = logging.getLogger("hal.browser")

# not "browser": Hermes names a toolset after each MCP server, and its own
# (disabled) browser toolset is called "browser"
NAME = "pal_browser"
# Playwright MCP tools PAL never offers: arbitrary JavaScript, files from the container.
EXCLUDED = ("browser_evaluate", "browser_run_code_unsafe", "browser_file_upload", "browser_drop",
            "browser_install")

LOGIN_NOTE = (
    "This is PAL's own browser; it stays signed in to sites the user signed in to. "
    "Never type passwords, one-time codes or card numbers and never solve captchas: "
    "when a site asks the user to sign in or verify, stop and tell the user to open "
    "the Browser live view (the Browser button in the web chat) and do it there, then "
    "continue when they say it's done. Buying, paying, sending, posting, deleting or "
    "booking needs the user's yes first: describe exactly what will happen and ask.")


# Playwright names its tools browser_*; Hermes keeps those names for its own
# (disabled) browser toolset and drops them, so PAL offers them as page_*.
def agent_name(tool: str) -> str:
    return "page_" + tool[len("browser_"):] if tool.startswith("browser_") else tool


def tool_name(agent: str) -> str:
    return "browser_" + agent[len("page_"):] if agent.startswith("page_") else agent


def url() -> str:
    return os.environ.get("PAL_BROWSER_URL", "").strip()


def enabled() -> bool:
    return bool(url())


def spec() -> dict | None:
    if not enabled():
        return None
    return {"name": NAME, "url": url(), "transport": "http", "headers": {}, "enabled": True,
            "include": [], "exclude": [agent_name(n) for n in EXCLUDED]}


# ---- who may use it -----------------------------------------------------------------

def refusal(state) -> str | None:
    """None when this turn may use the browser, else why not."""
    if getattr(state, "webchat_sink", None) is not None:
        return None
    conv = getattr(state, "conversation", None)
    origin = getattr(conv, "_turn_origin", None) if conv is not None else None
    pairing = getattr(state, "pairing", None)
    if origin and pairing is not None and pairing.token_scope(origin) == "full":
        return None
    return ("PAL's browser can only be used from the web chat or the PAL app on a paired "
            "phone, not by voice at home or from a house phone or watch. Tell the user that.")


# ---- confirmations ------------------------------------------------------------------------

_CONSEQUENTIAL = re.compile(
    r"\b(buy|purchase|order|checkout|check out|pay|payment|place order|book|booking|reserve|"
    r"send|post|publish|tweet|reply|comment|submit|delete|remove|cancel|unsubscribe|confirm|"
    r"transfer|donate|subscribe|sign up|register|accept|agree|save changes|apply|share|invite|"
    r"follow|add to cart|add to basket|kaufen|bestellen|zahlen|bezahlen|senden|absenden|"
    r"löschen|bestätigen|buchen|kündigen)\b", re.I)
_YES = re.compile(r"^\W*(yes|yeah|yep|yup|sure|ok|okay|do it|go ahead|go on|confirm(ed)?|"
                  r"please do|proceed|ja|jawohl|si|sí|oui|affirmative|correct)\b", re.I)
PENDING_TTL_S = 600


def consequential(name: str, args: dict) -> str | None:
    """What a tool call would do, when it looks consequential; else None."""
    args = args or {}
    if name == "browser_click":
        what = str(args.get("element") or "")
        return f"click “{what}”" if _CONSEQUENTIAL.search(what) else None
    if name in ("browser_type", "browser_fill_form") and args.get("submit"):
        what = str(args.get("element") or "the form")
        return f"submit “{what}”"
    if name == "browser_press_key" and str(args.get("key", "")).lower() == "enter":
        return None          # a search box: the page itself decides (clicks are the gate)
    if name == "browser_select_option":
        what = str(args.get("element") or "")
        return f"choose “{', '.join(map(str, args.get('values') or []))}” in “{what}”" \
            if _CONSEQUENTIAL.search(what) else None
    return None


def _turn(state) -> tuple[str, str]:
    """(an id for the current turn, the user's message in it)."""
    sink = getattr(state, "webchat_sink", None)
    if sink is not None:
        msgs = [m for m in getattr(sink.thread, "messages", []) if m.get("role") == "user"]
        last = msgs[-1] if msgs else {}
        return f"web:{last.get('seq', 0)}", str(last.get("text") or "")
    conv = getattr(state, "conversation", None)
    hist = [m for m in (getattr(conv, "history", None) or []) if m.get("role") == "user"]
    text = hist[-1].get("content") if hist else ""
    if isinstance(text, list):
        text = " ".join(p.get("text", "") for p in text if isinstance(p, dict))
    return f"app:{getattr(conv, '_turn_origin', '')}:{len(hist)}", str(text or "")


class Confirmations:
    def __init__(self, clock=time.time):
        self.pending: dict[str, dict] = {}
        self.clock = clock

    @staticmethod
    def key(name: str, what: str) -> str:
        return hashlib.sha256(f"{name}\0{what}".encode()).hexdigest()[:24]

    def check(self, state, name: str, args: dict) -> str | None:
        """None = go ahead; else the message for the model (asked, not done)."""
        what = consequential(name, args)
        if what is None:
            return None
        now = self.clock()
        self.pending = {k: v for k, v in self.pending.items() if now - v["at"] < PENDING_TTL_S}
        k = self.key(name, what)
        turn, text = _turn(state)
        p = self.pending.get(k)
        if p is not None and p["turn"] != turn and _YES.search(text or ""):
            self.pending.pop(k, None)
            log.info(f"[browser] confirmed by the user: {what}")
            return None
        if p is None or p["turn"] != turn:
            self.pending[k] = {"turn": turn, "at": now, "what": what}
        return (f"NOT DONE: this would {what}. Ask the user to confirm exactly that "
                f"(say what will happen). Only after they answer yes in their next message, "
                f"call {name} again with the same element.")


# ---- signed-in sites (CDP) ---------------------------------------------------------------

def _cdp_base() -> str | None:
    m = re.match(r"^https?://([^/:]+)", url())
    if not m:
        return None
    host = m.group(1)
    try:
        ip = socket.gethostbyname(host)      # Chrome only answers Host: <ip> / localhost
    except OSError:
        return None
    return f"{ip}:{os.environ.get('PAL_BROWSER_CDP_PORT', '9223')}"


async def _cdp(method: str, params: dict | None = None) -> dict:
    import httpx
    import websockets
    base = _cdp_base()
    if base is None:
        raise RuntimeError("browser not configured")
    async with httpx.AsyncClient(timeout=5) as c:
        info = (await c.get(f"http://{base}/json/version")).json()
    ws_url = re.sub(r"^ws://[^/]+", f"ws://{base}", info["webSocketDebuggerUrl"])
    async with websockets.connect(ws_url, max_size=32 << 20, open_timeout=5) as ws:
        await ws.send(json.dumps({"id": 1, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(await ws.recv())
            if msg.get("id") == 1:
                if "error" in msg:
                    raise RuntimeError(msg["error"].get("message", "CDP error"))
                return msg.get("result") or {}


def site_of(domain: str) -> str:
    d = (domain or "").lstrip(".").lower()
    parts = d.split(".")
    # good enough for grouping: example.co.uk / example.com.au keep three labels
    if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "net", "ac", "gov") and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def group_sites(cookies: list[dict], now: float | None = None) -> list[dict]:
    """[{site, cookies, expires}] from CDP cookies (pure)."""
    now = time.time() if now is None else now
    sites: dict[str, dict] = {}
    for c in cookies:
        s = site_of(c.get("domain", ""))
        if not s:
            continue
        e = sites.setdefault(s, {"site": s, "cookies": 0, "expires": 0})
        e["cookies"] += 1
        exp = c.get("expires") or 0
        if exp > now:
            e["expires"] = max(e["expires"], int(exp))
    return sorted(sites.values(), key=lambda e: e["site"])


async def signed_in_sites() -> list[dict]:
    r = await _cdp("Storage.getCookies")
    return group_sites(r.get("cookies") or [])


async def forget(site: str) -> int:
    """Delete the cookies of one site (and its subdomains). Returns how many."""
    r = await _cdp("Storage.getCookies")
    expired = [{"name": c["name"], "value": "", "domain": c["domain"], "path": c.get("path", "/"),
                "secure": bool(c.get("secure")), "httpOnly": bool(c.get("httpOnly")), "expires": 1}
               for c in r.get("cookies") or [] if site_of(c.get("domain", "")) == site]
    if expired:     # the browser-level target has no Network domain: expire them instead
        await _cdp("Storage.setCookies", {"cookies": expired})
    hosts = {site} | {c["domain"].lstrip(".") for c in expired}
    for h in hosts:
        for scheme in ("https", "http"):
            try:
                await _cdp("Storage.clearDataForOrigin", {"origin": f"{scheme}://{h}", "storageTypes": "all"})
            except Exception as e:
                log.debug(f"[browser] clear {scheme}://{h}: {e}")
    log.info(f"[browser] forgot {site} ({len(expired)} cookies)")
    return len(expired)
