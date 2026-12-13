// App entry. Reads stored config (or runs onboarding), injects HAL_CONFIG for
// the reused kiosk display, mounts the display + input overlay.

import {
  loadConfig, saveConfig, injectHalConfig, resolveActiveBase, type HalConfig,
} from "./config/hal-config";
import { runOnboarding } from "./onboarding/onboarding";
import { mountDisplay } from "./display/inject";
import { mountOverlay } from "./overlay/overlay";
import { observeResponses } from "./overlay/tts-local";
import { mountSatelliteAudio } from "./overlay/satellite-audio";
import { startPhotoFrameIdle } from "./overlay/photo-frame-idle";
import { configurePlatform, hideSplash, onResume } from "./platform/platform";
import { registerPush } from "./platform/push";
import { configureWidget, onWidgetLaunch } from "./platform/widget";
import { App } from "@capacitor/app";
import { openBrowserSignIn, signInRequestId } from "./overlay/webchat-scan";
import { configureHaApi } from "./ha/api";
import { mountLayout } from "./layout/layout";

async function main(): Promise<void> {
  await configurePlatform();

  const stored = await loadConfig();
  const cfg = stored ?? (await runOnboarding());
  if (!stored) await saveConfig(cfg);

  // Pick home-vs-gateway for this session (home preferred; gateway when away).
  // The stored config keeps BOTH bases; we substitute the active one into the
  // session cfg so every surface (input bar, TTS fetch, photo frame, the
  // injected HAL_CONFIG) targets the same reachable host without threading a
  // URL through each mount.
  const active = await resolveActiveBase(cfg);
  console.log(`[hal] using ${active.usingGateway ? "gateway" : "home"} base: ${active.serverBaseUrl}`);
  const sessionCfg: HalConfig = {
    ...cfg, serverBaseUrl: active.serverBaseUrl, wsUrl: active.wsUrl,
  };

  injectHalConfig(cfg, active);
  mountSatelliteAudio(sessionCfg);  // window.HALSatelliteAudio (HAL's server TTS)
  await mountDisplay();   // loads app.js → connects to HAL_CONFIG.wsUrl
  mountOverlay(sessionCfg);      // text + mic input bar
  // HA cards + per-orientation layout (orb/clock/text placement). Uses the
  // ACTIVE base so it works through the gateway too. Non-blocking.
  configureHaApi(sessionCfg.serverBaseUrl, cfg.token);
  void mountLayout();
  observeResponses(false); // on-device TTS off (server voice via satellite-audio)
  startPhotoFrameIdle(sessionCfg); // ambient photo frame after the phone goes idle

  // Register for native push so PAL can notify this device while the app is
  // closed (speak / timer / orb image). Best-effort, non-blocking; uses the
  // active base + paired token. Covers cold-launch; token refreshes re-fire.
  void registerPush(active.serverBaseUrl, cfg.token);

  // Home-screen notes widget: give it the stored HOME + gateway bases (it picks
  // the reachable one itself) and open the Notes view when launched from it.
  configureWidget(cfg);
  // A web chat sign-in QR scanned with the phone's own camera opens
  // palapp://signin?id=… — go straight to allowing that browser.
  const signIn = (url?: string) => {
    const rid = url ? signInRequestId(url) : null;
    if (rid) openBrowserSignIn(sessionCfg, rid);
  };
  App.getLaunchUrl().then((r) => signIn(r?.url)).catch(() => {});
  App.addListener("appUrlOpen", (e) => signIn(e.url)).catch(() => {});

  onWidgetLaunch((action) => {
    type View = { open: () => void; isShown?: () => boolean };
    const w = window as unknown as { HALNotes?: View; HALBucket?: View };
    const api = action === "notes" ? w.HALNotes : action === "bucket" ? w.HALBucket : undefined;
    if (api && !(api.isShown && api.isShown())) api.open();
  });

  // On foreground resume, re-resolve: if home↔gateway reachability flipped
  // (left the house / came back), reload so every surface re-targets the now-
  // correct base. No-op when nothing changed.
  let usingGateway = active.usingGateway;
  onResume(async () => {
    try {
      const next = await resolveActiveBase(cfg);
      if (next.usingGateway !== usingGateway) {
        usingGateway = next.usingGateway;
        console.log(`[hal] base changed → ${next.usingGateway ? "gateway" : "home"}; reloading`);
        location.reload();
      }
    } catch { /* keep current base */ }
  });

  await hideSplash();
}

main().catch((e) => {
  console.error("[hal] boot failed", e);
  void hideSplash();
});
