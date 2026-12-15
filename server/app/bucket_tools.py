"""The bucket list as agent tools (voice, the apps' chat, the web chat, MCP).

In a web chat turn every bucket tool also puts the bucket list card into the
reply (one card per turn, the items this turn touched highlighted).
"""
from __future__ import annotations

import logging

from .bucket_list import card, format_list, spoken_list
from .people import owner, viewer

log = logging.getLogger("hal.bucket")


def register(tools, state, show_targets) -> None:
    """`show_targets(msg) -> where` routes a show/hide message like the notes view."""

    def store():
        return getattr(state, "bucket", None)

    def who() -> str:
        people = getattr(state, "people", None)
        if people is not None and owner():
            return people.name(owner()) or "Someone"
        if getattr(state, "webchat_sink", None) is not None:
            return "Web chat"
        conv = getattr(state, "conversation", None)
        origin = getattr(conv, "_turn_origin", None) if conv is not None else None
        pairing = getattr(state, "pairing", None)
        if origin and pairing is not None:
            name = pairing.device_name(origin)
            if name:
                return name
        if isinstance(origin, str) and origin.startswith("phone:"):
            return f"Phone {origin.split(':', 1)[1]}"
        return "Hub"

    def to_chat(touched: str | None = None) -> None:
        sink = getattr(state, "webchat_sink", None)
        b = store()
        if sink is None or b is None:
            return
        old = [c for c in sink.extra_cards if c.get("domain") == "bucket"]
        prev = old[0].get("touched", []) if old else []
        sink.extra_cards = [c for c in sink.extra_cards if c.get("domain") != "bucket"]
        sink.add_card(card(b.snapshot(viewer()), prev + ([touched] if touched else [])))

    def pick(args: dict):
        """(item, error text) from args.id or args.item (words)."""
        b = store()
        key = str(args.get("id") or args.get("item") or "").strip()
        if not key:
            return None, "Say which bucket list item."
        found = b.find(key, viewer())
        if not found:
            return None, f"Nothing on the bucket list matches '{key}'."
        if len(found) > 1:
            names = "; ".join(f"{i['title']} (id {i['id']})" for i in found[:6])
            return None, f"More than one item matches '{key}': {names}. Ask which one, then use its id."
        return found[0], ""

    NOT_READY = "The bucket list isn't available right now."

    async def add(args: dict) -> str:
        from .bucket_media import attach_existing, attach_link
        from .link_preview import Blocked, find_url
        b = store()
        if b is None:
            return NOT_READY
        text = " ".join(str(args.get("text") or "").split())
        url = str(args.get("url") or "").strip() or find_url(text)
        if url and text == url:
            text = ""
        sink = getattr(state, "webchat_sink", None)
        media = list(getattr(sink, "user_media", []) or []) if (sink is not None and args.get("attach")) else []
        try:
            item = await b.add(text, added_by=who(), shared=bool(url or media),
                               owner=owner(), private=bool(args.get("private")))
        except ValueError as e:
            return str(e)
        notes = []
        if url:
            try:
                await attach_link(b, item["id"], url, wait=True)
                notes.append("the link")
            except Blocked as e:
                notes.append(f"(the link couldn't be added: {e})")
        n_media = 0
        for path, kind in media[:10]:
            try:
                if await attach_existing(b, item["id"], path, kind):
                    n_media += 1
            except Exception as e:
                log.info(f"[bucket] chat media not attached: {e}")
        if n_media:
            notes.append(f"{n_media} photo/video{'s' if n_media != 1 else ''} from the chat")
        item = b.get(item["id"]) or item
        to_chat(item["id"])
        n = len(b.items("open", viewer()))
        with_ = f" with {' and '.join(notes)}" if notes else ""
        mine = " (private: only they will see it)" if item.get("private") else ""
        return (f"Added to the bucket list{with_}{mine}: \"{item['title']}\" (id {item['id']}). "
                f"{n} open item{'s' if n != 1 else ''} now; it gets sorted into a category "
                f"in the morning tidy-up.")

    async def list_(args: dict) -> str:
        b = store()
        if b is None:
            return NOT_READY
        to_chat()
        snap = b.snapshot(viewer())
        cat = str(args.get("category") or "").strip().lower()
        if cat:
            snap = dict(snap, items=[i for i in snap["items"] if (i["category"] or "").lower() == cat])
        if args.get("spoken"):          # the guard answering for the model
            return spoken_list(snap, chat=getattr(state, "webchat_sink", None) is not None)
        text = format_list(snap, include_done=bool(args.get("include_done")))
        if getattr(state, "webchat_sink", None) is not None:
            text += "\n(The bucket list card is now in the chat above your answer: keep the answer short.)"
        return text

    async def update(args: dict) -> str:
        b = store()
        if b is None:
            return NOT_READY
        item, err = pick(args)
        if item is None:
            return err
        fields = {}
        if args.get("done") is not None:
            fields["status"] = "done" if args.get("done") else "open"
        for k in ("title", "category", "details"):
            if args.get(k) is not None:
                fields[k] = args[k]
        if args.get("priority") is not None:
            fields["priority"] = {"soon": 1, "normal": 2, "someday": 3}.get(str(args["priority"]), None)
        if args.get("private") is not None:
            fields["private"] = bool(args["private"])
        if not fields:
            return "Nothing to change: give done, title, category, details, priority or private."
        try:
            new = await b.update(item["id"], person=viewer(), **fields)
        except PermissionError as e:
            return str(e)
        if new is None:
            return "That item isn't available."
        to_chat(item["id"])
        if fields.get("status") == "done":
            return f"Ticked off: \"{new['title']}\". Well done!"
        if fields.get("status") == "open":
            return f"\"{new['title']}\" is back on the list."
        if "private" in fields and len(fields) == 1:
            return (f"\"{new['title']}\" is now private." if new.get("private")
                    else f"\"{new['title']}\" is now shared with the household.")
        return f"Updated \"{new['title']}\"."

    async def remove(args: dict) -> str:
        b = store()
        if b is None:
            return NOT_READY
        item, err = pick(args)
        if item is None:
            return err
        await b.remove(item["id"], person=viewer())
        to_chat()
        return f"Removed \"{item['title']}\" from the bucket list."

    async def show(args: dict) -> str:
        b = store()
        if b is None:
            return NOT_READY
        if getattr(state, "webchat_sink", None) is not None:
            to_chat()
            return ("The bucket list card is now in the chat above your answer. "
                    "Introduce it in a sentence; don't list the items.")
        where = await show_targets({"type": "show_bucket_list", "duration_s": 45})
        return f"Bucket list shown on the {where}."

    async def hide(_args: dict) -> str:
        await show_targets({"type": "hide_bucket_list"})
        return "Bucket list hidden."

    async def organize(_args: dict) -> str:
        from .bucket_list import model_caller
        b = store()
        if b is None:
            return NOT_READY
        gate = getattr(state, "bucket_gate", None)
        if gate is not None and not gate.allow():
            return "It was tidied a moment ago."
        try:
            report = await b.organize(model_caller(state))
        except Exception as e:
            log.warning(f"[bucket] organize (tool) failed: {e}")
            return "Couldn't tidy up the bucket list right now."
        to_chat()
        msg = f"Tidied the bucket list: {report['organized']} items sorted"
        if report.get("merged"):
            msg += f", {report['merged']} duplicate{'s' if report['merged'] != 1 else ''} merged"
        note = b.summary_for(viewer())
        return msg + (f". {note}" if note else ".")

    ITEM = {"type": "string", "description": "Which item: its id (from list_bucket_list) or a few of its words"}
    tools.register(
        "add_to_bucket_list",
        "Add something to the household's bucket list (everyday to-dos like errands, chores "
        "and calls, and things to do, see, learn or try one day). Use for 'add X to my bucket "
        "list', 'put X on the bucket list', 'one day I want to X, remember that'. Pass the item in the user's words; the morning tidy-up sorts it. "
        "A link the user gives goes in url; in the web chat, set attach=true when they sent a "
        "photo or video for it ('add this to my bucket list').",
        {"type": "object", "properties": {
            "text": {"type": "string", "description": "The wish, e.g. 'see the northern lights' (may be empty when a link is given)"},
            "url": {"type": "string", "description": "A link to keep with it (a place, recipe, event, video …)"},
            "private": {"type": "boolean", "description": "Only when the user asks to keep it to themselves ('just for me', 'private', 'secret'); shared with the household otherwise"},
            "attach": {"type": "boolean", "description": "Web chat: attach the photos/videos the user sent with this message"}}},
        add)
    tools.register(
        "list_bucket_list",
        "Read the bucket list (open items by category, with this morning's note). Use to answer "
        "questions about it: 'what's on my bucket list', 'what travel things are on it', 'pick one "
        "for this weekend'. To put it on a screen use show_bucket_list.",
        {"type": "object", "properties": {
            "category": {"type": "string", "description": "Only this category (e.g. Travel)"},
            "include_done": {"type": "boolean", "description": "Also list items already done"}}},
        list_)
    tools.register(
        "update_bucket_item",
        "Change a bucket list item: tick it off as done (done=true), put it back (done=false), "
        "rename it, move it to another category, add details, or set its priority. Use for 'I did "
        "X, tick it off', 'cross off the Japan one', 'make the cooking class a priority'.",
        {"type": "object", "properties": {
            "item": ITEM, "id": {"type": "string", "description": "The item id, when known"},
            "done": {"type": "boolean"}, "title": {"type": "string"},
            "category": {"type": "string"}, "details": {"type": "string"},
            "priority": {"type": "string", "enum": ["soon", "normal", "someday"]},
            "private": {"type": "boolean", "description": "true = only the user sees it; false = share it with the household"}}},
        update)
    tools.register(
        "remove_from_bucket_list",
        "Delete an item from the bucket list (only when the user asks to remove it; to mark it "
        "done use update_bucket_item with done=true).",
        {"type": "object", "properties": {"item": ITEM, "id": {"type": "string"}}},
        remove)
    tools.register(
        "show_bucket_list",
        "Show the bucket list on screen (the hub, the phone the user asked from, or the web "
        "chat). Use for 'show my bucket list', 'open the bucket list'.",
        {"type": "object", "properties": {}},
        show)
    tools.register(
        "hide_bucket_list",
        "Close the bucket list view. Use for 'hide / close the bucket list'.",
        {"type": "object", "properties": {}},
        hide)
    tools.register(
        "organize_bucket_list",
        "Tidy up the bucket list now (it also happens every morning): sort into categories, "
        "clean up the wording, merge duplicates, set priorities. Only when the user asks.",
        {"type": "object", "properties": {}},
        organize)
