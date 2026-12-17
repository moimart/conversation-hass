# PAL Round

A native PAL satellite for two round Waveshare boards, built from the same code:

| Board | Screen | Buttons PAL can read | Battery | Build |
|---|---|---|---|---|
| **ESP32-S3-Touch-AMOLED-1.75C** | 466×466 AMOLED | BOOT + PWR | AXP2101 PMU | `./build.sh` |
| **ESP32-S3-Touch-LCD-1.85B** | 360×360 LCD (ST77916) | BOOT only (PWR is wired to the power circuit) | BQ27220 gauge | `PAL_BOARD=185b ./build.sh` |

Both have capacitive touch, an ES8311 speaker codec and an ES7210 dual mic. The
layout is tuned for 466 px and scaled for the 1.85B (`S()` in `main/app.h`); its
orb is 336 px. Each board reports its own model (`pal-round` / `pal-round-185b`),
so OTA never offers one board the other's firmware.

**1.85B orientation:** the picture is turned 90° counter-clockwise from the panel's
native one, in the display controller (`bsp_display_new`), with matching touch flags
(`bsp_display_start`).

**1.85B buttons:** BOOT does everything (PWR only switches the board on / off, in
hardware): **1 tap** = voice note, **2 taps** = lock / unlock, **3 taps** = voice
command; while a note or a command is recording, **one tap** stops it (at once, no
counting). **Hold** = screen on / off (also while locked). Taps are counted until a
~0.5 s pause. To switch it off, hold the PWR button (there is no software power-off).

## What it does

| Screen | |
|---|---|
| **Home** | The orb (~96% of the screen) with what you said and PAL's reply in a box over it. Talking is buttons-only: touching the orb never listens; holding it opens Settings |
| **Swipe left** | Clock, date and weather, then Home Assistant pages. Either a **dashboard** (picked on the Round or in the phone app) as native round tiles (tap = toggle / run; long-press a light or cover = brightness / position dial) with full-page climate, media and weather controls, or **device controls**: up to 3 entities picked in the phone app (Settings → PAL Round), each a full page: a light (power button, one dial for brightness, warmth or colour, chosen by the chips under it), a thermostat (target temperature dial + mode button), a media player (volume dial, play/pause, skip) or a cover (position dial, open / stop / close). The choice is stored on PAL too, so the app and the Round stay in sync; console `ui ctl [0-2]` shows sample control pages for screenshots |
| **Swipe right** (from the orb) | Status page: **Online / Reaching PAL… / Offline**, the connection in use (Wi-Fi network + signal, or the phone over Bluetooth), whether PAL is reached at home or over the internet, the paired phone, the firmware version, the battery level, the **collection switch** (shown once the phone app has device-control collections: each tap steps to the next collection — Home, Gym, On the go… — and a moment later the controls right of the orb switch to it; disabled while locked), and the **lock**: while locked, BOOT and PWR do nothing (no talk, no notes, no power-off) except the top-button double press (screen on / off) and touch is limited to the orb, this page and the fidget page — no Settings, no clock/HA pages — so PAL can't listen at all and nothing can be changed. A lock icon shows under the orb; swipe back here to unlock. Saved across reboots |
| **Swipe right twice** (from the orb) | Fidget: a round pop-it of rainbow bubbles — press to pop (soft pop sound), they all spring back once every one is popped. Reachable and usable while locked |
| **Hold the orb** | Settings: volume, brightness, screen timeout, HA dashboard, orb, **Cloud AI** (how many questions of each conversation go to PAL's cloud model before local AI: Off, 1–20 or Always; default 5; the same setting as on the Round's card in the phone app), firmware update, Wi-Fi setup, phone (Bluetooth), re-pair. The dashboard and orb you pick apply when Settings closes; the orb then loads in the background ("Changing orb…" on the home screen) while everything else keeps working |

**Buttons:** the bottom one (**BOOT**) is for voice commands, the top one (**PWR**) for
voice notes. One press starts, the next press stops; touching the orb never records.
**Double-press the top button** to turn the screen off, or back on (a single top press
waits ~0.5 s to tell the two apart). This works even while locked. A screen turned off this way
ignores touch — only a button press (or PAL speaking) brings it back; a screen that timed out still
wakes on touch.

**Talking to PAL:** press the bottom button and speak; press it again to send (it also
sends by itself when you pause). The audio goes to
PAL's speech-to-text (`/api/satellite/stt`), the text to `/api/command`, and the
reply comes back over the device's `/ws/ui` socket: state, text, and the spoken
reply (`tts_play` → `/api/satellite/tts?rate=16000`). Announcements, finished
timers and the per-device voice all work as on the phones. The turn runs on
PAL's agent like every other device's; the **Cloud AI** setting decides local
or cloud, and spoken cues override it — *"ask the cloud …"* for one question,
*"switch to the cloud"* / *"switch to local"* for this Round until 5 quiet
minutes. All of that is server-side: no firmware change involved.

**Voice notes:** press the top button (PWR). Two
blips, and the box shows "● Recording note 0:12". Talk as long as you like (10 min
cap); the audio streams to `POST /api/satellite/note` while you speak. Press it once
more to finish: PAL transcribes it and stores it in the Notes list (the Notes
view on the hub/phones, and the `list_notes` MCP tool).

**PWR button:** short press = voice note start / save, double press = screen on / off, long press = power off.

**The orb** shows the hub's orb, or this device's own pick from Settings. The server
re-renders the theme's clips or a custom orb as `.palm` files: 448 px circular
JPEG frames at 12 fps. Frames are decoded on core 0 and written straight to the
panel (LVGL only redraws the bands under the text box/status), which is what
keeps a steady 12 fps at this size. The device caches them in flash and decodes them with
`esp_new_jpeg`. Themes without orb media get a native LVGL orb in the theme's
accent colour.

## Server side

`server/app/device_api.py` + `routes_device.py` (`/api/device/{info,orb,pages,firmware}`, `/api/satellite/rounds` where the app sets what each Round shows, and `/api/satellite/round-collections`: the user's named sets of up to 3 controls, e.g. Home / Gym, that the agent can switch with `show_round_collection`),
all gateway-allowlisted, so the device also works away from home via the
gateway URL it received at pairing.

## Build & flash

Needs only podman or docker. It uses Espressif's `espressif/idf:v5.5.2` image:

```bash
./build.sh                    # build (1.75C)
./build.sh flash /dev/ttyACM0 # flash over the USB-C port
PAL_BOARD=185b ./build.sh flash /dev/ttyACM0   # the 1.85B (build-185b/, sdkconfig.185b)
```

The 1.85B has 16 MB of flash (`partitions_16mb.csv`: two 5 MB app slots + a 5.9 MB
cache) and its own BSP component (`components/esp32_s3_touch_lcd_1_85b`, same API as
the 1.75C one).

## First setup

**Without a computer:** on first boot the device opens a Wi-Fi network called
`PAL-Round-XXXX` and shows a QR code to join it. Your phone pops a setup page
(or open `192.168.4.1`). Pick your Wi-Fi network and enter its password; the PAL
server is found automatically (mDNS `_pal._tcp`). Then type the 6-digit code the
hub shows into the round keypad.

**Over USB (serial console, 115200):**

```
wifi "My Network" password
wifi2 "Backup Network" password    # optional backup network (wifi2 - removes it)
server http://10.20.30.185:8765     # optional (otherwise discovered)
status
```

**Backup Wi-Fi:** after 4 failed attempts on one network the device switches to
the other; while on the backup it scans for the main network every 10 minutes and
moves back when it's in range. Set it on the console (`wifi2`) or in the setup
portal. `net main|backup|check` forces a switch / the check (for testing).

## OTA updates

Put a build on the server and the device offers it under Settings → Update:

```bash
mkdir -p server/runtime/firmware/pal-round
cp build/pal-round.bin server/runtime/firmware/pal-round/firmware.bin
echo 0.1.1 > server/runtime/firmware/pal-round/version   # = CONFIG_APP_PROJECT_VER
```

For the 1.85B use `server/runtime/firmware/pal-round-185b/` and `build-185b/pal-round.bin`.

## Notes

- **Fonts:** Inter for text and Material Design Icons (the set Home Assistant uses)
  are embedded as TTFs and rendered with tiny_ttf at runtime. The icon names the
  server may send are in `tools/icon_names.txt`. Run `tools/gen_icons.py` to
  regenerate `main/icons.h` + `server/app/device_icons.py`.
- **Audio:** everything runs at 16 kHz mono 16-bit on one full-duplex I2S port.
- **Power:** dynamic frequency scaling (240 ↔ 40 MHz) with automatic light sleep;
  Wi-Fi modem sleep keeps the PAL socket up (every DTIM beacon with the screen on,
  every 3rd with it off). Screen off = the panel in deep standby, LVGL not drawing,
  the orb stopped; the codecs and speaker amp are powered only while recording or
  playing; the orb only decodes on the home page. LVGL's clock comes from
  `esp_timer` (no 1 ms tick timer). Light sleep is held off while a USB host is
  attached (so the console works). Console `pm` / `top` show lock and per-task
  CPU time; `beep` / `rec` test the speaker / mic.

## Screenshots

With the Round on USB: `/usr/bin/python3 tools/shot.py out.png ["console cmd" …]` — the
console `shot` command renders the screen + top layer with LVGL's snapshot and the
script composites them into a round PNG. Console helpers for scripted views:
`ui page <n>` (0 fidget, 1 status, 2 orb, 3 clock, 4+ HA), `ui settings [n]`, `ui close`,
`ui lock`, `ui home`, `press`, `note`, `dbl`. The orb's video frames are blitted straight
to the panel, so they don't appear in shots.
