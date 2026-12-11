#!/bin/bash
# Virtual screen → window manager → Chromium (persistent profile, CDP on
# localhost) → Playwright MCP attached to it, plus the live view (x11vnc on
# localhost, websockify/noVNC on :6080) and CDP for PAL's cookie list (:9223).
set -u
W=${SCREEN_W:-1280}; H=${SCREEN_H:-800}
mkdir -p /data/profile /data/output
rm -f /tmp/.X99-lock /data/profile/SingletonLock /data/profile/SingletonSocket /data/profile/SingletonCookie

Xvfb :99 -screen 0 "${W}x${H}x24" -nolisten tcp &
for _ in $(seq 50); do [ -e /tmp/.X11-unix/X99 ] && break; sleep 0.1; done
openbox &

CHROME=$(ls -d /ms-playwright/chromium-*/chrome-linux*/chrome | head -1)
chrome_loop() {
  while true; do
    "$CHROME" --no-sandbox --user-data-dir=/data/profile \
      --remote-debugging-port=9222 --remote-debugging-address=127.0.0.1 \
      --no-first-run --no-default-browser-check --disable-dev-shm-usage \
      --password-store=basic --window-position=0,0 --window-size="${W},${H}" \
      --start-maximized about:blank
    sleep 2
  done
}
chrome_loop &
for _ in $(seq 100); do curl -sf http://127.0.0.1:9222/json/version >/dev/null && break; sleep 0.2; done

x11vnc -display :99 -localhost -rfbport 5900 -shared -forever -nopw -quiet -noxdamage &
websockify --web /usr/share/novnc 0.0.0.0:6080 127.0.0.1:5900 &
socat TCP-LISTEN:9223,fork,reuseaddr,bind=0.0.0.0 TCP:127.0.0.1:9222 &

cd /opt/pal-browser
while true; do
  node node_modules/@playwright/mcp/cli.js \
    --cdp-endpoint http://127.0.0.1:9222 \
    --host 0.0.0.0 --port 8931 --allowed-hosts '*' \
    --output-dir /data/output --image-responses allow \
    --timeout-navigation 45000
  sleep 2
done
