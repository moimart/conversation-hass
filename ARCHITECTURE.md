# PAL — Architecture

This document describes how the pieces fit together: the nodes, the
audio + LLM pipeline, the streaming surfaces, the mobile/remote surfaces,
the self-healing logic, and the file/module layout.

For the public-facing surface (REST + MQTT) see [`API.md`](./API.md)
and [`MQTT.md`](./MQTT.md). For theme authoring see
[`THEMES.md`](./THEMES.md).

---

## Table of contents

- [Node layout](#node-layout)
- [Pipeline walkthrough](#pipeline-walkthrough)
- [The agent: Hermes, local or cloud](#the-agent-hermes-local-or-cloud)
- [Speech-to-Text engines](#speech-to-text-engines)
- [Push-to-Talk](#push-to-talk)
- [Camera / video / image in the orb](#camera--video--image-in-the-orb)
- [Conversation log](#conversation-log)
- [Voice timers](#voice-timers)
- [Alarms](#alarms)
- [Bucket list](#bucket-list)
- [Mobile satellites & pairing](#mobile-satellites--pairing)
- [Satellite HA cards + layouts](#satellite-ha-cards--layouts)
- [Custom orbs](#custom-orbs)
- [Satellite gateway (remote access)](#satellite-gateway-remote-access)
- [Push notifications](#push-notifications)
- [House phones (Asterisk)](#house-phones-asterisk)
- [More than one kiosk](#more-than-one-kiosk)
- [Web chat](#web-chat)
- [Live runtime config](#live-runtime-config)
- [Sendspin (multi-room audio)](#sendspin-multi-room-audio)
- [Self-healing behaviour](#self-healing-behaviour)
- [Project structure](#project-structure)

---

## Node layout

```
┌─────────────────────────────────────────────────────────────────────────────────────────┐
│                                      LOCAL NETWORK                                      │
│                                                                                         │
│  ┌──────────────────────────────┐              ┌──────────────────────────────────────┐  │
│  │       RASPBERRY PI           │   WebSocket  │           AI SERVER (GPU)            │  │
│  │                              │    :8765     │                                      │  │
│  │  ┌────────────────────────┐  │              │  ┌──────────────────────────────┐    │  │
│  │  │   Audio Streamer       │  │  PCM 16-bit  │  │       FastAPI Server          │   │  │
│  │  │                        │──┼──────────────┼─►│                              │    │  │
│  │  │  Anker Powerconf S330  │  │   mono audio │  │  ┌────────┐  ┌───────────┐  │    │  │
│  │  │  (48kHz stereo → 16kHz │  │              │  │  │Silero  │  │ Remote    │  │    │  │
│  │  │   mono, FIR filtered)  │  │              │  │  │VAD     │─►│ STT (HTTP)│  │    │  │
│  │  │  ┌──────┐  ┌───────┐  │◄─┼──────────────┼──│  │(voice  │  │ → :8770   │  │    │  │
│  │  │  │ Mic  │  │Speaker│  │  │  WAV audio   │  │  │activity│  │           │  │    │  │
│  │  │  └──────┘  └───────┘  │  │  + JSON msgs │  │  └────────┘  └─────┬─────┘  │    │  │
│  │  └────────────────────────┘  │              │  │                    │         │    │  │
│  │                              │              │  │  ┌────────────────▼──────┐  │    │  │
│  │  ┌────────────────────────┐  │              │  │  │  Speaker Filter       │  │    │  │
│  │  │   Web UI  (:8080)      │  │  transcript  │  │  │  (resemblyzer)        │  │    │  │
│  │  │                        │◄─┼──────────────┼──│  │  human vs AI voice    │  │    │  │
│  │  │  PAL eye / orb         │  │  + state     │  │  └──────────┬────────────┘  │    │  │
│  │  │  (14 themes,           │  │  + wake flash│  │             │               │    │  │
│  │  │   auto day/night)      │  │              │  │  ┌──────────▼────────────┐  │    │  │
│  │  │  Live Transcription    │  │  + JPEG      │  │  │ Conversation Manager  │  │    │  │
│  │  │  Response Display      │  │   snapshots  │  │  │                       │  │    │  │
│  │  │  Calendar overlay      │  │              │  │  │  Wake word + chime    │  │    │  │
│  │  └────────────────────────┘  │              │  │  │  Push-to-Talk         │  │    │  │
│  │                              │              │  │  │  Follow-up window     │  │    │  │
│  │  ┌────────────────────────┐  │              │  │  └─┬────────────┬───┬────┘  │    │  │
│  │  │   Sendspin sidecar     │  │              │  │    │            │   │       │    │  │
│  │  │   (Music Assistant     │  │              │  │  ┌─▼─────┐ ┌───▼───▼────┐  │    │  │
│  │  │    multi-room player)  │  │              │  │  │Hermes │ │ Wyoming    │  │    │  │
│  │  │   + Pulse role-ducking │  │              │  │  │agent  │ │ TTS        │  │    │  │
│  │  └────────────────────────┘  │              │  │  │(tools)│ └────────────┘  │    │  │
│  │                              │              │  │  └───┬───┘                 │    │  │
│  └──────────────────────────────┘              │  │      │ MCP + LocalTools    │    │  │
│                                                │  │  ┌───▼──────────────────┐  │    │  │
│                                                │  │  │ Multi-MCP Client     │──┼────┼──► HA MCP Server(s)
│                                                │  │  └──────────────────────┘  │    │  │
│                                                │  └──────────────────────────────┘   │  │
│                                                │                                      │  │
│                                                │  ┌──────────────────────────────┐    │  │
│                                                │  │  MQTT Bridge                 │    │  │
│                                                │  │  HA auto-discovery → state,  │────┼──► MQTT broker → HA
│                                                │  │  volume, mute, theme, cam,   │    │  │
│                                                │  │  speak text, PTT             │    │  │
│                                                │  └──────────────────────────────┘    │  │
│                                                │  ┌──────────────────────────────┐    │  │
│                                                │  │  Shodh Memory (:3030)        │    │  │
│                                                │  │  Hebbian long-term memory    │    │  │
│                                                │  └──────────────────────────────┘    │  │
│                                                └──────────────────────────────────────┘  │
└─────────────────────────────────────────────────────────────────────────────────────────┘
```

The Raspberry Pi handles all I/O — microphone capture, speaker
playback, the hub UI. The AI server orchestrates everything else:
voice-activity detection, the transcription cadence, speaker filtering,
language understanding, tool calls, speech synthesis, memory, MQTT.

Speech-to-text itself runs in a **separate `stt-service` container**
(its own model + GPU load, reachable over HTTP) so it can be slimmed out
of the AI-server image or placed on a different GPU/host. The AI server
keeps the latency-sensitive front-end local (VAD, buffering, the
partial/final cadence, speaker filter) and calls the remote service only
to turn an audio buffer into text. See
[Speech-to-Text engines](#speech-to-text-engines).

The only persistent connection between the Pi and the AI server is a
single WebSocket (`/ws/audio`) carrying raw PCM upstream and TTS audio +
JSON control messages downstream.

The diagram above is the **core voice loop**. In practice the system spans
more processes than two boxes — the AI server is the hub the rest connect
to:

| Node / container | Where | Role |
|---|---|---|
| **AI server** (`ai-server`) | GPU host | The hub: VAD front-end, conversation engine, MCP tools, TTS client, MQTT bridge, all REST/WS surfaces |
| **STT service** (`stt-service`) | GPU host (own container) | The heavy ASR model behind `RemoteTranscriber` — see [STT engines](#speech-to-text-engines) |
| **Hub RPi** (`audio-streamer`, `sendspin`) | Raspberry Pi | Mic/speaker I/O + the hub Chromium display (`/ws/ui`) |
| **Postgres** (`hal-postgres`) | with AI server | Persistent [conversation log](#conversation-log) (text + image thumbnails) |
| **Satellite gateway** (`hal-gateway`) | with AI server | Token-gated reverse proxy that exposes the satellite surface to the internet — see [gateway](#satellite-gateway-remote-access) |
| **Mobile satellites** (PAL app) | phones / tablets, anywhere | Paired companion apps over `/ws/ui` + REST; reach home on the LAN or the gateway when away |
| **Home Assistant + Mosquitto** | HA box | HA control (via MCP) + the MQTT broker the bridge publishes to |
| **Hermes agent** (`pal-hermes`) | with AI server | Runs every turn's agent loop (tools over MCP) on the local or cloud model PAL picks — see [the agent](#the-agent-hermes-local-or-cloud) |
| **vLLM** (`pal-vllm`) | GPU host | The local model: Qwen4-35B-A3B (FP8, 1M-token context) |
| **Wyoming TTS, go2rtc, Shodh memory** | with AI server | Speech synthesis, RTSP↔WebRTC, long-term memory |

---

## Pipeline walkthrough

1. **Continuous listening** — The Pi captures audio from the Anker
   PowerConf S330 USB speakerphone (48kHz stereo, FIR anti-alias
   filtered and downmixed to 16kHz mono) and streams raw PCM over
   WebSocket to the AI server.

2. **Always-on transcription** — The AI server runs Silero VAD
   (voice activity detection) and a configurable STT engine to
   transcribe everything said in the room. All transcriptions appear
   live on the web UI regardless of whether a command was issued.

3. **Speaker identification** — Resemblyzer voice embeddings
   distinguish human speakers from the AI's own TTS output, preventing
   the assistant from responding to itself.

4. **Wake word or always-on or push-to-talk** — Three modes:
   - **Wake word** (default): Transcribed text is monitored for the
     wake word. Only after detecting it does the system engage the
     LLM. A two-tone chime plays and the PAL eye flashes white as
     confirmation. A 10-second follow-up window allows natural
     back-and-forth without repeating the wake word.
   - **Always-on**: Set `WAKE_WORD=` empty to process every
     transcribed line through the LLM.
   - **Push-to-Talk**: External apps / hardware open a session via
     HTTP / MQTT / WebSocket; the session bypasses the wake word
     and runs the LLM on whatever was captured. See
     [Push-to-Talk](#push-to-talk) below.

5. **The agent, with multi-MCP tool calling** — PAL picks where the
   turn runs (local model or cloud, see
   [the agent](#the-agent-hermes-local-or-cloud)) and sends persona,
   time, memories and history to the **Hermes agent**, which runs the
   model-and-tools loop. The tools are discovered at startup from one
   or more MCP servers (typically Home Assistant and web search, plus
   PAL's built-in `LocalTools` server: `ui_set_theme`,
   `audio_set_volume`, `audio_toggle_mute`, `get_sun_times`,
   `speak_verbatim`, `show_camera`, `show_image`, `stream_camera`,
   `stream_rtsp`, `play_video`, `stop_streaming`, `show_calendar`,
   timers, intercom, …), plus any server added on the agent's settings
   page. The model searches for entities by friendly name, then calls
   HA services with the correct entity IDs. With the agent off or
   down, PAL's own tool loop does the same directly against vLLM /
   Ollama / the cloud model. The system prompt lives in
   `server/system_prompt.txt` — edit it to customise PAL's
   personality.

6. **Long-term memory** — Before each LLM call, relevant memories
   are recalled from [Shodh Memory](https://www.shodh-memory.com/)
   and injected into the prompt as context. After each exchange, the
   conversation is stored as a new memory. Shodh uses Hebbian
   learning and natural decay, so frequently referenced facts
   strengthen over time while irrelevant ones fade — like biological
   memory.

7. **Local TTS** — The response is synthesised via a Wyoming-protocol
   TTS service and streamed back to the Raspberry Pi for playback
   through the speaker (resampled to the device's native rate).

8. **Web UI with themes** — A modern glowing-eye interface
   with metallic bezel ring, animated eye, live transcription, AI
   responses, and state indicators. Seventeen themes spanning the
   AI-pantheon (`dark`/`sal`/`glados`/`mother`/`joi`/`kitt`/
   `cyberpunk`/`matrix`) and ambient aesthetics
   (`birch`/`odyssey`/`japandi`/`forest`/`sunset`/`material_you`);
   optional auto day/night switching driven by HA's `sun.sun`
   entity. See [`THEMES.md`](./THEMES.md) for authoring docs.

9. **Home Assistant integration** — When MQTT is configured, the AI
   server publishes HA Discovery messages so PAL appears as a single
   device exposing state, volume, mute, theme, a camera (the latest
   UI snapshot), text inputs that speak/command, PTT buttons,
   calendar buttons, and live runtime-config selectors. The
   audio_streamer captures the hub via the Chrome DevTools Protocol
   against the running hub Chromium and forwards a JPEG to the
   server every minute (live video frames, custom fonts, animations,
   masks, and filters all included — exact pixels, no html2canvas
   approximations).

10. **Multi-room audio** (optional) — A Sendspin sidecar on the Pi
    registers an [Open Home Foundation](https://www.openhomefoundation.org/)
    multi-room player in Music Assistant. PAL TTS and Sendspin music
    share the same PulseAudio socket; HA announcements duck the
    music via `module-role-ducking` while PAL speaks. Hardware
    volume buttons on the Anker target MA when music is playing and
    PAL TTS otherwise. See [Sendspin](#sendspin-multi-room-audio).

11. **Camera in the orb** — Ask PAL to show or stream any HA camera
    and it appears inside the eye (filling the area up to the
    metallic rim, with the bezel and crystal highlights still on
    top). See [Camera / video / image in the orb](#camera--video--image-in-the-orb).

---

## The agent: Hermes, local or cloud

Step 5 above runs on the **Hermes agent** (NousResearch hermes-agent, the
`pal-hermes` container). PAL decides *where* each turn runs; Hermes runs the
agent loop there:

```
voice / app / Round ─► PAL: STT, persona + time + memories + history, local-or-cloud
                         │ POST /v1/chat/completions   model = pal-local | cloud:<provider>/<model>
                         ▼
                       Hermes (:8642, compose network only) ── tools ──► MCP servers
                         │                                               ("pal" first: /agent-mcp)
                         ▼
                       PAL /api/agent-llm/v1 ─► vLLM (Qwen4-35B-A3B) | cloud provider
```

- **Local or cloud** — in order: a spoken choice (`engine_choice.py`:
  "cloud, …" / "ask the cloud …" / "…, ask the cloud" for one question,
  "local, …" to force local; "switch to the cloud" / "switch to local" for
  the rest of that device's conversation, until 5 quiet minutes — PAL
  confirms without calling a model); the global **Cloud Override** switch; a
  PAL Round's own *Cloud AI* setting (off / first 1–20 questions / always,
  `round_cloud.py`; set on the Round or its card in the phone app); else
  local. The cloud model is HA's
  "Cloud Model" select. A spoken cloud choice works even when a Round's
  budget is used up; a spoken local choice beats Cloud Override.
- **Models through PAL** (`agent_llm.py`) — Hermes' one provider is PAL's
  `/api/agent-llm/v1` proxy: `pal-local` → vLLM with thinking off,
  `pal-local-think` → vLLM with thinking, `pal-cloud` / `cloud:<p>/<m>` → the
  cloud provider with its key from `runtime/cloud_providers.json`. Hermes holds
  no cloud keys. A failed cloud turn finishes on `pal-local` (Hermes'
  `fallback_providers`).
- **Tools** (`agent_mcp.py`) — `/agent-mcp/mcp` serves exactly the tools PAL's
  own loop has (Home Assistant, web search, PAL's local tools) by proxying
  PAL's MCP client, so tool calls still go through PAL's single dispatch point
  (the intent guard sees them). Hermes' own terminal/file/browser/code
  toolsets are off. More MCP servers are added on the **`/agent` page**
  (`routes_agent.py`; LAN, and the app's Settings → PAL → Agent & tools),
  stored in `runtime/hermes_mcp.json`; saving restarts Hermes via
  `pal-llm-control`.
- **Other settings on the same page** (`settings.py`) — values HA and the
  apps don't show, kept in runtime config and applied live: the end-of-speech
  pause (`AudioPipeline.silence_threshold`), the follow-up window (after a
  question PAL accepts an answer without the wake word for N seconds), reply
  length (one extra line in the system prompt), the persona
  (`runtime/persona.txt` over `system_prompt.txt`), phone-call settings (read
  per call), the music pause, and the kiosk (`kiosk_settings` /
  `kiosk_reload` to the hub's audio_streamer, which acts on them itself:
  snapshot interval, CDP page reload). The page describes behaviour only.
- **Config** — PAL renders Hermes' `config.yaml` + `SOUL.md` into
  `server/runtime/hermes` (= its `/opt/data`) at boot and on every page change
  (`hermes_agent.py`). Shared secret: `HERMES_API_KEY` (PAL → Hermes, and
  Hermes → PAL's proxy + tools).
- **Fallback** — HA switch **Hermes Agent** off, Hermes unreachable, or an
  empty answer → PAL's own tool loop answers the turn (direct vLLM / cloud).
  The router model and OpenClaw are no longer used for PAL turns while the
  agent is on (OpenClaw can keep running for its own channels, e.g. Telegram;
  `pal-llm-control` keeps it pointed at the same vLLM model).
- **Diagnostics** — the HA LLM sensors describe the agent's turn: the proxy
  records every model call (time, time to first token, tokens; vLLM streams
  are asked for usage), and PAL sums the calls of the turn into *LLM Rounds*,
  *LLM Duration* (model time), *Tools Duration* (the rest of the agent's
  time), *Generation Speed* and *Prompt Eval Speed* (only the prompt growth
  since the previous call — vLLM's prefix cache holds the rest).
  *Conversation Engine* reads `hermes`, *Last Model* `hermes:pal-local` or
  `hermes:cloud:<provider>/<model>`, and *Context Usage* is the real prompt
  size of the last call against the context window. That prompt is ~85k
  tokens with ~110 tools, almost all of it tool definitions; the prefix
  cache makes later calls cheap (~0.1 s to the first token).

**Local model** — `pal-vllm` (`llm/docker-compose.llm.yml`) serves
`Qwen/Qwen4-35B-A3B-FP8` as `qwen4-35b-a3b` with a 1,048,576-token context
(NVFP4 KV cache, MTP speculative decoding, its n-gram table kept on the GPU),
started by **`pal-llm-control`** (`llm-control/app.py`). *LLM Context Size* and
*LLM Concurrency* (HA) set its context and concurrency (vLLM fixes both at
startup, so changing them restarts it).

**Intent hints + guard** — tool-shaped phrases (show/hide the conversation
log, start/cancel a timer, pair a device) are matched by `_INTENT_HINTS`
in `conversation.py`. The match does **not** bypass the LLM: it appends a
one-line steering note to the engine input (history stays clean) and arms
a post-turn guard that calls the tool directly if the model didn't, so the
deterministic action still happens at full engine quality.

### Claimed but not done

A small model sometimes answers "turn on the office lights" with "they're on"
without calling any tool. Every tool the agent uses goes through PAL's agent
MCP server, which records the call, so `action_check.py` can tell: when a
request to change something gets a reply that says it's done and the turn
made no tool call, PAL asks the agent once more with a plain note ("you
called no tool, nothing changed, do it now"). If it claims it again without
acting, PAL tells the user nothing was changed instead of passing the claim
on. Voice and web chat turns both go through this check. Questions ("are
the lights on?") and clarifying replies ("which light?") are left alone.

---

## Speech-to-Text engines

STT runs in its own **`stt-service`** container (port **8770**). The AI
server talks to it through a `RemoteTranscriber` (engine `remote`) that
POSTs a raw float32 16kHz PCM buffer to `/transcribe` and gets back
`{"text": ...}`. The split keeps the heavy ASR model (faster-whisper /
NeMo, CUDA, model weights) out of the AI-server image and lets STT run on
a separate GPU or host.

**What stays in the AI server (local, latency-sensitive):** Silero VAD,
audio buffering, the partial/final transcription cadence, and the
resemblyzer speaker/echo filter. Because the cadence stays local, live
~0.5 s partials are preserved without any streaming protocol — the
pipeline simply calls `transcribe()` repeatedly (partials on a 0.5 s
tick, the final on 1.5 s of silence), and each call is one small HTTP
round-trip. If the `stt-service` is unreachable, `RemoteTranscriber`
returns an empty string rather than raising, so the pipeline degrades to
"no transcript" instead of wedging.

**What runs in `stt-service`:** the same two engines as before, selected
via `STT_ENGINE` / `STT_MODEL` **on the stt-service**:

| Engine               | Models                                                                | Speed       | Best for                                  |
|----------------------|-----------------------------------------------------------------------|-------------|-------------------------------------------|
| `whisper` (default)  | `large-v3-turbo`, `large-v3`, `medium`, `base`                        | Baseline    | Accuracy, multilingual, noisy environments|
| `nemotron`           | `nvidia/parakeet-tdt-0.6b-v2`, `nvidia/parakeet-ctc-1.1b`             | ~21x faster | Real-time streaming, low latency          |

```ini
# .env — the stt-service engine/model (the AI server is pinned to STT_ENGINE=remote)
STT_ENGINE=whisper
STT_MODEL=large-v3-turbo
# Optional: where the AI server reaches the STT service
STT_REMOTE_URL=http://stt-service:8770
```

`stt-service` reuses `server/app/transcriber.py` (the same
`WhisperTranscriber` / `NemotronTranscriber` classes, COPYd in at build
time — single source of truth). It loads and **warms** the model at
startup (one dummy inference on 1 s of silence) and keeps it resident, so
the first real request doesn't pay the cold-start tax for CUDA kernel JIT
and cuDNN autotuning. Models are cached in a Docker volume across
restarts. The AI server waits for the service's `/health` at startup but
treats it as non-fatal.

---

## Push-to-Talk

PTT opens a session that bypasses the wake-word check and runs the
LLM on the captured audio when the session ends. Three trigger
surfaces — all share one server function:

- **HTTP** `POST /api/ptt/{start,end,cancel}` — see [`API.md`](./API.md#push-to-talk)
- **WebSocket** `/ws/ptt` — JSON `{type:"start"|"end"|"cancel"}`
- **MQTT** `hal/<device>/ptt/{start,end,cancel}` — see [`MQTT.md`](./MQTT.md#push-to-talk)

The session is owned by the **first** trigger to send `start`; the
first `end` (or 20 s safety timeout) closes it. While a session is
open:

- If TTS is playing, it's cancelled mid-stream (PyAudio write loop
  honours a flag set by `tts_cancel`).
- If the mic was muted at rest, it's auto-unmuted (and restored on
  end).
- `conversation._wake_detected` is flipped so STT output flows into
  the command buffer.
- The hub receives `ptt_active=true` so the PTT chip + circular
  orb aura show up.

On end, `audio_pipeline.force_finalize()` flushes whatever the VAD
has been buffering through STT immediately (no 1.5 s silence wait),
then `conversation.on_silence()` runs the LLM exactly like a
wake-word turn. If `end` arrives less than 100 ms after `start` it's
treated as a debounce bounce — buffer is dropped, no LLM call.

Source: `server/app/ptt.py`.

---

## Camera / video / image in the orb

PAL can paint any image — HA camera snapshot, live WebRTC stream, or
arbitrary URL — inside the eye, filling the area up to the metallic
rim while keeping the bezel and crystal highlights on top. Five
modes, all mutually exclusive (newest replaces previous):

- **HA camera snapshot** — `show_camera(entity_id, duration_s=150)`
  fetches a single JPEG via the HA MCP server and displays it for
  5–900 s (default 150).

- **HA camera live stream** — `stream_camera(entity_id, duration_s=300)`
  opens a WebRTC peer connection. The hub owns the
  `RTCPeerConnection`; the server proxies SDP/ICE between hub and
  HA's `camera/webrtc/offer` subscription. Default 5 min, max 30.
  End early with `stop_streaming` ("stop streaming", "stop the
  video", etc.). Audio is dropped (video only).

- **Arbitrary RTSP live stream** — `stream_rtsp(rtsp_url, duration_s=300)`
  takes any RTSP URL (with optional inline credentials) and streams
  it via the bundled go2rtc sidecar. The server registers a
  temporary stream in go2rtc, then exchanges a non-trickle SDP
  offer/answer through go2rtc's HTTP API (hub waits for ICE
  gathering to complete before sending the offer; candidates are
  bundled in the SDP). Same `stop_streaming` ends it.

- **HTTP video / HLS** — `play_video(url, duration_s, loop, muted)`
  plays an MP4 / WebM / HLS playlist directly in the hub's
  `<video>` element. No server-side fetching, no transcoding — the
  browser handles playback. HLS is detected by `.m3u8` and routed
  through hls.js; everything else uses native `<video src>`. Audio
  plays by default and **auto-ducks while PAL is speaking**, then
  restores the user's muted preference when PAL goes back to idle.

- **Arbitrary image push** — `show_image(url, duration_s=60)` from
  the LLM, or publish to MQTT `hal/<id>/image/set` (URL, binary
  JPEG/PNG/GIF/WebP, or JSON wrapper), or write to the
  `text.<id>_show_image` HA entity. Server-side URL fetcher caps
  responses at 8 MB and 10 s, refuses non-image content types, and
  auto-attaches `HA_TOKEN` when the URL starts with `HA_URL`.

Streaming requires HA 2024.11+ (built-in go2rtc) and a Long-Lived
Access Token in `HA_TOKEN` plus `HA_URL`. See [`API.md`](./API.md)
and [`MQTT.md`](./MQTT.md) for the exact endpoints.

---

## Conversation log

Every user turn, assistant reply, proactive announcement, and orb image is
appended to a persistent **PostgreSQL** log (`server/app/conversation_log.py`,
`hal-postgres` container). The schema self-migrates on connect (idempotent
`ALTER … IF NOT EXISTS`), so there is no migration framework. Image rows
store a ≤512px JPEG thumbnail (`image BYTEA`); pages never ship the bytes —
the hub/app view lazy-loads them via `GET /api/conversation/log/image?id=`.

The log view (`rpi/web/conversation_log.js`, shown on the hub and in the
app) paginates by keyset (`before_id`, 100 rows/page, capped at 1500
rendered rows). On mobile, image thumbnails are tappable into a
pinch-to-zoom lightbox. Writes never raise — a DB hiccup degrades to
warn-and-drop so a turn is never broken.

---

## Alarms

`server/app/alarms.py` (`AlarmManager` on `state.alarms`) + `alarm_tools.py` (`set_alarm`,
`list_alarms`, `cancel_alarm`, `stop_alarm`). Alarms are kept in `runtime/alarms.json` (0600):
`time` (HH:MM, the server's local time), either `date` (one-off) or `days` (repeating weekdays,
with an optional one-day `skip`), a `label`, and `targets`: `[]` = everywhere, else `hub`,
`kiosk:<id>` and `dev:<public_id>` (pairing public ids, resolved to tokens when it rings, so a
re-paired device keeps nothing stale). A 1 s scheduler fires each alarm once per minute (or per
snooze instant); an alarm missed by more than 2 minutes is dropped.

A ringing alarm (`Ringing`, cancelled on stop) runs `deliver()` every `RING_EVERY_S` (60 s) for up
to `RING_FOR_S` (5 min): `alarm_ringing` to its screens (hub via `_push_to_rpi` + the audio
streamer's forward allowlist, satellites via `send_to_device`, extra kiosks), the line with the
timer beeps prepended (`alarm.prepend_alarm`) through `announce_on_hub` / `speak_to_satellites(only=…)`
/ `kiosks.speak_all(only=…)`, and on the first ring the activity log and `push_announcement(tokens=…)`
(only the targeted closed apps). Stopping, from any source, sends `alarm_stopped` to the same
screens. Sources: the `stop_alarm` tool (intent hint + guard, active only while something rings, so
a bare "stop" means the alarm), and `{"type": "alarm_stop", "alarm_id", "action": "stop"|"snooze"}`
from `/ws/ui` satellites, the hub (`/ws/audio`, forwarded by the audio streamer) and extra kiosks →
`main.handle_alarm_stop`. Snooze = a one-off copy at now + 9 min. A screen that (re)connects mid-ring
gets `alarm_ringing` again (`replay_alarms`; the audio streamer also replays it to a reloaded page).

Screens: `rpi/web/alarm_overlay.js` (hub + apps; full-screen Stop / Snooze), PAL Round
`ui_alarm_show` (any button press stops it too).

## Bucket list

`server/app/bucket_list.py` keeps the list in `runtime/bucket_list.json` (0600, rewritten
atomically under a lock). Items are only ever added as said. Every change calls the store's
listeners, and `main.py` turns that into a `bucket_updated` message to the hub
(`_push_to_rpi`, forward-allowlisted by the audio_streamer) and every satellite
(`broadcast_force_action`), so an open view refetches.

The agent tools (`bucket_tools.py`) are local tools, so the same set reaches voice turns,
Hermes (through the agent MCP), the LAN MCP server (`mcp_server.py` wrappers) and the remote
MCP tiers. Items are named by id or by a few of their words; an ambiguous match makes the tool
ask which. In a web chat turn every bucket tool replaces the turn's bucket card, so a reply
carries one card with every item the turn touched. Voice intent hints ("add X to my bucket
list", "show/hide the bucket list") steer the model, and the guard calls the tool when the
model doesn't.

**The morning tidy-up** (`run_daily`) checks once a minute whether today's run, at
`bucket_organize_time` in house-local time, is due. It sends the open items, the recently
finished titles and the current categories to the local model (vLLM, thinking off,
temperature 0.2) and asks for a JSON plan: categories in order, and per item a title,
category, details, priority, order and `merge_into`. `apply_plan` is defensive. It ignores
unknown ids, keeps items the plan skipped as they were, and never touches `text` or `status`.
A merge folds the duplicate's wordings into the kept item's `merged` list before removing it.
An answer that isn't a usable plan changes nothing, and the run is retried after 15 minutes.
"Tidy it up now" (settings page, apps, tool) runs the same thing at most once a minute.

**Attachments** (`bucket_media.py`). A link is attached at once and previewed in the
background by `link_preview.py`, which is written for a home network. It allows http(s)
on ports 80/443 only and follows redirects by hand. Every hop is resolved and refused
unless all of its addresses are public, and the connection goes to the checked address
(Host header + SNI), so DNS rebinding can't reach the LAN. Reads are capped (HTML 1 MB,
image 8 MB), and the preview image is re-encoded and stored locally. Photos go through the
web chat's image sandbox (PIL in an isolated subprocess). Videos are moved aside as `.in`
files (never served) and transcoded one at a time with the web chat's ffmpeg settings. An
item with no words gets a placeholder title from its first link or its media; the
organizer sees link titles and descriptions and names the item properly. Each stored photo
(and each video's poster frame) is shown to the same local model in the background, one
at a time, at 1024 px. Its JSON answer goes on the attachment as `seen`: a description,
a place only when clearly recognized, an activity, keywords, readable text and a
bucket-list-style `wish`. A wordless item takes the `wish` as its placeholder title. The
organizer and the agent get `seen` in the attachment line instead of a bare "photo", so
pictures drive the title, category and details, while the user's own words still win.
Pictures with no `seen` yet (the model was down, or older items) are looked at before each
tidy-up. An unusable answer is retried up to three times. `seen.v` is the prompt version:
pictures seen by an older prompt are looked at again.

**To-dos from voice notes** (`note_bucket.py`). After `/api/satellite/note` stores a note, a
background task asks the local model (`model_caller`) for the things to do in it (everyday
to-dos and someday wishes; the list holds both), given the open titles its audience already
sees, and adds each with the note's owner/privacy (`added_by` = the device). Facts and thoughts
add nothing. It never delays or fails the note; settings
page `notes_to_bucket` (default on) switches it.

**Dates from pictures → calendar** (`bucket_calendar.py`). The same look also returns
`event` when a picture clearly shows one dated event (an appointment card, a ticket, an
invitation, a booking), with a year inferred from today when none is printed. PAL then adds
it through Home Assistant's `calendar.create_event`. Where it goes is a setting, and an
empty value means automatic (the default). For shared items the setting is the settings
page's `bucket_calendar`. On automatic, the local model picks among the calendars that take
new events (`supported_features` has CREATE_EVENT, so subscribed and holiday feeds are left
out), or picks none. It is given the event, the household's names and the calendar names,
and its answer must be one of those ids. For private items the setting is the owner's
`calendar` (Household card; an admin or that person sets it). On automatic, a private item
only goes to the single writable calendar whose name contains that person's name. That is
decided in code, never by the model, so a private event can't land in a shared or someone
else's calendar. `off` means never, and a calendar id means always that one. Only dates from today up to two years ahead are added: timed events last an hour
unless an end time is printed, and the rest are all-day. The outcome stays on the attachment
as `calendar` {entity, name, title, start, all_day, status added|exists|failed}. An event the
calendar already has (same time, similar name) is marked `exists`. A failure, or "none fits"
(status `none`), records the setting it was decided under and is reconsidered only when
that setting changes. On automatic it is also reconsidered once the house's writable
calendars change, so a house with no calendar (or with Home Assistant unreachable at the
time) catches up when one appears. Choosing a calendar
runs `sync_all`, so dates already seen go in at once, and the morning tidy-up runs it too.
The list views show an "In <calendar> · date" badge, and the agent and the organizer see it
in the attachment line. A merge moves the
duplicate's attachments onto the kept item. Android's share target is a native
`ShareActivity` that reads the token and the home/gateway choice from the widget's
encrypted store, so sharing never boots the WebView. The iPhone's is a share extension
(`mobile/ios/App/PALShare`, "Bucket list" with PAL's icon) doing the same two requests; the
app hands it the bases and token through a keychain item in an access group both share
(`PalShareStore`, written by the iOS `PalWidget` plugin on every launch). It re-encodes HEIC
photos as JPEG before sending.

---

## People and privacy

`people.py` keeps the household (`runtime/people.json`, 0600): people (`p…` ids, `admin`),
which device (pairing public id, never the token) is whose, pending "this is me" / lend
requests, and current lends. Anything stored per person carries `owner` (a person id, `""` =
household) and `private`; `people.visible(item, person)` is the one rule.

**Who is asking** is a contextvar, `people.current` (a `Caller`: `person`, `hide_private`,
`writer`), set where calls come in and read by the tools and routes:

| Entry point | Caller |
|---|---|
| Voice / app turn (`conversation.on_silence`) | the origin device's person (`caller_for_token`) |
| Hub turn | household; a recognised voice (`voice_id.py`) is only the `writer` (owns what it adds) |
| Web chat turn | the session's person (set when a phone approved the sign-in) |
| Hermes' tool calls (`agent_mcp`) | the one turn in flight (`people.turn_caller`); two at once → household |
| Remote MCP | the grant's person |
| HTTP routes | the Bearer / `?token=` device (`person_for_request`) |
| Anything else (LAN MCP, scripts) | household |

Hermes' calls carry nothing that ties them to a turn, hence the in-flight registry and the
fail-closed rule. `hide_private` (setting `people_private_local`) makes a cloud turn or a Claude
connection see shared things only, while what it adds is still owned.

Per-person data: bucket items, voice notes and conversation-log rows (`owner`/`private` columns,
filtered in SQL), the rolling history (entries stamped with their owner; others' turns are
left out of a turn's context and out of the shared summary), Shodh memories (`<user>:<person>`
store, recalled together with the household's), and the morning organizer (each audience
organized separately, its own note). A private voice note's `note_added` goes only to its
owner's devices.

Management (`routes_people.py`, settings page *Household*): admins, or anyone while
`setup_open()` (no admin owns a device yet). Pairing invites carry a person through
`/api/pair/redeem`. Voice lessons run at the hub (`/api/people/voice/learn`): for a minute,
human utterances there feed the speaker's profile and are not requests.


**A phone paired again keeps its person.** Pairing again happens when the app loses its
key, for example after a reinstall or a move to another signing team. When a new pairing
registers a push token that an older pairing held (`PairingManager.same_install`, in
`/api/pair/push-register`), `People.carry_over` gives the new pairing the old one's person
and returns the old pairing to the household. Nothing moves if the new pairing already has
an owner. A token that can't be read (like a new Apple team's) won't match, so the Household
list also shows each device's last use. `last_seen` is updated by `is_valid_token` and
written at most every 6 hours, and a device unused for 30 days or more is flagged as stale.

## Voice timers

`server/app/timers.py` (`TimerManager` on `state.timer_manager`) runs
in-memory voice timers named in the local language ("Timer 1", "Timer 2", …
from runtime templates). The originating device shows a last-10-seconds
countdown in its orb; when a timer finishes, `announce_everywhere()` speaks
the finish line on **every** device (hub + all satellites) with a
prepended alarm beep (`server/app/alarm.py`). Timers are mirrored to
pre-created HA helpers `timer.pal_timer_1..5` (PAL is the source of truth);
>5 concurrent are tracked but unmirrored. Timers do **not** survive an
ai-server restart (startup best-effort cancels the HA pool to avoid ghosts).

---

## Mobile satellites & pairing

The **PAL** companion app (Capacitor, `mobile/`) reuses the hub display
(`rpi/web`, copied into the app bundle) and connects as a **satellite**:
the same `/ws/ui` feed the hub uses, plus a satellite-only REST surface
(server TTS, MJPEG camera fallback, photo frame, conversation log).

Pairing (`server/app/pairing.py`) trades a short-lived 6-digit code shown
on the hub for a long-lived device **token** (32-byte urlsafe, persisted
to `pairing_tokens.json`). The app stores the token in the iOS
Keychain / Android Keystore (`@aparajita/capacitor-secure-storage`), never
in the plaintext config blob. Token auth is opt-in server-wide
(`HAL_REQUIRE_TOKEN`); satellite-only routes always enforce it. The server
tracks connected satellites in `state.satellite_ws` (`token → WebSocket`),
which doubles as the "is this device's app open?" signal used by push.

Tokens carry a **scope**, enforced per-route on the server (the gateway edge
only checks validity): `full` (phones; unrestricted) or `watch` (command +
status + push-register only — everything else 403, and `/ws/ui` closes with
`4403` rather than degrade a scoped token to a tokenless mirror). A full
token mints a scoped child via the LAN-only `POST /api/pair/derive` — the
phone-vouches-for-the-watch enrollment primitive; children can't chain,
`full` isn't derivable, and each child revokes independently.

### Watch apps (Apple Watch + Pixel Watch)

Two **native** standalone watch apps — `mobile/ios/App/PALWatch` (SwiftUI) and
`mobile/wear` (Kotlin/Compose, a separate Gradle project). No Capacitor/WebView
on either platform. Shared flow: **dictation → `POST /api/command`
(`wait_reply: true`) over the gateway HTTPS base → PAL's reply in the same HTTP
response + a wrist haptic.** `wait_reply` exists because the `watch` scope has
no `/ws/ui` reply channel; the gateway proxy timeout is 100 s to cover the
turn's 90 s cap, and the turn routes to its own token so the **hub stays
quiet** (like a satellite).

- **Dictation:** Apple Watch uses the system dictation screen (watchOS ships no
  Speech framework, so no in-app recognizer — audio leaves only as final text);
  the Pixel does in-app live recognition (`SpeechRecognizer`, network-backed on
  the Pixel Watch 3 today).
- **Enrollment:** each watch self-enrolls by typing the hub's 6-digit code →
  `POST /api/pair/redeem` with `scope: "watch"` (LAN-only, cleartext — hence
  the iOS ATS exception / Wear `usesCleartextTraffic`), persisting the scoped
  token on the watch.
- **Push haptics:** the Pixel registers its own FCM token (`/api/pair/push-register`)
  — "another android device" to `FcmSender`, no server change, `NO_BRIDGING` to
  avoid doubling; the Apple Watch gets PAL pushes free via iPhone notification
  mirroring.
- **Quick-launch:** a Pixel **Tile** (swipe → tap → listening) and an Apple
  Watch **complication** (`mobile/ios/App/PALComplication`, a WidgetKit
  app-extension embedded in PALWatch).

Build/deploy gotchas (watchOS portal registration + tunnel flakiness; Wear adb
quirks) live in `mobile/README.md`.

---

## Satellite HA cards + layouts

Satellites can place Home Assistant Lovelace cards on their display and move
the orb, clock, transcript and response, with separate portrait and landscape
layouts stored per device on the server. Ported from the docker-home launcher.

- **Server** — `ha_bridge.py` owns ONE dedicated HA WebSocket (its own
  reconnect loop; never `state.ha_ws`, so WebRTC streaming and the photo frame
  are unaffected) with a full state cache. Each satellite *retains* the entity
  ids on its screen over `/ws/ui` (`ha_retain`) and gets only those changes;
  relayed subscriptions keep a bridge-local id across HA reconnects. Reads and
  service calls go through `/api/ha/*` (`routes_ha.py`, `ha` scope);
  `/local` + `/hacsfiles` are proxied for custom-card scripts. Layouts live in
  `layouts.py` (`runtime/satellite_layouts.json`, keyed by public id).
- **App** — `mobile/src/ha` renders every built-in card type natively in the
  PAL theme (each card re-renders only on its own entities) and runs HACS
  `custom:` cards with a bridge-backed `hass`. `mobile/src/layout` lays items
  on a square-cell grid (6 portrait / 12 landscape columns) between the gear
  row and the input bar; the orb is positioned + scaled in place, never moved
  in the DOM. No saved layout = the stock phone look. Settings → Layout opens
  the drag/resize editor (cards from a dashboard, an entity search, or YAML).
- **Remote** — the gateway allowlists all of it, *including service calls*: a
  paired token can control HA entities directly, not only through the LLM.

---

## Custom orbs

The orb's in-eye media is the active theme's `state_videos` by default. Users
can add **custom orbs** from a satellite (Settings → Orb → New orb): a name,
a required idle video/image and optional listening/thinking/speaking media.
`orbs.py` normalises uploads with ffmpeg (480² H.264 / 720² JPEG — playable on
the hub's Chromium and iOS alike) under `runtime/orbs/`. The selection is
global — the hub, every satellite, and the HA **Orb** select — pushed as
`set_orb` (cached + replayed by the audio_streamer like weather; media proxied
through the RPi at `/orbs/...`). A satellite can stop following the hub and
show its own orb. `rpi/web/state_videos.js mountOrbMedia` renders both theme
clips and custom orbs; a custom orb survives theme changes.

---

## Satellite gateway (remote access)

`gateway/gateway.py` (`hal-gateway` container, `:8766`) is a tiny aiohttp
**reverse proxy** that lets paired phones reach PAL from the internet while
the AI server stays LAN-only. It reimplements nothing: it forwards an
explicit **default-DENY allowlist** of satellite routes (+ the `/ws/ui`
upgrade) to `ai-server:8765` and 404s everything else. The home-control
surface (pairing mint/redeem, speak, display, volume, PTT, MCP, MQTT) is
simply absent from the allowlist, so a token can only ever be minted at
home.

Token-gated routes are validated at the edge by an auth subrequest to the
server's own `GET /api/pair/status` (30s positive cache). The gateway holds
**no secrets** — compromising it yields only a LAN network position.
Exposure is via a Cloudflare Tunnel (e.g. `pal.martinez.sh` →
`http://…:8766`). The app stores both bases and fails over: `boot.ts`
probes the home `/health` (2s) and uses the gateway only when home is
unreachable, re-probing on resume. See the gateway runbook in `CLAUDE.md`.

```
                  ┌────────────────────── home LAN ──────────────────────┐
                  │   hub RPi ──/ws/audio──►  ai-server:8765  ◄─► HA/MQTT │
                  │                                  ▲                      │
  satellite ──────┼──── /ws/ui + REST (token) ───────┤                      │
  (home Wi-Fi)    │                                  │  allowlist +         │
                  │                                  │  edge auth           │
                  │                         hal-gateway:8766 ───────────────┘
                  └──────────────────────────────▲───────────────────────┘
                                                 │  Cloudflare Tunnel (wss/https)
  satellite ───────────────────────────────────┘
  (away / cellular)

  · · · · · · · · · · · · · · · · · · · · · · · · · · · · · · · · · · · · · · ·
  push:  ai-server ──► APNs / FCM ──► device   (reaches it anywhere; NOT via the gateway)
```

A satellite on home Wi-Fi talks **straight** to `ai-server:8765` (`/ws/ui` +
the satellite REST surface). Away from home it routes the **same** calls
through the Cloudflare Tunnel → `hal-gateway:8766`, which allowlists and
edge-authenticates them before forwarding to the unchanged `ai-server`. Push
delivery is a third, independent path: the server calls APNs/FCM directly and
Apple/Google deliver to the device wherever it is — the gateway isn't involved
(only the later signed-image *fetch* rides back through it).

---

## Push notifications

When a paired device's app is **closed** (its token is absent from
`state.satellite_ws`), PAL delivers native push notifications for three
event classes — **speak** announcements, **finished timers**, and **orb
images** — via **APNs** (iOS) and **FCM** (Android). The dispatch layer
(`server/app/push.py`) is transport-agnostic; credentials live in
`server/runtime/push_providers.json` (APNs `.p8` + FCM service account,
hot-reloaded, never logged).

Images ride as an **inline thumbnail**: the push carries a short-lived
HMAC-**signed URL** (`/api/push/image/{id}.jpg`) that the device fetches
from the gateway — the image bytes come from your own infrastructure, never
Apple/Google; only the notification + URL transit them. On iOS a
Notification Service Extension (`mobile/ios/App/NotificationServiceExtension/`)
downloads and attaches the image; on Android FCM's `notification.image`
renders BigPicture natively. Push delivery itself bypasses the gateway
(APNs/FCM reach the device anywhere). The signed-image route is the one
public, *server*-signature-gated entry in the gateway allowlist, so the
gateway stays secret-free. Devices register their token via
`POST /api/pair/push-register` after pairing and on each launch.

---

## House phones (Asterisk)

`server/app/phone.py` + `routes_phone.py`. An Asterisk extension dials
`Dial(WebSocket/pal/c(slin16)f(json)v(caller=…))`. Asterisk opens
`ws://<ai-server>:8765/ws/phone` and streams the call as 16 kHz PCM. Each call
runs as a `PhoneCall`:

```
caller audio ─► Endpointer (Silero VAD, 32 ms windows; 0.7 s of silence, or
                no audio for 0.7 s, ends an utterance)
            ─► transcriber (the hub's STT service)
            ─► run_private_turn(origin "phone:<caller>")
                   = the watch's wait_reply path: on_silence() runs a normal
                     turn; the reply comes from history and the audio from the
                     satellite TTS cache (send_to_device is a no-op for a
                     phone origin, so the hub stays silent)
            ─► TTS WAV → 16 kHz PCM → START_MEDIA_BUFFERING, whole frames,
               STOP_MEDIA_BUFFERING (Asterisk re-times it)
```

- **Barge-in**: speech that starts during playback sends `FLUSH_MEDIA`. The
  first 0.4 s of playback is ignored so the line's own echo can't cut PAL off.
- **Ending**: "goodbye" plays "Goodbye." then sends `HANGUP`. So do 2 minutes
  with nobody talking (`PAL_PHONE_IDLE_S`) and a 30-minute cap.
- **Spoken cues and memory** work per line: "switch to the cloud" is keyed by
  the `phone:<caller>` origin, and the conversation thread is PAL's one shared
  thread.
- A new utterance that arrives while PAL is still answering is ignored.
- **Phonebook and putting calls through** (`phonebook.py`, `phonebook_tools.py`):
  `runtime/phonebook.json` maps names to the house's extensions, used only on phone calls (outside numbers
  are refused until there's a line out). The agent fills it in through
  `phonebook_save`. A call's standing note lists it and names the calling extension so
  PAL can learn it. Outside a live call (hub, apps, web chat) the note is empty and
  the tools refuse. `forward_call` (steered on phone
  turns by `_phone_call_hint`, which replaces the intercom hint) records the target
  for the call id that the dialplan passed in `v(call=${UNIQUEID})` (memory only,
  60 s). PAL then hangs up its leg after the reply. Dial's `g` option keeps the
  caller in the dialplan, which `CURL`s `POST /api/phone/forward {call}` (LAN only,
  never proxied; `PAL_PHONE_KEY` if set) and rings the extension it returns. If
  nobody answers, the caller goes back to PAL with `missed=<ext>` ("Nobody answered
  at Kitchen").

---

## More than one kiosk

`server/app/kiosks.py`. The main kiosk keeps its own path (`state.audio_websocket`,
`state.pipeline`, PAL's own HA device). An extra Pi sets `KIOSK_ID` / `KIOSK_NAME`.
It then connects to `/ws/audio?kiosk=<id>&name=<name>&rate=<hz>`, and its
snapshots go to `/api/snapshot?kiosk=<id>`.

- **Its own ears**: one `AudioPipeline` per kiosk with its own Silero VAD. The STT
  client and speaker filter are the main pipeline's (no second model load). The
  wake word and follow-up window are kept on the `Kiosk` object (`hear` / `claim`,
  the same rules as `ConversationManager.process_text`). Voice lessons stay on the
  main hub (no `voice_hook`).
- **Its turns** are private turns with origin `kiosk:<id>`
  (`conversation.run_private`, like phone calls). `main.send_to_device` routes
  `kiosk:` tokens to that kiosk's socket, so the turn's state, its reply text,
  timer countdowns and the log/notes/bucket views reach only it. The reply audio is
  taken from the satellite TTS cache and sent as `tts_start`, bytes and `tts_end`.
  The kiosk's own pipeline is muted for the echo until `tts_finished`.
- **Household messages**: `send_to_satellites` (behind `broadcast_force_action`)
  and `speak_to_satellites` also call `kiosks.broadcast` / `speak_all`. Themes, orb,
  weather, calendar, pictures, notes, bucket updates and announcements therefore
  reach every kiosk. Live streams, WebRTC and `tts_play` are left out.
- **One turn at a time**: `ConversationManager.turn_lock` covers `on_silence`
  and `run_private`. A private turn claims only its own text and puts the hub's
  half-heard words, wake and follow-up straight back (`_after_claim`). Only hub
  turns open the hub's follow-up window. Phone, watch, satellite and HA `command`
  turns use `run_private` too, so before this, overlapping turns could cross-route
  replies.
- **Home Assistant**: one device per kiosk (`<device_id>_kiosk_<id>`,
  `via_device` PAL). Topics are under `hal/<device_id>/kiosk/<id>/…`, with one
  wildcard subscription that calls `kiosks.control`. Availability needs both PAL's
  and the kiosk's own. `runtime/kiosks.json` keeps the names and per-kiosk settings
  (orientation, orb side, start muted, volume). Forgetting a kiosk publishes empty
  discovery configs.
- **Not yet on extra kiosks**: live camera video (`stream_camera` falls back to a
  snapshot), intercom calls, voice lessons, the HA push-to-talk buttons. If two
  kiosks hear the same "hey PAL", both answer.

---

## Web chat

A browser chat with PAL (`webchat.py`, `routes_webchat.py`, page in
`webchat_static/`), reachable from the internet through the gateway: on a path
(`/chat`) or on its own hostname.

- **Sign-in** (QR, approved by a paired app): the browser asks for a login
  request and gets a QR holding a one-time 256-bit request id, a 6-symbol
  match code, and a cookie with a separate 256-bit browser secret. The app
  (`mobile/src/overlay/webchat-scan.ts`, jsQR / BarcodeDetector) scans the QR,
  looks the request up with its pairing token, shows device + address + match
  code, and allows or denies it. The settings page can do the same by match
  code. The browser, polling with its secret, receives a 256-bit session
  cookie once. Requests live 2 min in memory; sessions 24 h, stored as
  SHA3-256 hashes in `runtime/webchat.json` (0600). Seeing a QR approves only
  the browser that showed it.
- **The apps' chat button** (`mobile/src/overlay/chat.ts`): the app is already a
  paired device, so it skips the QR. `POST /api/webchat/app-link` (Bearer, `webchat`
  scope) returns a one-time 256-bit code (60 s, single use, memory only; 10 per device
  per 10 min) and the public chat address. The app opens
  `<chat>/api/login/link?code=…` in an in-app browser (`@capacitor/browser`:
  SFSafariViewController / Custom Tabs). That route trades the code for a session of
  the device's person and 303s to the chat page (no-store, no-referrer), so the code
  never stays in the address bar. At home `<chat>` is the server's `/webchat`;
  through the gateway it's `PAL_WEBCHAT_URL`. A used or stale code lands on the page
  signed out.
- **Turns**: each browser has its own thread (`runtime/webchat/<id>/`). A turn
  builds PAL's persona + time + memories + a web-chat note, the thread's last
  20 messages (older media become a short note) and this message with its
  images as `image_url` parts (videos as 6 stills), and runs it on Hermes with
  all tools — local, or the cloud on a cue or with the override on. Web turns
  run one at a time (`turn_lock`).
- **Media out**: while a web turn runs, `state.webchat_sink` is set, and
  `media._dispatch_show_image` / `_dispatch_play_video` deliver into the chat
  instead of the hub (videos are fetched and re-encoded server-side). Live
  camera streams can't be shown there; the model is told to use snapshots.
- **Entity cards** (`webchat_cards.py`): `agent_mcp` reports every tool call
  of a web turn to the sink. Entity ids of the card domains are collected
  from two places:
  - the call's arguments (`light`, `switch`, `climate`, `media_player`);
  - the result, for search results or lists, but only those whose name the reply mentions.

  After the turn, PAL reads their states from Home Assistant's REST API
  (0.8 s after an action, so devices can report). It turns each state into a
  card of plain values: the colour is rebuilt from the RGB numbers or the
  kelvin, and a player's artwork is fetched from HA and re-encoded like any
  image. Cards are stored on the assistant message (≤ 6), and the page draws
  them with DOM nodes only.
- **Calendar preview**: in a web turn, `show_calendar`'s chat version
  (`local_tools_register.web_calendar`) adds `webchat_cards.calendar_card(data)`
  to the sink. That card holds the range and every event as plain
  dates/times in the house's local time, with location and notes. The tool
  tells the model the card is in the chat, so its answer stays short.
  Schedule questions ("what do I have tomorrow") get a hint toward the
  calendar tool, but the guard doesn't force a call.
- **Header orb**: `GET /webchat/api/orb` lists the hub's orb media (custom
  orb, else the chat theme's `state_videos`, else a CSS-drawn orb); the page
  switches listening / processing / speaking from the chat's own activity.
- **Uploads** are never served back as sent: images are re-encoded by a
  separate Python process (Pillow), videos by ffmpeg (≤ 720 px, ≤ 180 s), each
  under CPU / memory / file-size rlimits and a timeout.
- **Gateway**: `GATEWAY_CHAT_PATH` (e.g. `/chat`) maps `<path>/…` on any host
  to `/webchat/…`, and a Host in `GATEWAY_CHAT_HOSTS` sees only the chat
  routes at its root. Only the chat's own routes pass either way; the
  server's `/webchat` is never reachable directly. `X-Forwarded-Prefix` scopes
  the cookies to the chat's path. The page sends a strict CSP and renders replies as text nodes only.

## PAL's browser

`browser/` = the `pal-browser` container (compose profile `browser`):
- Xvfb + openbox + Playwright's Chromium, with a persistent profile in
  `runtime/browser/profile` and CDP on localhost;
- Playwright MCP attached to that Chromium over CDP (`:8931/mcp`);
- x11vnc + websockify/noVNC (`:6080`) for the live view;
- CDP re-exposed on `:9223` for PAL's signed-in sites list.

No ports are published.

PAL relays the browser as the built-in ext server `pal_browser`
(`pal_browser.py`, when `PAL_BROWSER_URL` is set). Two naming rules keep it
visible to Hermes:
- **Server name:** Hermes turns every MCP server into a toolset named after
  the server, and `browser` is Hermes' own browser toolset, which PAL disables.
  A server called `browser` vanished with it, so the name is `pal_browser` (a
  test keeps it out of `DISABLED_TOOLSETS`).
- **Tool names:** Playwright's `browser_*` tools are offered as `page_*` and
  mapped back.

It goes through the same `/agent-mcp/ext/<name>/mcp`
path as the user's servers. `_browser_gate` in `agent_mcp.py` adds the rules:
- **who:** a web turn or a paired `full` token;
- **tools:** `EXCLUDED` tools are hidden and refused;
- **confirmation:** a consequential click or submit is refused until a *later*
  user message says yes (`Confirmations`, keyed on tool + element
  description, 10 min).

The live view (`routes_browser.py`, `webchat_static/live.*`) needs a web chat
session and is never open to tokenless LAN access, because it is also reachable
through the gateway's chat path. The page loads noVNC's modules from the
container through PAL; `/webchat/live/ws` relays the VNC stream after checking
the session cookie and the Origin. The gateway passes `<chat>/live/…` and that
WebSocket only.

**Why not Hermes' own browser?** Hermes 1.0 has one, a good one:
`browser_exec`, a model-blind password vault, "real profile" mode on your own
Chrome, and approvals. PAL keeps its `browser` toolset off and runs its own
for four reasons:
- **Who is asking:** Hermes can't tell a web-chat or paired-phone turn from a
  voice at home, so it can't apply PAL's who-may rule.
- **Signing in:** its login features assume Chrome on the user's desktop; PAL's
  live view works from a phone, anywhere.
- **Approvals:** Hermes' prompts need a Hermes surface to answer them, which
  PAL's API-only use doesn't have.
- **Pictures:** screenshots reach the web chat only through PAL's relay.

The vault is the idea worth borrowing later for sites where typing the
login by hand is a chore.

Signed-in sites: `Storage.getCookies` grouped by site. "Sign out" expires
that site's cookies (`Storage.setCookies`, expires 1) and clears its storage.

## Live runtime config

A handful of settings can be changed from HA without restarting the
server. They live in **`server/runtime/config.json`** (created on
first boot from the matching `.env` values). Once the file exists,
**the file wins over `.env`** — `.env` is only consulted to
bootstrap.

| Key                          | Type        | Bootstraps from         | HA control |
|------------------------------|-------------|-------------------------|------------|
| `theme_day`                  | string      | `THEME_DAY`             | select |
| `theme_night`                | string      | `THEME_NIGHT`           | select |
| `tts_voice`                  | string      | `WYOMING_TTS_VOICE`     | select (voices from Wyoming) |
| `wake_word`                  | string      | `WAKE_WORD`             | text |
| `llm_backend`                | `vllm`\|`ollama` | `LLM_BACKEND`     | select *LLM Backend* (starts/stops vLLM via `pal-llm-control`) |
| `num_ctx`                    | int         | `OLLAMA_NUM_CTX`        | number *LLM Context Size* (vLLM: up to `VLLM_CONTEXT_MAX`, restarts vLLM) |
| `hermes_enabled`             | bool        | `HERMES_ENABLED` (true) | switch *Hermes Agent* |
| `cloud_llm_model`            | string      | `CLOUD_LLM_MODEL`       | select *Cloud Model* (`provider/model-id`) |
| `ollama_model`               | string      | `OLLAMA_MODEL`          | select (models from Ollama `/api/tags`; legacy backend) |
| `router_enabled`, `router_model` | bool, string | `ROUTER_ENABLED`, `ROUTER_MODEL` | switch + select (legacy: unused while the agent is on) |
| `openclaw_enabled`, `openclaw_gateway_url`, `openclaw_workspace` | bool, string | `OPENCLAW_*` | switch + text (legacy: unused while the agent is on) |
| `auto_theme`                 | bool        | `AUTO_THEME`            | switch |
| `start_muted`                | bool        | `START_MUTED`           | switch |
| `calendar_default_source`    | string      | `CALENDAR_DEFAULT_SOURCE` | text |
| `calendar_dismiss_seconds`   | int (5-600) | `CALENDAR_DISMISS_SECONDS` (30) | number |

This is a selection; the full list (photo frame, display, timers, weather,
intercom, …) is in `server/app/runtime_config.py` and every entity is in
[`MQTT.md`](./MQTT.md).

Changing any control from HA writes the file atomically, applies the
change live (theme reapplied if currently visible, TTS voice on the
next utterance, model on the next LLM round, etc.) and publishes the
new state back to MQTT so HA stays in sync.

To reset to env defaults: stop the server, delete the file, restart.

---

## Sendspin (multi-room audio)

A separate sidecar container on the Pi registers a
[Sendspin](https://www.music-assistant.io/player-support/sendspin/)
player in Music Assistant named `${HAL_DEVICE_NAME} Speaker`. Channel
mode is configured in MA's player settings — set `Mono` for the
Anker since it's effectively a mono device.

**One-time host setup** — append this to `~/.config/pulse/default.pa`
on the Pi:

```
load-module module-role-ducking trigger_roles=phone ducking_roles=music volume=-25dB
```

Then `systemctl --user restart pulseaudio`. PAL TTS streams (tagged
`media.role=phone`) trigger ducking; music streams (`media.role=music`)
duck by 25 dB while PAL speaks and resume automatically.

Set `SENDSPIN_PLAYER_ENTITY=media_player.hal_speaker` (or your actual
entity) on the *server* `.env` to enable hardware-volume-button
redirection (buttons drive MA when music is playing) and the optional
Shape C explicit pause/resume (`SENDSPIN_PAUSE_DURING_TTS=true`).
Shape C only resumes if MA was actually playing when PAL spoke —
manual user pauses are never overridden.

See `rpi/sendspin/README.md` for details.

---

## Self-healing behaviour

A few things keep the assistant resilient on real-world hardware:

- **STT/VAD self-reload** — If no successful transcription happens in
  `_vad_reset_interval` seconds (default 300), the pipeline reloads
  both models in an executor. Exponential backoff after the first
  reload (doubles, capped at 1 h). After a reload, the warm-up
  timestamp is updated so we don't immediately reload again.
- **VAD inference timeout** — Each VAD call has a 5 s hard ceiling.
  If it exceeds that we replace the executor (the old thread may be
  stuck forever) and reload the model.
- **STT transcribe timeout** — 15 s ceiling per call. After 3
  consecutive failures the executor is replaced and the model
  reloaded.
- **PortAudio device cache recovery** — On the RPi, if the Anker
  speaker drops out of PortAudio's stale device list during TTS,
  `play_tts_audio` reinits PyAudio (forcing a fresh enumeration),
  clears the cached output device/rate, and retries once.
- **Audio websocket keepalive** — Server pings the RPi every 15 s;
  3 missed pongs = 45 s timeout = disconnect.
- **MQTT retained state** — All `state` topics are retained, QoS 1.
  Bridge re-publishes every cached state on connect. LWT `offline`
  on unclean disconnect.

---

## Project structure

```
conversation-hass/
├── docker-compose.server.yml / .server-ghcr.yml   # AI server + gateway + postgres (build / pre-built)
├── docker-compose.rpi.yml / .rpi-ghcr.yml          # RPi: audio_streamer + sendspin (build / pre-built)
├── .env.example, setup.sh
├── API.md, MQTT.md, THEMES.md, ARCHITECTURE.md, README.md
│
├── server/
│   ├── Dockerfile, requirements.txt                # python:3.11-slim + torch-CPU (ASR lives in stt-service)
│   ├── system_prompt.txt, mcp_servers.json, themes/
│   ├── runtime/                                    # gitignored live config + secrets
│   │   ├── config.json                             #   HA-editable live runtime config
│   │   ├── cloud_providers.json                    #   cloud-LLM keys (chmod 600, hot-reloaded)
│   │   ├── push_providers.json                     #   APNs .p8 + FCM service account (chmod 600)
│   │   ├── hermes_mcp.json                         #   MCP servers added on the /agent page (0600)
│   │   └── hermes/                                 #   the Hermes agent's home: config.yaml + SOUL.md rendered by PAL
│   └── app/
│       ├── main.py                                 # FastAPI app, lifespan, AppState, dispatch helpers
│       ├── routes_http.py / routes_ws.py           # REST + WebSocket route modules
│       ├── audio_pipeline.py / transcriber.py / speaker_filter.py   # VAD + STT cadence + speaker filter
│       ├── conversation.py                         # turn engine: local/cloud choice, intent hints+guard, Hermes turn, own tool loop
│       ├── hermes_agent.py / agent_llm.py / agent_mcp.py  # Hermes client + config, its model proxy, its tools
│       ├── engine_choice.py / routes_agent.py      # spoken local/cloud cues; the /agent settings page (+ agent_page.html)
│       ├── settings.py                             # settings only on that page: listening, persona, phone, kiosk (applied live)
│       ├── webchat.py / routes_webchat.py          # browser chat: QR sign-in approved by a paired app, threads, media both ways (+ webchat_static/)
│       ├── pal_browser.py / routes_browser.py      # PAL's own browser: who may use it, confirmations, live view, signed-in sites
│       ├── webchat_cards.py                        # web chat cards for the lights / switches / thermostats / players a turn touched
│       ├── round_cloud.py / vllm_backend.py        # per-device cloud turns; PAL's own vLLM client
│       ├── openclaw_client.py / cloud_llm.py       # legacy agentic path + cloud transport
│       ├── mcp_client.py / mcp_server.py / local_tools*.py          # MCP + in-process LocalTools
│       ├── pairing.py                              # device pairing, tokens, push-register
│       ├── conversation_log.py                     # postgres log (text + image thumbnails)
│       ├── timers.py / alarm.py                    # voice timers + finish alarm
│       ├── phone.py / routes_phone.py              # house phones: Asterisk chan_websocket → /ws/phone → private PAL turns
│       ├── push.py / push_providers.py             # APNs/FCM dispatch, signed image URLs, creds
│       ├── media.py / media_player.py / streaming.py / go2rtc.py / qr_code.py   # orb image/video/stream
│       ├── photo_frame.py / display.py             # ambient photo frame + hub display control
│       ├── ptt.py, calendar_ha.py, memory.py       # push-to-talk, calendar, Shodh memory
│       ├── mqtt_bridge.py / mqtt_callbacks.py      # HA Discovery + MQTT state/command bridge
│       └── runtime_config.py, themes.py, tts.py, ha_ws.py
│
├── stt-service/                                    # decoupled ASR microservice (own GPU container)
├── llm/                                            # vLLM compose (pal-vllm) + llm.env.example (model, context, parsers)
├── llm-control/                                    # pal-llm-control: starts/stops vLLM, restarts Hermes, keeps OpenClaw's model in sync
│
│
├── gateway/                                        # internet-facing satellite reverse proxy (hal-gateway)
│   └── gateway.py                                  #   default-DENY allowlist + edge auth subrequest
│
├── rpi/
│   ├── audio_streamer/                             # mic/speaker I/O, CDP snapshot loop, HID buttons
│   ├── web/                                        # hub display (ALSO bundled into the mobile app)
│   │   └── app.js, style.css, calendar.*, conversation_log.*, timer_overlay.*, pairing_overlay.js
│   └── sendspin/                                   # multi-room audio sidecar
│
├── mobile/                                         # PAL companion app (Capacitor; iOS + Android + watchOS)
│   ├── src/                                        # boot.ts, config/, onboarding/, overlay/, platform/ (push.ts)
│   ├── android/  ios/                              # native (FCM google-services.json; iOS NSE target)
│   ├── ios/App/PALWatch/                           # native SwiftUI Apple Watch app (PTT + enrollment)
│   ├── ios/App/PALComplication/                    # watch-face complication (WidgetKit app-extension)
│   ├── ios/App/PALWidgets/  ios/App/PALShare/      # home-screen widgets; bucket list share extension
│   ├── wear/                                       # native Kotlin/Compose Pixel Watch app (separate gradle)
│   └── scripts/                                    # build.mjs + sync-web.mjs (copies rpi/web → www)
│
├── firmware/pal-round/                              # ESP32-S3 round-display satellite (ESP-IDF + LVGL)
├── demo/  docker-compose.demo.yml                  # throwaway public demo instance (App Store review)
├── desktop/                                        # Rust/GTK4 desktop command app
├── openclaw-skill/  openclaw-channel/              # legacy OpenClaw skill + channel integration
├── docs/themes/                                    # README screenshot gallery
│
└── tests/                                          # pytest suite (~60 files, mocked, no GPU) — incl.
                                                    #   test_pairing, test_gateway, test_timers, test_push,
                                                    #   test_hermes_agent, test_engine_choice, …
```

---

## See also

- [`API.md`](./API.md) — REST + WebSocket reference
- [`MQTT.md`](./MQTT.md) — MQTT topic + HA Discovery reference
- [`THEMES.md`](./THEMES.md) — Plug-in theme authoring
- [`README.md`](./README.md) — Setup + feature overview
