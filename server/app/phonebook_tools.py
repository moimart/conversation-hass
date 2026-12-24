"""The house phonebook as agent tools, and putting a phone call through."""
from __future__ import annotations

import logging

from .phonebook import PhonebookError, check_number, spoken

log = logging.getLogger("hal.phonebook")


def put_through(state, o: str, target: str) -> str:
    """Forward the live phone call from origin `o` to `target` (a phonebook
    name or an extension). Returns the line to say; the forward is armed only
    when it starts with "Putting you through"."""
    from .phone import PHONE_PREFIX, active_call, request_forward
    call = active_call(o)
    if call is None:
        return "The call has already ended."
    if not call.call_id:
        return ("The phone system doesn't support putting calls through yet "
                "(its dialplan must pass the call id).")
    target = (target or "").strip()
    if not target:
        return "Who should I put you through to?"
    b = getattr(state, "phonebook", None)
    name = ""
    entries = b.find(target) if b is not None else []
    if len(entries) == 1:
        name, number = entries[0]["name"], entries[0]["number"]
    elif len(entries) > 1:
        return ("More than one phone matches: "
                + ", ".join(e["name"] for e in entries) + ". Ask which one.")
    else:
        try:
            number = check_number(target)
        except PhonebookError as err:
            if any(c.isdigit() for c in target):
                return str(err)
            return (f"I don't know the '{target}' phone yet. Ask for its extension, "
                    "save it with phonebook_save, then put the call through.")
    if number == o[len(PHONE_PREFIX):]:
        return "That's the phone you're calling from."
    request_forward(call, number)
    log.info(f"[phonebook] {o} → forward to {number} ({name or 'by number'})")
    return f"Putting you through to {name or spoken(number)}."


def register(tools, state) -> None:
    def book():
        return getattr(state, "phonebook", None)

    def origin() -> str | None:
        conv = getattr(state, "conversation", None)
        return getattr(conv, "_turn_origin", None) if conv is not None else None

    def who() -> str:
        from .people import owner
        from .phone import is_phone_origin, phone_label
        people = getattr(state, "people", None)
        if people is not None and owner():
            return people.name(owner()) or ""
        o = origin()
        if is_phone_origin(o):
            return phone_label(o)
        if getattr(state, "webchat_sink", None) is not None:
            return "Web chat"
        pairing = getattr(state, "pairing", None)
        if o and pairing is not None:
            return pairing.device_name(o) or ""
        return "Hub"

    NOT_READY = "The phonebook isn't available right now."
    PHONE_ONLY = ("The phonebook is only used on phone calls to PAL: call PAL from a "
                  "house phone to teach it or to be put through.")

    def on_call() -> bool:
        """The phonebook is for phone calls only (not the hub, apps or web chat)."""
        from .phone import active_call, is_phone_origin
        o = origin()
        return (getattr(state, "webchat_sink", None) is None and is_phone_origin(o)
                and active_call(o) is not None)

    def describe(e: dict) -> str:
        s = f"{e['name']}: {e['number']}"
        if e.get("aliases"):
            s += f" (also called {', '.join(e['aliases'])})"
        if e.get("note"):
            s += f". {e['note']}"
        return s

    async def save(args: dict) -> str:
        b = book()
        if b is None:
            return NOT_READY
        if not on_call():
            return PHONE_ONLY
        from .phone import PHONE_PREFIX
        number = args.get("number")
        if not str(number or "").strip() and args.get("this_phone"):
            number = origin()[len(PHONE_PREFIX):]
        aliases = args.get("aliases")
        if isinstance(aliases, str):
            aliases = [aliases]
        try:
            e, what = b.save(args.get("name"), number,
                             aliases=aliases if isinstance(aliases, list) else None,
                             note=args.get("note"), by=who())
        except PhonebookError as err:
            return str(err)
        if what == "alias":
            return f"Saved: {e['number']} is now also called {args.get('name')}."
        if what == "added":
            return f"Saved {e['name']} as {spoken(e['number'])} in the phonebook."
        return f"Updated {e['name']}: {spoken(e['number'])}."

    async def lookup(args: dict) -> str:
        b = book()
        if b is None:
            return NOT_READY
        if not on_call():
            return PHONE_ONLY
        q = str(args.get("query") or "").strip()
        entries = b.find(q) if q else b.all()
        if not entries:
            return (f"No '{q}' in the phonebook." if q else
                    "The phonebook is empty: tell me which phone has which extension.")
        return "Phonebook: " + "; ".join(describe(e) for e in entries)

    async def remove(args: dict) -> str:
        b = book()
        if b is None:
            return NOT_READY
        if not on_call():
            return PHONE_ONLY
        try:
            e = b.remove(str(args.get("name") or ""))
        except PhonebookError as err:
            return str(err)
        return f"Removed {e['name']} ({e['number']}) from the phonebook."

    async def forward(args: dict) -> str:
        from .phone import is_phone_origin
        o = origin()
        if getattr(state, "webchat_sink", None) is not None or not is_phone_origin(o):
            return ("Putting a call through only works during a phone call to PAL. "
                    "From here, use an intercom call instead.")
        return put_through(state, o, str(args.get("to") or ""))

    tools.register(
        "phonebook_save",
        "Phone calls to PAL only. Save a phone in the phonebook, or correct one: a name and its number: a house "
        "extension ('the kitchen phone is 102') or an outside number, with its area or country code "
        "('Grandma is 030 1234567', '+49 …'). Use whenever someone tells you a phone's or a person's "
        "number, or, on a phone call, says "
        "which phone they're calling from ('I'm on the bedroom phone': this_phone=true). Saving "
        "a new name for a number that's already there adds it as another name.",
        {"type": "object", "properties": {
            "name": {"type": "string", "description": "What the phone is called, e.g. 'Kitchen' or 'Mama's phone'"},
            "number": {"type": "string", "description": "Its extension, e.g. '102', or an outside number, e.g. '0049 30 1234567' (leave empty with this_phone)"},
            "this_phone": {"type": "boolean", "description": "On a phone call: the phone the caller is using"},
            "aliases": {"type": "array", "items": {"type": "string"}, "description": "Other names for it"},
            "note": {"type": "string", "description": "Anything worth remembering about it (where it is, whose it is)"}},
         "required": ["name"]},
        save)
    tools.register(
        "phonebook_lookup",
        "Phone calls to PAL only. Read the phonebook (the house's phones and their extensions, and outside numbers by name). Leave query "
        "empty for all of it; to put a call through use forward_call.",
        {"type": "object", "properties": {
            "query": {"type": "string", "description": "A name or a number"}}},
        lookup)
    tools.register(
        "phonebook_remove",
        "Phone calls to PAL only. Delete a phone from the house phonebook (only when asked to).",
        {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
        remove)
    tools.register(
        "forward_call",
        "During a phone call to PAL: put the caller through to another phone in the house or to "
        "an outside number ('put me through to the kitchen', 'call Grandma for me', 'connect me to "
        "103'). By phonebook name, extension or outside number. The call is handed over right after your reply, so answer in one "
        "short line (e.g. 'Putting you through to the kitchen.').",
        {"type": "object", "properties": {
            "to": {"type": "string", "description": "The phone: a phonebook name, an extension or an outside number"}},
         "required": ["to"]},
        forward)
