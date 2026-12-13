// "Sign in a browser" — approve a PAL web chat sign-in by scanning the QR code
// the browser shows (server: server/app/webchat.py, routes_webchat.py).
//
// The QR carries only a one-time request id, as a link ("palapp://signin?id=<id>",
// so the phone's own camera opens PAL on it; older ones "PALCHAT1:<id>"). This app looks
// the request up with its own pairing token, shows which browser is asking
// (device, address, the match code the browser displays) and allows or denies
// it. The browser's session goes only to the browser that made the request.

import jsQR from "jsqr";
import type { HalConfig } from "../config/hal-config";

/** The request id in a scanned QR or an opened link, or null if it isn't ours. */
export function signInRequestId(text: string): string | null {
  const t = (text || "").trim();
  const m = /^(?:PALCHAT1:|palapp:\/\/signin\/?\?(?:[^#]*&)?id=)([A-Za-z0-9_-]{20,100})(?:[&#]|$)/.exec(t);
  return m ? m[1] : null;
}

interface LoginRequest { id: string; match: string; ip: string; device: string; expires: number }

function api(cfg: HalConfig) {
  const base = cfg.serverBaseUrl.replace(/\/+$/, "");
  const auth: Record<string, string> = cfg.token ? { Authorization: `Bearer ${cfg.token}` } : {};
  const json = async (r: Response) => {
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.error || `Error ${r.status}`);
    return body;
  };
  return {
    lookup: (rid: string) =>
      fetch(`${base}/api/webchat/request?id=${encodeURIComponent(rid)}`, { headers: auth }).then(json) as Promise<LoginRequest>,
    decide: (rid: string, allow: boolean) =>
      fetch(`${base}/api/webchat/request`, {
        method: "POST", headers: { ...auth, "Content-Type": "application/json" },
        body: JSON.stringify({ id: rid, allow }),
      }).then(json),
  };
}

const esc = (s: string) => s.replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]!));

/** Scan a browser's QR code, or (with `requestId`, from a link the phone's camera
 *  opened) go straight to allowing that request. */
export function openBrowserSignIn(cfg: HalConfig, requestId?: string): void {
  const root = document.createElement("div");
  root.className = "hal-scan";
  root.innerHTML = `
    <video class="hal-scan-video" playsinline muted></video>
    <div class="hal-scan-frame"></div>
    <div class="hal-scan-top">
      <div class="hal-scan-title">Sign in a browser</div>
      <button class="hal-scan-x" aria-label="Close">✕</button>
    </div>
    <div class="hal-scan-panel">
      <div class="hal-scan-msg">Point the camera at the QR code in the browser.</div>
    </div>`;
  document.body.appendChild(root);
  const video = root.querySelector<HTMLVideoElement>("video")!;
  const panel = root.querySelector<HTMLElement>(".hal-scan-panel")!;
  const canvas = document.createElement("canvas");
  const ctx = canvas.getContext("2d", { willReadFrequently: true })!;
  const client = api(cfg);
  let stream: MediaStream | null = null;
  let scanning = true;
  let raf = 0;
  const Detector = (window as unknown as { BarcodeDetector?: new (o: object) => { detect(v: HTMLVideoElement): Promise<{ rawValue: string }[]> } }).BarcodeDetector;
  const detector = Detector ? new Detector({ formats: ["qr_code"] }) : null;

  const stop = () => {
    scanning = false;
    cancelAnimationFrame(raf);
    stream?.getTracks().forEach((t) => t.stop());
    stream = null;
  };
  const close = () => { stop(); root.remove(); };
  root.querySelector(".hal-scan-x")!.addEventListener("click", close);

  const message = (html: string) => { panel.innerHTML = html; };

  async function found(text: string) {
    const rid = signInRequestId(text);
    if (!rid) return;                                       // someone else's QR: keep looking
    scanning = false;
    await ask(rid);
  }

  async function ask(rid: string) {
    message(`<div class="hal-scan-msg">Checking…</div>`);
    let req: LoginRequest;
    try { req = await client.lookup(rid); }
    catch (e) { return retry((e as Error).message); }
    message(`
      <div class="hal-scan-ask">${esc(req.device)} wants to use PAL</div>
      <div class="hal-scan-detail">From ${esc(req.ip)}. The browser should show</div>
      <div class="hal-scan-match">${esc(req.match)}</div>
      <div class="hal-scan-warn">Only allow a browser you are using yourself. It will be able to do anything PAL can, for 24 hours.</div>
      <div class="hal-scan-btns"><button class="hal-sheet-btn" data-a="deny">Deny</button><button class="hal-sheet-btn primary" data-a="allow">Allow</button></div>`);
    panel.querySelectorAll<HTMLButtonElement>("button[data-a]").forEach((b) =>
      b.addEventListener("click", async () => {
        const allow = b.dataset.a === "allow";
        try {
          await client.decide(rid, allow);
          message(`<div class="hal-scan-msg">${allow ? "Allowed. The browser is signing in." : "Denied."}</div>`);
          setTimeout(close, 1400);
        } catch (e) { retry((e as Error).message); }
      }));
  }

  function retry(msg: string) {
    message(`<div class="hal-scan-msg err">${esc(msg)}</div>
      <div class="hal-scan-btns"><button class="hal-sheet-btn" data-a="again">Scan again</button></div>`);
    panel.querySelector("button")!.addEventListener("click", () => {
      message(`<div class="hal-scan-msg">Point the camera at the QR code in the browser.</div>`);
      scanning = true;
      if (stream) tick(); else startCamera();
    });
  }

  async function tick() {
    if (!scanning) return;
    if (video.readyState >= 2 && video.videoWidth) {
      try {
        if (detector) {
          const codes = await detector.detect(video);
          if (codes.length) { await found(codes[0].rawValue); }
        } else {
          const w = 480, h = Math.round(480 * video.videoHeight / video.videoWidth);
          canvas.width = w; canvas.height = h;
          ctx.drawImage(video, 0, 0, w, h);
          const img = ctx.getImageData(0, 0, w, h);
          const code = jsQR(img.data, w, h, { inversionAttempts: "dontInvert" });
          if (code?.data) { await found(code.data); }
        }
      } catch { /* a bad frame: try the next one */ }
    }
    if (scanning) raf = requestAnimationFrame(() => { void tick(); });
  }

  function startCamera() {
    navigator.mediaDevices.getUserMedia({ video: { facingMode: "environment" }, audio: false })
      .then((s) => { stream = s; video.srcObject = s; return video.play(); })
      .then(() => tick())
      .catch(() => message(`<div class="hal-scan-msg err">PAL needs the camera to scan the code.
        You can also allow the browser in Agent &amp; tools → Web chat by its match code.</div>`));
  }

  if (requestId) { scanning = false; void ask(requestId); }
  else startCamera();
}
