<h1 align="center">PAL — Local Voice Assistant for Home Assistant</h1>

<p align="center"><em>A local-first, always-listening voice assistant with a personality, a face, and a memory.<br>Everything runs on your network — a cloud model only when you ask for one.</em></p>

<p align="center">
  <img src="docs/themes/sunset_animated.jpg" width="420" alt="PAL hub — Sunset Animated theme with golden-hour bokeh and looping in-orb state video">
</p>

---

## What PAL does

- 🎙️ **Listens continuously** through a USB speakerphone, transcribing every utterance in the room
- 🗣️ **Talks back** in a voice you pick, through a Wyoming-protocol TTS service
- 🏠 **Controls Home Assistant** via MCP tool-calling — switches, scenes, climate, media, all of it
- 🤖 **Runs on an agent** — every turn runs on the [Hermes agent](#the-agent-local-or-cloud), on a local model (Qwen4-35B-A3B on vLLM, 1M-token context) or a cloud model; say *"ask the cloud …"* or *"switch to the cloud"* to pick per question or per device, and add more MCP servers (tools) from a themed settings page
- 🧠 **Remembers** what you've told it (Shodh Hebbian long-term memory) so context survives across days
- 👁️ **Shows itself** through a hub styled after fiction's iconic AIs — an animated eye and 17 switchable themes, including those with looping in-orb state videos that change with PAL's mood
- 📸 **Displays cameras, images, and videos** inside the orb (HA snapshots, live WebRTC, RTSP, HLS playlists)
- 📅 **Pops up a calendar overlay** (month / week / day) pulled from any HA calendar, on voice or HA button
- 📜 **Keeps a conversation log** — every request, answer, and announcement persisted forever in PostgreSQL, browsable full-screen on the hub (by voice or HA button) and in the companion app, with timestamps, origin labels (which phone asked, which channel announced), and inline thumbnails of every image shown on the orb
- ⏲️ **Voice timers** — "set a timer for 5 minutes" from the hub or any phone; auto-named (Timer 1, Timer 2, …, templates configurable in any language), the asking device shows the last 10 seconds as a big countdown inside the orb, and **every** device announces when it's done. Mirrored to HA `timer.*` helpers for dashboards/automations, with an Active Timers MQTT sensor
- ⏰ **Alarms** — *"wake me at 7:30 tomorrow"*, *"set an alarm every weekday at 6:45 here"*, *"alarm at 18:00 on the Fold and the kitchen Round: take the pills"*. One-off or repeating, kept on PAL (they survive restarts), ringing everywhere or only on the devices you name. A ringing alarm beeps and speaks every minute until you stop it (say *"stop"* / *"snooze"*, tap **Stop** / **Snooze** on the screen, or press any button on a PAL Round), for up to 5 minutes. Closed apps get a push, but only the devices the alarm is for. See [Alarms](#alarms).
- 🪣 **A household bucket list** (everyday to-dos and someday wishes) — *"add see the northern lights to my bucket list"*, *"I did the cooking class, tick it off"*, *"what's on our bucket list?"*. Add and tick off items by voice, in the apps, in the web chat, or from any MCP client. Every morning PAL's local model tidies it up: categories, clean titles, duplicates merged, priorities, and a short note on what stands out. Your own words are always kept. See [Bucket list](#bucket-list).
- 🖼️ **Photo frame mode** — ambient full-screen image from a configurable HA `image.*` entity, white drop-shadow clock + Ken-Burns zoom, auto-crossfades when HA rotates the photo, dismisses on any hub action; **optional auto-activate after N minutes of inactivity**
- 💤 **Display power (DPMS)** — actually powers the panel off (not just a black overlay), with optional idle auto-blank; wakes automatically on the next wake word / PTT / TTS / takeover. Same code path on RPi (Wayland) and x86 (Wayland or X11).
- 🎯 **Wake word** *or* **Push-to-Talk** — your choice per situation (PTT triggerable from HA, an HTTP call, a WebSocket, or the desktop popup app)
- 💬 **Web chat from any browser** — the whole of PAL in a chat page, reachable from anywhere and signed in by scanning a QR code with the app. Photos and videos go both ways, calendar answers come with a full calendar preview, and live cards show the lights, thermostats, players and switches a reply touched. See [Web chat](#web-chat).
- 📱 **Companion app (iOS + Android)** — pair a phone as a **satellite**: talk to PAL by text or tap-to-talk voice (on-device speech, with an automatic server-side STT fallback for devices whose recognizer PAL can't use) and hear replies in PAL's own server voice, while household broadcasts (spoken announcements, theme changes, live cameras/RTSP) get pushed to your screen — all sharing the hub's conversation, history, and memory. Each satellite can override its own theme and photo-frame display locally. Capacitor app that reuses the hub display verbatim. See [`mobile/`](./mobile/README.md).
- 🎵 **Multi-room audio** via an optional Music-Assistant Sendspin sidecar with PulseAudio role-ducking
- 🔌 **Speaks every protocol your house already speaks** — REST, MQTT, WebSocket — and HA auto-discovers it as a single device with sensors, switches, selects, text inputs, and buttons

Setup is two `docker compose` commands. See [Quick start](#quick-start) below.

---

## Themes

Seventeen built-in themes, switchable from the hub's picker, the LLM (`ui_set_theme` tool), the MQTT `Theme` select, or the auto day/night scheduler. Two of them (`birch_animated`, `sunset_animated`) declare per-state looping videos in their manifest — short clips that play inside the orb and crossfade as PAL moves between idle / listening / processing / speaking. Any theme can opt in via the `state_videos` field. Authoring guide: [`THEMES.md`](./THEMES.md).

| Preview | Theme | Vibe |
|---|---|---|
| <img src="docs/themes/dark.jpg" width="200"> | `dark` | The *2001: A Space Odyssey* look — matte black panel, deep red eye, white-hot core when speaking |
| <img src="docs/themes/sal.jpg" width="200"> | `sal` | SAL 9000 — the twin from *2010*, cyan eye on deep blue-black |
| <img src="docs/themes/glados.jpg" width="200"> | `glados` | Portal 2 — Aperture Science amber optic on warm black |
| <img src="docs/themes/matrix.jpg" width="200"> | `matrix` | Phosphor green on pitch black — old-CRT terminal with digital-rain canvas |
| <img src="docs/themes/mother.jpg" width="200"> | `mother` | Alien *Nostromo* — industrial dim amber on grimy near-black |
| <img src="docs/themes/joi.jpg" width="200"> | `joi` | Blade Runner 2049 — hot pink/magenta on deep teal-blue |
| <img src="docs/themes/kitt.jpg" width="200"> | `kitt` | Knight Rider — saturated crimson on chrome-edged black, with the iconic red scanner sweeping along the bottom |
| <img src="docs/themes/cyberpunk.jpg" width="200"> | `cyberpunk` | Night City — high-contrast neon yellow + electric cyan on black with animated scanlines and occasional glitch bars |
| <img src="docs/themes/birch.jpg" width="200"> | `birch` | Warm beige Scandinavian wood tones — light-room friendly |
| <img src="docs/themes/birch_animated.jpg" width="200"> | `birch_animated` | Birch palette with stylised autumn leaves drifting across the page, plus looping in-orb state videos that change with PAL's mood |
| <img src="docs/themes/odyssey.jpg" width="200"> | `odyssey` | Bright white background, minimalist — for very bright rooms |
| <img src="docs/themes/japandi.jpg" width="200"> | `japandi` | Earthy Japandi with subtle decorative background patterns |
| <img src="docs/themes/material_you.jpg" width="200"> | `material_you` | Material You light theme tuned for birch wood + white furniture, with a slow lava-lamp drift of the Google brand colours in the background |
| <img src="docs/themes/forest.jpg" width="200"> | `forest` | Moss green + amber on dark walnut — calm and organic |
| <img src="docs/themes/sunset.jpg" width="200"> | `sunset` | Coral + peach on dusk plum — warm and gentle, with drifting golden-hour bokeh |
| <img src="docs/themes/sunset_animated.jpg" width="200"> | `sunset_animated` | Sunset's plum/coral palette and bokeh drift, plus looping in-orb state videos that change with PAL's mood |
| <img src="docs/themes/card_table.jpg" width="200"> | `card_table` | Classic card-room baize — velvety felt green with a soft vignette and warm table-gold accents, white type, plus looping in-orb state videos |

---

## How you talk to PAL

| Mode                              | What it is                                                                                                                            |
|-----------------------------------|---------------------------------------------------------------------------------------------------------------------------------------|
| **Wake word**                     | Say `"hey hal"` (or whatever `WAKE_WORD` you set), pause, then your command. Chime fires + eye flashes when wake is detected.        |
| **Push-to-Talk (PTT)**            | Bypass the wake word. Trigger via the desktop popup's hold-button, an HA dashboard button, an HTTP POST, an MQTT publish, or a persistent WebSocket. Hold-to-talk via Zigbee remote works too. See [`API.md`](./API.md#push-to-talk) + [`MQTT.md`](./MQTT.md#push-to-talk). |
| **Typed text**                    | `POST /api/command` (or write to HA's `text.<id>_command` entity, or publish to MQTT `hal/<id>/command`) — runs the full LLM round with tools. |
| **Verbatim announcement**         | `POST /api/speak` (or `text.<id>_speak`, or MQTT `hal/<id>/speak`) — PAL says the exact words you wrote, no LLM in the loop. |
| **Companion app (satellite)**     | Pair an iOS/Android phone. Text or PTT voice runs in the shared conversation, but that turn's transcript, orb, reply, and voice route **only to your phone** — plus it receives household broadcasts. See [`mobile/`](./mobile/README.md). |
| **Watch (wrist PTT)**             | Apple Watch or Pixel Watch: tap the orb, dictate, and PAL's reply lands back on your wrist — standalone via the gateway, least-privilege `watch`-scope token, hub stays quiet. Timer haptics + quick-launch (Tile / complication). See [`mobile/`](./mobile/README.md#watch-apps). |
| **Web chat (any browser)**       | A chat page at `https://<gateway>/chat/`, signed in by scanning a QR code with the app. Send photos and videos, get camera clips and images back, and see live cards for the devices a reply touched. See [Web chat](#web-chat). |
| **Local or cloud, by voice**      | Start with *"cloud, …"* / *"ask the cloud …"* (or end with *"…, ask the cloud"*) for one cloud answer; *"local, …"* forces the local model. *"Switch to the cloud"* / *"switch to local"* sets it for that device until 5 quiet minutes. See [the agent](#the-agent-local-or-cloud). |
| **Follow-up window**              | After a turn ends, you have ~10 s to reply without repeating the wake word.                                                          |
| **Always-on mode**                | Set `WAKE_WORD=` (empty) to process every transcribed line through the LLM.                                                           |

---

## Web chat

<p align="center">
  <img src="docs/webchat/desktop.jpg" width="820" alt="PAL web chat — replies with live cards for lights (colour and brightness), a thermostat, a music player with artwork and a switch">
</p>

PAL in any browser, from anywhere: a full chat with the same agent, tools and
memory as the hub, at `https://<your-gateway>/chat/`. Sign in by scanning a QR
code with the PAL app, the way WhatsApp Web works. There's no password.

- 💬 **Everything PAL can do**: control the house, ask questions, set timers,
  take notes, search the web. Each browser has its own conversation thread.
- 💡 **Live device cards.** When a reply turns on, adjusts or checks a light,
  switch, thermostat or media player, a card shows its state afterwards:
  - lights: colour and brightness;
  - thermostats: current and target temperature, plus heating or cooling;
  - media players: what's playing, with album artwork and volume;
  - switches: on or off.

  The cards are also controls: tap to switch a light or switch, slide to dim,
  step a thermostat's target or change its mode, and play, pause, skip, mute or
  set the volume of a player. Only devices already shown in that chat can be
  controlled from it.
- 📅 **Calendar previews.** Ask what's on this month, this week, today or
  tomorrow, and a calendar card comes with the answer.
  - **Month:** a grid with every event named in its day (thin coloured bars on a phone).
  - **Every event in full:** start and end times, duration, calendar, location and notes. An event spanning several days is shown once, with its dates.
  - **Week and day:** every day listed, free days included.
  - **Today and tomorrow** are marked.

  <img src="docs/webchat/calendar.jpg" width="560" alt="Calendar preview in the web chat: a month grid with every event named, then each event with times, duration, calendar, location and notes">
- 🖼️ **Photos and videos both ways.**
  - **Sending:** attach a picture or clip and PAL looks at it (videos as a few stills).
  - **Receiving:** camera snapshots, an 8-second clip of a camera's live stream, generated images and videos land in the chat instead of on the hub's screen.
- 📜 **Your activity log, notes and calendar** come back as chat answers, not
  "it's on the screen".
- 👁️ **A small live orb** in the header: the hub's own orb (your custom one,
  or the theme's), which listens while you type, thinks while PAL works and
  speaks when the reply lands.
- 🌐 **PAL's own browser** — PAL browses sites for you; you sign in yourself in a live view, and buying, paying or sending waits for your yes. See [PAL's own browser](#pals-own-browser).
- 🎨 **Any PAL theme.** Pick the chat's theme on the settings page, or let it
  follow the hub.

| Sign in | Dark | Birch | Cyberpunk |
|:---:|:---:|:---:|:---:|
| <img src="docs/webchat/sign-in.jpg" width="190" alt="Sign-in page with a QR code and a match code"> | <img src="docs/webchat/phone-dark.jpg" width="190" alt="Web chat on a phone, default theme"> | <img src="docs/webchat/phone-birch.jpg" width="190" alt="Web chat on a phone, Birch theme"> | <img src="docs/webchat/phone-cyberpunk.jpg" width="190" alt="Web chat on a phone, Cyberpunk theme"> |

### Signing in

The page shows a QR code. In the PAL app:
1. Open Settings → PAL → **Sign in a browser**.
2. Scan the code.
3. Check which browser is asking, and allow it.

No phone camera at hand? Open Settings → PAL → *Agent & tools* → *Web chat*. It lists the request next to the short code the browser shows.

A sign-in lasts 24 hours. The settings page lists signed-in browsers and can sign them out. Every new sign-in sends a push notification.

There is no password anyone could guess:
- the QR holds a one-time 256-bit request id;
- the browser keeps a separate 256-bit secret;
- only that browser receives its 256-bit session.

All of these stay 128-bit strong even against a quantum computer (Grover). The server keeps only SHA3-256 hashes of them. The page renders replies as plain text under a strict Content-Security-Policy. See `server/app/webchat.py` for the full security notes.

### PAL's own browser

PAL can browse the web for you from the web chat or the PAL app on a paired
phone: look something up on a site, check an order, fill in a form. It uses
**its own Chromium** in a container on the AI server, never your desktop
browser. Screenshots it takes appear in the chat.

- **Signing in stays with you.** Tap **Browser** at the top of the web chat to
  see PAL's browser live, and sign in to a site there yourself, 2FA included.
  What you type goes straight to the page, never to the model. PAL stays signed
  in afterwards; when a site asks again, PAL tells you to open Browser.
- **Your yes first.** Clicking something that buys, pays, sends, posts, deletes
  or books is held until your next message says yes.
- **Who can use it.** The web chat and the PAL app on a paired phone only, not
  voices at home, house phones or watches.
- **Signed-in sites.** The settings page lists the sites PAL's browser is signed
  in to, with a *Sign out* button for each.
- **No risky tools.** Running JavaScript and uploading files are left out.

**Why its own browser, not the agent's?** Hermes, the agent behind PAL, has a
browser of its own. PAL keeps that one off and uses this one, because:
- only PAL knows whether a request comes from the web chat, your phone or a
  voice in the room;
- the live view lets you sign in from your phone anywhere;
- the yes-before-buying rule is enforced by PAL itself;
- screenshots land in the chat.

Turn it on: start the container with
`docker compose -f docker-compose.server-ghcr.yml --profile browser up -d pal-browser`,
set `PAL_BROWSER_URL=http://pal-browser:8931/mcp` in `.env` and recreate
`ai-server` (and rebuild the gateway so the live view works remotely).

### Setting it up

Turn it on with the *Web chat* switch on the settings page. On the home
network it's at `http://<ai-server-ip>:8765/webchat/`. To use it from
anywhere through the gateway, set in `.env` and recreate `ai-server` and
`gateway`:

```bash
PAL_WEBCHAT_PATH=/chat                          # https://<gateway>/chat/
PAL_WEBCHAT_URL=https://pal.example.com/chat/   # shown on the settings page
```

Or give it **its own hostname** (a second Cloudflare hostname pointing at the
gateway) with `PAL_WEBCHAT_HOSTS=palchat.example.com`: nothing but the chat
exists there, which keeps it apart from PAL's other public pages in the
browser. Either way the chat's cookies are scoped to where it lives.

---

## Bucket list

A shared list of the things the household wants to do, see, learn or try one day.

- **By voice** (hub, phones, watches, house phones): *"add learning to sail to our bucket list"*,
  *"show my bucket list"*, *"what travel things are on the bucket list?"*, *"I ran the marathon,
  tick it off"*, *"pick one for this weekend"*.
- **Share from any Android app**: *Share → Bucket list* (PAL icon) takes a link, text, a
  photo or video, or several photos and videos at once. Add a note if you like, tap *Add to
  bucket list*, and it uploads without opening the app. Links get their page title,
  description and preview picture. An item shared with no words is named after its link,
  or "Photo shared by …" until the morning tidy-up or you rename it.
- **From voice notes**: when a voice note mentions things to do, everyday ones ("call the plumber
  about the boiler") or someday wishes ("…and one day I want to see the northern lights"), PAL
  also puts them on the list. A private note adds private items. Settings page → *Add to-dos from
  voice notes*.
- **In the apps**: the bucket list button next to the notes button opens the list. Add items,
  tap the circle to tick one off, rename or delete from the ⋯ menu, or tidy it up right away.
  The hub shows the same view (read-only) when you ask for it.
- **In the web chat**: answers about the list come with a bucket list card (what just changed is
  highlighted, and you can tick items off on the card), and the **Bucket list** button in the
  header opens the full list.
- **On its own page**: `https://<gateway>/bucket` (it forwards to `<chat>/bucket`) is just the
  list (add, tick off, edit, photos and videos), signed in the same way as the web chat. One
  sign-in covers both.
- **From MCP clients**: `list_bucket_list`, `add_to_bucket_list`, `update_bucket_item`,
  `remove_from_bucket_list`, `organize_bucket_list`, `show_bucket_list`. Over the remote MCP
  (Claude connectors) the *read* tier can read it and the *control* tier can change it.

**Every morning** (07:00 by default; time and on/off on the [settings page](#settings-page))
PAL's local model organizes the open items: it picks 3–8 categories, cleans up each title,
adds a short helpful detail (best season, how to start), sets a priority (soon / normal /
someday), merges duplicates and writes a one-line note on what stands out. It never deletes or
finishes anything. The words you added are kept on each item, and a merged duplicate's wording
stays on the item it was merged into. New items appear at the top under *New* until the next
tidy-up. The list lives in `server/runtime/bucket_list.json`; photos, videos and link
previews in `server/runtime/bucket_media/`.

Attachments show everywhere: photo thumbnails (tap for full size), videos (tap to play),
and link cards with the page's picture, title and site. Photos are re-encoded (≤1600 px,
plus a thumbnail). Videos are converted in the background (H.264, ≤720 px, ≤3 minutes) and
show as *processing* until they're ready. PAL fetches link previews itself: only public
web addresses, never anything on your home network, and the preview picture is stored on
PAL so the views never load third-party images. In the web chat, *"add this to my bucket
list"* with a photo or video attached keeps that photo or video with the item.

---

## Household (people and privacy)

PAL has no accounts or passwords. A **person** is a name, and the proof of who is asking is the
paired device: every phone, watch or tablet belongs to one person or to the household.

- **Who sees what.** A person's devices see their own private things plus everything shared.
  The hub, the house phones, devices that belong to nobody, the home-network MCP and scripts see
  only what's shared.
- **What can be private:** voice notes (a person's notes are private by default), bucket list
  items ("add X to my bucket list, just for me", or *Only me* in an item's menu), their
  conversations with PAL (filed under them in the activity log and kept out of the shared
  conversation and its summary), and their long-term memories.
- **Setting it up** (settings page → *Household*): add the people and mark who manages the
  household (admins). Assign existing devices, or *Pair a device* for a person so the new
  phone is theirs as it pairs. Until an admin has a device of their own, anyone at home can do
  this; after that only admins can.
- **"This is me".** A device that belongs to nobody can ask to be someone's. An admin, or one of
  that person's own devices, allows it.
- **Using a shared device as yourself.** The kitchen tablet can ask to be used as Mama for
  15 minutes, an hour or 4 hours; only Mama can allow it, from her own device.
- **Web chat** sessions belong to the person whose phone approved the sign-in.
- **Claude connections** (remote MCP): the approval page asks who the connection is for; the code
  then shows only on that person's devices.
- **The hub knows voices** (optional): from your own device tap *Teach PAL my voice*, stand by the
  hub and talk for half a minute. Then what you add at the hub is yours (shared). The hub never
  reads anything private aloud: a voice can be imitated and the room can hear it.
- **Cloud AI.** *Keep personal things away from cloud AI* (on by default; admins only): when
  PAL answers with a cloud model, or a Claude connection asks, it sees only shared things.
- **What it protects.** This keeps people's things apart from each other. It is not protection
  from whoever runs the server: they can read the files and the database.

## The agent: local or cloud

Every turn runs on the **[Hermes agent](https://github.com/NousResearch/hermes-agent)**
(`pal-hermes` container). PAL still builds the turn — persona, time, long-term
memories, the shared history — and decides **where** it runs; Hermes runs the
model-and-tools loop and hands back the answer PAL speaks.

- **Local** (default): Qwen4-35B-A3B on vLLM with a **1M-token context**,
  thinking off for voice-speed answers — about 1–2 s for a turn that calls a
  Home Assistant tool.
- **Cloud**: any model from your `cloud_providers.json` (picked in HA's
  *Cloud Model* select). Keys stay in PAL — Hermes reaches every model through
  PAL's internal proxy and holds none.
- **Who decides**, first match wins: a spoken cue (*"ask the cloud …"*, or
  *"switch to the cloud"* for that device), then the **Cloud Override** switch,
  then a PAL Round's own *Cloud AI* setting (off / first 1–20 questions /
  always), else local.
- **Tools**: PAL's whole tool set — Home Assistant, web search, PAL's own
  (timers, display, cameras, intercom …) — plus any MCP server you add on the
  **Agent & tools** page: `http://<ai-server-ip>:8765/agent` on the LAN, or
  Settings → PAL → *Agent & tools* in the app (through the gateway it needs a
  paired device's token). The page uses the kiosk themes; saving restarts the
  agent with the new servers. Only URL (HTTP/SSE) servers can be added — never
  programs to run on the server.
- **Safety net**: if Hermes is down, returns nothing, or HA's *Hermes Agent*
  switch is off, PAL's own tool loop answers instead. Hermes' built-in shell,
  file, browser and code tools are disabled.

Details: [`ARCHITECTURE.md`](./ARCHITECTURE.md#the-agent-hermes-local-or-cloud).

---

## Companion app (satellites)

Pair an **iOS or Android** phone and it becomes a **satellite** — not a mirror of the hub. A satellite shares the same household conversation, history, and long-term memory, but anything *you* trigger on the phone (its transcript, orb state, reply text, and PAL's **server-voice TTS**) routes **only to that phone**, never the hub. The home display keeps doing its own thing.

Phones also receive **household broadcasts** — proactive actions fired from voice, HA, or MQTT propagate to every connected satellite:

- 🔊 Spoken announcements (`/api/speak`) — the text **and** PAL's voice
- 🎨 Theme changes
- 📸 Camera snapshots, images, and on-orb video (auto-dismiss on the same `duration_s` as the hub)
- 🎥 Live streams — RTSP (via go2rtc) and HA-camera WebRTC, each phone negotiating its own peer

Each phone also gets its own idle **photo-frame** screensaver, dismissed automatically when a broadcast arrives. Per-phone pairing tokens gate access, and turns from different phones stay isolated from one another.

> Live video is peer-to-peer to your cameras / go2rtc on the LAN, so streams need a phone on home Wi-Fi; text, announcements, themes, and snapshots work from anywhere the server is reachable.

Build & install steps (Android + iOS, Capacitor): [`mobile/README.md`](./mobile/README.md).

### Intercom (call between your devices)

Paired devices can **call each other** — 1:1 audio/video, peer-to-peer (WebRTC).
Say **"call the kitchen"** (any device's name) and it rings; the remote party's
**video renders on the orb**, or their voice drives an **audio-wave** when there's
no camera. Each side shows only the *other* participant (camera-on ↔ camera-off
falls out naturally — the camera-less side sees video, the other sees the wave).

- 📇 **Addressed by name** — every device has a unique, persistent address
  (`sha256(token)`, never the secret token). Name each one from its settings
  ("Kitchen", "Maria's phone") so duplicate defaults don't collide — iOS reports
  *every* device as "iPhone". "call the hub" reaches the home display.
- 🛰️ **The hub answers hands-free** — the PAL display unit ("hub") auto-answers
  and shows the caller on its orb. It's a **native WebRTC endpoint** (`aiortc`
  inside the audio_streamer, which owns the speaker/mic) — a kiosk browser can't
  do full-duplex call audio on shared hardware.
- 🗣️ **Voice-controlled** — "call X" / "hang up" fire reliably whichever
  model answers (the intent guard calls the tool if the model doesn't).
- 🌐 **LAN-direct, remote-capable** — on home Wi-Fi calls connect peer-to-peer
  with no relay; off-network they use a TURN server (e.g. Cloudflare TURN) set in
  `server/runtime/intercom_turn.json` (hot-reloaded). The server only relays
  **signaling** over the existing `/ws/ui` socket — call media never flows
  through it.

### Remote access (optional satellite gateway)

By default a phone reaches PAL only on your LAN (or a VPN like Tailscale). The
optional **`hal-gateway`** container (in `docker-compose.server*.yml`) is a
token-gated reverse proxy you can expose to the internet — paired phones then
work from anywhere, while the AI server itself stays LAN-only:

- It forwards **only** the satellite-capable routes (talk, conversation log,
  server-voice TTS, camera MJPEG fallback, photo-frame, themes, the agent
  settings page) and rejects
  everything else — the home-control surface (pairing, announce, display,
  volume, MCP, MQTT) is never reachable from outside.
- Every private route is authenticated **at the edge** by the device's pairing
  token (validated against the server's own `/api/pair/status`). The gateway
  holds no secrets.
- **Pairing is local-only**: you can only add a phone at home; afterwards it
  uses the gateway. The app tries your home URL first and falls back to the
  gateway when away (set `HAL_GATEWAY_URL`, pair once at home).

Put it behind any TLS ingress — a Cloudflare Tunnel hostname, a reverse proxy,
or Tailscale Funnel. Allowlist details in [`API.md`](./API.md) and `gateway/`.

### Watch apps (push-to-talk)

Native watch apps for **Apple Watch** (`mobile/ios/App/PALWatch`, SwiftUI) and
**Pixel Watch / Wear OS** (`mobile/wear`, Compose) turn the wrist into PAL's
fastest input: **tap the orb → dictate → PAL runs the command → the reply
lands on your wrist** with a haptic. Both are **standalone** — on a cellular
watch they work with no phone present.

- 🎙️ **Dictation** — the watch transcribes and sends only the final *text*.
  Apple Watch uses the system dictation screen (watchOS has no in-app
  recognizer); the Pixel does in-app live recognition (orb-as-mic).
- 🔐 **Least-privilege, self-enrolled** — each watch types the hub's 6-digit
  code and redeems a `watch`-scope token (`POST /api/pair/redeem`, scope
  `watch`), persisted on the watch. That token may only command PAL, probe its
  validity, and register for push — *nothing else* (no live mirror, no cloud
  override, no admin) — and revokes on its own without touching the phone.
- 🌍 **Works anywhere** — talks to the satellite gateway over HTTPS and uses
  `wait_reply` on `POST /api/command`, so PAL's reply returns in the same
  request (no WebSocket). The turn is **private** — the hub stays quiet,
  exactly like a phone satellite.
- ⏲️ **Push haptics** — finished timers/announcements buzz the wrist while the
  app is closed: the Pixel registers its own FCM token; the Apple Watch mirrors
  the iPhone's PAL notifications.
- ⚡ **Quick-launch** — a Pixel **Tile** (swipe → tap → listening) and an Apple
  Watch **complication** (tap the face → PAL).

Build & deploy notes (plus the platform gotchas): [`mobile/README.md`](./mobile/README.md).

### Push notifications (when the app is closed)

When a paired phone's app is **closed or backgrounded**, PAL can still reach it
with native OS notifications — via **APNs** (iOS) and **FCM** (Android):

- 🔔 **Spoken announcements** — the text PAL announced
- ⏲️ **Finished timers** — on their own notification channel/sound
- 🖼️ **Orb images** — shown as an **inline thumbnail** in the notification

Privacy-preserving by design: the notification text/URL transits Apple/Google,
but the **image bytes are fetched from your own gateway** via a short-lived
signed link — they never touch Apple or Google. Delivery only happens when the
device is offline (the app open = it gets the live `/ws/ui` feed instead, no
push). Requires an Apple Developer account (APNs key) and a Firebase project
(FCM); credentials live in `server/runtime/push_providers.json` (hot-reloaded,
never committed). Setup notes in `CLAUDE.md`; the build/install is in
[`mobile/README.md`](./mobile/README.md).

### House phones (Asterisk)

If you run an **Asterisk** PBX (22.6 or newer), ordinary phones can call PAL. A
call to PAL's extension streams over Asterisk's WebSocket media channel to the
AI server's `/ws/phone`. There, PAL:

- greets the caller;
- detects when they stop talking (Silero VAD);
- transcribes with the hub's STT;
- answers with a normal agent turn, including tools and the local/cloud cues;
- speaks the reply back down the line.

Each call is **private** like a watch turn: the hub doesn't show or speak it.
The activity log labels it "Phone 101". You can **talk over PAL** to interrupt
it, and saying **"goodbye"** hangs up. Nothing needs installing on the phones.
Analog phones work through an ATA (e.g. a Grandstream HT801).

On the PBX, add a connection to `websocket_client.conf` and an extension:

```ini
; websocket_client.conf
[pal]
type = websocket_client
uri = ws://<ai-server>:8765/ws/phone
protocols = media
connection_type = per_call_config

; extensions.conf, in the phones' context
exten => 725,1,Dial(WebSocket/pal/c(slin16)f(json)v(caller=${URIENCODE(${CALLERID(num)})}),60)
```

**Putting calls through.** PAL keeps a **house phonebook** that it learns as you
talk: "the kitchen phone is 102", or, on a call, "I'm on the bedroom phone". On a
call, "put me through to the kitchen" (or "call 103") makes PAL say so and hang
up its side. The dialplan then asks PAL where the call should go and rings that
phone. If nobody answers, the caller comes back to PAL. Only the house's own
extensions for now. For this, use the longer extension instead (the `g` option
keeps the call alive when PAL hangs up; adjust the `REGEX` to your extensions;
add `&key=<PAL_PHONE_KEY>` to the CURL data if you set one):

```ini
exten => 725,1,Set(PAL_HOPS=0)
 same => n,Set(PAL_BACK=)
 same => n(pal),Dial(WebSocket/pal/c(slin16)f(json)v(caller=${URIENCODE(${CALLERID(num)})},call=${UNIQUEID}${PAL_BACK}),60,g)
 same => n,Set(FWD=${CURL(http://<ai-server>:8765/api/phone/forward,call=${UNIQUEID})})
 same => n,GotoIf($[${REGEX("^10[1-3]$" ${FWD})}]?fwd)
 same => n,Hangup()
 same => n(fwd),Dial(PJSIP/${FWD},30,r)
 same => n,GotoIf($["${DIALSTATUS}" = "ANSWER"]?done)
 same => n,Set(PAL_HOPS=$[${PAL_HOPS} + 1])
 same => n,GotoIf($[${PAL_HOPS} >= 3]?done)
 same => n,Set(PAL_BACK=,missed=${FWD})
 same => n,Goto(pal)
 same => n(done),Hangup()
```

The first four can also be changed live on the settings page (below); the
variables only seed them the first time.

| Variable              | Default                            | Description                                                   |
|-----------------------|------------------------------------|---------------------------------------------------------------|
| `PAL_PHONE_GREETING`  | `How can I help you?` | Said when PAL picks up (empty = no greeting)                  |
| `PAL_PHONE_BARGE_IN`  | `1`                                | Talking over PAL stops it (`0` if the line's echo cuts it off) |
| `PAL_PHONE_IDLE_S`    | `120`                              | Hang up after this many seconds of nobody talking             |
| `PAL_PHONE_VOICE`     | *(hub voice)*                      | A different TTS voice for calls                               |
| `PAL_PHONE_KEY`       | *(unset)*                          | Shared secret: Asterisk must send it (`password =` in the connection, or `?key=`) |

`/ws/phone` is LAN-only (the gateway never proxies it). With `PAL_PHONE_KEY`
unset it follows the LAN trust below. With `HAL_REQUIRE_TOKEN=1` and no key,
phone calls are refused.

---

### Settings page

`http://<ai-server-ip>:8765/settings` (same page as `/agent`; in the app,
Settings → PAL → *Agent & tools*) also holds the settings that Home Assistant
and the apps don't show. Every change applies at once, without a restart:

- **Listening & replies**: how long a pause ends your sentence; how long PAL
  takes an answer without the wake word after it asked you a question (0 =
  always say the wake word); reply length (short / normal / detailed).
- **Persona**: edit PAL's personality and standing instructions. The edited
  copy is kept in `server/runtime/persona.txt`; *Reset to original* goes back
  to `server/system_prompt.txt`.
- **Phone calls**: greeting, whether callers can interrupt, hang-up delay,
  phone voice. The line password stays in `.env` (`PAL_PHONE_KEY`), because
  Asterisk must be given the same one.
- **Kiosk**: how often the hub screen picture is refreshed (0 = off), pausing
  music while PAL speaks and which player, and a button to reload the hub
  screen.
- **Bucket list**: the morning tidy-up on or off, its time, how many items are
  open and done, and a *Tidy it up now* button.

The values live in `runtime/config.json`; `END_OF_SPEECH_S`,
`FOLLOWUP_WINDOW_S`, `REPLY_LENGTH`, `SNAPSHOT_INTERVAL_S`,
`SENDSPIN_PAUSE_DURING_TTS`, `SENDSPIN_PLAYER_ENTITY` and the `PAL_PHONE_*`
variables only seed them on first boot.

## Integrations & extension points

| Doc                                       | What's in it                                                                                                       |
|-------------------------------------------|--------------------------------------------------------------------------------------------------------------------|
| [`API.md`](./API.md)                      | Full REST + WebSocket reference (PTT, command, speak, mute, volume, snapshots, themes; `/ws/{ptt,ui,audio}`)        |
| [`MQTT.md`](./MQTT.md)                    | Every MQTT topic the bridge subscribes to or publishes; complete HA Discovery entity table; automation snippets    |
| [`THEMES.md`](./THEMES.md)                | Plug-in theme authoring (CSS variable reference, `effect.js` API, manifest schema, hot-reload behaviour)            |
| [`ARCHITECTURE.md`](./ARCHITECTURE.md)    | Node layout, pipeline, the Hermes agent (local/cloud choice, model proxy, tools), STT, PTT, orb camera/video, conversation log, timers, satellites + gateway, push notifications, project structure |
| [`openclaw-channel/hal/`](./openclaw-channel/hal/README.md) | *Legacy.* OpenClaw channel plugin — the agentic path before Hermes; skipped while the Hermes agent is on |
| `openclaw-skill/hal/SKILL.md`             | *Legacy.* OpenClaw skill teaching an OpenClaw agent how to control PAL's hub via mcporter                          |
| `desktop/`                                | Rust/GTK4 Wayland overlay for typing commands + hold-to-talk PTT from your Linux desktop                            |
| [`mobile/`](./mobile/README.md)           | iOS + Android companion app (Capacitor) — pair a phone as a satellite for text/voice + household broadcasts          |

---

## Quick start

> Two `docker compose` commands once `.env` is configured. Full env variable reference at the [bottom of this README](#configuration-reference); pipeline internals in [`ARCHITECTURE.md`](./ARCHITECTURE.md).

### Prerequisites

| Component                       | Requirement                                                                              |
|---------------------------------|------------------------------------------------------------------------------------------|
| AI Server                       | Linux box with NVIDIA GPU, Docker + nvidia-container-toolkit                             |
| Raspberry Pi                    | Pi 4/5 with Docker, USB speakerphone (e.g. Anker PowerConf S330)                         |
| Local LLM                       | vLLM on the AI server's GPU (`llm/docker-compose.llm.yml`, started by `pal-llm-control`); default Qwen4-35B-A3B-FP8 with a 1M-token context needs ~88 GB of VRAM — set a smaller model/context in `llm/llm.env`. Ollama still works as the legacy backend |
| Home Assistant                  | Running, with an MCP server exposed over HTTP(S)                                         |
| Wyoming TTS                     | Any Wyoming-protocol TTS service (e.g. [wyoming-piper](https://github.com/rhasspy/wyoming-piper)) |
| MQTT broker *(optional)*        | Mosquitto, EMQX, the HA Mosquitto add-on — anything Paho/aiomqtt can speak v3.1.1 to     |
| Music Assistant *(optional)*    | Required only for the Sendspin multi-room sidecar                                        |

### 1. Clone and configure

```bash
git clone https://github.com/moimart/conversation-hass.git
cd conversation-hass
cp .env.example .env
# Edit .env — see the Configuration reference at the bottom
```

### 2. Start the AI server

```bash
# Pre-built (recommended for first try):
docker compose -f docker-compose.server-ghcr.yml up -d

# Or build from source:
docker compose -f docker-compose.server.yml up --build -d
```

Brings up `hal-ai-server` (port **8765**), `hal-stt-service` (port **8770** — decoupled speech-to-text), `hal-shodh-memory` (port **3030**), a `go2rtc` sidecar (host networking, port **1984**), the **Hermes agent** (`pal-hermes`, compose network only), `pal-llm-control` (starts/stops vLLM; vLLM itself comes up on the first turn or HA's *LLM Backend*), and the optional `hal-gateway` (**8766**).

Set `HERMES_API_KEY` in `.env` (any long random string, e.g. `openssl rand -hex 32`) — without it the agent is off and PAL answers with its own tool loop. The agent's settings page is at `http://<ai-server-ip>:8765/agent`.

### 3. Start the Raspberry Pi

```bash
# Pre-built arm64:
docker compose -f docker-compose.rpi-ghcr.yml up -d

# Or build from source:
docker compose -f docker-compose.rpi.yml up --build -d
```

Brings up `hal-audio-streamer` (port **8080**, web UI + mic capture + speaker playback) and the optional `hal-sendspin` sidecar.

### 4. Open the hub

Navigate to `http://<rpi-ip>:8080`. For HA snapshots to work, launch the hub Chromium with the DevTools Protocol enabled:

```bash
chromium-browser --hub http://localhost:8080 \
  --autoplay-policy=no-user-gesture-required \
  --remote-debugging-port=9222
```

### More than one kiosk

Each Pi with a screen and a speakerphone can be its own kiosk. Set two variables
in the extra Pi's `.env` and start it the same way. Leave them empty on the
main hub:

```bash
KIOSK_ID=bedroom        # short id: letters, digits, dashes
KIOSK_NAME=Bedroom      # how it shows up in Home Assistant and the activity log
```

Each kiosk has its own wake word and conversation. PAL answers on the kiosk you
spoke to. Announcements, timers, themes, the orb, the weather and pictures that
PAL shows to the whole house reach every kiosk. Each extra kiosk is its own Home
Assistant device, **PAL Bedroom**, with screen on/off, mute, volume, photo frame,
a screen snapshot, orientation and a reload button. The settings page lists them,
and **Forget** removes one and its HA device. For now, live camera video and
intercom calls stay on the main hub; an extra kiosk shows a camera snapshot
instead.

### 5. (Optional) Desktop command popup

A lightweight Rust/GTK4 Wayland overlay that types commands and hold-to-talks PTT from your Linux desktop.

```bash
cd desktop && ./install.sh
# Hyprland keybind:  bind = SUPER, H, exec, hal-command
```

### 5b. (Optional) PAL on your Mac or Linux desktop

Two satellite apps: the PAL window (the phone app's satellite screen: orb, chat,
bucket list, voice notes, activity log, voice) plus global shortcuts for two
popups: one adds to the bucket list (text, pasted pictures, files), the other
talks to PAL and brings the answer forward (shown and spoken; alarms with
Stop / Snooze).

- **Mac:** `desktop/mac` — a menu-bar app (⌥⌘B note, ⌥⌘P command). See
  [desktop/mac/README.md](desktop/mac/README.md).
- **Linux:** `desktop/quickshell` — a Quickshell add-on in Material You colours
  (`qs -c pal`), its own config next to your shell. See
  [desktop/quickshell/README.md](desktop/quickshell/README.md).

### 6. (Optional) Companion app (iOS + Android)

Pair a phone as a satellite. Build and run from `mobile/` (Capacitor):

```bash
cd mobile && npm install && npm run build
npx cap run android      # or: npx cap run ios
```

On first launch, enter the server URL (`http://<ai-server-ip>:8765`), then ask PAL to pair and type the 6-digit code shown on the hub. Full build notes (emulator, iOS signing, Info.plist exceptions): [`mobile/README.md`](./mobile/README.md).

---

## Pre-built images

| Image                                                                  | Platform     | Purpose                                                            |
|------------------------------------------------------------------------|--------------|--------------------------------------------------------------------|
| `ghcr.io/moimart/conversation-hass/hal-ai-server:latest`               | `linux/amd64`| FastAPI server, VAD + transcription cadence, MCP routing, MQTT bridge |
| `ghcr.io/moimart/conversation-hass/hal-rpi:latest`                     | `linux/arm64`| Pi audio_streamer + hub web UI                                   |
| `ghcr.io/moimart/conversation-hass/hal-sendspin:latest`                | `linux/arm64`| Sendspin daemon for Music Assistant                                |

Tagged versions also published (`:0.10`, etc. — the previous stable is preserved with each release for easy revert).

> **`stt-service`** (decoupled speech-to-text) builds from source — it's defined in both server compose files with `build:` (context = repo root, `stt-service/Dockerfile`) and brought up automatically by `docker compose … up`. No pre-built image is published yet.

---

## Configuration reference

> Bootstrap-from-env on first run; runtime-changeable keys are listed in the [Live runtime config table](./ARCHITECTURE.md#live-runtime-config) — once changed from HA, the file (`server/runtime/config.json`) wins over `.env`.

### Network

| Variable             | Default                       | Description                                                          |
|----------------------|-------------------------------|----------------------------------------------------------------------|
| `AI_SERVER_HOST`     | —                             | IP of the AI server (used by RPi to connect)                         |
| `RPI_HOST`           | —                             | IP of the RPi (informational; not consumed by code)                  |
| `WEB_PORT`           | `8080`                        | Port for the RPi web UI                                              |
| `CHROMIUM_DEBUG_URL` | `http://127.0.0.1:9222`       | Hub Chromium's DevTools endpoint (for snapshot capture)            |
| `SNAPSHOT_INTERVAL_S`| `60`                          | Seconds between CDP screenshots posted to the AI server              |

### Speech & LLM

| Variable             | Default                              | Description                                                |
|----------------------|--------------------------------------|------------------------------------------------------------|
| `WAKE_WORD`          | `hey hal`                            | Activation phrase. Empty = always-on                       |
| `STT_ENGINE`         | `whisper`                            | STT engine the **`stt-service`** loads: `whisper` or `nemotron`. (The AI server itself is pinned to `remote` in compose and calls the stt-service.) |
| `STT_MODEL`          | (auto per engine)                    | Model for the stt-service engine — Whisper: `large-v3-turbo`; Nemotron: `nvidia/parakeet-tdt-0.6b-v2` |
| `STT_REMOTE_URL`     | `http://stt-service:8770`            | Where the AI server reaches the decoupled STT service      |
| `LLM_BACKEND`        | `ollama`                             | Local model server: `vllm` (recommended) or `ollama` (legacy). Live in HA as *LLM Backend* |
| `VLLM_URL`           | `http://host.docker.internal:8000`   | vLLM's OpenAI API, as the AI server reaches it             |
| `VLLM_SERVED_NAME`   | `qwen4-35b-a3b`                      | The name vLLM serves the model under (`llm/llm.env`)       |
| `VLLM_CONTEXT_MAX`   | `1048576`                            | Upper bound of HA's *LLM Context Size* on vLLM             |
| `LLM_CONTROL_URL`    | `http://llm-control:8790`            | `pal-llm-control` (starts/stops vLLM, restarts Hermes)     |
| `OLLAMA_HOST`        | `http://localhost:11434`             | Ollama API (legacy backend)                                |
| `OLLAMA_MODEL`       | `llama3.2`                           | Ollama model name (must support tool calling)              |
| `OLLAMA_NUM_CTX`     | `32768`                              | Context window in tokens (HA *LLM Context Size*; also vLLM's `--max-model-len`) |
| `OLLAMA_NUM_PREDICT` | `512`                                | Max tokens per answer on PAL's own tool loop               |
| `WYOMING_TTS_HOST`   | `localhost`                          | Wyoming TTS host                                           |
| `WYOMING_TTS_PORT`   | `10200`                              | Wyoming TTS port                                           |
| `WYOMING_TTS_VOICE`  | (server default)                     | Voice name; empty = service default                        |
| `SYSTEM_PROMPT_FILE` | `/app/system_prompt.txt`             | LLM system prompt path inside the container                |

#### The agent (Hermes)

| Variable                | Default              | Description                                                          |
|-------------------------|----------------------|----------------------------------------------------------------------|
| `HERMES_API_KEY`        | (empty)              | Shared secret PAL ⇄ Hermes. **Empty = agent off** (PAL's own tool loop answers) |
| `HERMES_URL`            | `http://hermes:8642` | Hermes' API server on the compose network                            |
| `HERMES_ENABLED`        | `true`               | Initial state of HA's *Hermes Agent* switch                          |
| `HERMES_CONTEXT_LENGTH` | `1048576`            | Context length Hermes is told the local model has                    |
| `HERMES_PAL_URL`        | `http://ai-server:8765` | How Hermes reaches PAL (its model proxy + tools)                  |
| `HERMES_TAG`            | `v1.0.0`             | `nousresearch/hermes-agent` image tag                                |

#### Cloud models (optional)

A cloud model answers a turn when you ask for it by voice (*"ask the
cloud …"*, *"switch to the cloud"*), when a device's own cloud setting says so
(a PAL Round's *Cloud AI* turns, set on the Round or its card in the app), or for every turn while
the **Cloud Override** switch (HA / `POST /api/cloud_llm`) is on. With the agent
on, the cloud model runs inside Hermes with the same tools; with it off, PAL's
own tool loop calls the provider directly. **Cloud Override always boots OFF after a restart** (cloud spend requires a
deliberate flip); the chosen model persists. Providers + API keys live ONLY in
a hot-reloadable secrets file `server/runtime/cloud_providers.json` (gitignored
— keys never appear on MQTT, in logs, or in API responses):

```json
{
  "providers": [
    { "name": "openai",    "base_url": "https://api.openai.com/v1",    "api_key": "sk-..." },
    { "name": "anthropic", "base_url": "https://api.anthropic.com/v1", "api_key": "sk-ant-..." }
  ]
}
```

The HA **Cloud Model** select lists `provider/model-id` entries fetched live
from every configured provider's `/models` API (DeepSeek, Kimi, OpenRouter —
any OpenAI-compatible endpoint works; Anthropic goes through its OpenAI-compat
layer). Editing the file needs **no restart** (mtime hot-reload). Env fallback:
`OPENAI_API_KEY` / `ANTHROPIC_API_KEY` auto-create those two profiles.
`CLOUD_PROVIDERS_PATH` overrides the file location.

### MCP & Memory

| Variable           | Default                              | Description                                       |
|--------------------|--------------------------------------|---------------------------------------------------|
| `MCP_SERVERS_FILE` | `/app/mcp_servers.json`              | Path to the MCP server list inside the container  |
| `MCP_SERVER_URL`   | —                                    | Single-server fallback if `mcp_servers.json` is absent |
| `MEMORY_URL`       | `http://shodh-memory:3030`           | Shodh Memory service URL                          |
| `MEMORY_USER_ID`   | `hal-default`                        | User ID for memory isolation                      |
| `MEMORY_API_KEY`   | —                                    | Shodh API key (if your instance requires auth)    |

### OpenClaw (legacy agentic backend)

Only used while the Hermes agent is off.

| Variable                | Default              | Description                                                          |
|-------------------------|----------------------|----------------------------------------------------------------------|
| `OPENCLAW_ENABLED`      | `false`              | Enable OpenClaw as conversation engine (falls back to PAL's own loop on error) |
| `OPENCLAW_GATEWAY_URL`  | (empty)              | Gateway URL, e.g. `http://gateway-host:18789`                        |
| `OPENCLAW_WORKSPACE`    | (empty)              | Workspace name on the gateway                                        |

See [`openclaw-channel/hal/README.md`](./openclaw-channel/hal/README.md) for full setup.

### Home Assistant (live streaming, calendar, image fetch)

| Variable   | Default | Description                                                         |
|------------|---------|---------------------------------------------------------------------|
| `HA_URL`   | —       | HA base URL, e.g. `http://homeassistant.local:8123` (empty disables streaming/calendar/image-fetch) |
| `HA_TOKEN` | —       | HA Long-Lived Access Token                                          |
| `GO2RTC_URL` | `http://host.docker.internal:1984` | go2rtc HTTP/WS endpoint reachable from the AI server container |

### Audio (RPi)

| Variable      | Default   | Description                                       |
|---------------|-----------|---------------------------------------------------|
| `AUDIO_DEVICE`| `default` | ALSA device (auto-detects USB speakerphones)      |
| `SAMPLE_RATE` | `16000`   | Target audio sample rate (Hz)                     |
| `CHANNELS`    | `1`       | Target audio channels                             |
| `CHUNK_SIZE`  | `4096`    | Audio buffer size per WebSocket frame             |

### Themes

| Variable      | Default | Description                                                          |
|---------------|---------|----------------------------------------------------------------------|
| `AUTO_THEME`  | `true`  | Auto-switch themes at dusk/dawn via `sun.sun`                        |
| `THEME_DAY`   | `birch` | Theme used when sun is above horizon                                 |
| `THEME_NIGHT` | `dark`  | Theme used when sun is below horizon                                 |

### MQTT (HA auto-discovery)

| Variable           | Default              | Description                                            |
|--------------------|----------------------|--------------------------------------------------------|
| `MQTT_BROKER_HOST` | (empty = disabled)   | MQTT broker hostname/IP                                |
| `MQTT_BROKER_PORT` | `1883`               | MQTT broker port                                       |
| `MQTT_USERNAME`    | —                    | Broker username (optional)                             |
| `MQTT_PASSWORD`    | —                    | Broker password (optional)                             |
| `HAL_DEVICE_ID`    | `hal-default`        | MQTT object id (slug)                                  |
| `HAL_DEVICE_NAME`  | `PAL`                | Display name in HA                                     |
| `START_MUTED`      | `false`              | Boot with mic muted (live-toggleable from HA)          |

### Calendar overlay

| Variable                     | Default | Description                                                          |
|------------------------------|---------|----------------------------------------------------------------------|
| `CALENDAR_DEFAULT_SOURCE`    | (empty) | Default calendar name; empty = merge all HA calendars                |
| `CALENDAR_DISMISS_SECONDS`   | `30`    | Default duration the overlay stays up before auto-dismissing         |

### Conversation log

| Variable               | Default                                              | Description                                                       |
|------------------------|------------------------------------------------------|-------------------------------------------------------------------|
| `POSTGRES_PASSWORD`    | (empty = log disabled)                               | Password for the bundled `postgres` service (compose-network only, no published port). No default: without it the postgres container does not start and the log stays off |
| `CONVERSATION_LOG_DSN` | `postgresql://hal:${POSTGRES_PASSWORD}@postgres:5432/hal` | Override to point at an external PostgreSQL instead              |

Every user request, assistant answer, and announcement is stored forever
(origin-labeled: which paired phone asked, which channel — `api` / `mqtt` /
`openclaw` / `voice-tool` — announced). Browse it full-screen: say *"show the
conversation log"* (hub, auto-dismisses after 30 s of no interaction), press
the HA **Show Conversation Log** button, or tap the list button in the
companion app (stays open until ✕). Scroll up to page older history in. A
postgres outage never breaks a turn — writes are dropped with a warning and
the connection heals itself.

### Voice timers

| Variable                  | Default            | Description                                                  |
|---------------------------|--------------------|--------------------------------------------------------------|
| `TIMER_NAME_TEMPLATE`     | `Timer {n}`        | How timers are named (`{n}` = number) — any language          |
| `TIMER_ANNOUNCE_TEMPLATE` | `{name} is ready.` | What PAL says when a timer finishes (`{name}` = timer name)  |

Both are live runtime config (HA text entities) — the env vars only seed the
first boot. Say *"set a timer for 5 minutes"* (hub or phone): the device that
asked shows the final 10 seconds as a countdown inside the orb, and every
device plays a kitchen-timer alarm followed by the spoken announcement (the
beep pattern is prepended to the TTS audio server-side, so even a TTS outage
still makes noise). Timers mirror onto pre-created HA helpers
`timer.pal_timer_1`–`timer.pal_timer_5` (live remaining time in dashboards,
`timer.finished` for automations) — PAL is the source of truth, so cancelling
the HA entity does **not** stop the timer; cancel by voice ("cancel timer 2",
"cancel all timers"). Active timers don't survive an AI-server restart.

### Alarms

Set them by voice or in any chat: *"set an alarm for 7"*, *"wake me at 6:30 on
Saturday"*, *"every weekday at 6:45, here"*, *"alarm at 20:00 on the Fold: call
grandma"*, *"what alarms do I have?"*, *"cancel the 7:30 alarm"*, *"skip tomorrow's
alarm"* (a repeating one only skips its next ring).

- **Where it rings:** everywhere unless you name devices (paired devices by their
  name, *here* = the device you're talking to, *hub*, extra kiosks by name).
- **Ringing:** the alarm beeps (the timer beep pattern) and says its label every
  minute on its devices, and every screen it's for shows a big **Stop** button and
  **Snooze 9 min**. It stops on *"stop"* / *"snooze"* (while it rings, a bare "stop"
  means the alarm), on those buttons, or on any button press on a PAL Round, and
  gives up after 5 minutes.
- **Closed apps:** the first ring sends a push notification, only to the devices
  the alarm is for.
- Stored in `server/runtime/alarms.json`; times are the AI server's local time. An
  alarm missed by more than 2 minutes (the server was down) doesn't ring late.

### Sendspin (multi-room audio)

| Variable                     | Default              | Description                                                                          |
|------------------------------|----------------------|--------------------------------------------------------------------------------------|
| `SENDSPIN_PLAYER_ENTITY`     | (empty = disabled)   | MA `media_player.*` entity_id — enables button redirection and the optional Shape C  |
| `SENDSPIN_PAUSE_DURING_TTS`  | `false`              | Shape C: explicit pause/resume around TTS (only resumes if MA was playing)           |
| `SENDSPIN_LOG_LEVEL`         | `INFO`               | Sendspin daemon log level                                                            |

---

## Security model

PAL is a home appliance with a deliberately simple trust model. Read this before
exposing anything beyond your LAN.

### Trust boundaries

| Surface | Who can reach it | Auth |
|---|---|---|
| **AI server** `:8765` (hub, RPi, HA, MQTT, satellites-on-VPN) | Your LAN (and Tailscale, if you use it) | **LAN-trusted** — most routes need no token by default |
| **Satellite gateway** `:8766` (only if you expose it) | The internet, via your TLS ingress | **Token-gated allowlist** — every private route requires a paired-device token |

**The LAN is trusted.** By default (`HAL_REQUIRE_TOKEN` unset) the AI server
treats anything on your network as authorized — `/api/command`, `/ws/ui`,
`/ws/phone` (house phones), etc. need no token. Anyone on your Wi-Fi can talk to PAL, and **talking to PAL can
control your house** (lights, locks, anything Home Assistant exposes), because
PAL drives HA through the LLM. This is fine for a home LAN; it is **not** a
public service. The satellite-only routes (`/api/satellite/*`) always require a
token even on the LAN. You can flip the whole server to token-required with
`HAL_REQUIRE_TOKEN=1` once every device is paired.

### Pairing & tokens

- A phone becomes a **satellite** by redeeming a 6-digit code **shown on the
  hub** for a long-lived device token (32-byte URL-safe random). Pairing
  therefore requires physical access to the display — it can only happen at
  home, never remotely.
- Tokens are persisted server-side (`runtime/pairing_tokens.json`) and, on the
  phone, in the **iOS Keychain / Android Keystore**-backed secure store (not
  plaintext Preferences); the non-secret config lives in Preferences. Still,
  treat a paired phone as a house key.
- **Revoke a lost/compromised device** with the LAN-only routes
  `GET /api/pair/devices` (lists names + token *prefixes*, never full tokens)
  and `POST /api/pair/revoke` (`{"device_name": "..."}` or `{"token": "..."}`).
  A revoked token dies immediately on the server and within ~30 s on the remote
  (gateway) path.

### Exposing to the internet (the gateway)

The optional `hal-gateway` (see *Remote access* above) is the **only** thing you
should put on the internet — never port-forward `:8765` directly. It is a
default-deny reverse proxy:

- It forwards an explicit **allowlist** of satellite routes (+ the `/ws/ui`
  upgrade) and `404`s everything else — pairing mint/redeem, device admin,
  `/api/speak`, `/api/display`, `/api/volume`, `/api/ptt/*`, `/mcp`, and MQTT
  are all unreachable from outside.
- Every private route is authenticated **at the edge** against the server's own
  `/api/pair/status`; `/ws/ui` requires a valid token (no public mirror mode).
- It **holds no secrets** — compromising the gateway container yields only the
  network position any LAN device already has.
- Put it behind real TLS (Cloudflare Tunnel, a reverse proxy, or Tailscale
  Funnel). Do **not** add a Cloudflare Access / SSO policy in front — the
  pairing token *is* the auth; an extra login layer would just break the app.

**Residual risk to accept before exposing:** a stolen device token lets the
holder talk to PAL from the internet — i.e. command the house through the LLM.
It's revocable (above) and rate-limited at the gateway, but it is real. If that
isn't acceptable for your threat model, keep satellites on Tailscale instead of
exposing the gateway.

### Secrets

The main repo (`moimart/conversation-hass`) is **public**. No secrets live in
it: `.env`, `cloud_providers.json`, and pairing tokens are gitignored; real
secrets live encrypted in a separate git-crypt vault. Cloud-LLM provider keys
stay server-side in `server/runtime/cloud_providers.json` (hot-reloaded, never
sent to the app, MQTT, or the conversation log). The **Cloud LLM override boots
OFF after every restart** so a cloud bill is never an accident. The conversation
log stores a device's friendly name as the origin of a turn — **never** its
token. `HERMES_API_KEY` (in `.env`) guards the agent's internal model proxy
(`/api/agent-llm`) and tool endpoint (`/agent-mcp`); neither is ever forwarded
by the gateway. The Agent & tools page stores added MCP servers' headers (API
keys) in `server/runtime/hermes_mcp.json` (0600) and never shows them again.

---

## Running tests

```bash
uv venv .venv && source .venv/bin/activate
uv pip install -r requirements-test.txt
pytest tests/ -v
```

All tests run without GPU, ML models, or external services — every external dependency (HA WS, MCP servers, TTS, audio devices, runtime config) is mocked.

---

## License

MIT
