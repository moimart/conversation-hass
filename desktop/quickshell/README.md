# PAL for Linux (Quickshell add-on)

Two popups over your desktop, in your Quickshell shell's Material You colours
(read live from caelestia's `~/.local/state/caelestia/scheme.json`). It is its own
Quickshell config (`qs -c pal`), so it never touches the shell itself.

- **Note:** add something to PAL's bucket list. Type, paste text, **Ctrl+V** a
  picture or files copied in the file manager, drop files on it, or **Attach**.
  **Ctrl+Enter** adds it.
- **Command:** tell PAL something. The answer (and any picture PAL shows) comes
  back in this popup, which comes forward with the keyboard, and PAL says it out
  loud (switch that off in settings). A ringing alarm shows here with Stop / Snooze.

- **The PAL window:** the full satellite screen, the same as the phone app — the
  orb, chat, the bucket list, voice notes, the activity log, talking by voice. It
  opens in a Chromium app window (own profile); while it's open it is this
  computer's connection to PAL, so answers show and play there.

## Install

```bash
./install.sh                         # links ~/.config/quickshell/pal and starts it
qs -c pal ipc call pal settings      # pair: PAL shows a 6-digit code, type it here
```

Start it with your session, e.g. in Hyprland: `exec-once = qs -c pal -d`.

## Shortcuts

Hyprland global shortcuts (the popups toggle):

```
bind = SUPER ALT, B, global, pal:note
bind = SUPER ALT, P, global, pal:command
bind = SUPER ALT, O, global, pal:window
```

Any other compositor or launcher: `qs -c pal ipc call pal note|command|window|settings|hide`.

## How it works

`pal-bridge.py` (run by the add-on, JSON lines on stdin/stdout) keeps the pairing
token in `~/.config/pal/desktop.json` (0600) and does all the talking to PAL:
pairing, `/api/command`, the bucket list (`/api/bucket` + each file to
`/api/bucket/<id>/media`), the satellite socket `/ws/ui` for replies, pictures and
alarms, and plays the spoken replies with `pw-play`. The QML never sees the token.
