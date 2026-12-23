#!/usr/bin/env bash
# Install PAL for Linux (a Quickshell add-on, its own config next to your shell).
#   ./install.sh        link it as ~/.config/quickshell/pal and start it
# Needs: quickshell, python3 + python-websockets, wl-clipboard, zenity,
# pipewire (pw-play) and avahi (to find PAL). Then bind the shortcuts — see README.md.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)/pal"
mkdir -p ~/.config/quickshell
ln -sfn "$here" ~/.config/quickshell/pal
# The PAL window = the phone app's satellite screen (mobile/www, which bundles rpi/web).
( cd "$here/../../../mobile" && npm run build >/dev/null ) && rm -rf "$here/web" && cp -R "$here/../../../mobile/www" "$here/web"
for t in qs python3 wl-paste zenity pw-play avahi-browse chromium; do
  command -v "$t" >/dev/null || echo "missing: $t"
done
python3 -c "import websockets" 2>/dev/null || echo "missing: python websockets (python-websockets)"
qs -c pal kill >/dev/null 2>&1 || true
qs -c pal -d
echo "PAL started. Pair it: qs -c pal ipc call pal settings"
