// The mobile input overlay: a fixed bottom bar (text field + send + mic) that
// floats above the mirrored display without disturbing the orb. It lives in
// #hal-overlay-root (a sibling of the display, NOT inside #orientation-wrapper)
// so it never inherits the orb's transform/perspective.

import { clearConfig, type HalConfig } from "../config/hal-config";
import { clearWidget, refreshWidget } from "../platform/widget";
import { getLayout, resetLayout } from "../layout/layout";
import { startLayoutEditor } from "../layout/editor";
import { mountOrbSection, ORB_SECTION_HTML } from "./orbs";
import { openBrowserSignIn } from "./webchat-scan";
import { mountRoundPages, ROUND_PAGES_HTML } from "./round-pages";
import { sendCommand } from "./command";
import { startListening, stopListening, isListening } from "./mic";
import { sttMode, setSttMode, startCapture, stopCaptureAndTranscribe, isCapturing } from "./stt";
import { unlockAudio } from "./satellite-audio";
import {
  NOTE_MAX_SECONDS, isRecordingNote, noteElapsedSeconds, startNoteRecording, stopNoteAndUpload,
} from "./voice-note";
import { mountMirror, hasFrontCamera } from "./mirror";
import { openChat } from "./chat";
import { hasHomeAssistant, markDevice, openHomeAssistant } from "./apps";
import {
  PalLink, isBleLinkSupported, gatewayHostFor, requestRoundPairingMode, bleStatusText,
  bleDeviceText, type BleLinkStatus,
} from "./ble-link";
import { Haptics, ImpactStyle } from "@capacitor/haptics";

export function mountOverlay(cfg: HalConfig): void {
  const root = document.getElementById("hal-overlay-root");
  if (!root) return;
  root.innerHTML = "";

  const bar = document.createElement("div");
  bar.className = "hal-input-bar";

  const input = document.createElement("input");
  input.className = "hal-input";
  input.type = "text";
  input.placeholder = "Message PAL…";
  input.autocomplete = "off";
  input.autocapitalize = "sentences";
  input.enterKeyHint = "send";

  const mic = document.createElement("button");
  mic.className = "hal-btn hal-mic";
  mic.setAttribute("aria-label", "Voice");
  mic.innerHTML = micIcon();

  const send = document.createElement("button");
  send.className = "hal-btn hal-send";
  send.setAttribute("aria-label", "Send");
  send.innerHTML = sendIcon();

  // The text field + send only show after tapping the keyboard button; the
  // resting bar is just mic + keyboard (voice-first satellites).
  const kbd = document.createElement("button");
  kbd.className = "hal-btn hal-kbd";
  kbd.setAttribute("aria-label", "Type a message");
  kbd.innerHTML = keyboardIcon();

  // Voice note: tap to start recording, tap again to stop + upload. The
  // server transcribes and stores it (browse with the notes button up top).
  const rec = document.createElement("button");
  rec.className = "hal-btn hal-rec";
  rec.setAttribute("aria-label", "Record a voice note");
  rec.innerHTML = recordIcon();

  // Elapsed-time pill shown next to the buttons while a note is recording.
  const recTime = document.createElement("div");
  recTime.className = "hal-rec-time";
  recTime.hidden = true;

  // PAL's web chat (threads, photos, cards) in an in-app browser sheet.
  const chatBtn = document.createElement("button");
  chatBtn.className = "hal-btn hal-chat";
  chatBtn.setAttribute("aria-label", "Chat");
  chatBtn.innerHTML = chatIcon();
  chatBtn.addEventListener("click", async () => {
    void haptic();
    chatBtn.disabled = true;
    const err = await openChat(cfg);
    chatBtn.disabled = false;
    if (err) showToast(err);
  });

  bar.classList.add("collapsed");
  bar.append(mic, rec, recTime, kbd, chatBtn, input, send);
  root.appendChild(bar);

  function setTyping(on: boolean) {
    bar.classList.toggle("collapsed", !on);
    kbd.innerHTML = on ? closeIcon() : keyboardIcon();
    kbd.setAttribute("aria-label", on ? "Close keyboard" : "Type a message");
    if (on) input.focus();
    else input.blur();
  }
  kbd.addEventListener("click", () => {
    void haptic();
    setTyping(bar.classList.contains("collapsed"));
  });
  // Tapping away from an empty field closes it again (the delay lets a tap on
  // send / keyboard land first).
  input.addEventListener("blur", () => {
    setTimeout(() => {
      if (document.activeElement !== input && !input.value.trim() && !isListening() && !isCapturing()) setTyping(false);
    }, 200);
  });

  // Settings / re-pair affordance (top-right). Lets you point at a different
  // server or re-pair — clears the stored config and returns to onboarding.
  const gear = document.createElement("button");
  gear.className = "hal-gear";
  gear.setAttribute("aria-label", "Settings");
  gear.innerHTML = gearIcon();
  gear.addEventListener("click", () => showSettings(cfg));
  root.appendChild(gear);

  // Conversation log (next to the gear). Opens the full-screen history view
  // locally — app.js exposes window.HALConversationLog; no auto-dismiss on
  // mobile (the view shows its own ✕ button).
  const logBtn = document.createElement("button");
  logBtn.className = "hal-gear hal-log";
  logBtn.setAttribute("aria-label", "Conversation log");
  logBtn.innerHTML = logIcon();
  logBtn.addEventListener("click", () => {
    const getApi = () => (window as unknown as {
      HALConversationLog?: { open: () => void; close: () => void };
    }).HALConversationLog;
    const api = getApi();
    if (api) {
      if (document.body.classList.contains("show-conversation-log")) api.close();
      else api.open();
    } else {
      // app.js may still be booting right after launch — try again shortly
      // instead of silently doing nothing.
      setTimeout(() => getApi()?.open(), 800);
    }
  });
  root.appendChild(logBtn);

  // Voice notes (next to the conversation log). Opens the full-screen notes
  // view locally via window.HALNotes (app.js); same open/close behavior.
  const notesBtn = document.createElement("button");
  notesBtn.className = "hal-gear hal-notes";
  notesBtn.setAttribute("aria-label", "Voice notes");
  notesBtn.innerHTML = notesIcon();
  notesBtn.addEventListener("click", () => {
    const api = notesApi();
    if (api) {
      if (document.body.classList.contains("show-notes")) api.close();
      else api.open();
    } else {
      setTimeout(() => notesApi()?.open(), 800);   // app.js still booting
    }
  });
  root.appendChild(notesBtn);

  // Bucket list (next to the notes button). Opens the editable list locally
  // via window.HALBucket (app.js); same open/close behavior.
  const bucketBtn = document.createElement("button");
  bucketBtn.className = "hal-gear hal-bucket";
  bucketBtn.setAttribute("aria-label", "Bucket list");
  bucketBtn.innerHTML = bucketIcon();
  bucketBtn.addEventListener("click", () => {
    const api = bucketApi();
    if (api) {
      if (document.body.classList.contains("show-bucket")) api.close();
      else api.open();
    } else {
      setTimeout(() => bucketApi()?.open(), 800);   // app.js still booting
    }
  });
  root.appendChild(bucketBtn);

  // Mirror (front camera) — sits left of the conversation-log button. Created
  // hidden; revealed only once hasFrontCamera() confirms the device has one, so
  // a camera-less device never shows a dead button.
  const mirrorBtn = document.createElement("button");
  mirrorBtn.className = "hal-gear hal-mirror";
  mirrorBtn.setAttribute("aria-label", "Mirror");
  mirrorBtn.hidden = true;
  mirrorBtn.innerHTML = mirrorIcon();
  mirrorBtn.addEventListener("click", () => { void haptic(); void mountMirror(cfg); });
  root.appendChild(mirrorBtn);
  void hasFrontCamera().then((ok) => { mirrorBtn.hidden = !ok; });

  // Home Assistant launcher — leftmost of the cluster, accent-tinted. Android-
  // only; revealed (like the mirror) only when the HA companion app is installed.
  const haBtn = document.createElement("button");
  haBtn.className = "hal-gear hal-ha";
  haBtn.setAttribute("aria-label", "Home Assistant");
  haBtn.hidden = true;
  haBtn.innerHTML = haIcon();
  haBtn.addEventListener("click", () => { void haptic(); void openHomeAssistant(); });
  root.appendChild(haBtn);
  void hasHomeAssistant().then((ok) => { haBtn.hidden = !ok; });
  void markDevice();

  async function submit() {
    const text = input.value;
    if (!text.trim()) return;
    input.value = "";
    if (!bar.classList.contains("collapsed")) setTyping(false);
    void haptic();
    unlockAudio();   // this tap is the gesture that lets HAL's TTS autoplay
    await sendCommand(cfg, text);
  }

  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); void submit(); }
    else if (e.key === "Escape") { input.value = ""; setTyping(false); }
  });
  send.addEventListener("click", () => void submit());

  // Mic: TAP-TO-TOGGLE. Tap once to start dictating (partials stream into the
  // field; the on-device recognizer auto-sends on silence). Tap again to stop +
  // send. `listenServer` tracks whether the active session is the server-STT
  // capture path (for devices whose on-device recognizer PAL can't use).
  // Live readout in the display's transcript box (app.js, satellites only).
  const live = () => (window as unknown as {
    HALLocalTranscript?: { partial(t: string): void; cancel(): void };
  }).HALLocalTranscript;
  let listenServer = false;
  let serverTimer: ReturnType<typeof setTimeout> | null = null;
  function micActive(on: boolean) {
    mic.classList.toggle("active", on);
    input.placeholder = on ? "Listening…" : "Message PAL…";
  }
  async function beginServer() {
    listenServer = true;
    try {
      await startCapture();
      live()?.partial("…");   // server STT has no partials: show it's hearing
      // Safety: never record forever if the user forgets to tap again.
      serverTimer = setTimeout(() => { void endListen(); }, 15000);
    } catch (e) {
      listenServer = false; micActive(false); live()?.cancel();
      console.warn("[hal] mic capture failed", e);
    }
  }
  async function beginListen() {
    if (isListening() || isCapturing()) return;
    void haptic();
    unlockAudio();   // the tap doubles as the autoplay-unlock gesture
    input.value = "";
    micActive(true);
    listenServer = false;
    // Devices that have already fallen back skip the on-device attempt entirely.
    if (sttMode() === "server") { await beginServer(); return; }
    try {
      await startListening(
        (partial) => { input.value = partial; live()?.partial(partial); },
        (final) => {
          micActive(false);
          if (final) { input.value = final; void submit(); } else live()?.cancel();
        },
      );
    } catch (e) {
      // On-device recognizer can't start (e.g. a Meta Portal whose only
      // recognizer is HA's). Latch server STT for good and use it now.
      console.warn("[hal] on-device STT unavailable; switching to server STT", e);
      setSttMode("server");
      await beginServer();
    }
  }
  async function endListen() {
    if (serverTimer !== null) { clearTimeout(serverTimer); serverTimer = null; }
    micActive(false);
    if (listenServer) {
      listenServer = false;
      const text = await stopCaptureAndTranscribe(cfg);
      if (text) { input.value = text; void submit(); } else live()?.cancel();
      return;
    }
    if (!isListening()) return;   // already auto-stopped/sent on silence
    const final = await stopListening();
    if (final) { input.value = final; void submit(); } else live()?.cancel();
  }
  mic.addEventListener("click", () => {
    if (isRecordingNote() || noteBusy) { showToast("Finish the voice note first"); return; }
    if (isListening() || isCapturing()) void endListen();
    else void beginListen();
  });

  // --- Voice note recorder (tap to start, tap to stop + upload) ---
  let noteBusy = false;                                   // uploading/transcribing
  let noteTick: ReturnType<typeof setInterval> | null = null;
  const fmt = (s: number) => {
    const n = Math.floor(s);
    return `${Math.floor(n / 60)}:${String(n % 60).padStart(2, "0")}`;
  };
  function recUi(state: "idle" | "recording" | "busy") {
    rec.classList.toggle("active", state === "recording");
    rec.classList.toggle("busy", state === "busy");
    bar.classList.toggle("recording-note", state !== "idle");
    rec.innerHTML = state === "recording" ? stopIcon() : recordIcon();
    rec.setAttribute("aria-label", state === "recording" ? "Stop and save the voice note" : "Record a voice note");
    recTime.hidden = state === "idle";
    recTime.classList.toggle("busy", state === "busy");
    if (state === "busy") recTime.textContent = "Saving…";
  }
  function stopTick() {
    if (noteTick !== null) { clearInterval(noteTick); noteTick = null; }
  }
  async function beginNote() {
    if (isListening() || isCapturing()) { showToast("Finish speaking to PAL first"); return; }
    void haptic();
    unlockAudio();
    try {
      await startNoteRecording();
    } catch (e) {
      console.warn("[hal] voice note: mic unavailable", e);
      showToast("Microphone unavailable");
      return;
    }
    recUi("recording");
    recTime.textContent = `● 0:00 / ${fmt(NOTE_MAX_SECONDS)}`;
    noteTick = setInterval(() => {
      const t = noteElapsedSeconds();
      recTime.textContent = `● ${fmt(t)} / ${fmt(NOTE_MAX_SECONDS)}`;
      if (t >= NOTE_MAX_SECONDS) { showToast("10-minute limit reached"); void endNote(); }
    }, 250);
  }
  async function endNote() {
    if (!isRecordingNote() || noteBusy) return;
    stopTick();
    void haptic();
    noteBusy = true;
    recUi("busy");
    let result;
    try {
      result = await stopNoteAndUpload(cfg);
    } finally {
      noteBusy = false;
      recUi("idle");
    }
    if (result.ok) {
      const text = (result.note.text || "").trim();
      const words = text.split(/\s+/).slice(0, 8).join(" ");
      showToast(`Note saved: “${words}${text.length > words.length ? "…" : ""}”`, 4500);
      notesApi()?.add?.(result.note);
      refreshWidget();
    } else if (result.reason === "no_speech") {
      showToast("Nothing heard — note not saved");
    } else if (result.reason === "empty") {
      showToast("Too short — note not saved");
    } else {
      showToast(`Couldn't save the note: ${result.message || "error"}`, 4500);
    }
  }
  rec.addEventListener("click", () => {
    if (noteBusy) return;
    if (isRecordingNote()) void endNote();
    else void beginNote();
  });
}

type BucketApi = { open: () => void; close: () => void; isShown?: () => boolean };
function bucketApi(): BucketApi | undefined {
  return (window as unknown as { HALBucket?: BucketApi }).HALBucket;
}

type NotesApi = { open: () => void; close: () => void; add?: (row: unknown) => void };
function notesApi(): NotesApi | undefined {
  return (window as unknown as { HALNotes?: NotesApi }).HALNotes;
}

// Small transient status line above the input bar (voice-note results).
let toastTimer: ReturnType<typeof setTimeout> | null = null;
function showToast(text: string, ms = 3000): void {
  const root = document.getElementById("hal-overlay-root");
  if (!root) return;
  let el = root.querySelector<HTMLElement>(".hal-toast");
  if (!el) {
    el = document.createElement("div");
    el.className = "hal-toast";
    el.setAttribute("role", "status");
    root.appendChild(el);
  }
  el.textContent = text;
  el.classList.add("visible");
  if (toastTimer !== null) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el!.classList.remove("visible"), ms);
}

function showSettings(cfg: HalConfig): void {
  const root = document.getElementById("hal-overlay-root");
  if (!root) return;
  const back = document.createElement("div");
  back.className = "hal-sheet-backdrop";
  back.innerHTML = `
    <div class="hal-sheet">
      <div class="hal-sheet-page" data-page="main">
        <div class="hal-sheet-head"><div class="hal-sheet-h1">Settings</div></div>
        <button class="hal-nav-row" data-go="device">
          <span class="hal-nav-ic">${navIcon("device")}</span>
          <span class="hal-nav-text"><span class="hal-nav-label">This device</span>
            <span class="hal-nav-sub" id="hal-nav-device-sub">Name and voice</span></span>
          <span class="hal-nav-chev">›</span>
        </button>
        <button class="hal-nav-row" data-go="look">
          <span class="hal-nav-ic">${navIcon("look")}</span>
          <span class="hal-nav-text"><span class="hal-nav-label">Look</span>
            <span class="hal-nav-sub">Theme, orb, photo frame, layout</span></span>
          <span class="hal-nav-chev">›</span>
        </button>
        <button class="hal-nav-row" data-go="round" id="hal-nav-round" hidden>
          <span class="hal-nav-ic">${navIcon("round")}</span>
          <span class="hal-nav-text"><span class="hal-nav-label">PAL Round</span>
            <span class="hal-nav-sub" id="hal-nav-round-sub">Screens and Bluetooth</span></span>
          <span class="hal-nav-chev">›</span>
        </button>
        <button class="hal-nav-row" data-go="pal">
          <span class="hal-nav-ic">${navIcon("pal")}</span>
          <span class="hal-nav-text"><span class="hal-nav-label">Connection</span>
            <span class="hal-nav-sub">${esc(cfg.serverName || cfg.serverBaseUrl)}</span></span>
          <span class="hal-nav-chev">›</span>
        </button>
        <button class="hal-sheet-btn" id="hal-cancel">Close</button>
      </div>
      <div class="hal-sheet-page" data-page="device" hidden>
        ${subHead("This device")}
      <div class="hal-sheet-title">Name</div>
      <div class="hal-sheet-namerow">
        <input class="hal-name-input" id="hal-name-input" type="text" maxlength="64"
               placeholder="Device name (e.g. Kitchen)" autocomplete="off" autocapitalize="words" />
        <button class="hal-sheet-btn hal-name-save" id="hal-name-save">Save</button>
      </div>
      <div class="hal-sheet-row-sub" id="hal-name-hint">Used when someone calls this device.</div>
      <div id="hal-voice-row" hidden>
        <div class="hal-sheet-title" style="margin-top:14px">Voice</div>
        <div class="hal-sheet-row">
          <div class="hal-sheet-row-text">
            <div class="hal-sheet-row-label">PAL's voice here</div>
            <div class="hal-sheet-row-sub" id="hal-voice-sub">Replies and announcements on this device.</div>
          </div>
          <select class="hal-sheet-select" id="hal-voice"></select>
        </div>
      </div>
      </div>
      <div class="hal-sheet-page" data-page="look" hidden>
        ${subHead("Look")}
      <div class="hal-sheet-title">Theme</div>
      <div class="hal-sheet-row">
        <div class="hal-sheet-row-text">
          <div class="hal-sheet-row-label">Follow hub theme</div>
          <div class="hal-sheet-row-sub" id="hal-theme-mode-sub">This device matches the hub.</div>
        </div>
        <button class="hal-switch on" id="hal-theme-follow" role="switch" aria-checked="true" aria-label="Follow hub theme"></button>
      </div>
      <div id="hal-theme-local" hidden>
        <div class="hal-sheet-row">
          <div class="hal-sheet-row-text"><div class="hal-sheet-row-label">Day theme</div></div>
          <select class="hal-sheet-select" id="hal-theme-day"></select>
        </div>
        <div class="hal-sheet-row">
          <div class="hal-sheet-row-text"><div class="hal-sheet-row-label">Night theme</div></div>
          <select class="hal-sheet-select" id="hal-theme-night"></select>
        </div>
        <div class="hal-sheet-row">
          <div class="hal-sheet-row-text">
            <div class="hal-sheet-row-label">Follow system dark mode</div>
            <div class="hal-sheet-row-sub">Switch day/night with the OS. Off = always day.</div>
          </div>
          <button class="hal-switch" id="hal-theme-os" role="switch" aria-checked="false" aria-label="Follow system dark mode"></button>
        </div>
      </div>
${ORB_SECTION_HTML}
      <div class="hal-sheet-title" style="margin-top:14px">Photo frame</div>
      <div class="hal-sheet-row">
        <div class="hal-sheet-row-text">
          <div class="hal-sheet-row-label">Show on this device</div>
          <div class="hal-sheet-row-sub">Hide the hub's photo frame here, without affecting other devices.</div>
        </div>
        <button class="hal-switch on" id="hal-pf-toggle" role="switch" aria-checked="true" aria-label="Show photo frame"></button>
      </div>
      <div id="hal-pf-quiet-box">
        <div class="hal-sheet-row">
          <div class="hal-sheet-row-text">
            <div class="hal-sheet-row-label">Quiet hours</div>
            <div class="hal-sheet-row-sub" id="hal-pf-quiet-sub">No photo frame during these hours.</div>
          </div>
          <button class="hal-switch" id="hal-pf-quiet" role="switch" aria-checked="false" aria-label="Photo frame quiet hours"></button>
        </div>
        <div class="hal-sheet-row" id="hal-pf-quiet-times" hidden>
          <div class="hal-sheet-row-text"><div class="hal-sheet-row-label">From</div></div>
          <input class="hal-sheet-select hal-time" id="hal-pf-quiet-start" type="time" />
          <div class="hal-sheet-row-text" style="flex:0 0 auto"><div class="hal-sheet-row-label">to</div></div>
          <input class="hal-sheet-select hal-time" id="hal-pf-quiet-end" type="time" />
        </div>
      </div>
      <div class="hal-sheet-title" style="margin-top:14px">Layout</div>
      <div class="hal-sheet-row">
        <div class="hal-sheet-row-text">
          <div class="hal-sheet-row-label">Home Assistant cards &amp; orb</div>
          <div class="hal-sheet-row-sub">Place cards and move the orb. Portrait and landscape are separate.</div>
        </div>
        <button class="hal-sheet-select" id="hal-layout-edit">Edit</button>
      </div>
      <button class="hal-sheet-btn" id="hal-layout-reset" hidden>Reset layout</button>
      </div>
      <div class="hal-sheet-page" data-page="round" hidden>
        ${subHead("PAL Round")}
${ROUND_PAGES_HTML}
      <div id="hal-round-box" hidden>
        <div class="hal-sheet-title" style="margin-top:14px">Internet over Bluetooth</div>
        <div class="hal-sheet-row">
          <div class="hal-sheet-row-text">
            <div class="hal-sheet-row-label">Share internet with PAL Round</div>
            <div class="hal-sheet-row-sub" id="hal-round-status">Not paired</div>
          </div>
          <button class="hal-switch" id="hal-round-toggle" role="switch" aria-checked="false" aria-label="Share internet with PAL Round"></button>
        </div>
        <div class="hal-sheet-row-sub" id="hal-round-hint" hidden></div>
        <div id="hal-round-list" style="display:contents"></div>
        <button class="hal-sheet-btn" id="hal-round-pair">Pair a PAL Round</button>
      </div>
      </div>
      <div class="hal-sheet-page" data-page="pal" hidden>
        ${subHead("Connection")}
      <div class="hal-sheet-title">PAL</div>
      <div class="hal-sheet-sub">${cfg.serverName ? cfg.serverName + " · " : ""}${cfg.serverBaseUrl}</div>
      <div class="hal-sheet-row" id="hal-cloud-row" hidden>
        <div class="hal-sheet-row-text">
          <div class="hal-sheet-row-label">Cloud LLM</div>
          <div class="hal-sheet-row-sub" id="hal-cloud-model"></div>
        </div>
        <button class="hal-switch" id="hal-cloud-toggle" role="switch" aria-checked="false" aria-label="Cloud LLM"></button>
      </div>
      <button class="hal-sheet-btn" id="hal-agent">Agent &amp; tools (MCP servers)</button>
      <button class="hal-sheet-btn" id="hal-webchat-scan">Sign in a browser (web chat)</button>
      <button class="hal-sheet-btn danger" id="hal-repair">Re-pair / change server</button>
      </div>
    </div>`;
  root.appendChild(back);
  const close = () => back.remove();
  back.addEventListener("click", (e) => { if (e.target === back) close(); });
  back.querySelector("#hal-cancel")!.addEventListener("click", close);
  back.querySelectorAll(".hal-sheet-x").forEach((x) => x.addEventListener("click", close));
  back.querySelector("#hal-repair")!.addEventListener("click", async () => {
    await clearConfig();
    clearWidget();
    location.reload();   // boot.ts re-runs with no config → onboarding (code entry)
  });
  back.querySelector("#hal-agent")!.addEventListener("click", () => { close(); openAgentPage(cfg); });
  back.querySelector("#hal-webchat-scan")!.addEventListener("click", () => { close(); openBrowserSignIn(cfg); });
  void mountDeviceRename(cfg, back);
  void mountCloudToggle(cfg, back);
  void mountVoicePicker(cfg, back);
  mountDeviceTheme(back);
  mountPhotoFrameToggle(back);
  mountLayoutControls(back, close);
  mountOrbSection(cfg, back);
  const navRound = back.querySelector<HTMLElement>("#hal-nav-round")!;
  if (isBleLinkSupported()) navRound.hidden = false;
  void mountRoundLink(cfg, back);
  void mountRoundPages(cfg, back).then((n) => {
    if (n > 0) navRound.hidden = false;
    else back.querySelector<HTMLElement>("#hal-rp-box")?.setAttribute("hidden", "");
    if (n > 0 || isBleLinkSupported()) {
      const sub = back.querySelector<HTMLElement>("#hal-nav-round-sub");
      if (sub) sub.textContent = n > 0 && isBleLinkSupported() ? "Screens and Bluetooth"
        : n > 0 ? "What each Round shows" : "Share this phone's internet";
    }
  });
  // Menu → sub-page navigation (back chevron returns to the menu).
  const sheet = back.querySelector<HTMLElement>(".hal-sheet")!;
  const go = (page: string) => {
    back.querySelectorAll<HTMLElement>(".hal-sheet-page").forEach((p) => { p.hidden = p.dataset.page !== page; });
    sheet.scrollTop = 0;
  };
  back.querySelectorAll<HTMLElement>("[data-go]").forEach((b) =>
    b.addEventListener("click", () => go(b.dataset.go!)));
  back.querySelectorAll<HTMLElement>(".hal-sheet-back").forEach((b) =>
    b.addEventListener("click", () => go("main")));
}

function subHead(title: string): string {
  return `<div class="hal-sheet-head"><button class="hal-sheet-back" aria-label="Back">‹</button>
    <div class="hal-sheet-h1">${title}</div><button class="hal-sheet-x" aria-label="Close">✕</button></div>`;
}

function esc(s: string): string {
  return s.replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
}

function navIcon(kind: string): string {
  const paths: Record<string, string> = {
    device: '<rect x="6" y="2" width="12" height="20" rx="2.5"/><line x1="11" y1="18" x2="13" y2="18"/>',
    look: '<circle cx="13.5" cy="6.5" r="1.2"/><circle cx="17.5" cy="10.5" r="1.2"/><circle cx="8.5" cy="7.5" r="1.2"/><circle cx="6.5" cy="12.5" r="1.2"/><path d="M12 2a10 10 0 0 0 0 20c.9 0 1.7-.8 1.7-1.7 0-.4-.2-.8-.4-1.1-.3-.3-.4-.7-.4-1.1 0-.9.8-1.7 1.7-1.7h2A5.5 5.5 0 0 0 22 11c0-5-4.5-9-10-9z"/>',
    round: '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="4"/>',
    pal: '<path d="M5 12.5a10 10 0 0 1 14 0"/><path d="M8.5 16a5 5 0 0 1 7 0"/><circle cx="12" cy="19.5" r="1"/><path d="M1.5 9a15 15 0 0 1 21 0"/>',
  };
  return `<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">${paths[kind] || ""}</svg>`;
}

// PAL Round BLE link (Android only, like the HA launcher): share this phone's
// internet with a bonded PAL Round when it has no Wi-Fi. The relay only ever
// talks to the paired gateway host, so it needs a gateway URL from pairing.
async function mountRoundLink(cfg: HalConfig, back: HTMLElement): Promise<void> {
  if (!isBleLinkSupported()) return;
  const box = back.querySelector<HTMLElement>("#hal-round-box");
  const toggle = back.querySelector<HTMLButtonElement>("#hal-round-toggle");
  const statusEl = back.querySelector<HTMLElement>("#hal-round-status");
  const hint = back.querySelector<HTMLElement>("#hal-round-hint");
  const pairBtn = back.querySelector<HTMLButtonElement>("#hal-round-pair");
  const list = back.querySelector<HTMLElement>("#hal-round-list");
  if (!box || !toggle || !statusEl || !hint || !pairBtn || !list) return;

  let status: BleLinkStatus;
  try { status = await PalLink.status(); } catch { return; }   // plugin missing (old build)
  box.hidden = false;
  box.style.display = "contents";   // children join the sheet's flex column

  const gwHost = gatewayHostFor(cfg);
  let pairing = false;
  const setHint = (text: string | null) => {
    hint.textContent = text ?? "";
    hint.hidden = !text;
  };
  const render = (s: BleLinkStatus) => {
    status = s;
    const on = s.enabled && s.paired;
    toggle.classList.toggle("on", on);
    toggle.setAttribute("aria-checked", String(on));
    toggle.disabled = !s.paired || (!gwHost && !on);
    statusEl.textContent = bleStatusText(s);
    pairBtn.textContent = s.paired ? "Pair another PAL Round" : "Pair a PAL Round";
    pairBtn.disabled = pairing;
    renderList(s);
    if (!pairing) {
      setHint(!gwHost
        ? "This app has no gateway address — re-pair it with PAL to enable sharing."
        : null);
    }
  };
  // One row per paired Round: its name, its own link state and a Forget button.
  function renderList(s: BleLinkStatus): void {
    if (!list) return;
    const devs = s.devices ?? (s.paired
      ? [{ address: "", name: s.deviceName || "PAL Round", connected: s.connected, streams: s.streams }]
      : []);
    list.replaceChildren(...devs.map((d) => {
      const row = document.createElement("div");
      row.className = "hal-sheet-row";
      const text = document.createElement("div");
      text.className = "hal-sheet-row-text";
      const label = document.createElement("div");
      label.className = "hal-sheet-row-label";
      label.textContent = d.name;
      const sub = document.createElement("div");
      sub.className = "hal-sheet-row-sub";
      sub.textContent = bleDeviceText(s, d);
      text.append(label, sub);
      const forget = document.createElement("button");
      forget.className = "hal-sheet-btn danger";
      forget.style.width = "auto";
      forget.style.margin = "0";
      forget.textContent = "Forget";
      forget.addEventListener("click", async () => {
        if (!confirm(`Forget ${d.name}? It will stop using this phone's internet.`)) return;
        try { render(await PalLink.unpair(d.address ? { address: d.address } : undefined)); }
        catch (e) { setHint(`Couldn't forget: ${(e as Error).message}`); }
      });
      row.append(text, forget);
      return row;
    }));
  }

  render(status);

  let handles: Array<{ remove(): Promise<void> }> = [];
  handles = await Promise.all([
    PalLink.addListener("statusChange", (s) => {
      if (!back.isConnected) { handles.forEach((h) => void h.remove()); return; }
      render(s);
    }),
    PalLink.addListener("pairState", (p) => {
      if (!back.isConnected || !pairing) return;
      setHint(p.state === "bonding"
        ? "Type the code shown on the PAL Round"
        : "Looking for the PAL Round…");
    }),
  ]);

  toggle.addEventListener("click", async () => {
    if (toggle.disabled) return;
    toggle.disabled = true;
    try {
      const turnOn = !toggle.classList.contains("on");
      render(turnOn && gwHost
        ? await PalLink.start({ gatewayHost: gwHost })
        : await PalLink.stop());
    } catch (e) {
      setHint(`Couldn't change sharing: ${(e as Error).message}`);
      toggle.disabled = false;
    }
  });

  pairBtn.addEventListener("click", async () => {
    if (pairing) return;
    pairing = true;
    pairBtn.disabled = true;
    setHint("Asking PAL to put the PAL Round in pairing mode…");
    const n = await requestRoundPairingMode(cfg, (status.devices ?? []).map((d) => d.name));
    // Scan regardless: the Round may already be in pairing mode by hand.
    setHint(n === 0
      ? (status.paired
        ? "No other PAL Round is online — on the new Round open Settings → Pair a phone"
        : "No PAL Round is online — on the Round open Settings → Pair a phone")
      : "Looking for the PAL Round…");
    try {
      const s = await PalLink.pair(gwHost ? { gatewayHost: gwHost } : {});
      pairing = false;
      render(s);
      const newest = s.devices?.[s.devices.length - 1]?.name;
      setHint(`Paired with ${newest || s.deviceName || "PAL Round"}.`);
    } catch (e) {
      pairing = false;
      render(status);
      setHint((e as Error).message || "Pairing failed");
    }
  });
}

// Satellite layout editor entry (mobile/src/layout). Opens edit mode over the
// live display; Reset drops this device's saved layout back to the stock look.
function mountLayoutControls(back: HTMLElement, closeSheet: () => void): void {
  const edit = back.querySelector<HTMLButtonElement>("#hal-layout-edit");
  const reset = back.querySelector<HTMLButtonElement>("#hal-layout-reset");
  if (!edit || !reset) return;
  const l = getLayout();
  reset.hidden = !(l.cards.length || l.portrait.items.length || l.landscape.items.length);
  edit.addEventListener("click", () => { closeSheet(); startLayoutEditor(); });
  reset.addEventListener("click", async () => {
    if (!confirm("Reset this device's layout? Its cards are removed.")) return;
    try { await resetLayout(); closeSheet(); }
    catch (e) { alert(`Couldn't reset: ${(e as Error).message}`); }
  });
}

// Per-device photo-frame override: the hub keeps driving the photo frame, but
// this device can locally refuse to display it. Lives in the WebView via
// window.HALPhotoFrameLocal (exposed by app.js) — device-local, no server.
type QuietHours = { enabled: boolean; start: string; end: string };
type PhotoFrameLocalApi = {
  get(): boolean; set(enabled: boolean): unknown;
  getQuiet?(): QuietHours; setQuiet?(q: Partial<QuietHours>): QuietHours;
};
function mountPhotoFrameToggle(back: HTMLElement): void {
  const api = (window as unknown as { HALPhotoFrameLocal?: PhotoFrameLocalApi }).HALPhotoFrameLocal;
  const sw = back.querySelector<HTMLButtonElement>("#hal-pf-toggle");
  const quietBox = back.querySelector<HTMLElement>("#hal-pf-quiet-box");
  const quietSw = back.querySelector<HTMLButtonElement>("#hal-pf-quiet");
  const quietTimes = back.querySelector<HTMLElement>("#hal-pf-quiet-times");
  const startIn = back.querySelector<HTMLInputElement>("#hal-pf-quiet-start");
  const endIn = back.querySelector<HTMLInputElement>("#hal-pf-quiet-end");
  if (!api || !sw) return;
  const setSw = (el: HTMLButtonElement, on: boolean) => {
    el.classList.toggle("on", on); el.setAttribute("aria-checked", String(on));
  };
  const hasQuiet = !!(api.getQuiet && api.setQuiet && quietBox && quietSw && quietTimes && startIn && endIn);
  const renderQuiet = () => {
    if (!hasQuiet) { if (quietBox) quietBox.hidden = true; return; }
    const q = api.getQuiet!();
    quietBox!.hidden = !api.get();          // only meaningful when the frame is enabled
    setSw(quietSw!, q.enabled);
    quietTimes!.hidden = !q.enabled;
    startIn!.value = q.start;
    endIn!.value = q.end;
  };
  setSw(sw, api.get());
  renderQuiet();
  sw.addEventListener("click", () => {
    const next = !sw.classList.contains("on");
    api.set(next);
    setSw(sw, next);
    renderQuiet();
  });
  if (hasQuiet) {
    quietSw!.addEventListener("click", () => {
      api.setQuiet!({ enabled: !quietSw!.classList.contains("on") });
      renderQuiet();
    });
    const saveTimes = () => {
      if (startIn!.value && endIn!.value) api.setQuiet!({ start: startIn!.value, end: endIn!.value });
      renderQuiet();
    };
    startIn!.addEventListener("change", saveTimes);
    endIn!.addEventListener("change", saveTimes);
  }
}

// Per-device theme: follow the hub (default) or pick a local day/night theme
// that can track the OS dark-mode setting (off ⇒ always day). Lives entirely in
// the display WebView via window.HALThemeLocal (exposed by app.js) — device-
// local, no server, no effect on the hub or other devices.
type ThemeLocalApi = {
  get(): { mode: string; day: string; night: string; followOs: boolean };
  getThemes(): Array<{ name: string; display_name?: string }>;
  set(partial: Record<string, unknown>): unknown;
};
function mountDeviceTheme(back: HTMLElement): void {
  const api = (window as unknown as { HALThemeLocal?: ThemeLocalApi }).HALThemeLocal;
  if (!api) return;   // app.js not ready (or not a satellite)
  const followSw = back.querySelector<HTMLButtonElement>("#hal-theme-follow");
  const localBox = back.querySelector<HTMLElement>("#hal-theme-local");
  const daySel = back.querySelector<HTMLSelectElement>("#hal-theme-day");
  const nightSel = back.querySelector<HTMLSelectElement>("#hal-theme-night");
  const osSw = back.querySelector<HTMLButtonElement>("#hal-theme-os");
  const modeSub = back.querySelector<HTMLElement>("#hal-theme-mode-sub");
  if (!followSw || !localBox || !daySel || !nightSel || !osSw) return;

  const cfg = api.get();
  let themes = api.getThemes() || [];
  if (themes.length === 0) {
    themes = [{ name: cfg.day, display_name: cfg.day }, { name: cfg.night, display_name: cfg.night }];
  }
  const fill = (sel: HTMLSelectElement, current: string) => {
    sel.innerHTML = "";
    for (const t of themes) {
      const o = document.createElement("option");
      o.value = t.name; o.textContent = t.display_name || t.name;
      if (t.name === current) o.selected = true;
      sel.appendChild(o);
    }
  };
  const setSwitch = (el: HTMLButtonElement, on: boolean) => {
    el.classList.toggle("on", on); el.setAttribute("aria-checked", String(on));
  };
  const render = () => {
    const c = api.get();
    const follow = c.mode !== "local";
    setSwitch(followSw, follow);
    setSwitch(osSw, !!c.followOs);
    localBox.hidden = follow;
    if (modeSub) modeSub.textContent = follow
      ? "This device matches the hub."
      : "This device uses its own theme.";
  };
  fill(daySel, cfg.day);
  fill(nightSel, cfg.night);
  render();

  followSw.addEventListener("click", () => {
    // Clicking flips it: currently following → switch to local, and vice-versa.
    const following = followSw.classList.contains("on");
    api.set({ mode: following ? "local" : "global" });
    render();
  });
  osSw.addEventListener("click", () => {
    api.set({ followOs: !osSw.classList.contains("on") });
    render();
  });
  daySel.addEventListener("change", () => api.set({ day: daySel.value }));
  nightSel.addEventListener("change", () => api.set({ night: nightSel.value }));
}

// Self-rename: each device names itself (authenticated by its own token). iOS
// reports "iPhone" for every device, so the intercom directory + voice calls
// ("call the kitchen") need user-chosen names to tell devices apart.
async function mountDeviceRename(cfg: HalConfig, back: HTMLElement): Promise<void> {
  const input = back.querySelector<HTMLInputElement>("#hal-name-input");
  const save = back.querySelector<HTMLButtonElement>("#hal-name-save");
  const hint = back.querySelector<HTMLElement>("#hal-name-hint");
  if (!input || !save) return;
  const headers = {
    "Content-Type": "application/json",
    ...(cfg.token ? { Authorization: `Bearer ${cfg.token}` } : {}),
  };
  // Prefill with the current name (pair/status now returns device_name).
  try {
    const res = await fetch(`${cfg.serverBaseUrl}/api/pair/status`, { headers });
    if (res.ok) {
      const s = await res.json();
      if (s.device_name) {
        input.value = s.device_name;
        const sub = back.querySelector<HTMLElement>("#hal-nav-device-sub");
        if (sub) sub.textContent = s.device_name;
      }
    }
  } catch { /* offline — leave blank */ }
  save.addEventListener("click", async () => {
    const name = input.value.trim();
    if (!name) return;
    save.disabled = true;
    try {
      const res = await fetch(`${cfg.serverBaseUrl}/api/pair/rename`, {
        method: "POST", headers, body: JSON.stringify({ name }),
      });
      if (hint) hint.textContent = res.ok ? `Saved — this device is now “${name}”.`
                                          : "Couldn't save the name.";
    } catch {
      if (hint) hint.textContent = "Couldn't reach the server.";
    } finally {
      save.disabled = false;
    }
  });
}

// Per-device voice (server-side, on this device's pairing entry): PAL's replies
// to this device, the announcements it hears and its call ring use it. "" =
// follow the hub voice. Hidden when the server can't list voices.
async function mountVoicePicker(cfg: HalConfig, back: HTMLElement): Promise<void> {
  const row = back.querySelector<HTMLElement>("#hal-voice-row");
  const sel = back.querySelector<HTMLSelectElement>("#hal-voice");
  const sub = back.querySelector<HTMLElement>("#hal-voice-sub");
  if (!row || !sel || !sub) return;
  const url = `${cfg.serverBaseUrl.replace(/\/+$/, "")}/api/satellite/voice`;
  const headers = {
    "Content-Type": "application/json",
    ...(cfg.token ? { Authorization: `Bearer ${cfg.token}` } : {}),
  };
  let info: { voice: string; hub_voice: string; voices: string[] };
  try {
    const res = await fetch(url, { headers });
    if (!res.ok) return;
    info = await res.json();
  } catch { return; }
  if (!info.voices || info.voices.length === 0) return;
  const hubLabel = info.hub_voice ? `Hub voice (${info.hub_voice})` : "Hub voice";
  sel.replaceChildren(new Option(hubLabel, ""), ...info.voices.map((v) => new Option(v, v)));
  sel.value = info.voices.includes(info.voice) ? info.voice : "";
  row.hidden = false;
  sel.addEventListener("change", async () => {
    sel.disabled = true;
    try {
      const res = await fetch(url, { method: "POST", headers, body: JSON.stringify({ voice: sel.value }) });
      sub.textContent = res.ok ? (sel.value ? `This device speaks as ${sel.value}.` : "This device uses the hub voice.")
                               : "Couldn't save the voice.";
    } catch {
      sub.textContent = "Couldn't reach the server.";
    } finally {
      sel.disabled = false;
    }
  });
}

// "Cloud LLM" switch (the server calls it the cloud override). Only shown when
// the server reports a configured provider (`available`) — most installs are
// fully local and shouldn't see a dead toggle. State lives server-side; the
// switch reflects whatever the server answers (HA/MQTT stay in sync because
// POST /api/cloud_llm dispatches through the same config callbacks).
async function mountCloudToggle(cfg: HalConfig, back: HTMLElement): Promise<void> {
  const row = back.querySelector<HTMLElement>("#hal-cloud-row");
  const toggle = back.querySelector<HTMLButtonElement>("#hal-cloud-toggle");
  const modelEl = back.querySelector<HTMLElement>("#hal-cloud-model");
  if (!row || !toggle || !modelEl) return;
  const headers = {
    "Content-Type": "application/json",
    ...(cfg.token ? { Authorization: `Bearer ${cfg.token}` } : {}),
  };
  const render = (s: { enabled: boolean; model: string }) => {
    toggle.classList.toggle("on", s.enabled);
    toggle.setAttribute("aria-checked", String(s.enabled));
    modelEl.textContent = s.model || "";
  };
  try {
    const res = await fetch(`${cfg.serverBaseUrl}/api/cloud_llm`, { headers });
    if (!res.ok) return;
    const status = await res.json();
    if (!status.available) return;   // no provider configured — keep hidden
    render(status);
    row.hidden = false;
  } catch {
    return;   // unreachable server: settings stays connection-only
  }
  toggle.addEventListener("click", async () => {
    toggle.disabled = true;
    try {
      const res = await fetch(`${cfg.serverBaseUrl}/api/cloud_llm`, {
        method: "POST",
        headers,
        body: JSON.stringify({ enabled: !toggle.classList.contains("on") }),
      });
      if (res.ok) render(await res.json());
    } catch (e) {
      console.warn("[hal] cloud llm toggle failed", e);
    } finally {
      toggle.disabled = false;
    }
  });
}

// The agent settings page (/agent on PAL: Hermes status + its MCP servers),
// full screen over the display in the device's current theme. The token rides
// in the URL because a frame can't send headers (the gateway accepts ?token=).
function openAgentPage(cfg: HalConfig): void {
  const theme = (document.body.className.match(/\btheme-([a-z0-9_-]+)/) || [])[1] || "";
  const url = new URL(`${cfg.serverBaseUrl.replace(/\/+$/, "")}/agent`);
  if (cfg.token) url.searchParams.set("token", cfg.token);
  if (theme) url.searchParams.set("theme", theme);
  const wrap = document.createElement("div");
  wrap.className = "hal-agent-frame";
  wrap.innerHTML = `<iframe title="Agent &amp; tools" referrerpolicy="no-referrer"></iframe>
    <button class="hal-agent-close" aria-label="Close">✕</button>`;
  wrap.querySelector("iframe")!.src = url.toString();
  wrap.querySelector("button")!.addEventListener("click", () => wrap.remove());
  document.body.appendChild(wrap);
}

async function haptic(): Promise<void> {
  try { await Haptics.impact({ style: ImpactStyle.Light }); } catch { /* web/no-op */ }
}

function gearIcon(): string {
  return `<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>`;
}

function logIcon(): string {
  return `<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><line x1="3" y1="6" x2="3.01" y2="6"/><line x1="3" y1="12" x2="3.01" y2="12"/><line x1="3" y1="18" x2="3.01" y2="18"/></svg>`;
}

function notesIcon(): string {
  return `<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="8" y1="13" x2="16" y2="13"/><line x1="8" y1="17" x2="13" y2="17"/></svg>`;
}

function bucketIcon(): string {
  return `<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M5 21V4"/><path d="M5 4h11l-2 4 2 4H5"/><polyline points="13 17 15 19 19 15"/></svg>`;
}

function recordIcon(): string {
  return `<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><circle cx="12" cy="12" r="8.5"/><circle cx="12" cy="12" r="4" fill="#e05545" stroke="none"/></svg>`;
}

function stopIcon(): string {
  return `<svg width="20" height="20" viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="6" width="12" height="12" rx="2"/></svg>`;
}

function mirrorIcon(): string {
  return `<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z"/><circle cx="12" cy="13" r="4"/></svg>`;
}

// Official Home Assistant logo (filled → uses currentColor, which we accent-tint).
function haIcon(): string {
  return `<svg width="20" height="20" viewBox="0 0 24 24" fill="currentColor"><path d="M22.939 10.627 13.061.749a1.505 1.505 0 0 0-2.121 0l-9.879 9.878C.478 11.21 0 12.363 0 13.187v9c0 .826.675 1.5 1.5 1.5h9.227l-4.063-4.062a2.034 2.034 0 0 1-.664.113c-1.13 0-2.05-.92-2.05-2.05s.92-2.05 2.05-2.05 2.05.92 2.05 2.05c0 .233-.041.456-.113.665l3.163 3.163V9.928a2.05 2.05 0 0 1-1.15-1.84c0-1.13.92-2.05 2.05-2.05s2.05.92 2.05 2.05a2.05 2.05 0 0 1-1.15 1.84v8.127l3.146-3.146A2.051 2.051 0 0 1 18 12.239c1.13 0 2.05.92 2.05 2.05s-.92 2.05-2.05 2.05c-.25 0-.488-.047-.709-.13L12.9 20.602v3.088h9.6c.825 0 1.5-.675 1.5-1.5v-9c0-.825-.477-1.977-1.061-2.561z"/></svg>`;
}

function micIcon(): string {
  return `<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="2" width="6" height="11" rx="3"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/><line x1="12" y1="19" x2="12" y2="23"/><line x1="8" y1="23" x2="16" y2="23"/></svg>`;
}

function keyboardIcon(): string {
  return `<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="5" width="20" height="14" rx="2"/><path d="M6 9h.01M10 9h.01M14 9h.01M18 9h.01M6 12.5h.01M10 12.5h.01M14 12.5h.01M18 12.5h.01M7 16h10"/></svg>`;
}

function chatIcon(): string {
  return `<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a8 8 0 0 1-11.6 7.1L4 20.5l1.4-4.6A8 8 0 1 1 21 12z"/><path d="M8.5 11h7M8.5 14h4.5"/></svg>`;
}

function closeIcon(): string {
  return `<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><line x1="6" y1="6" x2="18" y2="18"/><line x1="18" y1="6" x2="6" y2="18"/></svg>`;
}

function sendIcon(): string {
  return `<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><line x1="22" y1="2" x2="11" y2="13"/><polygon points="22 2 15 22 11 13 2 9 22 2"/></svg>`;
}
