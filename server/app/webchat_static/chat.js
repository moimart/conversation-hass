// PAL web chat. Same-origin only; every model reply is added as text nodes
// (never innerHTML), so a reply can't inject markup or script.
(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const H = { 'X-PAL-Chat': '1' };
  let lastSeq = 0;
  let polling = false;
  let pending = [];            // attachments in the tray: {id, kind, status, url, el}
  let loginTimer = null;
  let startedAt = 0;

  function toast(msg, err) {
    const t = $('toast');
    t.textContent = msg; t.className = 'toast show' + (err ? ' err' : '');
    clearTimeout(toast._t); toast._t = setTimeout(() => { t.className = 'toast'; }, 3800);
  }

  async function api(method, path, body) {
    const opts = { method, headers: { ...H }, credentials: 'same-origin' };
    if (body !== undefined) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
    const r = await fetch(path, opts);
    let data = {};
    try { data = await r.json(); } catch (_) {}
    if (r.status === 401) { showLogin(); throw new Error('signed out'); }
    if (!r.ok) throw new Error(data.error || ('HTTP ' + r.status));
    return data;
  }

  // ---- login ---------------------------------------------------------------
  function showLogin() {
    polling = false;
    $('chat').classList.add('hidden');
    $('login').classList.remove('hidden');
    startLogin();
  }

  async function startLogin() {
    clearTimeout(loginTimer);
    $('login-status').className = 'status';
    $('login-status').textContent = 'Waiting for your app…';
    try {
      const r = await fetch('api/login/start', { method: 'POST', headers: H, credentials: 'same-origin' });
      const d = await r.json();
      if (!r.ok) throw new Error(d.error || 'HTTP ' + r.status);
      $('qr').src = d.qr_png;
      $('match').textContent = d.match;
      const until = Date.now() + (d.ttl - 5) * 1000;
      startedAt = Date.now();
      pollLogin(until);
    } catch (e) {
      $('login-status').className = 'status err';
      $('login-status').textContent = e.message;
      loginTimer = setTimeout(startLogin, 15000);
    }
  }

  async function pollLogin(until) {
    if (Date.now() > until) { startLogin(); return; }       // fresh QR
    try {
      const r = await fetch('api/login/poll', { credentials: 'same-origin' });
      const d = await r.json();
      if (d.status === 'allowed') { showChat(); return; }
      if (d.status === 'denied') {
        $('login-status').className = 'status err';
        $('login-status').textContent = 'The request was denied.';
        loginTimer = setTimeout(startLogin, 4000); return;
      }
      if (d.status === 'expired') {
        // Never spin: a request that "expires" right away (a lost cookie, a
        // server restart) waits a little before asking for a new one.
        loginTimer = setTimeout(startLogin, Date.now() - startedAt < 10000 ? 10000 : 0);
        return;
      }
    } catch (_) {}
    loginTimer = setTimeout(() => pollLogin(until), 1500);
  }

  // ---- rendering -------------------------------------------------------------
  // Tiny, safe formatting: **bold**, `code`, and https links — built as DOM nodes.
  function formatInto(el, text) {
    const re = /(\*\*[^*\n]+\*\*|`[^`\n]+`|https:\/\/[^\s<>()]+[^\s<>().,!?;:'"])/g;
    let last = 0, m;
    while ((m = re.exec(text))) {
      if (m.index > last) el.appendChild(document.createTextNode(text.slice(last, m.index)));
      const t = m[0];
      if (t.startsWith('**')) { const b = document.createElement('b'); b.textContent = t.slice(2, -2); el.appendChild(b); }
      else if (t.startsWith('`')) { const c = document.createElement('code'); c.textContent = t.slice(1, -1); el.appendChild(c); }
      else { const a = document.createElement('a'); a.href = t; a.textContent = t; a.target = '_blank'; a.rel = 'noopener noreferrer'; el.appendChild(a); }
      last = m.index + t.length;
    }
    if (last < text.length) el.appendChild(document.createTextNode(text.slice(last)));
  }

  function mediaEl(m) {
    const src = 'media/' + encodeURIComponent(m.name);
    if (m.kind === 'video') {
      const v = document.createElement('video');
      v.controls = true; v.playsInline = true; v.preload = 'metadata'; v.src = src;
      if (m.poster) v.poster = 'media/' + encodeURIComponent(m.poster);
      v.addEventListener('loadedmetadata', keepPinned);
      return v;
    }
    const img = document.createElement('img');
    img.src = src; img.alt = m.label || 'image';
    img.addEventListener('load', keepPinned);
    img.addEventListener('click', () => { $('viewer').querySelector('img').src = src; $('viewer').classList.remove('hidden'); });
    return img;
  }


  // ---- entity cards (lights, switches, thermostats, players) ----
  const HEX = /^#[0-9a-f]{6}$/;
  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null && text !== '') e.textContent = text;
    return e;
  }
  function cap(s) { s = String(s || '').replace(/_/g, ' '); return s.charAt(0).toUpperCase() + s.slice(1); }
  function num(v) { return typeof v === 'number' && isFinite(v) ? v : null; }
  function deg(v) { return num(v) == null ? '–' : (Math.round(v * 10) / 10) + '°'; }
  function bar(pct, color) {
    const b = el('div', 'ec-bar'), f = el('div', 'ec-fill');
    f.style.width = Math.max(0, Math.min(100, pct)) + '%';
    if (color && HEX.test(color)) f.style.background = color;
    b.appendChild(f);
    return b;
  }
  const ICONS = {
    light: 'M9 21h6v-1H9v1zm3-19a7 7 0 0 0-4 12.7V17a1 1 0 0 0 1 1h6a1 1 0 0 0 1-1v-2.3A7 7 0 0 0 12 2z',
    switch: 'M17 7H7a5 5 0 0 0 0 10h10a5 5 0 0 0 0-10zm0 8a3 3 0 1 1 0-6 3 3 0 0 1 0 6z',
    climate: 'M15 13V5a3 3 0 0 0-6 0v8a5 5 0 1 0 6 0zm-3-9a1 1 0 0 1 1 1v3h-2V5a1 1 0 0 1 1-1z',
    media_player: 'M12 3v10.6A4 4 0 1 0 14 17V7h4V3h-6z',
  };
  function icon(domain) {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg'); svg.setAttribute('viewBox', '0 0 24 24');
    const p = document.createElementNS(ns, 'path'); p.setAttribute('d', ICONS[domain] || ICONS.switch);
    svg.appendChild(p);
    return svg;
  }
  function cardEl(c) {
    const card = el('div', 'ec ec-' + c.domain);
    const head = el('div', 'ec-head');
    const badge = el('div', 'ec-icon');
    const info = el('div', 'ec-info');
    info.appendChild(el('div', 'ec-name', c.name));
    const sub = el('div', 'ec-sub');
    info.appendChild(sub);
    head.append(badge, info);
    card.appendChild(head);
    if (!c.available) { badge.appendChild(icon(c.domain)); sub.textContent = 'Unavailable'; card.classList.add('off'); return card; }

    if (c.domain === 'light' || c.domain === 'switch') {
      badge.appendChild(icon(c.domain));
      card.classList.toggle('off', !c.on);
      const pill = el('div', 'ec-pill' + (c.on ? ' on' : ''));
      pill.appendChild(el('span'));
      head.appendChild(pill);
      if (c.domain === 'light' && c.on) {
        const color = HEX.test(c.color || '') ? c.color : '#ffd6a0';
        const pct = num(c.brightness);
        badge.style.color = color;
        badge.style.background = color + '2e';
        badge.style.boxShadow = '0 0 ' + Math.round(6 + (pct == null ? 60 : pct) * 0.22) + 'px ' + color + '88';
        sub.textContent = (pct != null ? pct + '%' : 'On') + (c.kelvin ? ' · ' + c.kelvin + ' K' : '');
        if (pct != null) card.appendChild(bar(pct, color));
      } else {
        sub.textContent = c.on ? 'On' : 'Off';
      }
    } else if (c.domain === 'climate') {
      badge.appendChild(icon('climate'));
      const act = String(c.action || '');
      card.classList.add('act-' + (/heat/.test(act) ? 'heat' : /cool/.test(act) ? 'cool' : act === 'off' || c.mode === 'off' ? 'off' : 'idle'));
      sub.textContent = cap(c.mode) + (act && act !== c.mode ? ' · ' + cap(act) : '') + (c.preset ? ' · ' + cap(c.preset) : '');
      const temps = el('div', 'ec-temps');
      const now = el('div', 'ec-now', deg(c.current));
      temps.appendChild(now);
      const tgt = num(c.target) != null ? deg(c.target)
        : (num(c.target_low) != null || num(c.target_high) != null) ? deg(c.target_low) + ' – ' + deg(c.target_high) : '';
      if (tgt) {
        const t = el('div', 'ec-target');
        t.append(el('span', 'ec-label', 'Set to'), el('span', '', tgt));
        temps.appendChild(t);
      }
      if (num(c.humidity) != null) {
        const h = el('div', 'ec-target');
        h.append(el('span', 'ec-label', 'Humidity'), el('span', '', c.humidity + '%'));
        temps.appendChild(h);
      }
      card.appendChild(temps);
      const lo = num(c.min), hi = num(c.max), cur = num(c.current);
      if (lo != null && hi != null && hi > lo && cur != null) card.appendChild(bar((cur - lo) / (hi - lo) * 100));
    } else if (c.domain === 'media_player') {
      if (c.art) {
        const img = document.createElement('img');
        img.src = 'media/' + encodeURIComponent(c.art); img.alt = '';
        img.addEventListener('load', keepPinned);
        badge.classList.add('art'); badge.appendChild(img);
      } else badge.appendChild(icon('media_player'));
      const playing = c.state === 'playing';
      card.classList.toggle('off', !playing && c.state !== 'paused');
      sub.textContent = cap(c.state) + (c.app ? ' · ' + c.app : c.source ? ' · ' + c.source : '');
      if (c.title) {
        const now = el('div', 'ec-track');
        now.appendChild(el('div', 'ec-title', c.title));
        const by = [c.artist, c.album].filter(Boolean).join(' — ');
        if (by) now.appendChild(el('div', 'ec-by', by));
        card.appendChild(now);
      }
      if (num(c.volume) != null) {
        const v = el('div', 'ec-vol');
        v.appendChild(el('span', 'ec-label', c.muted ? 'Muted' : 'Volume ' + c.volume + '%'));
        v.appendChild(bar(c.muted ? 0 : c.volume));
        card.appendChild(v);
      }
    }
    return card;
  }

  function render(m) {
    const box = $('messages');
    box.querySelector('.empty-hint')?.remove();
    const wrap = document.createElement('div');
    wrap.className = 'msg ' + (m.role === 'user' ? 'user' : 'assistant');
    if (m.media && m.media.length) {
      const media = document.createElement('div');
      media.className = 'media';
      m.media.forEach((x) => media.appendChild(mediaEl(x)));
      wrap.appendChild(media);
    }
    if (m.cards && m.cards.length) {
      const cards = document.createElement('div');
      cards.className = 'cards';
      m.cards.forEach((c) => { try { cards.appendChild(cardEl(c)); } catch (e) { /* skip a bad card */ } });
      wrap.appendChild(cards);
    }
    if (m.text) {
      const b = document.createElement('div');
      b.className = 'bubble';
      formatInto(b, m.text);
      wrap.appendChild(b);
    }
    const t = document.createElement('div');
    t.className = 'time';
    t.textContent = new Date(m.ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    wrap.appendChild(t);
    box.appendChild(wrap);
    lastSeq = Math.max(lastSeq, m.seq);
  }

  // Stay pinned to the newest message while the reader is at the bottom, also
  // when images and videos finish loading after the text.
  let stick = true;
  function scrollDown() { const b = $('messages'); b.scrollTop = b.scrollHeight; stick = true; }
  $('messages').addEventListener('scroll', () => {
    const b = $('messages');
    stick = b.scrollHeight - b.scrollTop - b.clientHeight < 80;
  });
  const keepPinned = () => { if (stick) scrollDown(); };

  function emptyHint() {
    const box = $('messages');
    box.textContent = '';
    const p = document.createElement('div');
    p.className = 'empty-hint';
    p.textContent = 'Ask PAL anything, or attach a photo or video. PAL can see them, and can show you cameras and images here.';
    box.appendChild(p);
  }

  // ---- the orb --------------------------------------------------------------------
  // Same orb as the hub: listening while you type, processing while PAL works,
  // speaking for a moment when a reply lands, idle otherwise.
  const orb = { el: null, media: null, state: 'idle', speakTimer: null, typeTimer: null };

  async function loadOrb() {
    orb.el = $('orb');
    let d;
    try { d = await api('GET', 'api/orb'); } catch (_) { return; }
    orb.el.textContent = '';
    if (d.kind !== 'media') { orb.el.classList.add('drawn'); orb.media = null; setOrb(orb.state, true); return; }
    orb.el.classList.remove('drawn');
    const byUrl = {};
    orb.media = {};
    for (const [st, m] of Object.entries(d.states)) {
      if (!byUrl[m.url]) {
        const el = document.createElement(m.type === 'image' ? 'img' : 'video');
        if (m.type !== 'image') { el.muted = true; el.loop = true; el.playsInline = true; el.preload = 'auto'; el.setAttribute('muted', ''); }
        el.src = m.url; el.alt = '';
        orb.el.appendChild(el);
        byUrl[m.url] = el;
      }
      orb.media[st] = byUrl[m.url];
    }
    setOrb(orb.state, true);
  }

  function setOrb(st, force) {
    if (!orb.el || (st === orb.state && !force)) return;
    orb.state = st;
    orb.el.classList.remove('idle', 'listening', 'processing', 'speaking');
    orb.el.classList.add(st);
    if (!orb.media) return;
    const on = orb.media[st] || orb.media.idle;
    for (const el of new Set(Object.values(orb.media))) {
      const active = el === on;
      el.classList.toggle('on', active);
      if (el.tagName === 'VIDEO') { if (active) el.play().catch(() => {}); else el.pause(); }
    }
  }

  function orbFromChat(busy) {
    if (busy) { clearTimeout(orb.speakTimer); orb.speakTimer = null; setOrb('processing'); return; }
    if (orb.speakTimer) return;                         // still "speaking" a fresh reply
    setOrb($('text').value.trim() && document.activeElement === $('text') ? 'listening' : 'idle');
  }

  function orbSpeak(text) {
    clearTimeout(orb.speakTimer);
    setOrb('speaking');
    const ms = Math.min(9000, Math.max(1800, (text || '').length * 45));
    orb.speakTimer = setTimeout(() => { orb.speakTimer = null; orbFromChat(false); }, ms);
  }

  // ---- thread ------------------------------------------------------------------
  async function showChat() {
    $('login').classList.add('hidden');
    $('chat').classList.remove('hidden');
    lastSeq = 0;
    try {
      const d = await api('GET', 'api/thread?after=0');
      emptyHint();
      d.messages.forEach(render);
      $('typing').classList.toggle('hidden', !d.busy);
      scrollDown();
      loadOrb().then(() => orbFromChat(d.busy));
    } catch (_) { return; }
    if (!polling) { polling = true; poll(); }
    updateSend();
  }

  async function poll() {
    while (polling) {
      try {
        const d = await api('GET', 'api/thread?wait=1&after=' + lastSeq);
        if (d.messages.length) { d.messages.forEach(render); scrollDown(); }
        $('typing').classList.toggle('hidden', !d.busy);
        const reply = d.messages.filter((m) => m.role === 'assistant').pop();
        if (reply && !d.busy) orbSpeak(reply.text); else orbFromChat(d.busy);
        updateSend();
      } catch (e) {
        if (e.message === 'signed out') return;
        await new Promise((r) => setTimeout(r, 3000));
      }
    }
  }

  // ---- attachments -----------------------------------------------------------------
  function upload(file) {
    const kind = file.type.startsWith('video/') ? 'video' : 'image';
    const item = { id: null, kind, status: 'uploading', el: document.createElement('div') };
    item.el.className = 'chip';
    const url = URL.createObjectURL(file);
    const preview = document.createElement(kind === 'video' ? 'video' : 'img');
    preview.src = url; if (kind === 'video') { preview.muted = true; }
    const st = document.createElement('div'); st.className = 'state'; st.textContent = '0%';
    const x = document.createElement('button'); x.textContent = '✕'; x.title = 'Remove';
    x.addEventListener('click', () => { pending = pending.filter((p) => p !== item); item.el.remove(); trayUpdate(); });
    item.el.append(preview, st, x);
    $('tray').appendChild(item.el);
    pending.push(item); trayUpdate();

    const xhr = new XMLHttpRequest();
    xhr.open('POST', 'api/upload');
    xhr.setRequestHeader('X-PAL-Chat', '1');
    xhr.setRequestHeader('Content-Type', file.type || 'application/octet-stream');
    xhr.upload.onprogress = (e) => { if (e.lengthComputable) st.textContent = Math.round(e.loaded * 100 / e.total) + '%'; };
    xhr.onload = () => {
      let d = {};
      try { d = JSON.parse(xhr.responseText); } catch (_) {}
      if (xhr.status === 401) { showLogin(); return; }
      if (xhr.status !== 200) { fail(item, st, d.error || 'Upload failed'); return; }
      item.id = d.id; item.status = 'processing'; st.textContent = kind === 'video' ? 'preparing…' : '…';
      waitReady(item, st);
    };
    xhr.onerror = () => fail(item, st, 'Upload failed');
    xhr.send(file);
  }

  function fail(item, st, msg) {
    item.status = 'failed'; item.el.classList.add('failed'); st.textContent = 'failed';
    toast(msg, true); trayUpdate();
  }

  async function waitReady(item, st) {
    for (let i = 0; i < 400 && pending.includes(item); i++) {
      try {
        const d = await api('GET', 'api/upload/' + item.id);
        if (d.status === 'ready') { item.status = 'ready'; st.textContent = item.kind === 'video' ? 'video' : ''; if (!st.textContent) st.remove(); trayUpdate(); return; }
        if (d.status === 'failed') { fail(item, st, 'PAL could not read that file.'); return; }
      } catch (_) {}
      await new Promise((r) => setTimeout(r, 1500));
    }
  }

  function trayUpdate() {
    $('tray').classList.toggle('hidden', pending.length === 0);
    updateSend();
  }

  function updateSend() {
    const busy = !$('typing').classList.contains('hidden');
    const waiting = pending.some((p) => p.status === 'uploading' || p.status === 'processing');
    const has = $('text').value.trim() || pending.some((p) => p.status === 'ready');
    $('send').disabled = busy || waiting || !has;
  }

  async function send() {
    if ($('send').disabled) return;
    const text = $('text').value.trim();
    const ids = pending.filter((p) => p.status === 'ready').map((p) => p.id);
    $('send').disabled = true;
    try {
      await api('POST', 'api/send', { text, attachments: ids });
      $('text').value = ''; autosize();
      pending = []; $('tray').textContent = ''; trayUpdate();
      $('typing').classList.remove('hidden');
      orbFromChat(true);
    } catch (e) { if (e.message !== 'signed out') toast(e.message, true); }
    updateSend();
  }

  function autosize() { const t = $('text'); t.style.height = 'auto'; t.style.height = Math.min(t.scrollHeight, window.innerHeight * 0.4) + 'px'; }

  // ---- wiring ----------------------------------------------------------------------
  $('text').addEventListener('input', () => {
    autosize(); updateSend(); orbFromChat(!$('typing').classList.contains('hidden'));
    clearTimeout(orb.typeTimer);                       // a pause in typing → idle again
    orb.typeTimer = setTimeout(() => { if (orb.state === 'listening') setOrb('idle'); }, 4000);
  });
  $('text').addEventListener('blur', () => orbFromChat(!$('typing').classList.contains('hidden')));
  $('text').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && window.matchMedia('(pointer: fine)').matches) { e.preventDefault(); send(); }
  });
  $('send').addEventListener('click', send);
  $('file').addEventListener('change', (e) => {
    const files = Array.from(e.target.files || []);
    if (pending.length + files.length > 6) toast('At most 6 attachments per message.', true);
    files.slice(0, Math.max(0, 6 - pending.length)).forEach(upload);
    e.target.value = '';
  });
  $('viewer').addEventListener('click', () => $('viewer').classList.add('hidden'));
  $('new').addEventListener('click', async () => {
    try { await api('POST', 'api/clear'); emptyHint(); lastSeq = 0; } catch (e) { toast(e.message, true); }
  });
  $('signout').addEventListener('click', async () => {
    try { await api('POST', 'api/logout'); } catch (_) {}
    showLogin();
  });

  fetch('api/me', { credentials: 'same-origin' }).then((r) => r.json()).then((d) => {
    if (d.signed_in) showChat(); else showLogin();
  }).catch(() => showLogin());
})();
