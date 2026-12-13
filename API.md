# PAL — REST + WebSocket API Reference

The AI server (default port **`8765`**) exposes a small REST surface and
three WebSocket endpoints. The Raspberry Pi audio_streamer (port
**`8080`** on the hub host) re-publishes a couple of these and serves
the hub UI.

**Two reachability tiers** (see [Reachability](#reachability-lan-vs-gateway)):

- **LAN (`:8765`)** — the full surface, **no authentication** (LAN trust).
  Keep it behind your firewall / VPN; never port-forward `:8765`.
- **Gateway (`:8766`)** — the optional internet-facing `hal-gateway` proxy
  exposes only a **token-gated allowlist** (the satellite subset). The
  home-control surface (speak, display, volume, PTT, pairing mint, MCP,
  MQTT) is **never** reachable through it.

* **Default base URL**: `http://<ai-server-host>:8765`
* **Content type for JSON bodies**: `application/json`
* **All responses**: `application/json` unless noted (binary endpoints
  return `image/jpeg`, etc.)

---

## Table of contents

- [Conventions](#conventions)
- [Reachability (LAN vs gateway)](#reachability-lan-vs-gateway)
  - [Token scopes](#token-scopes)
- [Health](#health)
- [Push-to-Talk](#push-to-talk)
  - [`POST /api/ptt/start`](#post-apipttstart)
  - [`POST /api/ptt/end`](#post-apipttend)
  - [`POST /api/ptt/cancel`](#post-apipttcancel)
- [Conversation](#conversation)
  - [`POST /api/command`](#post-apicommand)
  - [`POST /api/speak`](#post-apispeak)
  - [`GET /api/conversation/log`](#get-apiconversationlog)
- [Agent (Hermes)](#agent-hermes)
- [Web chat](#web-chat)
- [Voice notes](#voice-notes)
  - [`POST /api/satellite/note`](#post-apisatellitenote)
  - [`GET /api/notes`](#get-apinotes)
  - [`DELETE /api/notes/{id}`](#delete-apinotesid)
- [Cloud LLM override](#cloud-llm-override)
  - [`GET /api/cloud_llm`](#get-apicloud_llm)
  - [`POST /api/cloud_llm`](#post-apicloud_llm)
- [Audio control](#audio-control)
  - [`POST /api/mute`](#post-apimute)
  - [`GET /api/mute`](#get-apimute)
  - [`POST /api/volume`](#post-apivolume)
- [Snapshots (hub → server)](#snapshots)
  - [`POST /api/snapshot`](#post-apisnapshot)
  - [`GET /api/snapshot.jpg`](#get-apisnapshotjpg)
- [Photo frame](#photo-frame)
  - [`POST /api/photo_frame/start`](#post-apiphoto_framestart)
  - [`POST /api/photo_frame/end`](#post-apiphoto_frameend)
- [Satellite HA cards + layouts](#satellite-ha-cards--layouts)
- [Custom orbs](#custom-orbs)
- [Themes](#themes)
  - [`GET /api/themes`](#get-apithemes)
  - [`GET /themes/{name}/{filename}`](#get-themesnamefilename)
- [WebSocket endpoints](#websocket-endpoints)
  - [`/ws/ptt`](#wsptt)
  - [`/ws/ui`](#wsui)
  - [`/ws/audio`](#wsaudio)
  - [`/ws/phone`](#wsphone)
- [RPi audio_streamer (port 8080)](#rpi-audio_streamer-port-8080)
- [Errors and status codes](#errors-and-status-codes)

---

## Conventions

All JSON-returning endpoints follow this shape on **success**:

```json
{ "status": "ok", ... }
```

…and this shape on **failure** (HTTP still 200 — see [Errors](#errors-and-status-codes)):

```json
{ "status": "error", "message": "<human-readable reason>" }
```

Push-to-Talk and a few others return richer status strings — see each
endpoint.

---

## Reachability (LAN vs gateway)

The **LAN** surface (`:8765`) has **no auth** — the whole API below is
reachable on the local network. The optional **gateway** (`hal-gateway`,
`:8766`) is the only thing you expose to the internet, and it serves a
**default-deny, token-gated allowlist**: only the rows marked ✓ below reach
the server through it; everything else is `404` at the edge. So a route is
internet-reachable **only** if its "Gateway" cell is ✓.

| Endpoint | LAN `:8765` | Gateway `:8766` | Auth |
|---|:---:|:---:|---|
| `GET /health` | ✓ | ✓ | none (public) |
| `GET /api/themes`, `GET /themes/{name}/{file}` | ✓ | ✓ | none (public) |
| `POST /api/command` | ✓ | ✓ | token at gateway edge |
| `GET /api/conversation/log` (+ `/image`) | ✓ | ✓ | token |
| `POST /api/satellite/note` | ✓ | ✓ | token (`notes` scope) |
| `GET /api/notes`, `DELETE /api/notes/{id}` | ✓ | ✓ | token at gateway edge (`notes` scope if a token is sent) |
| `GET`/`POST /api/cloud_llm` | ✓ | ✓ | token |
| `GET /api/pair/status` | ✓ | ✓ | token (also the edge validator) |
| `POST /api/pair/push-register` | ✓ | ✓ | token |
| `GET /api/satellite/tts` | ✓ | ✓ | token |
| `GET /api/satellite/stream.mjpeg` | ✓ | ✓ | token (`?token=`) |
| `POST /api/satellite/photo_frame/{start,stop}` | ✓ | ✓ | token |
| `GET /api/push/image/{id}.jpg` | ✓ | ✓ | **signed URL** (HMAC, no token) |
| `WS /ws/ui` | ✓ (mirror, tokenless) | ✓ | **token REQUIRED** on the gateway |
| `WS /ws/phone` | ✓ | — | LAN-only; `PAL_PHONE_KEY` if set |
| `POST /api/speak` | ✓ | — | LAN-only |
| `POST /api/mute`, `GET /api/mute`, `POST /api/volume` | ✓ | — | LAN-only |
| `GET`/`POST /api/display`, `…/photo_frame/idle` | ✓ | — | LAN-only |
| `POST /api/snapshot`, `GET /api/snapshot.jpg` | ✓ | — | LAN-only |
| `POST /api/photo_frame/{start,end}` (hub) | ✓ | — | LAN-only |
| `POST /api/ptt/{start,end,cancel}`, `WS /ws/ptt` | ✓ | — | LAN-only |
| `POST /api/pair/request`, `/redeem` | ✓ | — | LAN-only — **pairing only happens at home** |
| `POST /api/pair/derive` | ✓ | — | LAN-only — scoped-token mint (full-token Bearer) |
| `GET /api/pair/devices`, `POST /api/pair/revoke` | ✓ | — | LAN-only — device admin stays home-side |
| `/mcp`, `WS /ws/audio`, all MQTT | ✓ | — | LAN-only |

Full gateway config + rationale: [Satellite gateway](#satellite-gateway-port-8766).

### Token scopes

Pairing tokens carry a **scope** that bounds what they may do *server-side*
(the gateway edge only checks validity, so scope is enforced per-route by the
server). `full` — phones, and every token issued before scopes existed —
is unrestricted. `watch` — the Apple Watch + Pixel Watch companions — may use
**only** `POST /api/command`, `GET /api/pair/status`, and
`POST /api/pair/push-register`; anything else (including the `ha` and
`layout` permissions behind the satellite card routes) returns `403` (or close code
`4403` on `/ws/ui` — a scoped token is never downgraded to a tokenless
mirror). Unknown scopes deny everything.

A scoped token is obtained two ways, both LAN-only:

- **`POST /api/pair/redeem`** with `{"code", "device_name", "scope": "watch"}`
  — the watch self-enrolls by typing the hub's 6-digit code (this is what
  the shipped watch apps do). `scope` defaults to `full`; a client-chosen
  scope can only *narrow*. Response echoes `scope` + the `gateway_url`.
- **`POST /api/pair/derive`** with `{"scope": "watch", "device_name"}`,
  authorized by an existing **full** token in the `Authorization: Bearer`
  header — the phone vouches for the watch (no code typing). Children can't
  derive further, and `full` is not derivable.

→ `{ "token": "...", "scope": "watch", "server_name": "...", "gateway_url": "..." }`
(mirrors `/api/pair/redeem`, so the enrollee learns the gateway base for
away-from-home use). Scoped tokens can't derive further tokens, `full` is not
derivable, and each derived token revokes independently via
`POST /api/pair/revoke`. `GET /api/pair/devices` shows each device's scope.

---

## Health

### `GET /health`

Cheap readiness probe. Returns the loaded-status of every major
subsystem.

**Response** `200`

```json
{
  "status": "ok",
  "pipeline_ready": true,
  "mcp_connected": true,
  "tts_available": true,
  "memory_available": true
}
```

| Field | Type | Meaning |
|---|---|---|
| `pipeline_ready` | bool | Audio pipeline (VAD + STT + speaker filter) loaded |
| `mcp_connected` | bool | At least one MCP tool registered |
| `tts_available` | bool | Wyoming TTS endpoint configured |
| `memory_available` | bool | Shodh long-term-memory backend reachable |

```bash
curl http://hal:8765/health
```

---

## Push-to-Talk

Three bare-trigger endpoints. All three are idempotent — POSTing twice
is safe. See [`PTT_INTERNALS`](#wsptt) below for the WebSocket variant.

### `POST /api/ptt/start`

Open a Push-to-Talk session: bypass the wake word, capture audio
through STT until [`/api/ptt/end`](#post-apipttend) (or
[`/api/ptt/cancel`](#post-apipttcancel), or the 20 s safety timeout).

**Side effects on the server**:
- If TTS is playing, cancel it immediately on the RPi.
- If the mic is muted, auto-unmute for the duration (snapshot the prior
  mute state, restore on end).
- Set `conversation._wake_detected = True` so STT output flows into the
  command buffer.
- Push `state=listening` and `ptt_active=true` to the hub.
- Schedule a 20 s safety timeout — if `end` never arrives, finalise
  anyway.

**Request body**: empty

**Response** `200`

| Status string | When | Session opened? |
|---|---|---|
| `"ok"` | New session opened | yes |
| `"already_active"` | A PTT session is already open (idempotent) | yes |
| `"rpi_disconnected"` | The RPi audio_streamer isn't connected — no audio path | **no** |
| `"not_ready"` | Pipeline or conversation manager not initialised yet | no |

```json
{ "status": "ok", "session": true }
```

```bash
curl -XPOST http://hal:8765/api/ptt/start
```

### `POST /api/ptt/end`

Close the active PTT session, force-finalise whatever audio the VAD has
been buffering, and run the LLM on the transcript.

**Behaviour**:
- If no session is open: no-op, returns `"not_active"`.
- If the session has been open for **< 100 ms** (likely button bounce):
  treated as cancel — buffer is dropped, no LLM call.
- Otherwise: transcribes the captured audio with a 15 s STT timeout,
  feeds the transcript into the conversation manager exactly like a
  wake-word turn, restores the prior mute state.

**Request body**: empty

**Response** `200`

| Status string | Meaning |
|---|---|
| `"ok"` | Session closed normally, LLM running (or queued) |
| `"cancelled"` | Closed but no LLM run (debounce, no audio captured, or explicit cancel) |
| `"not_active"` | No session was open |

```json
{ "status": "ok", "session": false }
```

```bash
curl -XPOST http://hal:8765/api/ptt/end
```

### `POST /api/ptt/cancel`

Close the active session and **discard** the captured audio — no
transcript, no LLM call. Use when the trigger party knows the press was
an accident.

**Request body**: empty

**Response** `200`

```json
{ "status": "cancelled", "session": false }
```

```bash
curl -XPOST http://hal:8765/api/ptt/cancel
```

---

## Conversation

### `POST /api/command`

Inject a text command as if the user had spoken it. Bypasses STT and
the wake word; runs the full LLM round (with tool calling), produces a
TTS response that plays on the RPi.

**Request body**

```json
{ "text": "turn off the kitchen lights" }
```

| Field | Type | Required | Notes |
|---|---|---|---|
| `text` | string | ✓ | The user's utterance. Empty/whitespace returns `"error"`. |
| `wait_reply` | bool | — | Default `false`. `true` = run the turn **synchronously** and return PAL's reply in this response. |

**Response** `200` (default, fire-and-forget)

```json
{ "status": "ok", "message": "Command received" }
```

The command runs asynchronously — the response confirms receipt, not
completion. Watch `/ws/ui` for state transitions or `state.last_response`
on MQTT for the eventual reply.

**Response** `200` (`wait_reply: true`)

```json
{ "status": "ok", "reply": "The kitchen lights are off, Master." }
```

The request blocks until the turn completes (capped at 90 s; on timeout
`reply` is `""` with a `message`). This is the reply channel for clients
without a `/ws/ui` connection — the Apple Watch app (whose token scope
excludes the WebSocket) uses it for every command. The gateway's proxy
timeout (100 s) accommodates it.

```bash
curl -XPOST http://hal:8765/api/command \
     -H 'Content-Type: application/json' \
     -d '{"text":"what time is it"}'
```

### `POST /api/speak`

Speak text **verbatim** through the RPi speaker. **Does not** run the
LLM — this is for announcements ("the package arrived"), notifications,
or anything where you want the exact wording vocalised in PAL's voice.

**Request body**

```json
{ "text": "Dinner is ready." }
```

**Response** `200`

```json
{ "status": "ok", "spoke": "Dinner is ready." }
```

Possible error statuses:
- `"Empty text"` — body is missing or whitespace
- `"RPi not connected"` — no audio_websocket
- `"TTS engine not available"` — Wyoming TTS unreachable
- `"TTS synthesis failed: <reason>"` — TTS server returned an error
- `"TTS produced no audio"` — TTS returned zero bytes

```bash
curl -XPOST http://hal:8765/api/speak \
     -H 'Content-Type: application/json' \
     -d '{"text":"Front door is open."}'
```

### `GET /api/conversation/log`

One page of the **persistent conversation log** (PostgreSQL-backed; see the
README's *Conversation log* section). Every user request, assistant answer,
and announcement is stored with a timestamp and an origin label. Rows come
back **oldest → newest** within the page.

**Query parameters**

| Param | Default | Notes |
|---|---|---|
| `limit` | `100` | Rows per page, clamped to 1–500 |
| `before_id` | (none) | Keyset pagination: return rows with `id` **below** this — pass the oldest `id` you have to page back through history |

**Response** `200`

```json
{
  "rows": [
    {"id": 41, "ts": "2026-06-05T07:50:32.072125+00:00", "kind": "user",
     "text": "what time is it", "origin": "Moi's Pixel", "meta": null},
    {"id": 42, "ts": "2026-06-05T07:50:35.901482+00:00", "kind": "assistant",
     "text": "It is ten to eight, Master.", "origin": null, "meta": null}
  ],
  "has_more": true
}
```

| Field | Notes |
|---|---|
| `kind` | `user` \| `assistant` \| `announcement` \| `image` (a static image shown on the orb; `origin` = its entity/source label) |
| `origin` | `null` for hub voice turns; the paired device's name for satellite turns; the source channel (`api`, `mqtt`, `openclaw`, `voice-tool`) for announcements. Never the pairing token. |
| `has_more` | `true` while older rows exist (keep paging with `before_id`) |
| `has_image` | `true` on `kind: "image"` rows (orb images) — fetch the thumbnail lazily via `GET /api/conversation/log/image?id=<row id>` (returns the stored JPEG; page payloads never carry bytes) |

Degraded shapes: `{"rows": [], "has_more": false, "disabled": true}` when no
DSN is configured, and `503` `{"error": "log_unavailable", "rows": []}` while
postgres is unreachable (the server reconnects lazily).

```bash
curl 'http://hal:8765/api/conversation/log?limit=50&before_id=1200'
```

---

## Agent (Hermes)

Every turn runs on the Hermes agent (see ARCHITECTURE.md). Its settings page
and API: token-gated through the gateway (`agent` scope; watch tokens get 403),
open on the LAN unless `HAL_REQUIRE_TOKEN` is set.

| Route | |
|---|---|
| `GET /agent` | The settings page (themed like the kiosk; `?theme=<name>`, `?token=` when framed) |
| `GET /api/agent/status` | `{hermes:{configured,enabled,online}, local:{model,context,backend}, cloud:{model,override}, servers:[…]}` |
| `GET /api/agent/servers` | `{servers:[…]}` — `pal` (built in) first; header **values are never returned** (`headers:{name:""}`, `header_names`) |
| `POST /api/agent/servers` | Add `{name, url, transport: "http"\|"sse", headers, include, exclude, enabled}` (URL servers only) → `{server, applied, error}`; Hermes restarts |
| `PUT /api/agent/servers/{name}` | Update (same body; an empty header value keeps the stored one) |
| `DELETE /api/agent/servers/{name}` | Remove |
| `POST /api/agent/servers/test` | Connect and list tools: `{url, transport, headers[, name]}` (or `{name:"pal"}`) → `{ok, tools, error}` |
| `GET /settings` | Same page as `/agent` |
| `GET /api/settings` | `{schema:[{key, group, kind, label, help, min, max, step, unit, choices}], values:{…}, voices:[…], phone:{line_password}, persona:{text, edited, max}, kiosk:{connected}}` |
| `PUT /api/settings` | `{key: value, …}` → `{values}`; all-or-nothing, 400 with a readable `error` on a bad value. Keys: `end_of_speech_s`, `followup_window_s`, `reply_length` (`short`\|`normal`\|`detailed`), `phone_greeting`, `phone_barge_in`, `phone_idle_s`, `phone_voice`, `kiosk_snapshot_s` (0 or 5–3600), `sendspin_pause_during_tts`, `sendspin_player_entity` |
| `PUT /api/settings/persona` | `{text}` → `{text, edited:true}` (PAL's system prompt, from the next turn) |
| `DELETE /api/settings/persona` | Back to the original → `{text, edited:false}` |
| `POST /api/settings/kiosk/reload` | Reload the hub screen → `{ok}`; 503 when the hub isn't connected |

Internal, never through the gateway, Bearer `HERMES_API_KEY`:

- `GET /api/agent-llm/v1/models`, `POST /api/agent-llm/v1/chat/completions` —
  the models Hermes uses: `pal-local`, `pal-local-think`, `pal-cloud`,
  `cloud:<provider>/<model>` (OpenAI wire format, streaming passed through).
- `/agent-mcp/mcp` — PAL's tools for Hermes (MCP streamable HTTP).

**Local or cloud by voice:** "cloud, …" / "ask the cloud …" / "…, ask the
cloud" (one question on the cloud model), "local, …" (one question on the
local model, even with Cloud Override on), "switch to the cloud" / "switch to
local" (that device's conversation, until 5 minutes without a turn; PAL only
confirms, no model call). Works the same from `/api/command`, the hub, the
apps and the PAL Round. Order of precedence: spoken choice → Cloud Override →
a PAL Round's *Cloud AI* turns → local.

---

## Web chat

The browser chat (`webchat.py`, `routes_webchat.py`). Browser routes live under
`/webchat/`; through the gateway they are served under `GATEWAY_CHAT_PATH`
(e.g. `/chat/…`) and/or from `/` on a chat-only hostname
(`GATEWAY_CHAT_HOSTS`). The gateway sends `X-Forwarded-Prefix` so the cookies
are scoped to that path. Browser calls use the
`pal_chat` session cookie (HttpOnly, SameSite=Strict, Secure behind the
gateway); state-changing calls also need the header `X-PAL-Chat: 1` and a
same-host `Origin`.

| Route | |
|---|---|
| `GET /webchat/` | The page (+ `chat.js`, `chat.css`); strict CSP, no inline script. 404 when the chat is off |
| `POST /webchat/api/login/start` | → `{qr_png, match, expires, ttl}` and a `pal_chat_req` cookie (the browser's secret). 429 when asked too often |
| `GET /webchat/api/login/poll` | → `{status: pending\|allowed\|denied\|expired}`; `allowed` sets `pal_chat` (once) |
| `GET /webchat/api/me` | → `{signed_in, expires, device}` |
| `POST /webchat/api/logout` | Ends this browser's session |
| `POST /webchat/api/upload` | Raw image/* or video/* body (≤ 100 MB) → `{id, kind, status:"processing"}` |
| `GET /webchat/api/upload/{id}` | → `{status: processing\|ready\|failed, kind, name, poster, duration}` |
| `POST /webchat/api/send` | `{text, attachments:[id…]}` (≤ 6) → `{seq}`; 409 while PAL is answering |
| `GET /webchat/api/thread?after=N&wait=1` | → `{messages:[{seq, role, text, media:[{kind, name, poster}], cards:[…], ts}], busy}`; `wait=1` long-polls ≤ 25 s. `cards` (assistant messages): one per light / switch / thermostat / media player the turn touched, its state after the turn: `{domain, entity_id, name, state, available}` plus `on, brightness, color, kelvin` (light), `on` (switch), `mode, action, current, target, target_low, target_high, humidity, min, max, preset` (climate), `title, artist, album, app, source, volume, muted, art` (media player; `art` is a media name). A calendar answer adds `{domain:"calendar", view, title, source, start, days, events:[{summary, date, end_date, time, end_time, all_day, calendar, location, description, c}], more}` (dates `YYYY-MM-DD` and times `HH:MM` in the house's local time; `c` = colour 0–5) |
| `POST /webchat/api/clear` | Start a new conversation (drops its media) |
| `POST /webchat/api/entity` | A card control: `{entity_id, action, value?}` → `{card}` (its state now). `action`: `toggle` (light/switch), `brightness` 1–100, `target` °, `mode` (one of the card's `modes`), `play_pause`/`next`/`previous`/`volume` 0–100/`mute` (as the card's `controls` allow). 403 for an entity this chat hasn't shown; 400 for an unavailable device or a control it lacks |
| `GET /webchat/media/{name}` | This session's media (`in-…`/`out-…` `.jpg`/`.mp4`); Range works for video |

Approving a sign-in (Bearer pairing token with the `webchat` permission —
watch tokens are refused; tokenless on the trusted LAN):

| Route | |
|---|---|
| `GET /api/webchat/request?id=PALCHAT1:…` | What a scanned QR asks for → `{id, match, ip, device, expires}`; 404 once expired |
| `POST /api/webchat/request` | `{id, allow}` → `{ok, allowed}` |

Settings page (`agent` scope, like `/api/settings`):

| Route | |
|---|---|
| `GET /api/webchat/admin` | `{enabled, url, sessions:[{id, created, expires, ip, device, approved_by}], pending:[{id, match, ip, device, expires}]}` |
| `POST /api/webchat/admin/decide` | `{id, allow}` — allow/deny a waiting browser by its public id |
| `POST /api/webchat/admin/signout` | `{id}` or `{all:true}` → `{signed_out}` |

## Voice notes

Satellites (phones, PAL Round) record a voice note and upload the raw audio;
the server transcribes it and stores the text in PostgreSQL (`voice_notes`
table, same database as the conversation log). The Notes view lists them;
agents read them through PAL's MCP server (`list_notes`, `get_note`,
`delete_note`). The `notes` permission is granted to `full` tokens only
(watch tokens get `403`).

### `POST /api/satellite/note`

Body = raw **mono PCM**, sent whole or streamed with chunked transfer encoding
(no `Content-Length` required — the PAL Round streams while recording).

| Header | Default | Notes |
|---|---|---|
| `Authorization` | — | `Bearer <paired token>` — required (`401` without, `403` without the `notes` scope) |
| `X-Sample-Rate` | `16000` | integer 8000–48000 (`400` otherwise) |
| `X-Sample-Format` | `f32le` | `f32le` (same as `/api/satellite/stt`) or `s16le` (`400` otherwise) |

Limits: body ≤ 64 MB (`413 {"error":"too_large"}`), audio ≤ 630 s
(10 min + slack; `413 {"error":"too_long"}`). The audio is resampled to
16 kHz and transcribed by the same STT service as the hub. Long recordings
are split into ≤ 28 s windows, each cut at the quietest 20 ms frame within its
last 4 s, transcribed in order and joined; digitally silent windows are
skipped.

**Response** `200`

```json
{"id": 12, "ts": "2026-11-15T09:12:03.120000+00:00", "text": "Buy oat milk",
 "origin": "Moi's Pixel", "duration_s": 3.4, "stored": true}
```

`origin` is the paired device's name (never the token). After storing, the
server broadcasts `{"type":"note_added","note":{id, ts, text, origin,
duration_s}}` to UI clients, satellites and the hub.

| Status | Body | When |
|---|---|---|
| `200` | `{..., "id": null, "stored": false}` | Transcribed but the database is disabled/unreachable — the text is still returned, never lost silently |
| `422` | `{"error":"no_speech"}` | Empty transcription (nothing stored) |
| `503` | `{"error":"stt_unavailable"}` | No transcriber |
| `502` | `{"error":"stt_failed"}` | Decoding/transcription crashed |
| `403` | `{"error":"notes_disabled_in_demo"}` | Public demo instance |

```bash
# 16 kHz s16le from a WAV (header stripped)
tail -c +45 note.wav | curl -X POST -H "Authorization: Bearer $TOKEN" \
  -H 'X-Sample-Rate: 16000' -H 'X-Sample-Format: s16le' \
  --data-binary @- http://hal:8765/api/satellite/note
```

### `GET /api/notes`

One page of voice notes, **oldest → newest** within the page — keyset
pagination exactly like [`GET /api/conversation/log`](#get-apiconversationlog).
LAN-open like the log (satellites send their Bearer anyway).

| Param | Default | Notes |
|---|---|---|
| `limit` | `100` | 1–500 |
| `before_id` | (none) | rows with `id` below this |
| `q` | (none) | case-insensitive substring search on the text |

→ `{"rows": [{"id", "ts", "text", "origin", "duration_s"}], "has_more": bool}`.
Degraded: `{"rows": [], "has_more": false, "disabled": true}` without a DSN;
`503 {"error":"notes_unavailable","rows":[]}` while postgres is down.

### `DELETE /api/notes/{id}`

`204` deleted, `404` no such note. Same posture as the list (LAN-open; with
`HAL_REQUIRE_TOKEN` set a valid token is required; a token without the
`notes` scope → `403`).

---

## Bucket list

The household bucket list (`server/app/bucket_list.py`). LAN-open like the notes routes
(with `HAL_REQUIRE_TOKEN` set a valid token is required); the `bucket` permission is granted
to `full` tokens only (watch tokens get `403`). Every route is on the gateway allowlist
(token required). Any change broadcasts `{"type": "bucket_updated", "op": …}` to the hub and
satellites; `{"type": "show_bucket_list", "duration_s": 45}` / `{"type": "hide_bucket_list"}`
open and close the view.

| Route | |
|---|---|
| `GET /api/bucket` | `{items, categories, organized_at, summary}`, items in display order (new first, then by category, done last) |
| `POST /api/bucket` | `{"text": "see the northern lights"}` → the item (`201`); the same words again return the existing item; `400` when empty |
| `PATCH /api/bucket/{id}` | any of `title`, `category`, `details`, `status` (`open`/`done`), `priority` (`1` soon, `2`, `3` someday, `null`) → the item, or `404` |
| `DELETE /api/bucket/{id}` | `204`, or `404` |
| `POST /api/bucket/organize` | tidy it up now with the local model → `{report: {organized, merged}, …list}`; `429` within a minute of the last one, `503` when the model can't |

Sharing and attachments:

| Route | |
|---|---|
| `POST /api/bucket` | also takes `url` (or finds a link inside `text`) and `media` (how many photos/videos will follow); with either, `text` may be empty |
| `POST /api/bucket/{id}/media` | raw body, `Content-Type: image/*` or `video/*` (≤300 MB; streamed through the gateway) → `202 {attachment, item}`. A photo is ready at once; a video is `processing` until transcoded. `415` for anything else, `413` too large |
| `DELETE /api/bucket/{id}/media/{aid}` | `204` / `404` (the files are deleted) |
| `GET /api/bucket/media/{name}` | the files (`<24 hex>.jpg`, `-t.jpg` thumbs, `.mp4`); Bearer or `?token=` (for `<img>`/`<video>`) |

Attachment: `{id, kind: "link", url, title, description, site, image, status}`,
`{id, kind: "image", file, thumb, width, height, status}` or
`{id, kind: "video", file, thumb, duration, width, height, status: "processing"|"ready"|"failed"}`.
`image`, `file` and `thumb` are media names. When a link preview or a video finishes,
`bucket_updated` is broadcast again.

Item: `{id, text, title, category, details, priority, status, added_by, added_at, done_at,
updated_at, merged, new, attachments}`. `text` is the wording as added, never changed. `title` is the
tidied version, and `merged` holds the wordings of duplicates folded in.

`GET /webchat/bucket` is the web chat page in bucket-only mode (same session cookie; the gateway
serves it as `<chat path>/bucket` and redirects `/bucket` there).
The web chat has the same list under its session cookie: `GET/POST /webchat/api/bucket`,
`PATCH/DELETE /webchat/api/bucket/{id}`, `GET /webchat/api/bucket/media/{name}`,
`DELETE /webchat/api/bucket/{id}/media/{aid}` (same-origin for writes). A web chat reply that used a
bucket tool carries a card: `{"domain": "bucket", "title", "summary", "organized_at", "open",
"done", "categories": [{"name", "items": [{id, title, details, priority, status, new}]}],
"touched": [ids changed this turn]}`.

---

## Household (people)

Settings-page routes (same check as `/api/settings`; a Bearer or `?token=` says which device
is asking). Managing needs an admin's device, or first-run setup (no admin owns a device yet).

| Route | |
|---|---|
| `GET /api/people` | people, this device (`me`), pending requests, `setup`, `can_manage`; `devices` (with `id` = public id) for managers |
| `POST /api/people` | `{name, admin?}` → `{id}` |
| `PATCH /api/people/{pid}` | `{name?, admin?}` (the last admin stays) |
| `DELETE /api/people/{pid}` | `{items: "delete" \| "household"}`: their private things go or become shared |
| `POST /api/people/devices/{public_id}` | `{person: pid \| null}` |
| `POST /api/people/invite` | `{person}` → a pairing code (on the hub) that makes the new device theirs. Home network only |
| `POST /api/people/claim` | this device: `{person}` ("this is me") or `{person, minutes}` (use a shared device as them) |
| `POST /api/people/claims/{cid}` | `{allow}`: admin or that person ("this is me"); only that person (lend) |
| `POST /api/people/lend/end` | this device stops being used as someone |
| `GET /api/people/voice`, `POST /api/people/voice/learn\|stop`, `DELETE /api/people/voice` | the hub learns your voice (your own device only) |

Per-person filtering elsewhere: `GET /api/bucket` (now also returns `me`), `GET /api/notes`,
`GET /api/conversation/log` and their writes show and change only what the asking device's
person may see. `PATCH /api/bucket/{id}` and `PATCH /api/notes/{id}` take `{"private": bool}`
(only from a person's own device). `POST /api/bucket` takes `private`.

## Cloud LLM override

Runs every turn (tool calls included) on the cloud model chosen in HA's
"Cloud Model" select (through the Hermes agent when it is on, see
[Agent](#agent-hermes)). Providers + API keys are configured
server-side only (`server/runtime/cloud_providers.json`, hot-reloaded) — keys
are **never accepted or returned** by these endpoints. The enabled switch
always boots OFF after a server restart; the model choice persists.

### `GET /api/cloud_llm`

**Response** `200`

```json
{ "enabled": false, "model": "openai/gpt-5.5", "options": ["openai/gpt-4o", "openai/gpt-5.5", "..."], "available": true }
```

`options` is the merged `provider/model-id` list fetched live from each
configured provider's `/models` API, filtered to chat-completions-capable
models. `available` is `true` when at least one cloud provider is configured
(file or env) — the companion app's settings sheet shows its **Cloud LLM**
toggle only then. The response never includes keys or endpoints.

### `POST /api/cloud_llm`

All fields optional. Dispatches through the same callbacks as the HA MQTT
config entities, so HA stays in sync.

**Request body**

```json
{ "enabled": true, "model": "openai/gpt-5.5", "refresh": true }
```

- `enabled` — flip the override on/off
- `model` — pick a `provider/model-id` (must be in `options`)
- `refresh` — re-fetch the model list from all providers

**Response** `200` — same shape as `GET`.

```bash
curl -XPOST http://hal:8765/api/cloud_llm \
     -H 'Content-Type: application/json' \
     -d '{"enabled": true, "model": "openai/gpt-5.5"}'
```

---

## Audio control

### `POST /api/mute`

Toggle the RPi mic mute. Sends a `mute_toggle` message over `/ws/audio`;
the RPi flips its `mic_muted` state and echoes a `mute_sync` back.

**Request body**: empty

**Response** `200`

```json
{ "status": "ok" }
```

`{"status": "error", "message": "RPi not connected"}` if the
audio_websocket is down.

```bash
curl -XPOST http://hal:8765/api/mute
```

### `GET /api/mute`

Return the cached mute state (the server mirrors the RPi's
`mute_sync` echoes).

**Response** `200`

```json
{ "muted": false }
```

```bash
curl http://hal:8765/api/mute
```

### `POST /api/volume`

Bump the RPi TTS volume up or down by a relative step.

**Request body**

```json
{ "direction": "up", "step": 0.1 }
```

| Field | Type | Default | Notes |
|---|---|---|---|
| `direction` | `"up"` \| `"down"` | required | Sign of the delta |
| `step` | float | `0.1` | Absolute size; `0.1` = 10% |

**Response** `200`

```json
{ "status": "ok" }
```

```bash
curl -XPOST http://hal:8765/api/volume \
     -H 'Content-Type: application/json' \
     -d '{"direction":"up","step":0.05}'
```

---

## Display power (DPMS)

Real hardware DPMS — the panel actually powers off, not just a black
overlay. The RPi-side container picks the first available backend at
startup: `wlr-randr` (Wayland kiosks, including labwc on the RPi),
`xset` (X11 kiosks), or `vcgencmd` (Pi-firmware fallback). If none of
the three is available, all control routes return
`{"status":"unavailable"}` and the HA switch is greyed out.

### `GET /api/display`

Return the current display power state and the idle-blank timeout.

**Response** `200`

```json
{ "state": "on", "auto_off_seconds": 300, "available": true }
```

| Field | Type | Notes |
|---|---|---|
| `state` | `"on"` \| `"off"` | The server's view of the panel state. |
| `auto_off_seconds` | int | How long with no hub activity before auto-blank. `0` = disabled. |
| `available` | bool | False = no DPMS backend found on the hub host. |

```bash
curl http://hal:8765/api/display
```

### `POST /api/display`

Turn the hub display on or off.

**Request body**

```json
{ "state": "off" }
```

| Field | Type | Notes |
|---|---|---|
| `state` | `"on"` \| `"off"` \| `"toggle"` | required |

**Response** `200`

```json
{ "status": "ok", "state": "off" }
```

`{"status":"rpi_disconnected","state":"off"}` if the audio_websocket is
down (the change is still stored server-side and will apply on
reconnect). `{"status":"unavailable",...}` if the hub container has
no working DPMS backend.

Any incoming hub activity — wake-word fire, PTT, calendar / photo
frame / camera / image / video takeover, PAL TTS playback — auto-wakes
the display before the activity proceeds.

```bash
curl -XPOST http://hal:8765/api/display \
     -H 'Content-Type: application/json' \
     -d '{"state":"off"}'
```

---

## Photo-frame idle auto-activation

The hub can auto-fall-back to the photo frame after a configurable
idle period. `0` minutes disables the feature. Range 0–720 (12 h).

Activity that resets the timer: wake word, PTT, video / image /
calendar / camera takeover, PAL TTS playback, and a
`photo_frame_dismissed` event from the hub. The photo frame itself
opening does **not** reset the timer — that would re-arm it forever and
prevent re-trigger after a manual dismiss.

### `GET /api/photo_frame/idle`

**Response** `200`

```json
{ "minutes": 30, "active": false }
```

| Field | Type | Notes |
|---|---|---|
| `minutes` | int | Idle threshold in minutes; `0` = disabled. |
| `active` | bool | Whether a photo-frame session is currently open. |

### `POST /api/photo_frame/idle`

**Request body**

```json
{ "minutes": 30 }
```

| Field | Type | Notes |
|---|---|---|
| `minutes` | int | required; clamped to `0..720`. `0` disables. |

```bash
curl -XPOST http://hal:8765/api/photo_frame/idle \
     -H 'Content-Type: application/json' \
     -d '{"minutes": 30}'
```

Also exposed via MQTT (`hal/<id>/config/photo_frame_idle_minutes/{state,set}`)
and the HA Number entity `Photo Frame Idle Minutes` (Configuration
category), both auto-discovered.

---

## Snapshots

### `POST /api/snapshot`

The RPi audio_streamer posts a JPEG of the hub view here every
`SNAPSHOT_INTERVAL_S` seconds. The server caches it for
[`GET /api/snapshot.jpg`](#get-apisnapshotjpg) and forwards it to MQTT
(`<base>/snapshot`) so HA sees it as a `camera` entity.

You don't normally call this yourself — but you can post any JPEG to
have it appear on the HA camera entity.

**Request body**: raw `image/jpeg` bytes (max 8 MB)

**Response** `200`

```json
{ "status": "ok", "size": 184320 }
```

### `GET /api/snapshot.jpg`

Return the most recent JPEG. `404` if no snapshot has been posted yet.

```bash
curl -o latest.jpg http://hal:8765/api/snapshot.jpg
```

---

## Photo frame

Ambient full-screen image from a configurable HA `image.*` entity,
with the hub clock overlaid in white and a slow Ken-Burns zoom. The
photo frame auto-dismisses on **any** hub activity (state change,
volume/mute interaction, PTT trigger, pointer tap, another overlay).

The feature is gated by `runtime_config["photo_frame_entity"]` (see
[`MQTT.md`](./MQTT.md#live-runtime-config)). If neither the config nor
the request body provides an entity, `start` is a silent no-op
(`status: "not_configured"`).

### `POST /api/photo_frame/start`

Open a photo frame session. Optional body overrides the configured
default entity.

**Request body** (optional)

```json
{ "entity_id": "image.weather_radar" }
```

**Response** `200`

| Status string       | Meaning                                                       |
|---------------------|---------------------------------------------------------------|
| `"ok"`              | New session opened; image is being shown on the hub.        |
| `"already_active"`  | A session was already open for the same entity; the hub got a fresh `photo_frame_update` (covers re-fetch when the entity rotated). |
| `"not_configured"`  | No entity given and `photo_frame_entity` runtime config is empty. Silent no-op — surface this in the UI text rather than as an error. |
| `"invalid_entity"`  | The supplied `entity_id` isn't an `image.*` or `camera.*`.    |
| `"fetch_failed"`    | HA returned a non-image content type, 404, or the request capped out. |

```json
{ "status": "ok", "session": true }
```

```bash
curl -XPOST http://hal:8765/api/photo_frame/start \
     -H 'Content-Type: application/json' \
     -d '{"entity_id":"image.weather_radar"}'

# Or with the configured default:
curl -XPOST http://hal:8765/api/photo_frame/start
```

### `POST /api/photo_frame/end`

Dismiss the active photo frame. No-op when nothing is open.

**Request body**: empty

**Response** `200`

| Status string  | Meaning                                                    |
|----------------|------------------------------------------------------------|
| `"ok"`         | Session closed; hub is fading out; HA subscription torn down. |
| `"not_active"` | No session was open.                                       |

```bash
curl -XPOST http://hal:8765/api/photo_frame/end
```

---

## Satellite HA cards + layouts

A paired phone/tablet can place Home Assistant Lovelace cards on its display
and move/resize the orb, clock, transcript and response — with separate
portrait and landscape layouts. The card layer lives in the app
(`mobile/src/ha`, `mobile/src/layout`); the server side is
`server/app/ha_bridge.py` (one dedicated, self-reconnecting HA WebSocket)
and `server/app/routes_ha.py`. The HA token never leaves the server.

All routes need a `full` token (`Authorization: Bearer`); `watch` → `403`.

| Method | Path | Notes |
|---|---|---|
| `GET`  | `/api/ha/status` | `{configured, connected, entities}` |
| `GET`  | `/api/ha/bootstrap` | `{config, registry, resources}` (5 min cache); `503` while HA is down |
| `POST` | `/api/ha/ws` | `{msg}` → `{result}`. A card's `hass.callWS`: **read-only allowlist** (`get_config`, history/statistics, registries, `lovelace/*` reads, …) plus `call_service`; anything else `403` |
| `POST` | `/api/ha/service` | `{domain, service, data, target}` → `{ok}`. Logged with the device name |
| `GET`  | `/api/ha/entities?q=&domain=` | search, ≤ 80 results |
| `GET`  | `/api/ha/history?e=a,b&hours=24` | ≤ 10 entities, 1–168 h |
| `POST` | `/api/ha/template` | `{template}` → `{text}` |
| `GET`  | `/api/ha/forecast?e=weather.x&type=daily` | |
| `GET`  | `/api/ha/dashboards` | `[{url_path, title}]` (default first) |
| `GET`  | `/api/ha/cards?dashboard=` | every card of a dashboard: `[{path, type, title, card}]` |
| `GET`  | `/api/ha/proxy?path=/api/camera_proxy/…` | camera / media art / `image_proxy` only. Accepts `?token=` (for `<img>`) |
| `GET`  | `/local/*`, `/hacsfiles/*` | HA's static files for custom cards. **No token** (module scripts can't send one; HA serves them unauthenticated too). Traversal rejected after decoding |
| `GET` `PUT` `DELETE` | `/api/satellite/layout` | this device's layout (below) |

**Live state** rides the device's `/ws/ui` socket, not HTTP:

| Direction | Message |
|---|---|
| → | `{"type":"ha_retain","ids":[…]}` — the entities on screen (replaces the set) |
| ← | `{"type":"ha_states","states":{id: state\|null},"connected":bool}` then `{"type":"ha_state","states":{…}}` per change, only for retained ids |
| → | `{"type":"ha_subscribe","req":n,"msg":{…}}` — `render_template`, `weather/subscribe_forecast`, `history/stream`, `logbook/event_stream`, `subscribe_entities`, `energy/solar_forecast` |
| ← | `{"type":"ha_subscribed","req":n,"sub":id}` (or `error`), then `{"type":"ha_sub","sub":id,"event":…}` |
| → | `{"type":"ha_unsubscribe","sub":id}` |

Everything a device holds is released when its socket closes.

**Layout** (`runtime/satellite_layouts.json`, keyed by the device's public id —
never the token; pruned when the device is revoked):

```json
{"cards": [{"id": "c1", "config": {"type": "tile", "entity": "light.kitchen"}}],
 "portrait":  {"items": [{"id": "orb", "x": 0, "y": 3, "w": 4, "h": 4},
                         {"id": "c1",  "x": 0, "y": 7, "w": 3, "h": 2}]},
 "landscape": {"items": []},
 "version": 3}
```

Item ids are `orb`, `clock`, `transcript`, `response` or a card id. Units are
square grid cells: 6 columns in portrait, 12 in landscape. `PUT` validates
(≤ 40 cards, ≤ 32 KB per card config, ids `^[a-z0-9-]{1,40}$`), clamps
rectangles to the grid, drops unknown placements and bumps `version`.

---

## Custom orbs

The orb's in-eye media normally comes from the active theme's `state_videos`.
A **custom orb** replaces it with your own video or image, created from a
satellite (`server/app/orbs.py`, `routes_orbs.py`). `idle` media is required;
`listening`, `processing` and `speaking` are optional (fallbacks:
processing → listening → idle, speaking → idle). Uploads are normalised by
ffmpeg: video → centre-cropped 480×480 H.264, no audio, ≤ 20 s; image →
720×720 JPEG; raw uploads ≤ 100 MB. `default` is reserved = the theme's orb.

The selection is **global** (hub + every satellite, persisted in runtime
config, HA select **Orb**); a satellite can stop following it in its settings
and show its own. A chosen orb survives theme changes.

All routes need a `full` token (`watch` → `403`).

| Method | Path | Notes |
|---|---|---|
| `GET` | `/api/orbs` | `{orbs: [{id, name, states}], selected}` |
| `POST` | `/api/orbs` | `{name}` → orb (names unique, case-insensitive) |
| `PUT` | `/api/orbs/{id}/media/{state}` | raw video/image body + `Content-Type`; transcoded |
| `DELETE` | `/api/orbs/{id}/media/{state}` | optional states only |
| `PATCH` | `/api/orbs/{id}` | `{name}` |
| `DELETE` | `/api/orbs/{id}` | selected → falls back to `default` |
| `POST` | `/api/orbs/select` | `{id}` — the global selection |
| `GET` | `/api/orbs/{id}/message` | the `set_orb` payload (a device's own pick) |
| `GET` | `/orbs/{id}/{state}.{mp4\|jpg}` | media. LAN-open like `/themes`; via the gateway `?token=` |

Displays receive `{"type":"set_orb","id","name","media":{state:{url,kind}}}`
on connect and on every change (`id: "default"`, empty `media` = theme orb).

---

## Themes

### `GET /api/themes`

List the installed plug-in themes. The hub uses this on first load
and on every `themes_changed` WebSocket event.

**Response** `200`

```json
{
  "themes": [
    {
      "name": "birch",
      "display_name": "Birch — Light",
      "description": "Warm beige Scandinavian wood tones — light-room friendly.",
      "kind": "light",
      "version": "1.0.0",
      "has_effect": false
    },
    {
      "name": "material_you",
      "display_name": "Material You — Sunlit Birch",
      "description": "Material You light theme tuned for birch wood…",
      "kind": "light",
      "version": "1.0.0",
      "has_effect": true
    }
  ]
}
```

`has_effect` indicates the theme ships an `effect.js` (animated
background) at `/themes/<name>/effect.js`.

### `GET /themes/{name}/{filename}`

Serve a theme's static asset (`theme.css`, `effect.js`, fonts, etc.).
Responses are sent with `Cache-Control: no-cache, no-store,
must-revalidate` so the hub always picks up the latest after a
hot-reload.

`404` if the theme or file doesn't exist. Path traversal is rejected.

```bash
curl http://hal:8765/themes/material_you/theme.css
```

---

## WebSocket endpoints

All three live on the AI server.

### `/ws/ptt`

Persistent low-latency Push-to-Talk channel. Apps that press the button
repeatedly should hold one of these open instead of making fresh HTTP
requests per press.

**Connect** to `ws://<ai-server>:8765/ws/ptt`. Send JSON text frames:

| Send                          | Server action                                 |
|-------------------------------|-----------------------------------------------|
| `{"type": "start"}`           | Calls `start_ptt(state)` — same as `POST /api/ptt/start` |
| `{"type": "end"}`             | Calls `end_ptt(state)` — same as `POST /api/ptt/end` |
| `{"type": "cancel"}`          | Calls `end_ptt(state, cancel=True)` |
| Anything else                 | Returns `{"status": "unknown_type", "type": "..."}` |

**Receive**: every command echoes the same status dict that the
equivalent HTTP route would return (see [PTT](#push-to-talk)).

```python
# Python example with `websockets`
import asyncio, json, websockets

async def hold(duration: float = 2.0):
    async with websockets.connect("ws://hal:8765/ws/ptt") as ws:
        await ws.send(json.dumps({"type": "start"}))
        print(await ws.recv())                      # {"status": "ok", "session": true}
        await asyncio.sleep(duration)
        await ws.send(json.dumps({"type": "end"}))
        print(await ws.recv())                      # {"status": "ok", "session": false}

asyncio.run(hold())
```

### `/ws/ui`

Read-only stream of UI events for any web client that wants to mirror
the hub. Connect and you'll receive every state change, transcription,
and LLM response. Volume / mute / theme-picker UI clients can use this.

**Server → client** message types (all JSON text frames):

| `type`            | Payload                                                                 |
|-------------------|-------------------------------------------------------------------------|
| `state`           | `{"state": "idle"\|"listening"\|"processing"\|"speaking", "wake_word": "..."}` (initial only) |
| `transcription`   | `{"text": "...", "is_partial": bool, "speaker": "human"\|"ai"\|"unknown"}` |
| `response`        | `{"text": "..."}` — what PAL said back |
| `wake`            | `{}` — wake word detected (also when chime fires) |
| `set_theme`       | `{"name": "<theme>"}` — active theme changed |
| `themes_changed`  | `{}` — hub should re-fetch `/api/themes` |
| `mute_sync`       | `{"muted": bool}` — mic mute state echo |
| `volume_sync`     | `{"level": 0.0–1.0}` — TTS volume |
| `show_camera`     | `{"image_b64": "...", "mime": "...", "duration_s": N, "entity_id": "..."}` |
| `stream_start`    | `{"session_id": "...", "rtsp_url": "...", "mode": "non-trickle"}` |
| `stream_stop`     | `{}` |
| `webrtc_signal`   | `{"kind": "answer"\|"candidate", "session_id": "...", ...}` |
| `play_video`      | `{"url": "...", "loop": bool, "muted": bool, "duration_s": N?}` |
| `video_stop`      | `{}` |
| `show_calendar`   | See [Calendar overlay](#calendar-overlay-payload) below |
| `hide_calendar`   | `{}` |
| `show_conversation_log` | `{"duration_s": N?}` — open the full-screen conversation log view (the client fetches rows itself via [`GET /api/conversation/log`](#get-apiconversationlog)) |
| `hide_conversation_log` | `{}` |
| `show_notes` | `{"duration_s": N?}` — open the full-screen voice notes view (the client fetches rows via [`GET /api/notes`](#get-apinotes)) |
| `hide_notes` | `{}` |
| `note_added` | `{"note": {"id", "ts", "text", "origin", "duration_s"}}` — a new voice note was stored (append it if the view is open) |
| `timer_countdown` | `{"timer_id": "...", "name": "Timer 1", "ends_at_epoch_ms": N, "remaining_s": N}` — show the last-10s countdown inside the orb (sent ONLY to the device that created the timer; the client ticks locally from `ends_at_epoch_ms`) |
| `timer_countdown_cancel` | `{"timer_id": "..."}` — tear the countdown down early (timer cancelled) |
| `timer_countdown_dismiss` | `{"timer_id": "..."}` — safety dismiss at fire (the client also self-dismisses at 0) |
| `ptt_active`      | `{"active": bool}` — PTT chip / orb glow on the hub |

**Client → server**:
- `{"type": "ping"}` → server replies `{"type": "pong"}`

#### Calendar overlay payload

```json
{
  "type": "show_calendar",
  "view": "month",
  "title": "May 2026",
  "source_label": "Family",
  "range": { "start": "2026-05-01T00:00:00+00:00", "end": "2026-06-01T00:00:00+00:00" },
  "events": [
    {
      "summary": "Standup",
      "start": "2026-05-16T09:00:00+00:00",
      "end":   "2026-05-16T09:30:00+00:00",
      "all_day": false,
      "calendar_entity": "calendar.work",
      "calendar_friendly_name": "Work",
      "color_idx": 2
    }
  ],
  "duration_s": 30
}
```

### `/ws/audio`

**Used by the RPi audio_streamer only.** Do not connect from third
parties — it's a stateful pipeline assuming exactly one peer.

* **Client → server (binary)**: raw 16-bit LE PCM audio chunks. Sample
  rate must match the server's `SAMPLE_RATE` (default 48000).
* **Client → server (JSON)**: `tts_finished`, `pong`, `mute_sync`,
  `volume_sync`, `ma_volume_adjust`, `webrtc_signal`, `snapshot`,
  `chime_*` (control), etc.
* **Server → client (JSON)**: every message type listed under
  [`/ws/ui`](#wsui) above, plus `mute_set`, `mute_toggle`,
  `mute_query`, `volume`, `volume_adjust`, `tts_start`, `tts_end`,
  `tts_cancel`, `chime_start`, `chime_end`, `ping`.
* **Server → client (binary)**: WAV bytes for TTS (between `tts_start`
  and `tts_end`) or wake chime (between `chime_start`/`chime_end`).

Documented here for completeness — the protocol evolves with the audio
pipeline and the audio_streamer.

### `/ws/phone`

**Asterisk's WebSocket media channel** (`chan_websocket`, Asterisk 22.6+)
connects here once per call to PAL's extension. Setup: README, "House phones
(Asterisk)".

* **Query**: `caller=<caller id>`, which names the turn origin `phone:<caller>`
  ("Phone 101" in the conversation log). With `PAL_PHONE_KEY` set, the key is
  required as the Basic-auth password or as `?key=`.
* **Subprotocol**: `media` (echoed when offered).
* **Asterisk → PAL (binary)**: the caller's audio, slin16 (16 kHz, 16-bit
  mono). Dial with `c(slin16)`.
* **Asterisk → PAL (text)**: JSON control events (`f(json)`). PAL uses
  `MEDIA_START` (for `optimal_frame_size`), `MEDIA_XOFF` / `MEDIA_XON` (flow
  control) and `MEDIA_BUFFERING_COMPLETED`. The plain-text format is understood
  too.
* **PAL → Asterisk (binary)**: TTS audio, slin16. Each message is a whole
  number of frames and under 64 KB, at most about 8 s ahead of playback.
* **PAL → Asterisk (text)**: `START_MEDIA_BUFFERING`, `STOP_MEDIA_BUFFERING`,
  `FLUSH_MEDIA` (barge-in) and `HANGUP` (after "goodbye", the idle timeout, or
  30 min).

Each utterance runs as a private PAL turn, like `wait_reply` on
`/api/command`: nothing is echoed to the hub.

---

## RPi audio_streamer (port 8080)

The hub-host service exposes its own small HTTP surface on the RPi.
It serves the hub UI assets and proxies a handful of AI-server
endpoints so the browser only has to talk to one origin.

| Method | Path | Purpose |
|---|---|---|
| `GET`  | `/` | Hub `index.html` |
| `GET`  | `/style.css`, `/app.js`, `/calendar.css`, `/calendar.js`, `/fonts/...` | Hub static assets (image-baked) |
| `GET`  | `/api/themes` | Proxy to AI server `/api/themes` |
| `GET`  | `/api/conversation/log` | Proxy to AI server [`/api/conversation/log`](#get-apiconversationlog) (query string forwarded) |
| `GET`  | `/api/conversation/log/image` | Proxy to the log's thumbnail route (`?id=N`) |
| `GET`  | `/api/notes` | Proxy to AI server [`/api/notes`](#get-apinotes) (query string forwarded) |
| `DELETE` | `/api/notes/{id}` | Proxy to AI server [`DELETE /api/notes/{id}`](#delete-apinotesid) |
| `GET`  | `/themes/{name}/{filename}` | Proxy to AI server theme assets |
| `GET`  | `/ws` | Hub WebSocket (see message table below) |
| `POST` | `/api/snapshot` | Receives JPEG from a hub client, forwards to AI server `/api/snapshot` |
| `POST` | `/api/music/state` | Sendspin daemon hook: tells the audio_streamer to route HW volume buttons to the media player instead of PAL TTS while a stream is active |

### Hub `/ws` message types

The hub's browser-side WebSocket. **Server (audio_streamer) → hub**
relays AI-server messages plus its own local sync:

| `type` | Origin | Payload |
|---|---|---|
| `state`, `transcription`, `response`, `wake`, `set_theme`, `themes_changed`, `show_camera`, `stream_*`, `webrtc_signal`, `play_video`, `video_stop`, `show_calendar`, `hide_calendar`, `show_conversation_log`, `hide_conversation_log`, `show_notes`, `hide_notes`, `note_added`, `timer_countdown`, `timer_countdown_cancel`, `timer_countdown_dismiss`, `ptt_active` | relayed from AI server | as in [`/ws/ui`](#wsui) |
| `mute_sync` | local | `{"muted": bool}` |
| `volume_sync` | local | `{"level": 0.0–1.0}` |

**Hub → server (audio_streamer)**:

| `type` | Effect |
|---|---|
| `{"type": "mute", "muted": bool}` | Sets RPi mic mute, forwards `mute_sync` to AI server |
| `{"type": "volume", "level": float}` | Sets RPi TTS volume, forwards `volume_sync` |
| `{"type": "volume_adjust", "step": float}` | Bumps RPi volume by `step`, forwards `volume_sync` |
| `{"type": "ma_volume_adjust", "step": float}` | Forwards upstream — adjusts the Sendspin media-player volume in HA |
| `{"type": "webrtc_signal", ...}` | Forwards upstream as-is |

---

## Satellite gateway (port 8766)

`hal-gateway` is an optional internet-exposable reverse proxy that lets paired
phones reach PAL without a VPN, while the AI server stays LAN-only. It serves a
**default-deny allowlist** — only the routes below exist; everything else is
`404`. Token-gated routes are validated at the edge against the server's own
`GET /api/pair/status` (30s positive cache). `?token=` (WS + MJPEG) is accepted
in addition to the `Authorization: Bearer` header and is redacted from logs.

| Method | Path | Token | Notes |
|---|---|---|---|
| `GET`  | `/health` | — | public |
| `GET`  | `/api/themes` | — | public display catalog |
| `GET`  | `/themes/{name}/{file}` | — | public theme assets |
| `GET`  | `/api/pair/status` | ✓ | also the edge auth validator |
| `POST` | `/api/command` | ✓ | talk to PAL |
| `GET`  | `/api/satellite/tts` | ✓ | server-voice audio |
| `GET`  | `/api/satellite/stream.mjpeg` | ✓ (`?token=`) | remote camera fallback |
| `POST` | `/api/satellite/photo_frame/{start,stop}` | ✓ | phone screensaver |
| `GET`  | `/api/conversation/log` (+ `/image`) | ✓ | history view |
| `POST` | `/api/satellite/note` | ✓ | voice note upload — body **streamed** upstream (chunked OK), 64 MB cap at the edge, 300 s upstream timeout |
| `GET`  | `/api/notes` | ✓ | notes view |
| `DELETE` | `/api/notes/{id}` | ✓ | delete one note (numeric id only) |
| `GET` `POST` | `/api/cloud_llm` | ✓ | settings (toggle allowed) |
| `POST` | `/api/pair/push-register` | ✓ | register APNs/FCM push token |
| `GET`  | `/api/push/image/{id}.jpg` | — (signed) | inline push-image thumbnail; **server**-validated HMAC, no token |
| `GET` `POST` | `/api/ha/*` (status, bootstrap, entities, history, forecast, dashboards, cards / ws, service, template) | ✓ | satellite HA cards — **service calls allowed remotely** |
| `GET`  | `/api/ha/proxy` | ✓ (`?token=`) | camera / art images for cards |
| `GET`  | `/local/*`, `/hacsfiles/*` | — | HA static files for custom cards (public, as on HA) |
| `GET` `PUT` `DELETE` | `/api/satellite/layout` | ✓ | this device's card/orb layout |
| `GET` `POST` `PUT` `PATCH` `DELETE` | `/api/orbs*` | ✓ | custom orbs (uploads up to 110 MB at the edge) |
| `GET` | `/orbs/{id}/{file}` | ✓ (`?token=`) | custom orb media |
| `WS`   | `/ws/ui` | ✓ (`?token=`) | **valid token required** — no public mirror mode |

Explicitly NOT proxied (LAN-only): `/api/pair/request`, `/api/pair/redeem`
(pairing is local-only), `/api/pair/devices`, `/api/pair/revoke` (device admin
stays home-side), `/api/speak`, `/api/display`, `/api/volume`, `/api/mute`,
`/api/ptt/*`, `/api/snapshot*`, `/api/photo_frame/*` (hub), `/mcp`, all MQTT.
Config: `AI_SERVER_URL`, `GATEWAY_PORT` (8766),
`AUTH_CACHE_TTL` (30s), `RATE_LIMIT_RPM` (240), `TRUST_CF_IP`. Expose via
Cloudflare Tunnel / reverse proxy / Tailscale Funnel; `HAL_GATEWAY_URL` on the
AI server is handed to the app at pairing for away-from-home failover.

---

## Errors and status codes

PAL deliberately keeps HTTP status codes simple — almost everything is
`200` and the *application-level* status sits in the body's `"status"`
field. This makes shell scripting and HA `rest_command` integration
straightforward (you check the JSON, not the HTTP code).

Exceptions:
- `404`  — `GET /api/snapshot.jpg` before any snapshot is posted; theme
           file not found
- `405`  — wrong HTTP method on a route
- `422`  — Pydantic validation failure on a JSON body (e.g. wrong type)

If you need stricter HTTP semantics for a route, that's a fair feature
request — the current shape is what calling code (the desktop app, the
HA `rest_command` definitions, ad-hoc curl) was easiest to write
against.

---

## See also

- [`MQTT.md`](./MQTT.md) — every MQTT topic the bridge subscribes to
  or publishes, plus the HA Discovery entity table.
- [`THEMES.md`](./THEMES.md) — theme-author guide (CSS variable
  reference, `effect.js` API, manifest schema).
- [`README.md`](./README.md) — top-level architecture and setup.
