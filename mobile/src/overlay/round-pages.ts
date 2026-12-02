// What each PAL Round shows right of its home screen, set from the phone
// (server: routes_device.py /api/satellite/rounds). A Round shows either an HA
// dashboard, nothing, or up to 3 "device controls": a light (brightness,
// colour temperature, colour), a thermostat, a media player (volume) or a
// cover, each as a whole page on the Round. Saving tells an online Round right
// away; an offline one picks it up when it's back.

import type { HalConfig } from "../config/hal-config";

interface Control { entity: string; name?: string }
interface RoundInfo {
  id: string; name: string; online: boolean; source: string;
  controls: Control[]; supports_controls: boolean;
}
interface Entity { id: string; name: string; domain: string }
interface RoundsResponse {
  rounds: RoundInfo[];
  dashboards: Array<{ url_path: string | null; title: string | null }>;
  entities: Entity[];
  max_controls: number;
}

const DOMAIN_LABEL: Record<string, string> = {
  light: "Lights", climate: "Climate", media_player: "Media players", cover: "Covers",
};
const DOMAIN_HINT: Record<string, string> = {
  light: "On/off, brightness, warmth and colour",
  climate: "Target temperature and mode",
  media_player: "Volume, play/pause, skip",
  cover: "Position, open/stop/close",
};

export const ROUND_PAGES_HTML = `
      <div id="hal-rp-box">
        <div class="hal-sheet-title">Screens</div>
        <div class="hal-sheet-row-sub hal-rp-msg" id="hal-rp-msg">Loading…</div>
        <div id="hal-rp-list"></div>
      </div>`;

const CONTROLS = "@controls";

function esc(s: string): string {
  return s.replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
}

/** Fills the "Screens" part of the PAL Round settings page. Resolves to the
 *  number of paired Rounds (0 when none / unreachable). */
export async function mountRoundPages(cfg: HalConfig, back: HTMLElement): Promise<number> {
  const msg = back.querySelector<HTMLElement>("#hal-rp-msg");
  const list = back.querySelector<HTMLElement>("#hal-rp-list");
  if (!msg || !list) return 0;
  const base = cfg.serverBaseUrl.replace(/\/+$/, "");
  const headers = {
    "Content-Type": "application/json",
    ...(cfg.token ? { Authorization: `Bearer ${cfg.token}` } : {}),
  };
  let data: RoundsResponse;
  try {
    const res = await fetch(`${base}/api/satellite/rounds`, { headers });
    if (!res.ok) {
      msg.textContent = res.status === 404
        ? "PAL needs an update to set up PAL Round screens."
        : "Couldn't load the PAL Rounds.";
      return 0;
    }
    data = await res.json();
  } catch {
    msg.textContent = "Couldn't reach PAL.";
    return 0;
  }
  if (!data.rounds.length) {
    msg.textContent = "No PAL Round is paired with PAL yet.";
    return 0;
  }
  msg.hidden = true;
  for (const r of data.rounds) list.appendChild(roundCard(r, data, base, headers));
  return data.rounds.length;
}

function roundCard(r: RoundInfo, data: RoundsResponse, base: string,
                   headers: Record<string, string>): HTMLElement {
  const max = data.max_controls || 3;
  const card = document.createElement("div");
  card.className = "hal-rp-card";
  let source = r.source || "";
  let controls: Control[] = r.controls.map((c) => ({ ...c }));
  let saved = JSON.stringify({ source, controls });

  const known = new Map(data.entities.map((e) => [e.id, e]));
  const dashOpts = data.dashboards.map((d) => ({
    value: d.url_path ? d.url_path : "_default",
    label: d.title || d.url_path || "Overview",
  }));

  card.innerHTML = `
    <div class="hal-rp-head">
      <span class="hal-rp-dot ${r.online ? "on" : ""}"></span>
      <span class="hal-rp-name">${esc(r.name)}</span>
      <span class="hal-rp-state">${r.online ? "Online" : "Offline"}</span>
    </div>
    <div class="hal-rp-seg" role="radiogroup" aria-label="Show on ${esc(r.name)}">
      <button data-mode="controls" role="radio">Controls</button>
      <button data-mode="dashboard" role="radio">Dashboard</button>
      <button data-mode="none" role="radio">Nothing</button>
    </div>
    <div class="hal-rp-explain"></div>
    <div class="hal-rp-dash" hidden>
      <select class="hal-sheet-select hal-rp-dashsel"></select>
    </div>
    <div class="hal-rp-controls" hidden></div>
    <div class="hal-rp-foot">
      <span class="hal-rp-status"></span>
      <button class="hal-sheet-btn hal-rp-save" disabled>Save</button>
    </div>`;

  const segBtns = Array.from(card.querySelectorAll<HTMLButtonElement>(".hal-rp-seg button"));
  const explain = card.querySelector<HTMLElement>(".hal-rp-explain")!;
  const dashBox = card.querySelector<HTMLElement>(".hal-rp-dash")!;
  const dashSel = card.querySelector<HTMLSelectElement>(".hal-rp-dashsel")!;
  const ctlBox = card.querySelector<HTMLElement>(".hal-rp-controls")!;
  const status = card.querySelector<HTMLElement>(".hal-rp-status")!;
  const saveBtn = card.querySelector<HTMLButtonElement>(".hal-rp-save")!;

  dashSel.replaceChildren(...dashOpts.map((d) => new Option(d.label, d.value)));
  let lastDash = source && source !== CONTROLS && source !== "-" ? source : (dashOpts[0]?.value ?? "_default");

  const mode = (): "controls" | "dashboard" | "none" =>
    source === CONTROLS ? "controls" : source === "-" || !source ? "none" : "dashboard";

  const dirty = () => JSON.stringify({ source, controls }) !== saved;
  const setStatus = (t: string) => { status.textContent = t; };

  const entitySelect = (current: string): HTMLSelectElement => {
    const sel = document.createElement("select");
    sel.className = "hal-sheet-select hal-rp-entity";
    sel.appendChild(new Option("Choose…", ""));
    if (current && !known.has(current)) sel.appendChild(new Option(`${current} (not found)`, current));
    for (const dom of Object.keys(DOMAIN_LABEL)) {
      const ents = data.entities.filter((e) => e.domain === dom);
      if (!ents.length) continue;
      const g = document.createElement("optgroup");
      g.label = DOMAIN_LABEL[dom];
      for (const e of ents) g.appendChild(new Option(e.name, e.id));
      sel.appendChild(g);
    }
    sel.value = current;
    return sel;
  };

  const renderControls = () => {
    ctlBox.replaceChildren();
    controls.forEach((c, i) => {
      const row = document.createElement("div");
      row.className = "hal-rp-ctl";
      const n = document.createElement("span");
      n.className = "hal-rp-num";
      n.textContent = String(i + 1);
      const mid = document.createElement("div");
      mid.className = "hal-rp-mid";
      const sel = entitySelect(c.entity);
      const hint = document.createElement("div");
      hint.className = "hal-sheet-row-sub hal-rp-hint";
      const dom = c.entity.split(".")[0];
      hint.textContent = DOMAIN_HINT[dom] || "";
      sel.addEventListener("change", () => {
        controls[i] = { entity: sel.value };
        render();
      });
      mid.append(sel, hint);
      const up = iconBtn("↑", "Move up", i === 0, () => {
        [controls[i - 1], controls[i]] = [controls[i], controls[i - 1]];
        render();
      });
      const rm = iconBtn("✕", "Remove", false, () => {
        controls.splice(i, 1);
        render();
      });
      row.append(n, mid, up, rm);
      ctlBox.appendChild(row);
    });
    if (controls.length < max) {
      const add = document.createElement("button");
      add.className = "hal-sheet-btn hal-rp-add";
      add.textContent = controls.length ? "Add another control" : "Add a control";
      add.disabled = !data.entities.length;
      add.addEventListener("click", () => {
        controls.push({ entity: "" });
        render();
        ctlBox.querySelectorAll<HTMLSelectElement>(".hal-rp-entity")[controls.length - 1]?.focus();
      });
      ctlBox.appendChild(add);
    }
  };

  const render = () => {
    const m = mode();
    segBtns.forEach((b) => {
      const on = b.dataset.mode === m;
      b.classList.toggle("on", on);
      b.setAttribute("aria-checked", String(on));
    });
    dashBox.hidden = m !== "dashboard";
    ctlBox.hidden = m !== "controls";
    if (m === "dashboard") dashSel.value = source;
    if (m === "controls") renderControls();
    explain.textContent = m === "controls"
      ? `Up to ${max} lights, thermostats, media players or covers, each as a full page on the Round.`
      : m === "dashboard"
        ? "Every card of the dashboard, as round tiles."
        : "Only the clock page, no Home Assistant.";
    const incomplete = m === "controls" && controls.some((c) => !c.entity);
    saveBtn.disabled = !dirty() || incomplete;
    if (m === "controls" && !r.supports_controls) {
      setStatus("Needs Round firmware 0.2.21: on the Round, Settings → Device → Update.");
    } else if (dirty()) {
      setStatus(incomplete ? "Pick an entity for every control." : "");
    }
  };

  segBtns.forEach((b) => b.addEventListener("click", () => {
    const m = b.dataset.mode;
    if (mode() === "dashboard") lastDash = source;
    source = m === "controls" ? CONTROLS : m === "none" ? "-" : lastDash;
    setStatus("");
    render();
  }));
  dashSel.addEventListener("change", () => { source = dashSel.value; lastDash = source; render(); });

  saveBtn.addEventListener("click", async () => {
    saveBtn.disabled = true;
    setStatus("Saving…");
    const body: { source?: string; controls: Control[] } = { controls: controls.filter((c) => c.entity) };
    if (source) body.source = source;
    try {
      const res = await fetch(`${base}/api/satellite/rounds/${r.id}`, {
        method: "PUT", headers, body: JSON.stringify(body),
      });
      const out = await res.json().catch(() => ({}));
      if (!res.ok) {
        setStatus(out.error || "Couldn't save.");
        render();
        return;
      }
      Object.assign(r, out);
      source = r.source;
      controls = r.controls.map((c) => ({ ...c }));
      saved = JSON.stringify({ source, controls });
      render();
      setStatus(r.online ? "Saved. The Round is updating." : "Saved. The Round picks it up when it's back online.");
    } catch {
      setStatus("Couldn't reach PAL.");
      render();
    }
  });

  render();
  if (!r.supports_controls && mode() !== "controls") setStatus("");
  return card;
}

function iconBtn(text: string, label: string, disabled: boolean, onClick: () => void): HTMLButtonElement {
  const b = document.createElement("button");
  b.className = "hal-rp-icon";
  b.textContent = text;
  b.setAttribute("aria-label", label);
  b.disabled = disabled;
  b.addEventListener("click", onClick);
  return b;
}
