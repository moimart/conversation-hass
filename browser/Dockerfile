# PAL's own browser: a real (headed) Chromium on a virtual screen, driven by
# PAL's agent through Playwright MCP, with a live view (noVNC) so the user can
# sign in to sites themselves. Nothing here is published on the host: PAL
# reaches it over the compose network and relays the live view to signed-in
# web-chat sessions only.
FROM docker.io/library/node:24-bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    DISPLAY=:99

RUN apt-get update && apt-get install -y --no-install-recommends \
        xvfb x11vnc novnc websockify socat openbox \
        fonts-noto fonts-noto-color-emoji fonts-noto-cjk ca-certificates tini curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/pal-browser
RUN npm init -y >/dev/null && npm install --omit=dev @playwright/mcp@0.0.87 \
    && npx --yes playwright-core install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* /root/.npm

COPY start.sh /opt/pal-browser/start.sh
RUN chmod +x /opt/pal-browser/start.sh

# /data/profile = the browser profile (cookies of the sites you signed in to)
VOLUME ["/data"]
EXPOSE 8931 6080 9223
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["/opt/pal-browser/start.sh"]
