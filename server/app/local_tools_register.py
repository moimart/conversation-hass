"""LocalToolsClient construction — all the in-process MCP tool registrations.

Extracted from main.py. ``build_local_tools(state)`` builds and returns the
``LocalToolsClient`` populated with HAL's in-process tools: theme picker,
volume / mute, sun times, verbatim speech, camera / image / video / RTSP,
calendar overlay, photo frame, display power, and the idle-minutes setter.

Cross-references to main.py helpers (apply_theme, _push_to_rpi,
_fetch_ha_image_entity, _stop_active_stream/_video, _ensure_go2rtc,
_VALID_CAL_VIEWS, _show_calendar, _hide_calendar, _set_display, broadcast_to_ui,
_theme_names) are imported *lazily inside* ``build_local_tools`` to avoid the
circular import that would otherwise happen (main.py imports this module).
Dispatchers and image push live in ``.media``.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import time
import uuid

from .local_tools import LocalToolsClient

log = logging.getLogger("hal.local_tools_register")


def build_local_tools(state) -> LocalToolsClient:
    """Construct the LocalToolsClient with all tools wired to AppState."""
    # Late imports — these would deadlock at module top because main.py
    # imports this module during its own load. By the time build_local_tools
    # is called (from the lifespan), main.py is fully defined.
    from .main import (
        _VALID_CAL_VIEWS,
        _ensure_go2rtc,
        _fetch_ha_image_entity,
        _hide_calendar,
        _push_to_rpi,
        _set_display,
        _show_calendar,
        _stop_active_stream,
        _stop_active_video,
        _theme_names,
        apply_theme,
        broadcast_to_ui,
    )
    from .media import (
        _dispatch_play_video,
        _dispatch_show_image,
        _push_image_payload,
    )

    tools = LocalToolsClient()

    async def set_theme(args: dict) -> str:
        name = (args.get("name") or "").lower().strip()
        valid = _theme_names(state)
        if name not in valid:
            return f"Invalid theme '{name}'. Valid: {', '.join(valid)}"
        ok = await apply_theme(state, name)
        return f"Theme set to {name}" if ok else "Failed to apply theme"

    tools.register(
        "ui_set_theme",
        "Change the HAL web UI theme. Use 'dark' at night/dusk, 'birch' or 'japandi' for light rooms during the day, 'odyssey' for a sterile white look.",
        {
            "type": "object",
            "properties": {
                "name": {"type": "string", "enum": _theme_names(state), "description": "Theme name"},
            },
            "required": ["name"],
        },
        set_theme,
    )

    async def get_current_theme(_args: dict) -> str:
        return f"Current theme: {state.current_theme}"

    tools.register(
        "ui_get_theme",
        "Get the currently active HAL UI theme.",
        {"type": "object", "properties": {}},
        get_current_theme,
    )

    async def set_volume(args: dict) -> str:
        try:
            level = float(args.get("level", 0.7))
        except (TypeError, ValueError):
            return "Volume level must be a number between 0 and 1"
        level = max(0.0, min(1.0, level))
        ok = await _push_to_rpi(state, {"type": "volume", "level": level})
        return f"Volume set to {level:.0%}" if ok else "RPi not connected"

    tools.register(
        "audio_set_volume",
        "Set the speaker volume on the Raspberry Pi (0.0 = silent, 1.0 = max).",
        {
            "type": "object",
            "properties": {
                "level": {"type": "number", "minimum": 0, "maximum": 1, "description": "Volume level"},
            },
            "required": ["level"],
        },
        set_volume,
    )

    async def adjust_volume(args: dict) -> str:
        direction = (args.get("direction") or "").lower()
        if direction not in ("up", "down"):
            return "direction must be 'up' or 'down'"
        try:
            step = float(args.get("step", 0.1))
        except (TypeError, ValueError):
            step = 0.1
        if direction == "down":
            step = -abs(step)
        else:
            step = abs(step)
        ok = await _push_to_rpi(state, {"type": "volume_adjust", "step": step})
        return f"Volume {direction} by {abs(step):.0%}" if ok else "RPi not connected"

    tools.register(
        "audio_adjust_volume",
        "Adjust the speaker volume up or down by a small step (default 10%).",
        {
            "type": "object",
            "properties": {
                "direction": {"type": "string", "enum": ["up", "down"]},
                "step": {"type": "number", "default": 0.1},
            },
            "required": ["direction"],
        },
        adjust_volume,
    )

    async def mute(_args: dict) -> str:
        ok = await _push_to_rpi(state, {"type": "mute_toggle"})
        return "Mic mute toggled" if ok else "RPi not connected"

    tools.register(
        "audio_toggle_mute",
        "Toggle the microphone mute on the Raspberry Pi.",
        {"type": "object", "properties": {}},
        mute,
    )

    async def get_sun_times(_args: dict) -> str:
        """Query Home Assistant's sun.sun entity for sunrise/sunset/dusk."""
        # Find an MCP server that has ha_get_state
        if not state.mcp_client or "ha_get_state" not in state.mcp_client.tool_names:
            return "Home Assistant integration not available"
        result = await state.mcp_client.call_tool("ha_get_state", {"entity_id": "sun.sun"})
        return result

    tools.register(
        "get_sun_times",
        "Get sunrise, sunset, dusk and dawn times from Home Assistant for the current location.",
        {"type": "object", "properties": {}},
        get_sun_times,
    )

    async def speak_verbatim(args: dict) -> str:
        """Speak the given text out loud through the RPi, exactly as written.

        Bypasses the natural-language reply: synthesizes TTS for the
        provided text and pushes it directly to the RPi audio websocket.
        Sets a flag so the LLM's final text response does not get spoken
        again (avoids double audio).
        """
        text = (args.get("text") or "").strip()
        if not text:
            return "Cannot speak empty text"

        # Reaches paired apps that are closed (household-wide proactive
        # announcement), regardless of kiosk/TTS availability.
        from .main import push_announcement
        await push_announcement(state, text)

        if not state.tts_engine:
            return "TTS engine not available"

        ws = state.audio_websocket
        if not ws:
            return "RPi not connected — cannot play audio"

        # Synthesize the verbatim text
        try:
            audio_bytes = await state.tts_engine.synthesize(text)
        except Exception as e:
            return f"TTS synthesis failed: {e}"

        if not audio_bytes:
            return "TTS produced no audio"

        # Send the verbatim text to UI clients as the response
        msg = {"type": "response", "text": text}
        try:
            await ws.send_json(msg)
        except Exception:
            pass
        await broadcast_to_ui(state, msg)
        # Force-speak also reaches satellites: show the text + play HAL's voice
        # on each connected phone (household-wide proactive announcement).
        from .main import speak_to_satellites
        await speak_to_satellites(state, text, audio_bytes)
        if state.mqtt_bridge:
            await state.mqtt_bridge.publish_last_response(text)
        if state.conversation_event_logger:
            await state.conversation_event_logger(
                "announcement", text, source="voice-tool",
                meta={"via": "speak_verbatim"},
            )

        # Push audio to RPi using the same protocol as on_response
        try:
            await ws.send_json({"type": "tts_start", "size": len(audio_bytes)})
            if state.pipeline:
                state.pipeline.set_ai_speaking(True)
            chunk_size = 8192
            for i in range(0, len(audio_bytes), chunk_size):
                await ws.send_bytes(audio_bytes[i : i + chunk_size])
            await ws.send_json({"type": "tts_end"})
        except Exception as e:
            if state.pipeline:
                state.pipeline.set_ai_speaking(False)
            return f"Failed to send audio: {e}"

        # Suppress the final TTS so the LLM's wrap-up doesn't get spoken too
        if state.conversation:
            state.conversation._suppress_final_tts = True

        return f"Spoke verbatim: {text[:80]}"

    tools.register(
        "speak_verbatim",
        "Speak text out loud through HAL's speaker, exactly as written. Use this when the user asks to 'say X out loud', 'repeat X', 'speak X exactly', or any request that needs the precise wording vocalized. After calling this, your text response will NOT be spoken (only the verbatim text is heard), so keep your text reply minimal — the user has already heard the words.",
        {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "The exact text to speak out loud"},
            },
            "required": ["text"],
        },
        speak_verbatim,
    )

    async def show_camera(args: dict) -> str:
        entity_id = (args.get("entity_id") or "").strip()
        if not (entity_id.startswith("camera.") or entity_id.startswith("image.")):
            return "entity_id must be a camera.* or image.* entity"
        try:
            duration_s = int(args.get("duration_s", 150))
        except (TypeError, ValueError):
            duration_s = 150
        duration_s = max(5, min(900, duration_s))

        # camera.* — fetch via MCP (returns base64 already)
        if entity_id.startswith("camera."):
            if not state.mcp_client or "ha_get_camera_image" not in state.mcp_client.tool_names:
                return "Camera fetch unavailable (Home Assistant MCP not connected)"
            content = await state.mcp_client.call_tool_content(
                "ha_get_camera_image", {"entity_id": entity_id}
            )
            image_b64 = ""
            mime = "image/jpeg"
            for item in content:
                data = getattr(item, "data", None)
                if data:
                    image_b64 = data
                    mime = getattr(item, "mimeType", None) or mime
                    break
            if not image_b64:
                return f"No image returned for {entity_id}"
            await _dispatch_show_image(state, image_b64, mime, duration_s, entity_id=entity_id)
            return f"Showing {entity_id} on the orb for {duration_s} seconds"

        # image.* — fetch via HA REST /api/image_proxy + bearer
        fetched = await _fetch_ha_image_entity(entity_id)
        if not fetched:
            return f"Could not fetch {entity_id}"
        raw, mime = fetched
        await _dispatch_show_image(
            state, base64.b64encode(raw).decode("ascii"), mime, duration_s, entity_id=entity_id,
        )
        return f"Showing {entity_id} on the orb for {duration_s} seconds"

    tools.register(
        "show_camera",
        "Show a camera (camera.*) or image entity (image.*) to the user ON THE ORB (kiosk + paired phones). THIS is the tool for any 'show me the <camera>' or 'show the <image entity>' request — it fetches the snapshot AND displays it for duration_s seconds (default 150). Do NOT use ha_get_camera_image (or other raw image-fetch tools) to display a camera: those return raw image bytes that CANNOT be shown to the user and bloat the context — show_camera does the fetch internally (camera.* via MCP, image.* via HA REST /api/image_proxy). Find the entity_id with ha_search_entities (domain=camera or image) first.",
        {
            "type": "object",
            "properties": {
                "entity_id": {"type": "string", "description": "camera.* or image.* entity_id, e.g. camera.front_door or image.weather_radar"},
                "duration_s": {"type": "integer", "minimum": 5, "maximum": 900, "default": 150, "description": "How long to keep the image on screen, in seconds"},
            },
            "required": ["entity_id"],
        },
        show_camera,
    )

    async def show_image(args: dict) -> str:
        url = (args.get("url") or "").strip()
        if not (url.startswith("http://") or url.startswith("https://")):
            return "url must start with http:// or https://"
        try:
            duration_s = int(args.get("duration_s", 60))
        except (TypeError, ValueError):
            duration_s = 60
        duration_s = max(5, min(600, duration_s))
        result = await _push_image_payload(state, url, default_duration=duration_s)
        return result

    tools.register(
        "show_image",
        "Display an arbitrary image (by URL) inside HAL's orb. Use when the user asks to 'show a picture of X', 'put X on screen', or 'display the photo at <url>'. Default duration is 60 s; pass duration_s for longer or shorter. Replaces any active camera snapshot or stream.",
        {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Public http(s) URL of the image"},
                "duration_s": {"type": "integer", "minimum": 5, "maximum": 600, "default": 60, "description": "How long to show the image, in seconds"},
            },
            "required": ["url"],
        },
        show_image,
    )

    async def stream_camera(args: dict) -> str:
        entity_id = (args.get("entity_id") or "").strip()
        if not entity_id.startswith("camera."):
            return "entity_id must be a camera.* entity"
        from .kiosks import is_kiosk_origin
        if is_kiosk_origin(getattr(state.conversation, "_turn_origin", None)):
            # Live video is the main kiosk's for now: show a snapshot instead.
            return await show_camera({"entity_id": entity_id})
        try:
            duration_s = int(args.get("duration_s", 300))
        except (TypeError, ValueError):
            duration_s = 300
        duration_s = max(10, min(1800, duration_s))

        if not os.environ.get("HA_URL") or not os.environ.get("HA_TOKEN"):
            return "Live streaming unavailable (HA_URL/HA_TOKEN not configured)"

        # Replace any active modality (snapshot or stream)
        await _stop_active_stream(state)
        ws = state.audio_websocket
        if not ws:
            return "RPi not connected — cannot start stream"

        session_id = uuid.uuid4().hex

        async def safety_stop():
            try:
                await asyncio.sleep(duration_s)
                await _stop_active_stream(state)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

        state.active_stream = {
            "session_id": session_id,
            "kind": "ha",
            "entity_id": entity_id,
            "ha_sub_id": None,
            "safety_task": asyncio.create_task(safety_stop()),
        }

        stream_start_msg = {
            "type": "stream_start",
            "session_id": session_id,
            "entity_id": entity_id,
            "mode": "trickle",
        }
        try:
            await ws.send_json(stream_start_msg)
        except Exception as e:
            await _stop_active_stream(state, notify_kiosk=False)
            return f"Failed to notify kiosk: {e}"

        # Fan the stream out to satellites: each phone opens its own per-peer HA
        # WebRTC subscription via /ws/ui (see ui_endpoint + _start_webrtc_stream).
        # Dismiss any idle photo frame first so the stream is visible. NOTE:
        # satellites need LAN reachability to the camera's WebRTC media path.
        from .main import send_to_satellites, dismiss_satellite_photo_frames
        await dismiss_satellite_photo_frames(state)
        n_sat = await send_to_satellites(state, stream_start_msg)
        if n_sat:
            log.info(f"stream_camera fanned out to {n_sat} satellite(s)")

        return f"Streaming {entity_id} live for up to {duration_s} seconds — say 'stop streaming' to end early"

    tools.register(
        "stream_camera",
        "Start a live WebRTC video stream from a Home Assistant camera and display it inside HAL's orb. Use when the user asks to 'watch <camera> live', 'stream the <camera>', or 'show <camera> live'. The stream stays up to duration_s seconds (default 300 = 5 minutes); the user can end it earlier with 'stop streaming'. Replaces any active snapshot or stream. To find the right entity_id, use ha_search_entities with domain=camera first.",
        {
            "type": "object",
            "properties": {
                "entity_id": {"type": "string", "description": "Camera entity_id, e.g. camera.front_door"},
                "duration_s": {"type": "integer", "minimum": 10, "maximum": 1800, "default": 300, "description": "Maximum stream duration in seconds (safety auto-stop)"},
            },
            "required": ["entity_id"],
        },
        stream_camera,
    )

    async def stream_rtsp(args: dict) -> str:
        rtsp_url = (args.get("rtsp_url") or "").strip()
        if not (rtsp_url.startswith("rtsp://") or rtsp_url.startswith("rtsps://")):
            return "rtsp_url must start with rtsp:// or rtsps://"
        try:
            duration_s = int(args.get("duration_s", 300))
        except (TypeError, ValueError):
            duration_s = 300
        duration_s = max(10, min(1800, duration_s))

        client = _ensure_go2rtc(state)
        if not client:
            return "Live RTSP streaming unavailable (GO2RTC_URL not configured)"

        await _stop_active_stream(state)
        ws = state.audio_websocket
        if not ws:
            return "RPi not connected — cannot start stream"

        session_id = uuid.uuid4().hex
        stream_name = f"hal_{session_id}"

        if not await client.register_stream(stream_name, rtsp_url):
            return f"Failed to register RTSP stream with go2rtc"

        async def safety_stop():
            try:
                await asyncio.sleep(duration_s)
                await _stop_active_stream(state)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

        state.active_stream = {
            "session_id": session_id,
            "kind": "rtsp",
            "rtsp_url": rtsp_url,
            "go2rtc_name": stream_name,
            "safety_task": asyncio.create_task(safety_stop()),
        }

        stream_start_msg = {
            "type": "stream_start",
            "session_id": session_id,
            "rtsp_url": rtsp_url,
            # go2rtc's HTTP API is non-trickle: each peer waits for ICE
            # gathering to complete before sending its bundled offer.
            "mode": "non-trickle",
        }
        try:
            await ws.send_json(stream_start_msg)
        except Exception as e:
            await _stop_active_stream(state, notify_kiosk=False)
            return f"Failed to notify kiosk: {e}"

        # Fan the stream out to satellites too: go2rtc serves the same registered
        # stream to multiple WebRTC peers, and each satellite negotiates its own
        # offer over /ws/ui (see ui_endpoint). Dismiss any idle photo frame first
        # so the stream is visible. NOTE: satellites must be able to reach go2rtc
        # directly for the media (LAN only — a remote phone can't).
        from .main import send_to_satellites, dismiss_satellite_photo_frames
        await dismiss_satellite_photo_frames(state)
        n_sat = await send_to_satellites(state, stream_start_msg)
        if n_sat:
            log.info(f"stream_rtsp fanned out to {n_sat} satellite(s)")

        return f"Streaming RTSP for up to {duration_s} seconds — say 'stop streaming' to end early"

    tools.register(
        "stream_rtsp",
        "Start a live WebRTC video stream from any RTSP URL (any IP camera, NVR, Frigate go2rtc, etc.) and display it inside HAL's orb. Use when the user gives an explicit rtsp:// or rtsps:// URL, or asks to 'stream the RTSP at <url>'. The stream stays up to duration_s seconds (default 300 = 5 minutes); end early with 'stop streaming'. Replaces any active snapshot, image, or stream. RTSP credentials may be inline in the URL (rtsp://user:pass@host/path).",
        {
            "type": "object",
            "properties": {
                "rtsp_url": {"type": "string", "description": "RTSP URL, e.g. rtsp://user:pass@10.0.0.20:554/stream1"},
                "duration_s": {"type": "integer", "minimum": 10, "maximum": 1800, "default": 300, "description": "Maximum stream duration in seconds (safety auto-stop)"},
            },
            "required": ["rtsp_url"],
        },
        stream_rtsp,
    )

    async def call_device(args: dict) -> str:
        """Start a 1:1 intercom call from the device the user is speaking on to
        another paired device. The caller's own device does the WebRTC capture;
        the server just tells it to begin (then relays signaling, see intercom.py).
        A voice turn with no satellite origin is the hub itself."""
        from . import intercom
        from .main import send_to_device, _push_to_rpi
        target = (args.get("target") or "").strip()
        if not target:
            return "Who would you like to call?"
        origin = getattr(state.conversation, "_turn_origin", None)
        from .kiosks import is_kiosk_origin
        if is_kiosk_origin(origin):
            return "Intercom calls from this screen aren't available yet; use the main hub or a phone."
        caller = origin if origin is not None else intercom.KIOSK_ID
        match = intercom.resolve_target(state, target, exclude_token=caller)
        if match is None:
            return f"I couldn't find a device called '{target}'."
        callee_id, callee_name, online = match
        if not online:
            return f"{callee_name} isn't reachable right now."
        start = {"type": "intercom_call_start", "to": callee_id, "to_name": callee_name}
        if caller == intercom.KIOSK_ID:
            await _push_to_rpi(state, start)
        else:
            await send_to_device(state, caller, start)
        return f"Calling {callee_name}…"

    tools.register(
        "intercom_call",
        "Place a 1:1 intercom audio/video call from the user's current device to another paired device in the home (a phone, tablet, or the hub). Use when the user says things like 'call the kitchen', 'call Bob's phone', 'call the hub', or 'video call the living room'. `target` is the spoken device name.",
        {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Name of the device/room to call, e.g. 'the kitchen', 'Bob's phone', 'the hub'"},
            },
            "required": ["target"],
        },
        call_device,
    )

    async def end_call(_args: dict) -> str:
        """Hang up the intercom call on the user's current device (voice 'hang up'
        — the hub has no touch). Targets the speaking device; harmless if none."""
        from . import intercom
        from .main import send_to_device, _push_to_rpi
        origin = getattr(state.conversation, "_turn_origin", None)
        msg = {"type": "intercom_voice_hangup"}
        if origin is None:
            await _push_to_rpi(state, msg)
        else:
            await send_to_device(state, origin, msg)
        return "Call ended."

    tools.register(
        "intercom_hangup",
        "Hang up / end the active intercom call on the user's current device. Use for 'hang up', 'end the call', 'stop the call'.",
        {"type": "object", "properties": {}},
        end_call,
    )

    async def play_video(args: dict) -> str:
        url = (args.get("url") or "").strip()
        if not (url.startswith("http://") or url.startswith("https://")):
            return "url must start with http:// or https://"
        try:
            duration_s = args.get("duration_s")
            duration_s = int(duration_s) if duration_s is not None else None
        except (TypeError, ValueError):
            duration_s = None
        if duration_s is not None:
            duration_s = max(1, min(7200, duration_s))
        loop = bool(args.get("loop", False))
        muted = bool(args.get("muted", False))
        ok = await _dispatch_play_video(
            state, url, duration_s=duration_s, loop=loop, muted=muted
        )
        if not ok:
            return "RPi not connected — kiosk did not receive the play_video message"
        bits = []
        if loop:
            bits.append("looping")
        if muted:
            bits.append("muted")
        if duration_s:
            bits.append(f"max {duration_s}s")
        suffix = f" ({', '.join(bits)})" if bits else ""
        return f"Playing video on the orb{suffix} — say 'stop streaming' to dismiss"

    tools.register(
        "play_video",
        "Play an HTTP(S) video (MP4, WebM, or HLS .m3u8 playlist) inside HAL's orb. Use when the user asks to 'play <video>', 'show this video', 'put on a movie'. Plays once and auto-stops on the video's end event unless `loop=true`. Optional `duration_s` is a hard cap. Audio plays unless `muted=true`; HAL's TTS auto-ducks the video while speaking. Replaces any active snapshot, image, or live stream. End early with stop_streaming.",
        {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Public http(s) URL of the video file or HLS playlist"},
                "duration_s": {"type": "integer", "minimum": 1, "maximum": 7200, "description": "Optional hard cap on playback duration"},
                "loop": {"type": "boolean", "default": False, "description": "Loop forever until stopped"},
                "muted": {"type": "boolean", "default": False, "description": "Start muted"},
            },
            "required": ["url"],
        },
        play_video,
    )

    async def stop_streaming(_args: dict) -> str:
        # Always tell the kiosk to clear video too — videos are kiosk-only
        # state, so state.active_stream tells us nothing about them.
        had_stream = state.active_stream is not None
        label = ""
        if state.active_stream:
            label = state.active_stream.get("entity_id") or state.active_stream.get("rtsp_url") or ""
        await _stop_active_stream(state)
        await _stop_active_video(state)
        if had_stream:
            return f"Stopped streaming {label}" if label else "Stopped video stream"
        return "Stopped any active video on the orb"

    tools.register(
        "stop_streaming",
        "Stop the live camera stream currently playing inside HAL's orb. Call this when the user says any of: 'stop streaming', 'stop the video', 'stop the camera', 'don't show the video anymore', 'hide the live view', 'turn off the camera feed', or anything else that asks to dismiss the live feed.",
        {"type": "object", "properties": {}},
        stop_streaming,
    )

    async def show_calendar_tool(args: dict) -> str:
        view = (args.get("view") or "month").lower().strip()
        if view not in _VALID_CAL_VIEWS:
            return f"view must be one of {_VALID_CAL_VIEWS}"
        calendar_name = (args.get("calendar_name") or "").strip()
        anchor_date = (args.get("anchor_date") or "").strip()
        duration_s = args.get("duration_s")
        try:
            duration_s = int(duration_s) if duration_s is not None else None
        except (TypeError, ValueError):
            duration_s = None
        payload = await _show_calendar(
            state,
            view=view,
            calendar_name=calendar_name,
            duration_s=duration_s,
            anchor_date=anchor_date,
        )
        n = len(payload.get("events") or [])
        src = payload.get("source_label") or "all calendars"
        return f"Showing {view} calendar from {src} for {payload.get('title','?')} ({n} events, {payload['duration_s']}s)"

    tools.register(
        "show_calendar",
        (
            "Display a full-screen calendar overlay on the kiosk (month, week, or "
            "day view) and pull events from Home Assistant. "
            "Use when the user asks 'show me my <name> calendar', 'show the calendar', "
            "'what's on this week', 'show me tomorrow's calendar', "
            "'show me my Family calendar for next Friday', 'what does May 25 look "
            "like', 'show last Monday', etc. "
            "Pass `calendar_name` with the source name (e.g. 'Family', 'Work') — "
            "partial / case-insensitive match against HA calendar entities. "
            "Empty `calendar_name` shows all calendars merged. "
            "Pass `anchor_date` as an ISO date string (YYYY-MM-DD) when the user "
            "names a specific day, week, or month other than today — e.g. for "
            "'tomorrow' compute tomorrow's date from the current date in your "
            "system prompt; for 'next Friday' or 'May 25' compute the absolute "
            "date. With view=day, the overlay shows that single day; with "
            "view=week, the Mon-Sun week containing that date; with view=month, "
            "the whole month containing that date. Omit `anchor_date` for "
            "today / this week / this month. "
            "The overlay rotates back to the orb after duration_s (default from "
            "runtime_config) and is preempted by show_camera / show_image / "
            "play_video / stream_camera."
        ),
        {
            "type": "object",
            "properties": {
                "view": {"type": "string", "enum": list(_VALID_CAL_VIEWS), "default": "month", "description": "Calendar view"},
                "calendar_name": {"type": "string", "description": "Optional source calendar name. Empty = merge all HA calendars."},
                "anchor_date": {"type": "string", "description": "Optional ISO date (YYYY-MM-DD) to anchor a specific day/week/month instead of today. Use this for 'tomorrow', 'next Friday', 'May 25', 'last week', etc."},
                "duration_s": {"type": "integer", "minimum": 5, "maximum": 600, "description": "How long to show before auto-dismissing"},
            },
        },
        show_calendar_tool,
    )

    async def hide_calendar_tool(_args: dict) -> str:
        await _hide_calendar(state)
        return "Calendar hidden"

    tools.register(
        "hide_calendar",
        "Dismiss the calendar overlay if it is currently shown on the kiosk. Use when the user says 'hide the calendar', 'close the calendar', 'go back to the orb', etc.",
        {"type": "object", "properties": {}},
        hide_calendar_tool,
    )

    async def _conversation_log_targets(msg: dict) -> str:
        """Route a conversation-log show/hide to the right surface: a turn
        asked FROM a phone opens it on that phone only; otherwise it opens on
        the kiosk (+ web mirrors, NOT satellites — phones use their button)."""
        from .main import broadcast_to_ui, send_to_device, _push_to_rpi
        origin = getattr(state.conversation, "_turn_origin", None) if state.conversation else None
        if origin:
            ok = await send_to_device(state, origin, msg)
            return "phone" if ok else "none"
        await _push_to_rpi(state, msg)
        await broadcast_to_ui(state, msg)
        return "kiosk"

    async def show_conversation_log_tool(args: dict) -> str:
        duration_s = args.get("duration_s")
        try:
            duration_s = max(5, min(600, int(duration_s))) if duration_s is not None else 30
        except (TypeError, ValueError):
            duration_s = 30
        where = await _conversation_log_targets({
            "type": "show_conversation_log",
            "duration_s": duration_s,
        })
        return f"Conversation log shown on the {where}"

    tools.register(
        "show_conversation_log",
        (
            "Display the full-screen conversation log — the timestamped history "
            "of everything the user asked, your answers, and announcements. Use "
            "when the user says 'show the conversation log', 'show the chat "
            "history', 'what did we talk about', 'show past conversations', etc. "
            "On the kiosk it auto-dismisses after duration_s (default 30s) of no "
            "interaction."
        ),
        {
            "type": "object",
            "properties": {
                "duration_s": {"type": "integer", "minimum": 5, "maximum": 600, "description": "Kiosk auto-dismiss after this many idle seconds (default 30)"},
            },
        },
        show_conversation_log_tool,
    )

    async def hide_conversation_log_tool(_args: dict) -> str:
        await _conversation_log_targets({"type": "hide_conversation_log"})
        return "Conversation log hidden"

    tools.register(
        "hide_conversation_log",
        "Dismiss the conversation log overlay. Use when the user says 'hide the log', 'close the conversation log', 'close the history', etc.",
        {"type": "object", "properties": {}},
        hide_conversation_log_tool,
    )

    # --- Voice notes ---------------------------------------------------------
    # Same routing as the conversation log (phone turn → that phone; else the
    # kiosk + web mirrors), plus read/delete access to the stored notes.

    async def show_notes_tool(args: dict) -> str:
        duration_s = args.get("duration_s")
        try:
            duration_s = max(5, min(600, int(duration_s))) if duration_s is not None else 30
        except (TypeError, ValueError):
            duration_s = 30
        where = await _conversation_log_targets({"type": "show_notes", "duration_s": duration_s})
        return f"Voice notes shown on the {where}"

    tools.register(
        "show_notes",
        (
            "Display the full-screen voice notes view — the timestamped list of "
            "voice notes the user recorded on their devices. Use when the user "
            "says 'show my notes', 'open my voice notes', 'bring up my notes', "
            "etc. On the kiosk it auto-dismisses after duration_s (default 30s) "
            "of no interaction. To READ notes (answer questions about them) use "
            "list_notes instead."
        ),
        {
            "type": "object",
            "properties": {
                "duration_s": {"type": "integer", "minimum": 5, "maximum": 600, "description": "Kiosk auto-dismiss after this many idle seconds (default 30)"},
            },
        },
        show_notes_tool,
    )

    async def hide_notes_tool(_args: dict) -> str:
        await _conversation_log_targets({"type": "hide_notes"})
        return "Voice notes hidden"

    tools.register(
        "hide_notes",
        "Dismiss the voice notes view. Use when the user says 'hide my notes', 'close the notes', etc.",
        {"type": "object", "properties": {}},
        hide_notes_tool,
    )

    def _notes_store():
        clog = getattr(state, "conversation_log", None)
        return clog if clog is not None and getattr(clog, "enabled", False) else None

    async def list_notes_tool(args: dict) -> str:
        from .routes_notes import format_note_line
        store = _notes_store()
        if store is None:
            return "Voice notes are not available (no database configured)."
        try:
            limit = max(1, min(100, int(args.get("limit", 20))))
        except (TypeError, ValueError):
            limit = 20
        query = str(args.get("query") or "").strip() or None
        try:
            from .people import viewer
            page = await store.fetch_notes(limit=limit, q=query, person=viewer())
        except Exception as e:
            return f"Voice notes are unavailable right now ({type(e).__name__})."
        rows = list(reversed(page.get("rows") or []))  # newest first
        if not rows:
            return f"No voice notes match '{query}'." if query else "There are no voice notes."
        head = f"{len(rows)} voice note(s), newest first:"
        return head + "\n" + "\n".join(format_note_line(n) for n in rows)

    tools.register(
        "list_notes",
        (
            "List the user's recorded voice notes (transcribed text), newest "
            "first. Each line is '#<id> [<YYYY-MM-DD HH:MM>, <device>] <text>'. "
            "`query` filters by a case-insensitive substring of the text; "
            "`limit` caps the count (default 20, max 100). Use it to answer "
            "'what did I note about X', 'read my last note', etc."
        ),
        {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20, "description": "Max notes to return (newest first)"},
                "query": {"type": "string", "description": "Optional case-insensitive text filter"},
            },
        },
        list_notes_tool,
    )

    async def get_note_tool(args: dict) -> str:
        from .routes_notes import format_note_line
        store = _notes_store()
        if store is None:
            return "Voice notes are not available (no database configured)."
        try:
            note_id = int(args.get("id"))
        except (TypeError, ValueError):
            return "I need a numeric note id."
        try:
            from .people import viewer
            note = await store.get_note(note_id, viewer())
        except Exception as e:
            return f"Voice notes are unavailable right now ({type(e).__name__})."
        if note is None:
            return f"There is no voice note #{note_id}."
        dur = note.get("duration_s")
        extra = f" ({dur:.0f}s recording)" if isinstance(dur, (int, float)) else ""
        return format_note_line(note) + extra

    tools.register(
        "get_note",
        "Get one voice note by its numeric id (as shown by list_notes): timestamp, recording device, and full text.",
        {
            "type": "object",
            "properties": {"id": {"type": "integer", "description": "Note id"}},
            "required": ["id"],
        },
        get_note_tool,
    )

    async def delete_note_tool(args: dict) -> str:
        store = _notes_store()
        if store is None:
            return "Voice notes are not available (no database configured)."
        try:
            note_id = int(args.get("id"))
        except (TypeError, ValueError):
            return "I need a numeric note id."
        try:
            from .people import viewer
            removed = await store.delete_note(note_id, viewer())
        except Exception as e:
            return f"Voice notes are unavailable right now ({type(e).__name__})."
        return f"Deleted voice note #{note_id}." if removed else f"There is no voice note #{note_id}."

    tools.register(
        "delete_note",
        "Permanently delete one voice note by its numeric id (as shown by list_notes). Only when the user explicitly asks to delete that note.",
        {
            "type": "object",
            "properties": {"id": {"type": "integer", "description": "Note id"}},
            "required": ["id"],
        },
        delete_note_tool,
    )

    # --- Voice timers --------------------------------------------------------

    async def start_timer_tool(args: dict) -> str:
        from .timers import spoken_duration
        try:
            duration_s = int(args.get("duration_s", 0))
        except (TypeError, ValueError):
            return "I need a duration in seconds to start a timer."
        if duration_s < 1:
            return "I need a duration in seconds to start a timer."
        if state.timer_manager is None:
            return "Timers are not available right now."
        # The origin token is only valid DURING the turn — capture it now so
        # the countdown minutes later still routes to the asking device.
        origin = getattr(state.conversation, "_turn_origin", None) if state.conversation else None
        timer = await state.timer_manager.create(duration_s, origin)
        return f"{timer.name} set for {spoken_duration(timer.duration_s)}."

    tools.register(
        "start_timer",
        (
            "Start a countdown timer (kitchen-timer style). Convert the user's "
            "phrasing to total seconds in duration_s (e.g. '5 minutes' -> 300, "
            "'1 hour 10 minutes' -> 4200). Timers are auto-named Timer 1, "
            "Timer 2, ... The originating device shows a 10-second countdown at "
            "the end, and every device announces when it finishes."
        ),
        {
            "type": "object",
            "properties": {
                "duration_s": {"type": "integer", "minimum": 1, "maximum": 86400,
                               "description": "Total timer length in seconds"},
            },
            "required": ["duration_s"],
        },
        start_timer_tool,
    )

    async def cancel_timer_tool(args: dict) -> str:
        if state.timer_manager is None:
            return "Timers are not available right now."
        name = (args.get("name") or "").strip()
        if not name:
            n = await state.timer_manager.cancel_all()
            return f"Cancelled {n} timer{'s' if n != 1 else ''}." if n else "No active timers."
        if await state.timer_manager.cancel_by_name(name):
            return f"Timer {name} cancelled." if name.isdigit() else f"{name} cancelled."
        return f"No active timer matching {name!r}."

    tools.register(
        "cancel_timer",
        (
            "Cancel a running timer. Pass name as the timer's name ('Timer 2') "
            "or just its number ('2'); omit name entirely to cancel ALL timers."
        ),
        {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Timer name or number; empty = cancel all"},
            },
        },
        cancel_timer_tool,
    )

    async def list_timers_tool(_args: dict) -> str:
        from .timers import spoken_duration
        if state.timer_manager is None:
            return "Timers are not available right now."
        active = state.timer_manager.list_active()
        if not active:
            return "No active timers."
        parts = [f"{t.name} with {spoken_duration(t.remaining_s())} left" for t in active]
        return "Active timers: " + "; ".join(parts) + "."

    tools.register(
        "list_timers",
        "List the active timers and how much time each has left. Use for 'how many timers', 'how long is left on the timer', etc.",
        {"type": "object", "properties": {}},
        list_timers_tool,
    )

    async def show_photo_frame_tool(args: dict) -> str:
        from .photo_frame import start_photo_frame
        entity_id = (args.get("entity_id") or "").strip()
        result = await start_photo_frame(state, entity_id=entity_id)
        status = result.get("status")
        if status == "not_configured":
            return (
                "Photo frame entity is not configured. Set photo_frame_entity in "
                "the HAL device's Configuration (or pass entity_id) to use this."
            )
        if status == "invalid_entity":
            return f"{entity_id!r} is not an image.* / camera.* entity — photo frame skipped."
        if status == "fetch_failed":
            return "I couldn't fetch that image from Home Assistant."
        if status == "already_active":
            return "Photo frame was already showing — refreshed the image."
        return "Photo frame shown on the kiosk."

    tools.register(
        "show_photo_frame",
        (
            "Display an ambient full-screen photo frame on the kiosk: a slow "
            "Ken-Burns image from a configurable Home Assistant image.* entity "
            "with the wall clock overlaid in white. Use when the user asks to "
            "'show the photo frame', 'start the photo display', 'show my "
            "pictures', 'put up the slideshow'. Pass `entity_id` only if the "
            "user names a specific image entity; otherwise omit it and the "
            "server uses the configured default (text.<id>_config_photo_frame_entity). "
            "If neither is set, the tool no-ops and tells you so — do NOT "
            "treat that as an error to the user, just explain the entity isn't "
            "configured. The photo frame dismisses itself automatically the "
            "moment ANY kiosk action happens (wake word, PTT, volume, touch, "
            "another overlay), so it's safe to leave running indefinitely."
        ),
        {
            "type": "object",
            "properties": {
                "entity_id": {
                    "type": "string",
                    "description": "Optional HA image.* or camera.* entity_id. Omit to use the configured default.",
                },
            },
        },
        show_photo_frame_tool,
    )

    async def hide_photo_frame_tool(_args: dict) -> str:
        from .photo_frame import stop_photo_frame
        result = await stop_photo_frame(state, reason="explicit")
        if result.get("status") == "not_active":
            return "Photo frame wasn't showing — nothing to hide."
        return "Photo frame hidden."

    tools.register(
        "hide_photo_frame",
        "Dismiss the photo frame if it is currently shown on the kiosk. Use when the user says 'hide the photo frame', 'stop the slideshow', 'close the pictures', etc.",
        {"type": "object", "properties": {}},
        hide_photo_frame_tool,
    )

    async def pair_phone_tool(_args: dict) -> str:
        from .pairing import begin_pairing
        code, ttl = await begin_pairing(state)
        spoken = " ".join(code)  # read digits individually for TTS clarity
        return (
            f"Pairing started. The code is {spoken}. It's shown on the screen — "
            f"enter it in the PAL app on your device within about {ttl} seconds."
        )

    tools.register(
        "pair_phone",
        (
            "Start pairing the PAL companion app on a phone or tablet. Generates "
            "a one-time 6-digit code, displays it full-screen on the kiosk, and "
            "returns it so you can read it aloud. Use when the user says 'pair my "
            "phone', 'pair my device', 'pair the app', 'connect my tablet to "
            "PAL', 'set up the mobile app', etc. The code expires in about two "
            "minutes; the user types it into the app's pairing screen. Refer to "
            "it as their 'device' (it may be a phone or a tablet). Read the "
            "digits clearly, one by one."
        ),
        {"type": "object", "properties": {}},
        pair_phone_tool,
    )

    async def set_display_power_tool(args: dict) -> str:
        target = (args.get("state") or "").strip().lower()
        if target not in ("on", "off"):
            return "state must be 'on' or 'off'"
        if not state.display_available:
            return "Display power control is not supported on this kiosk (no DPMS backend)."
        ok = await _set_display(state, target)
        if not ok:
            return "Kiosk is not connected; could not change the display power."
        return f"Display turned {target}."

    tools.register(
        "set_display_power",
        (
            "Turn the kiosk display (the screen) on or off using real DPMS. "
            "Use when the user says 'turn off the screen', 'blank the display', "
            "'wake the screen', 'go dark', 'screen on/off', etc. "
            "Argument 'state' must be 'on' or 'off'."
        ),
        {
            "type": "object",
            "properties": {
                "state": {"type": "string", "enum": ["on", "off"]},
            },
            "required": ["state"],
        },
        set_display_power_tool,
    )

    async def set_photo_frame_idle_minutes_tool(args: dict) -> str:
        try:
            n = int(args.get("minutes", 0))
        except (TypeError, ValueError):
            return "minutes must be an integer between 0 and 720"
        n = max(0, min(720, n))
        cb = state.mqtt_bridge._config_callbacks.get("photo_frame_idle_minutes") if state.mqtt_bridge else None
        if cb is None:
            # No MQTT bridge running — still apply locally + persist so
            # the loop picks it up.
            state.photo_frame_idle_minutes = n
            state.user_last_activity = time.time()
            try:
                state.runtime_config.set("photo_frame_idle_minutes", n)
            except Exception as e:
                log.warning(f"set_photo_frame_idle_minutes: persist failed: {e}")
        else:
            await cb(n)
        if n == 0:
            return "Photo-frame idle auto-activation disabled."
        return f"Photo frame will auto-activate after {n} minutes of inactivity."

    tools.register(
        "set_photo_frame_idle_minutes",
        (
            "Set how many minutes of inactivity must pass before the kiosk "
            "auto-activates the photo frame. 0 disables the feature. "
            "Use when the user says 'auto-show the photo frame after N minutes', "
            "'enable the screensaver after an hour', 'turn off the auto photo frame', etc."
        ),
        {
            "type": "object",
            "properties": {
                "minutes": {"type": "integer", "minimum": 0, "maximum": 720},
            },
            "required": ["minutes"],
        },
        set_photo_frame_idle_minutes_tool,
    )

    # --- PAL Round control collections (made in the phone app) -------------
    async def list_round_collections_tool(_args: dict) -> str:
        from .routes_device import describe_rounds
        return describe_rounds(state)

    tools.register(
        "list_round_collections",
        (
            "List the PAL Rounds (small round touch screens) and what each shows, plus "
            "the user's named collections of device controls (e.g. 'Home', 'Gym'), each "
            "up to 3 lights / thermostats / media players / covers. Collections are made "
            "by the user in the PAL app; use their names as given."
        ),
        {"type": "object", "properties": {}},
        list_round_collections_tool,
    )

    async def show_round_collection_tool(args: dict) -> str:
        from .routes_device import show_collection
        return await show_collection(state, args.get("collection") or "",
                                     args.get("round") or "")

    tools.register(
        "show_round_collection",
        (
            "Switch PAL Round(s) to show one of the user's named control collections "
            "as its pages (e.g. 'put the gym controls on the Round', 'Round to home "
            "mode'). Pass the collection's name; optionally `round` (part of a Round's "
            "name) to change just that one, otherwise every Round switches. Call "
            "list_round_collections first if unsure of the names."
        ),
        {
            "type": "object",
            "properties": {
                "collection": {"type": "string", "description": "Collection name, as the user named it."},
                "round": {"type": "string", "description": "Optional: which Round (part of its name). Omit for all."},
            },
            "required": ["collection"],
        },
        show_round_collection_tool,
    )

    # --- Activity log as data (any surface) ------------------------------------

    def _log_line(row: dict) -> str:
        from datetime import datetime
        when = ""
        try:
            when = datetime.fromisoformat(row["ts"]).astimezone().strftime("%Y-%m-%d %H:%M")
        except (TypeError, ValueError, KeyError):
            pass
        who = f", {row['origin']}" if row.get("origin") else ""
        text = (row.get("text") or "").replace("\n", " ").strip()
        if len(text) > 300:
            text = text[:300] + "…"
        img = " [image]" if row.get("has_image") else ""
        return f"#{row['id']} [{when}{who}] {row.get('kind')}: {text}{img}"

    async def get_conversation_log_tool(args: dict) -> str:
        store = _notes_store()
        if store is None:
            return "The activity log is not available (no database configured)."
        try:
            limit = max(1, min(50, int(args.get("limit", 10))))
        except (TypeError, ValueError):
            limit = 10
        kind = str(args.get("kind") or "").strip().lower()
        query = str(args.get("query") or "").strip().lower()
        images_only = bool(args.get("images_only"))
        try:
            from .people import viewer
            page = await store.fetch(limit=500 if (kind or query or images_only) else limit,
                                     person=viewer())
        except Exception as e:
            return f"The activity log is unavailable right now ({type(e).__name__})."
        rows = list(reversed(page.get("rows") or []))          # newest first
        rows = [r for r in rows
                if (not kind or r.get("kind") == kind)
                and (not query or query in (r.get("text") or "").lower())
                and (not images_only or r.get("has_image"))][:limit]
        if not rows:
            return "No matching activity log entries."
        out = f"{len(rows)} activity log entr{'y' if len(rows) == 1 else 'ies'}, newest first:\n"
        out += "\n".join(_log_line(r) for r in rows)
        sink = getattr(state, "webchat_sink", None)
        if sink is not None:
            shown = 0
            for r in rows:
                if r.get("has_image") and shown < 4:
                    try:
                        got = await store.fetch_image(r["id"], viewer())
                    except Exception:
                        got = None
                    if got:
                        await sink.add_image(base64.b64encode(got[0]).decode("ascii"), got[1],
                                             f"log #{r['id']}")
                        shown += 1
            if shown:
                out += f"\n({shown} of the entries' images are now in the chat.)"
        return out

    tools.register(
        "get_conversation_log",
        (
            "Read PAL's activity log (what was asked, the answers, announcements, "
            "images shown), newest first. Each line is '#<id> [<time>, <where>] "
            "<kind>: <text>' plus '[image]' when an image was shown. `limit` "
            "(default 10, max 50), optional `kind` (user | assistant | announcement "
            "| image), `query` (text contains) and `images_only`. Use it to answer "
            "questions about past activity, or to give the log in the web chat — "
            "there the entries' images are added to the chat as well."
        ),
        {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
                "kind": {"type": "string", "enum": ["user", "assistant", "announcement", "image"]},
                "query": {"type": "string", "description": "Only entries whose text contains this"},
                "images_only": {"type": "boolean", "description": "Only entries that have an image"},
            },
        },
        get_conversation_log_tool,
    )

    # --- The web chat: screen tools answer in the chat ---------------------------
    # During a web-chat turn (state.webchat_sink is set) the user is in a
    # browser, not in front of the hub, so tools that would open something on
    # the hub screen answer in the chat instead.

    async def web_calendar(args: dict) -> str:
        from .calendar_ha import calendar_events
        hint = getattr(getattr(state, "webchat_sink", None), "calendar_hint", None)
        if hint:     # the question named its time ("next week"): that wins over the model's pick
            args = {**args, **hint}
        data = await calendar_events(state, args.get("view") or "month",
                                     args.get("calendar_name") or "", args.get("anchor_date") or "")
        events = data["events"]
        sink = getattr(state, "webchat_sink", None)
        if sink is not None:
            from .webchat_cards import calendar_card
            sink.add_card(calendar_card(data))
        head = (f"{data['source_label']}, {data['title']} (a calendar preview is now in the chat "
                f"above your answer, so keep the answer short): ")
        if not events:
            return head + "no events. Tell the user in the chat."
        lines = []
        for e in events[:60]:
            when = e.get("start", "")
            lines.append(f"- {when}{' (all day)' if e.get('all_day') else ''}: {e.get('summary', '')}"
                         f" [{e.get('calendar_friendly_name', '')}]")
        return (head + f"{len(events)} events (mention the ones that matter, briefly):\n"
                + "\n".join(lines))

    async def web_log(args: dict) -> str:
        return await get_conversation_log_tool({"limit": args.get("limit", 10)}) + \
            "\n(Give these to the user in the chat.)"

    async def web_notes(args: dict) -> str:
        return await list_notes_tool({"limit": 20}) + "\n(Give these to the user in the chat.)"

    async def web_nothing_to_hide(_args: dict) -> str:
        return "Nothing to hide: in the web chat nothing is open on a screen."

    async def web_stream(args: dict) -> str:
        entity_id = (args.get("entity_id") or "").strip()
        sink = getattr(state, "webchat_sink", None)
        if not entity_id.startswith("camera.") or sink is None:
            return "Live streams can't play in the web chat. Use show_camera for a snapshot."
        if await sink.add_camera_clip(entity_id, seconds=8):
            return f"An 8-second clip from {entity_id} is now in the chat."
        await show_camera({"entity_id": entity_id})
        return f"{entity_id} can't stream to the chat; a snapshot of it is now in the chat."

    async def web_rtsp(_args: dict) -> str:
        return "Live streams can't play in the web chat. Use show_camera for a snapshot."

    async def web_pair(_args: dict) -> str:
        return ("Pairing a phone needs the code on the hub screen at home, so it can't "
                "be done from the web chat.")

    # --- optional webhook tools (runtime/webhook_tools.json, private) ---------------
    from .webhook_tools import register as _register_webhook_tools
    try:
        _register_webhook_tools(tools, state)
    except Exception as e:
        log.warning(f"webhook tools not registered: {e}")

    web_alternatives = {
        "show_calendar": web_calendar,
        "hide_calendar": web_nothing_to_hide,
        "show_conversation_log": web_log,
        "hide_conversation_log": web_nothing_to_hide,
        "show_notes": web_notes,
        "hide_notes": web_nothing_to_hide,
        "hide_bucket_list": web_nothing_to_hide,
        "stream_camera": web_stream,
        "stream_rtsp": web_rtsp,
        "pair_phone": web_pair,
    }
    from . import bucket_tools
    bucket_tools.register(tools, state, _conversation_log_targets)
    from . import phonebook_tools
    phonebook_tools.register(tools, state)
    from . import alarm_tools
    alarm_tools.register(tools, state)

    tools.override = lambda name: (web_alternatives.get(name)
                                   if getattr(state, "webchat_sink", None) is not None else None)

    return tools
