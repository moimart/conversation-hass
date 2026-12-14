// The chat button: PAL's web chat (threads, photos, cards) in an in-app browser
// sheet, already signed in as this device's person. The app asks PAL for a
// one-time code (POST /api/webchat/app-link, 60 s, single use) and opens
// <chat>/api/login/link?code=…, which trades it for the chat's own session
// cookie and lands on the chat. At home that's the server's /webchat/, away the
// public chat address (the gateway). Server: server/app/routes_webchat.py.

import { Browser } from "@capacitor/browser";
import type { HalConfig } from "../config/hal-config";

const trim = (u: string) => (u || "").replace(/\/+$/, "");

/** Open the web chat; resolves to an error message for the user, or null. */
export async function openChat(cfg: HalConfig): Promise<string | null> {
  const base = trim(cfg.serverBaseUrl);
  let data: { code?: string; chat_url?: string; error?: string };
  try {
    const r = await fetch(`${base}/api/webchat/app-link`, {
      method: "POST", headers: { Authorization: `Bearer ${cfg.token}` },
    });
    data = await r.json().catch(() => ({}));
    if (!r.ok || !data.code) return data.error || "Couldn't open the chat.";
  } catch {
    return "Couldn't reach PAL.";
  }
  const away = !!cfg.gatewayBaseUrl && trim(cfg.gatewayBaseUrl) === base;
  const chat = away ? trim(data.chat_url || "") : `${base}/webchat`;
  if (!chat) return "The chat has no public address, so it only opens at home.";
  try {
    await Browser.open({ url: `${chat}/api/login/link?code=${encodeURIComponent(data.code)}`,
                         presentationStyle: "fullscreen", toolbarColor: "#0a0c10" });
  } catch {
    return "Couldn't open the chat.";
  }
  return null;
}
