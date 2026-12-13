"""MCP server exposing HAL's tools to external MCP clients.

Mounted on the main FastAPI app at /mcp as a Starlette sub-application
using the Streamable HTTP transport. External MCP clients connect to
http://<hal>:8765/mcp to discover and call tools natively.
"""

from __future__ import annotations

import base64
import logging
from typing import TYPE_CHECKING

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

if TYPE_CHECKING:
    from .main import AppState

log = logging.getLogger("hal.mcp_server")


def build_mcp_server(state: "AppState", *, allow: set[str] | None = None,
                     on_call=None, **settings) -> FastMCP:
    """Create the MCP server with HAL's tools registered via decorators.

    The LAN server (`/mcp/sse`) gets every tool. The remote, OAuth-gated
    server (oauth_mcp.py) passes `allow` — every tool not in it is REMOVED
    (not hidden), so it can neither be listed nor called — plus `on_call`
    (audit hook: name, args) and FastMCP `settings` (streamable HTTP)."""
    mcp = FastMCP(
        "PAL Voice Assistant",
        instructions=(
            "PAL is a voice assistant kiosk with a display (the orb). "
            "Use these tools to control volume, mute, display power, "
            "show images/videos/cameras on the orb, open the photo frame "
            "or calendar, and speak text aloud. When you execute an action, "
            "always respond with a brief spoken confirmation."
        ),
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False,
        ),
        **settings,
    )

    async def _call(name: str, args: dict) -> str:
        if on_call is not None:
            on_call(name, args)
        if state.local_tools and name in state.local_tools.tool_names:
            return await state.local_tools.call_tool(name, args)
        return f"Tool {name} not available"

    @mcp.tool(name="set_volume", description="Set the kiosk speaker volume. Use 'direction' (up/down) and optional 'step' (0.0-1.0, default 0.1).")
    async def set_volume(direction: str, step: float = 0.1) -> str:
        return await _call("audio_set_volume", {"direction": direction, "step": step})

    @mcp.tool(name="adjust_volume", description="Adjust volume to a specific level (0.0-1.0).")
    async def adjust_volume(level: float) -> str:
        return await _call("audio_adjust_volume", {"level": level})

    @mcp.tool(name="toggle_mute", description="Toggle the microphone mute on the kiosk.")
    async def toggle_mute() -> str:
        return await _call("audio_toggle_mute", {})

    @mcp.tool(name="set_theme", description="Switch the kiosk UI theme. Pass a theme name.")
    async def set_theme(name: str) -> str:
        return await _call("ui_set_theme", {"name": name})

    @mcp.tool(name="get_theme", description="Get the current kiosk UI theme name.")
    async def get_theme() -> str:
        return await _call("ui_get_theme", {})

    @mcp.tool(name="speak_verbatim", description="Make HAL speak text exactly as given through the kiosk speaker. Bypasses the LLM.")
    async def speak_verbatim(text: str) -> str:
        return await _call("speak_verbatim", {"text": text})

    @mcp.tool(name="show_camera", description="Show a camera to the user ON THE ORB (kiosk + paired phones): fetches the latest snapshot AND displays it. This is THE tool for any 'show me the <camera>' request. Do NOT use ha_get_camera_image (or any raw image-fetch tool) to display a camera — those return raw image bytes that CANNOT be shown to the user and bloat your context; show_camera does the fetch internally.")
    async def show_camera(entity_id: str, duration_s: int = 150) -> str:
        return await _call("show_camera", {"entity_id": entity_id, "duration_s": duration_s})

    @mcp.tool(name="stream_camera", description="Open a live WebRTC stream from a HA camera entity on the kiosk orb.")
    async def stream_camera(entity_id: str, duration_s: int = 300) -> str:
        return await _call("stream_camera", {"entity_id": entity_id, "duration_s": duration_s})

    @mcp.tool(name="stream_rtsp", description="Stream an RTSP URL on the kiosk orb via go2rtc.")
    async def stream_rtsp(rtsp_url: str, duration_s: int = 300) -> str:
        return await _call("stream_rtsp", {"rtsp_url": rtsp_url, "duration_s": duration_s})

    @mcp.tool(name="show_image", description="Show an image (by URL) on the kiosk orb.")
    async def show_image(url: str, duration_s: int = 60) -> str:
        from .media import _push_image_payload
        try:
            return await _push_image_payload(state, url, default_duration=duration_s)
        except Exception as e:
            return f"Error: {e}"

    @mcp.tool(name="play_video", description="Play a video URL (MP4/WebM/HLS) on the kiosk orb.")
    async def play_video(url: str, duration_s: int = 300, loop: bool = False, muted: bool = False) -> str:
        return await _call("play_video", {"url": url, "duration_s": duration_s, "loop": loop, "muted": muted})

    @mcp.tool(name="stop_streaming", description="Stop any active video/camera stream on the kiosk orb.")
    async def stop_streaming() -> str:
        return await _call("stop_streaming", {})

    @mcp.tool(name="show_calendar", description="Pop up a calendar overlay on the kiosk. Views: month, week, day.")
    async def show_calendar(view: str = "month", calendar_name: str = "", anchor_date: str = "") -> str:
        return await _call("show_calendar", {"view": view, "calendar_name": calendar_name, "anchor_date": anchor_date})

    @mcp.tool(name="hide_calendar", description="Dismiss the calendar overlay.")
    async def hide_calendar() -> str:
        return await _call("hide_calendar", {})

    @mcp.tool(name="show_conversation_log", description="Open the full-screen conversation log view (the persistent history of requests, answers, and announcements) on the kiosk display.")
    async def show_conversation_log() -> str:
        return await _call("show_conversation_log", {})

    @mcp.tool(name="hide_conversation_log", description="Dismiss the conversation log view.")
    async def hide_conversation_log() -> str:
        return await _call("hide_conversation_log", {})

    @mcp.tool(name="show_notes", description="Open the full-screen voice notes view (the timestamped list of transcribed voice notes recorded on the user's devices) on the kiosk display.")
    async def show_notes() -> str:
        return await _call("show_notes", {})

    @mcp.tool(name="hide_notes", description="Dismiss the voice notes view.")
    async def hide_notes() -> str:
        return await _call("hide_notes", {})

    @mcp.tool(name="list_notes", description=(
        "List the user's voice notes (transcribed recordings from PAL's phones and devices), "
        "newest first. Returns one line per note: '#<id> [<YYYY-MM-DD HH:MM>, <device>] <text>'. "
        "`query` = optional case-insensitive substring filter on the text; `limit` = max notes "
        "(default 20, max 100). Use get_note for one note and delete_note to remove one."))
    async def list_notes(limit: int = 20, query: str = "") -> str:
        return await _call("list_notes", {"limit": limit, "query": query})

    @mcp.tool(name="get_note", description="Get one voice note by its numeric id (from list_notes): timestamp, recording device, duration and full text.")
    async def get_note(id: int) -> str:
        return await _call("get_note", {"id": id})

    @mcp.tool(name="delete_note", description="Permanently delete one voice note by its numeric id (from list_notes). Only when explicitly asked.")
    async def delete_note(id: int) -> str:
        return await _call("delete_note", {"id": id})

    @mcp.tool(name="list_bucket_list", description=(
        "Read the household bucket list (things to do, see, learn or try one day): open items "
        "by category with ids, details and this morning's note. category filters; "
        "include_done also lists finished ones."))
    async def list_bucket_list(category: str = "", include_done: bool = False) -> str:
        return await _call("list_bucket_list", {"category": category, "include_done": include_done})

    @mcp.tool(name="add_to_bucket_list", description="Add a wish to the bucket list, in the user's words (the morning tidy-up categorizes it). url: a link to keep with it (PAL fetches its title and preview); text may then be empty.")
    async def add_to_bucket_list(text: str = "", url: str = "", private: bool = False) -> str:
        return await _call("add_to_bucket_list", {"text": text, "url": url, "private": private})

    @mcp.tool(name="update_bucket_item", description=(
        "Change a bucket list item by id or a few of its words: done=true ticks it off "
        "(false puts it back), or set title / category / details / priority (soon|normal|someday)."))
    async def update_bucket_item(item: str, done: bool | None = None, title: str | None = None,
                                 category: str | None = None, details: str | None = None,
                                 priority: str | None = None, private: bool | None = None) -> str:
        return await _call("update_bucket_item", {"item": item, "done": done, "title": title,
                                                  "category": category, "details": details,
                                                  "priority": priority, "private": private})

    @mcp.tool(name="remove_from_bucket_list", description="Delete a bucket list item (id or words). Only when explicitly asked; to finish one use update_bucket_item done=true.")
    async def remove_from_bucket_list(item: str) -> str:
        return await _call("remove_from_bucket_list", {"item": item})

    @mcp.tool(name="show_bucket_list", description="Show the bucket list on the hub screen.")
    async def show_bucket_list() -> str:
        return await _call("show_bucket_list", {})

    @mcp.tool(name="hide_bucket_list", description="Close the bucket list view on the hub.")
    async def hide_bucket_list() -> str:
        return await _call("hide_bucket_list", {})

    @mcp.tool(name="organize_bucket_list", description="Tidy up the bucket list now with PAL's model (categories, clean titles, duplicates merged, priorities). Also runs every morning.")
    async def organize_bucket_list() -> str:
        return await _call("organize_bucket_list", {})

    @mcp.tool(name="start_timer", description="Start a countdown timer (kitchen-timer style). Pass duration_s as total seconds (e.g. '5 minutes' -> 300). Auto-named Timer 1, Timer 2, ...; every device announces when it finishes.")
    async def start_timer(duration_s: int) -> str:
        return await _call("start_timer", {"duration_s": duration_s})

    @mcp.tool(name="cancel_timer", description="Cancel a running timer by name ('Timer 2') or number ('2'); empty name cancels all timers.")
    async def cancel_timer(name: str = "") -> str:
        return await _call("cancel_timer", {"name": name})

    @mcp.tool(name="list_timers", description="List active timers and how much time each has left.")
    async def list_timers() -> str:
        return await _call("list_timers", {})

    @mcp.tool(name="pair_phone", description="Start pairing the PAL companion phone app: generates a one-time 6-digit code, shows it full-screen on the kiosk, and returns it so you can read it aloud digit by digit. Use for 'pair my phone', 'pair the app', 'connect my phone', 'set up the mobile app'. Never invent a code — call this tool to get the real one.")
    async def pair_phone() -> str:
        return await _call("pair_phone", {})

    @mcp.tool(name="show_photo_frame", description="Open the photo frame on the kiosk (full-screen ambient image with clock).")
    async def show_photo_frame(entity_id: str = "") -> str:
        return await _call("show_photo_frame", {"entity_id": entity_id})

    @mcp.tool(name="hide_photo_frame", description="Dismiss the photo frame.")
    async def hide_photo_frame() -> str:
        return await _call("hide_photo_frame", {})

    @mcp.tool(name="set_display_power", description="Turn the kiosk display on or off (real DPMS). State: 'on' or 'off'.")
    async def set_display_power(state_val: str) -> str:
        return await _call("set_display_power", {"state": state_val})

    @mcp.tool(name="set_photo_frame_idle_minutes", description="Set minutes of inactivity before auto-activating the photo frame. 0 disables.")
    async def set_photo_frame_idle_minutes(minutes: int) -> str:
        return await _call("set_photo_frame_idle_minutes", {"minutes": minutes})

    @mcp.tool(name="get_sun_times", description="Get sunrise/sunset times from Home Assistant.")
    async def get_sun_times() -> str:
        return await _call("get_sun_times", {})

    @mcp.tool(name="show_qr_code", description="Display a QR code on the kiosk orb for a URL or text.")
    async def show_qr_code(data: str, duration_s: int = 30) -> str:
        from .qr_code import generate_qr_png
        from .media import _dispatch_show_image
        qr_bytes = generate_qr_png(data)
        if not qr_bytes:
            return "QR generation failed"
        b64 = base64.b64encode(qr_bytes).decode("ascii")
        ok = await _dispatch_show_image(state, b64, "image/png", duration_s, entity_id="qr-code")
        return "QR code displayed" if ok else "Kiosk not connected"

    # --- custom orbs (shared library: hub + every satellite) -------------------
    # Media = an http(s) URL or a file name in the orb inbox
    # (server/runtime/orbs_inbox/ on the AI-server host).
    @mcp.tool(name="create_orb", description=(
        "Add a custom orb (or replace media of an existing one, matched by name) to the "
        "shared orb library every device can show. Each media argument is an http(s) URL "
        "or a file name in the orb inbox (server/runtime/orbs_inbox/ on the AI server); "
        "videos become 480x480 H.264 loops (max 20 s), images 720x720 JPEG. idle is "
        "required for a new orb; listening/processing/speaking are optional. "
        "select=true also makes it the orb shown everywhere."))
    async def create_orb(name: str, idle: str = "", listening: str = "", processing: str = "",
                         speaking: str = "", select: bool = False) -> str:
        from .orbs import OrbError
        from .routes_orbs import import_orb
        try:
            orb = await import_orb(state, name, {"idle": idle, "listening": listening,
                                                 "processing": processing, "speaking": speaking},
                                   select=select)
        except OrbError as e:
            return f"Orb import failed: {e}"
        return (f"Orb '{orb['name']}' ({orb['id']}) has media for: {', '.join(orb['states'])}"
                + ("; now selected everywhere" if select else ""))

    @mcp.tool(name="list_orbs", description="List the custom orbs in the shared library and which one is selected.")
    async def list_orbs() -> str:
        from .routes_orbs import orb_store
        orbs = orb_store(state).list()
        sel = getattr(state, "current_orb", None) or "default"
        lines = [f"- {o['name']} ({o['id']}): {', '.join(sorted(o.get('media', {})))}" for o in orbs]
        return f"Selected: {sel}\n" + ("\n".join(lines) if lines else "(no custom orbs)")

    @mcp.tool(name="select_orb", description="Show an orb everywhere (hub + satellites that follow the hub). Pass its name, or 'default' for the theme's orb.")
    async def select_orb(name: str) -> str:
        from .routes_orbs import apply_orb, orb_store
        orb_id = orb_store(state).id_for_name(name)
        if orb_id is None:
            return f"No orb called '{name}'"
        msg = await apply_orb(state, orb_id)
        return f"Orb set to {msg['name']}"

    @mcp.tool(name="delete_orb", description="Delete a custom orb from the shared library by name.")
    async def delete_orb(name: str) -> str:
        from .orbs import DEFAULT_ID
        from .routes_orbs import apply_orb, orb_store, refresh_orb_options
        store = orb_store(state)
        orb_id = store.id_for_name(name)
        if orb_id in (None, DEFAULT_ID) or not store.delete(orb_id):
            return f"No custom orb called '{name}'"
        await refresh_orb_options(state)
        if getattr(state, "current_orb", None) == orb_id:
            await apply_orb(state, DEFAULT_ID)
        return f"Deleted orb {name}"

    # --- PAL Round control collections ---------------------------------------
    @mcp.tool(name="list_round_collections", description="List the PAL Rounds, what each shows, and the user's named collections of device controls (made in the PAL app).")
    async def list_round_collections() -> str:
        return await _call("list_round_collections", {})

    @mcp.tool(name="show_round_collection", description="Switch PAL Round(s) to one of the user's named control collections (e.g. 'Gym'). Optional `round` = part of a Round's name; omit for every Round.")
    async def show_round_collection(collection: str, round: str = "") -> str:
        return await _call("show_round_collection", {"collection": collection, "round": round})

    log.info(f"MCP server built with {len(mcp._tool_manager._tools)} tools")
    if allow is not None:
        for t in [t.name for t in mcp._tool_manager.list_tools()]:
            if t not in allow:
                mcp.remove_tool(t)
        missing = allow - {t.name for t in mcp._tool_manager.list_tools()}
        if missing:
            log.warning(f"mcp allowlist names unknown tools: {sorted(missing)}")
    return mcp
