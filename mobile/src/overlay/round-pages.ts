// What each PAL Round shows right of its home screen, set from the phone
// (server: routes_device.py /api/satellite/rounds, /api/satellite/round-collections).
// A Round shows an HA dashboard, nothing, or one "collection": a named set the
// user makes here ("Home", "Gym", "On the go") of up to 3 device controls (a
// light, thermostat, media player or cover, each a whole page on the Round).
// PAL's agent can switch a Round between collections by name. Saving tells an
// online Round right away; an offline one picks it up when it's back.

import type { HalConfig } from "../config/hal-config";

interface Control { entity: string; name?: string }
interface Collection { id: string; name: string; controls: Control[] }
interface RoundInfo {
  id: string; name: string; online: boolean; source: string; collection?: string;
  controls: Control[]; supports_controls: boolean; cloud_turns?: number;
}
interface Entity { id: string; name: string; domain: string }
interface RoundsResponse {
  rounds: RoundInfo[];
  collections?: Collection[];
  dashboards: Array<{ url_path: string | null; title: string | null }>;
  entities: Entity[];
  max_controls: number;
  max_collections?: number;
  cloud?: { available: boolean; model: string; max_turns: number };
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
        <div id="hal-rc-box" hidden>
          <div class="hal-sheet-title">Collections</div>
          <div class="hal-rp-explain">Your own sets of up to 3 controls. A Round shows one of
            them; switch here, or ask PAL (“put the gym controls on the Round”).</div>
          <div id="hal-rc-list"></div>
        </div>
      </div>`;

const CONTROLS = "@controls";

function esc(s: string): string {
  return s.replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
}

interface Ctx {
  data: RoundsResponse;
  base: string;
  headers: Record<string, string>;
  list: HTMLElement;
  collList: HTMLElement;
  collBox: HTMLElement;
  /** Unsaved per-Round choices, kept across re-renders. */
  pending: Map<string, { source: string; collection: string }>;
  /** Which collection editor is open ("new" for a new one). */
  open: string | null;
}

/** Fills the "Screens" part of the PAL Round settings page. Resolves to the
 *  number of paired Rounds (0 when none / unreachable). */
export async function mountRoundPages(cfg: HalConfig, back: HTMLElement): Promise<number> {
  const msg = back.querySelector<HTMLElement>("#hal-rp-msg");
  const list = back.querySelector<HTMLElement>("#hal-rp-list");
  const collBox = back.querySelector<HTMLElement>("#hal-rc-box");
  const collList = back.querySelector<HTMLElement>("#hal-rc-list");
  if (!msg || !list || !collBox || !collList) return 0;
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
  const ctx: Ctx = { data, base, headers, list, collList, collBox, pending: new Map(), open: null };
  renderAll(ctx);
  return data.rounds.length;
}

function renderAll(ctx: Ctx): void {
  ctx.list.replaceChildren(...ctx.data.rounds.map((r) => roundCard(ctx, r)));
  const hasCollections = Array.isArray(ctx.data.collections);
  ctx.collBox.hidden = !hasCollections;
  if (hasCollections) renderCollections(ctx);
}

async function api(ctx: Ctx, method: string, path: string, body?: unknown):
  Promise<{ ok: boolean; out: any }> {
  try {
    const res = await fetch(`${ctx.base}${path}`, {
      method, headers: ctx.headers, body: body === undefined ? undefined : JSON.stringify(body),
    });
    const out = await res.json().catch(() => ({}));
    return { ok: res.ok, out: res.ok ? out : { error: out.error || "Couldn't save." } };
  } catch {
    return { ok: false, out: { error: "Couldn't reach PAL." } };
  }
}

// --- one card per Round: what it shows ---------------------------------------------

function roundCard(ctx: Ctx, r: RoundInfo): HTMLElement {
  const { data } = ctx;
  const colls = data.collections || [];
  const card = document.createElement("div");
  card.className = "hal-rp-card";
  const savedState = () => ({ source: r.source || "", collection: r.collection || "" });
  const cur = ctx.pending.get(r.id) ?? savedState();
  let { source, collection } = cur;
  if (!collection && colls.length) collection = colls[0].id;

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
    <div class="hal-rp-chips" role="radiogroup" aria-label="Collection" hidden></div>
    <div class="hal-rp-foot">
      <span class="hal-rp-status"></span>
      <button class="hal-sheet-btn hal-rp-save" disabled>Save</button>
    </div>
    <div class="hal-rp-cloud" hidden>
      <div class="hal-rp-cloudrow">
        <span class="hal-rp-cloudlabel">Cloud AI</span>
        <select class="hal-sheet-select hal-rp-cloudsel" aria-label="Cloud AI turns"></select>
      </div>
      <div class="hal-rp-explain hal-rp-cloudhint"></div>
    </div>`;

  mountCloud(ctx, r, card);

  const segBtns = Array.from(card.querySelectorAll<HTMLButtonElement>(".hal-rp-seg button"));
  const explain = card.querySelector<HTMLElement>(".hal-rp-explain")!;
  const dashBox = card.querySelector<HTMLElement>(".hal-rp-dash")!;
  const dashSel = card.querySelector<HTMLSelectElement>(".hal-rp-dashsel")!;
  const chips = card.querySelector<HTMLElement>(".hal-rp-chips")!;
  const status = card.querySelector<HTMLElement>(".hal-rp-status")!;
  const saveBtn = card.querySelector<HTMLButtonElement>(".hal-rp-save")!;

  dashSel.replaceChildren(...dashOpts.map((d) => new Option(d.label, d.value)));
  let lastDash = source && source !== CONTROLS && source !== "-" ? source : (dashOpts[0]?.value ?? "_default");

  const mode = (): "controls" | "dashboard" | "none" =>
    source === CONTROLS ? "controls" : source === "-" || !source ? "none" : "dashboard";
  const dirty = () => {
    const s = savedState();
    return source !== s.source || (mode() === "controls" && collection !== s.collection);
  };
  const setStatus = (t: string) => { status.textContent = t; };
  const remember = () => {
    if (dirty()) ctx.pending.set(r.id, { source, collection });
    else ctx.pending.delete(r.id);
  };

  const render = () => {
    const m = mode();
    segBtns.forEach((b) => {
      const on = b.dataset.mode === m;
      b.classList.toggle("on", on);
      b.setAttribute("aria-checked", String(on));
    });
    dashBox.hidden = m !== "dashboard";
    chips.hidden = m !== "controls" || !colls.length;
    if (m === "dashboard") dashSel.value = source;
    if (m === "controls") {
      chips.replaceChildren(...colls.map((c) => {
        const b = document.createElement("button");
        b.className = "hal-rp-chip" + (c.id === collection ? " on" : "");
        b.setAttribute("role", "radio");
        b.setAttribute("aria-checked", String(c.id === collection));
        b.textContent = c.name;
        b.addEventListener("click", () => { collection = c.id; remember(); setStatus(""); render(); });
        return b;
      }));
    }
    explain.textContent = m === "controls"
      ? (colls.length ? "Shows the controls of the collection picked here, one page each."
        : "Make a collection below first.")
      : m === "dashboard"
        ? "Every card of the dashboard, as round tiles."
        : "Only the clock page, no Home Assistant.";
    const incomplete = m === "controls" && !colls.some((c) => c.id === collection);
    saveBtn.disabled = !dirty() || incomplete;
    if (m === "controls" && !r.supports_controls) {
      setStatus("Needs Round firmware 0.2.21: on the Round, Settings → Device → Update.");
    }
  };

  segBtns.forEach((b) => b.addEventListener("click", () => {
    const m = b.dataset.mode;
    if (mode() === "dashboard") lastDash = source;
    source = m === "controls" ? CONTROLS : m === "none" ? "-" : lastDash;
    remember();
    setStatus("");
    render();
  }));
  dashSel.addEventListener("change", () => { source = dashSel.value; lastDash = source; remember(); render(); });

  saveBtn.addEventListener("click", async () => {
    saveBtn.disabled = true;
    setStatus("Saving…");
    const body: { source?: string; collection?: string } = {};
    if (source) body.source = source;
    if (mode() === "controls" && collection) body.collection = collection;
    const { ok, out } = await api(ctx, "PUT", `/api/satellite/rounds/${r.id}`, body);
    if (!ok) {
      setStatus(out.error);
      render();
      return;
    }
    Object.assign(r, out);
    source = r.source;
    collection = r.collection || collection;
    ctx.pending.delete(r.id);
    render();
    setStatus(r.online ? "Saved. The Round is updating." : "Saved. The Round picks it up when it's back online.");
  });

  render();
  if (!r.supports_controls && mode() !== "controls") setStatus("");
  return card;
}

// --- cloud AI turns: the Round's first turns of a conversation use the cloud model

const CLOUD_STEPS = [1, 2, 3, 5, 10, 20];

function mountCloud(ctx: Ctx, r: RoundInfo, card: HTMLElement): void {
  const box = card.querySelector<HTMLElement>(".hal-rp-cloud")!;
  const sel = card.querySelector<HTMLSelectElement>(".hal-rp-cloudsel")!;
  const hint = card.querySelector<HTMLElement>(".hal-rp-cloudhint")!;
  const cloud = ctx.data.cloud;
  if (!cloud || r.cloud_turns === undefined) return;   // older PAL
  box.hidden = false;
  const cur = r.cloud_turns;
  const steps = [...new Set([...CLOUD_STEPS, cur > 0 ? cur : 1])].sort((a, b) => a - b);
  sel.replaceChildren(
    new Option("Off", "0"),
    ...steps.map((n) => new Option(n === 1 ? "First turn" : `First ${n} turns`, String(n))),
    new Option("Always", "-1"),
  );
  sel.value = String(cur);
  const explain = (n: number, note = "") => {
    const model = cloud.model || "the cloud model";
    hint.textContent = note || (
      !cloud.available ? "No cloud provider is set up on PAL, so the Round stays local."
      : !cloud.model ? "Choose a Cloud Model in Home Assistant first; until then the Round stays local."
      : n === 0 ? "Local AI, unless Cloud Override is on for everything."
      : n === -1 ? `Every turn uses ${model}.`
      : `The first ${n === 1 ? "turn" : `${n} turns`} of each conversation use ${model}, then local AI. `
        + "The count restarts after 5 quiet minutes.");
  };
  explain(cur);
  sel.addEventListener("change", async () => {
    const n = Number(sel.value);
    sel.disabled = true;
    explain(n, "Saving…");
    const { ok, out } = await api(ctx, "PUT", `/api/satellite/rounds/${r.id}`, { cloud_turns: n });
    sel.disabled = false;
    if (!ok) {
      sel.value = String(r.cloud_turns);
      explain(r.cloud_turns ?? 0, out.error);
      return;
    }
    r.cloud_turns = out.cloud_turns;
    explain(n);
  });
}

// --- the collection library -------------------------------------------------------

function renderCollections(ctx: Ctx): void {
  const { data } = ctx;
  const colls = data.collections || [];
  const max = data.max_collections || 12;
  const known = new Map(data.entities.map((e) => [e.id, e]));
  const items: HTMLElement[] = colls.map((c) => collectionItem(ctx, c, known));
  if (ctx.open === "new") {
    items.push(collectionItem(ctx, { id: "", name: "", controls: [] }, known));
  } else if (colls.length < max) {
    const add = document.createElement("button");
    add.className = "hal-sheet-btn hal-rp-add";
    add.textContent = colls.length ? "New collection" : "Make a collection";
    add.disabled = !data.entities.length;
    add.addEventListener("click", () => { ctx.open = "new"; renderCollections(ctx); });
    items.push(add);
  }
  ctx.collList.replaceChildren(...items);
  ctx.collList.querySelector<HTMLInputElement>(".hal-rc-item.open .hal-rc-name-in")?.focus();
}

function shownOn(ctx: Ctx, cid: string): string[] {
  return ctx.data.rounds.filter((r) => r.source === CONTROLS && r.collection === cid).map((r) => r.name);
}

function collectionItem(ctx: Ctx, c: Collection, known: Map<string, Entity>): HTMLElement {
  const isNew = !c.id;
  const open = isNew || ctx.open === c.id;
  const item = document.createElement("div");
  item.className = "hal-rp-card hal-rc-item" + (open ? " open" : "");
  const label = (ctl: Control) => ctl.name || known.get(ctl.entity)?.name || ctl.entity;

  if (!open) {
    const on = shownOn(ctx, c.id);
    item.innerHTML = `
      <button class="hal-rc-head" aria-expanded="false">
        <span class="hal-rc-text">
          <span class="hal-rp-name">${esc(c.name)}</span>
          <span class="hal-rc-sum">${esc(c.controls.map(label).join(" · ") || "No controls yet")}</span>
          ${on.length ? `<span class="hal-rc-on">On ${esc(on.join(", "))}</span>` : ""}
        </span>
        <span class="hal-nav-chev">›</span>
      </button>`;
    item.querySelector("button")!.addEventListener("click", () => {
      ctx.open = c.id;
      renderCollections(ctx);
    });
    return item;
  }

  const max = ctx.data.max_controls || 3;
  let name = c.name;
  let controls: Control[] = c.controls.map((x) => ({ ...x }));
  const saved = JSON.stringify({ name, controls });

  item.innerHTML = `
    <input class="hal-sheet-input hal-rc-name-in" maxlength="32" placeholder="Name, e.g. Gym"
      aria-label="Collection name" value="${esc(name)}">
    <div class="hal-rp-controls"></div>
    <div class="hal-rp-foot">
      <button class="hal-sheet-btn hal-rc-del">${isNew ? "Cancel" : "Delete"}</button>
      <span class="hal-rp-status"></span>
      <button class="hal-sheet-btn hal-rc-close"${isNew ? " hidden" : ""}>Done</button>
      <button class="hal-sheet-btn hal-rp-save" disabled>${isNew ? "Create" : "Save"}</button>
    </div>`;
  const nameIn = item.querySelector<HTMLInputElement>(".hal-rc-name-in")!;
  const ctlBox = item.querySelector<HTMLElement>(".hal-rp-controls")!;
  const status = item.querySelector<HTMLElement>(".hal-rp-status")!;
  const saveBtn = item.querySelector<HTMLButtonElement>(".hal-rp-save")!;
  const delBtn = item.querySelector<HTMLButtonElement>(".hal-rc-del")!;
  const closeBtn = item.querySelector<HTMLButtonElement>(".hal-rc-close")!;
  const setStatus = (t: string) => { status.textContent = t; };

  const entitySelect = (current: string): HTMLSelectElement => {
    const sel = document.createElement("select");
    sel.className = "hal-sheet-select hal-rp-entity";
    sel.appendChild(new Option("Choose…", ""));
    if (current && !known.has(current)) sel.appendChild(new Option(`${current} (not found)`, current));
    for (const dom of Object.keys(DOMAIN_LABEL)) {
      const ents = ctx.data.entities.filter((e) => e.domain === dom);
      if (!ents.length) continue;
      const g = document.createElement("optgroup");
      g.label = DOMAIN_LABEL[dom];
      for (const e of ents) g.appendChild(new Option(e.name, e.id));
      sel.appendChild(g);
    }
    sel.value = current;
    return sel;
  };

  const update = () => {
    const dirty = JSON.stringify({ name: name.trim(), controls }) !== saved;
    const incomplete = controls.some((x) => !x.entity);
    saveBtn.disabled = !dirty || incomplete || !name.trim();
    closeBtn.textContent = dirty && !isNew ? "Discard" : "Done";
    if (incomplete) setStatus("Pick an entity for every control.");
    else if (!name.trim()) setStatus("Give it a name.");
    else if (status.textContent !== "Saving…") setStatus("");
  };

  const renderControls = () => {
    ctlBox.replaceChildren();
    controls.forEach((x, i) => {
      const row = document.createElement("div");
      row.className = "hal-rp-ctl";
      const n = document.createElement("span");
      n.className = "hal-rp-num";
      n.textContent = String(i + 1);
      const mid = document.createElement("div");
      mid.className = "hal-rp-mid";
      const sel = entitySelect(x.entity);
      const hint = document.createElement("div");
      hint.className = "hal-sheet-row-sub hal-rp-hint";
      hint.textContent = DOMAIN_HINT[x.entity.split(".")[0]] || "";
      sel.addEventListener("change", () => { controls[i] = { entity: sel.value }; renderControls(); });
      mid.append(sel, hint);
      const up = iconBtn("↑", "Move up", i === 0, () => {
        [controls[i - 1], controls[i]] = [controls[i], controls[i - 1]];
        renderControls();
      });
      const rm = iconBtn("✕", "Remove", false, () => { controls.splice(i, 1); renderControls(); });
      row.append(n, mid, up, rm);
      ctlBox.appendChild(row);
    });
    if (controls.length < max) {
      const add = document.createElement("button");
      add.className = "hal-sheet-btn hal-rp-add";
      add.textContent = controls.length ? "Add another control" : "Add a control";
      add.disabled = !ctx.data.entities.length;
      add.addEventListener("click", () => {
        controls.push({ entity: "" });
        renderControls();
        ctlBox.querySelectorAll<HTMLSelectElement>(".hal-rp-entity")[controls.length - 1]?.focus();
      });
      ctlBox.appendChild(add);
    }
    update();
  };

  nameIn.addEventListener("input", () => { name = nameIn.value; update(); });

  closeBtn.addEventListener("click", () => { ctx.open = null; renderCollections(ctx); });

  delBtn.addEventListener("click", async () => {
    if (isNew) { ctx.open = null; renderCollections(ctx); return; }
    const on = shownOn(ctx, c.id);
    const warn = on.length ? `\n${on.join(", ")} will switch to another collection.` : "";
    if (!window.confirm(`Delete the collection “${c.name}”?${warn}`)) return;
    setStatus("Deleting…");
    const { ok, out } = await api(ctx, "DELETE", `/api/satellite/round-collections/${c.id}`);
    if (!ok) { setStatus(out.error); return; }
    ctx.data.collections = out.collections;
    const first = out.collections[0]?.id || "";
    for (const r of ctx.data.rounds) if (r.collection === c.id) r.collection = first;
    ctx.open = null;
    renderAll(ctx);
  });

  saveBtn.addEventListener("click", async () => {
    saveBtn.disabled = true;
    setStatus("Saving…");
    const body = { name: name.trim(), controls };
    const { ok, out } = isNew
      ? await api(ctx, "POST", "/api/satellite/round-collections", body)
      : await api(ctx, "PUT", `/api/satellite/round-collections/${c.id}`, body);
    if (!ok) { setStatus(out.error); update(); return; }
    const colls = ctx.data.collections || (ctx.data.collections = []);
    const i = colls.findIndex((x) => x.id === out.id);
    if (i >= 0) colls[i] = out; else colls.push(out);
    for (const r of ctx.data.rounds) if (r.collection === out.id) r.controls = out.controls;
    ctx.open = null;
    renderAll(ctx);
  });

  renderControls();
  return item;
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
