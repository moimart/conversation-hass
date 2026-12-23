# PAL for Mac

A menu-bar satellite (no Dock icon). Pair it like a phone: Settings → address
(Find looks on the LAN) → "Show a code on PAL" → type the 6-digit code.

- **⌥⌘B — Add to the bucket list:** a floating panel over every window. Type or paste
  text; **⌘V** of a picture or of files copied in Finder attaches them; drop files
  on it, or **Attach…**. **⌘↩** adds it (photos, videos and any other file).
- **⌥⌘P — Tell PAL:** the answer (and any picture PAL shows) appears in the panel,
  which comes to the front, and PAL says it out loud (switch off in Settings). A
  ringing alarm shows there with Stop / Snooze.

Both shortcuts can be changed in Settings. The token is kept in the Keychain.

## Build

`./build.sh` builds and signs it on the Mac mini (`ssh minipro`, the team's Apple
Development certificate) and brings back `out/PAL-mac.zip`; `./build.sh install` also
puts it in the mini's /Applications. It isn't notarized (no Developer ID yet): a
downloaded copy needs **System Settings → Privacy & Security → Open anyway** once.
