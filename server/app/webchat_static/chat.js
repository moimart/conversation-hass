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
  const BUCKET_ONLY = document.body.classList.contains('bucket-only');
  let bucketTimer = null;
  function signedIn() { if (BUCKET_ONLY) showBucketOnly(); else showChat(); }
  function showBucketOnly() {
    $('login').classList.add('hidden');
    $('bucket-panel').classList.remove('hidden');
    loadBucketPanel();
    clearInterval(bucketTimer);
    bucketTimer = setInterval(() => { if (!document.hidden) loadBucketPanel(); }, 30000);
  }
  function showLogin() {
    polling = false;
    clearInterval(bucketTimer);
    if (BUCKET_ONLY) $('bucket-panel').classList.add('hidden');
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
      if (d.status === 'allowed') { signedIn(); return; }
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
    img.addEventListener('click', () => openViewer('image', src));
    return img;
  }

  // the full-screen viewer: a picture, or a video that plays with sound on tap
  function openViewer(kind, src, poster) {
    const v = $('viewer');
    v.replaceChildren();
    if (kind === 'video') {
      const vid = document.createElement('video');
      vid.controls = true; vid.playsInline = true; vid.preload = 'auto'; vid.src = src;
      if (poster) vid.poster = poster;
      vid.addEventListener('click', (e) => e.stopPropagation());
      v.appendChild(vid);
      v.classList.remove('hidden');
      vid.play().catch(() => {});
    } else {
      const img = document.createElement('img');
      img.alt = ''; img.src = src;
      v.appendChild(img);
      v.classList.remove('hidden');
    }
  }
  function closeViewer() {
    const v = $('viewer');
    v.querySelectorAll('video').forEach((x) => { try { x.pause(); } catch (_) {} x.removeAttribute('src'); x.load(); });
    v.classList.add('hidden');
    v.replaceChildren(document.createElement('img'));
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
    bucket: 'M5 3h2v18H5V3zm3 1h10.5l-2.2 4 2.2 4H8V4z',
    calendar: 'M7 2v2H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V6a2 2 0 0 0-2-2h-2V2h-2v2H9V2H7zM5 9h14v11H5V9zm2 2v2h2v-2H7zm4 0v2h2v-2h-2zm4 0v2h2v-2h-2z',
  };
  function icon(domain) {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg'); svg.setAttribute('viewBox', '0 0 24 24');
    const p = document.createElementNS(ns, 'path'); p.setAttribute('d', ICONS[domain] || ICONS.switch);
    svg.appendChild(p);
    return svg;
  }

  // ---- calendar preview: every event spelled out, nothing summarised ----
  const DAY_MS = 86400000;
  const ISO = /^\d{4}-\d{2}-\d{2}$/;
  const HM = /^\d{2}:\d{2}$/;
  function dayUTC(iso) { const [y, m, d] = iso.split('-').map(Number); return new Date(Date.UTC(y, m - 1, d)); }
  function isoOf(dt) { return dt.toISOString().slice(0, 10); }
  function addDays(iso, n) { return isoOf(new Date(dayUTC(iso).getTime() + n * DAY_MS)); }
  function localToday() { const n = new Date(); return [n.getFullYear(), String(n.getMonth() + 1).padStart(2, '0'), String(n.getDate()).padStart(2, '0')].join('-'); }
  function fmtDay(iso, opts) { return dayUTC(iso).toLocaleDateString([], Object.assign({ timeZone: 'UTC' }, opts)); }
  function fmtTime(hm) {
    if (!HM.test(hm || '')) return '';
    const [h, m] = hm.split(':').map(Number);
    return new Date(Date.UTC(2024, 0, 1, h, m)).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit', timeZone: 'UTC' });
  }
  function lastDay(e) {           // the last calendar day an event occupies
    let last = ISO.test(e.end_date || '') ? e.end_date : e.date;
    if (e.all_day && last > e.date) last = addDays(last, -1);    // all-day ends are exclusive
    if (!e.all_day && last > e.date && e.end_time === '00:00') last = addDays(last, -1);
    return last < e.date ? e.date : last;
  }
  function duration(e) {
    if (e.all_day || !HM.test(e.time || '') || !HM.test(e.end_time || '') || e.end_date !== e.date) return '';
    const mins = (Number(e.end_time.slice(0, 2)) * 60 + Number(e.end_time.slice(3))) - (Number(e.time.slice(0, 2)) * 60 + Number(e.time.slice(3)));
    if (mins <= 0) return '';
    const h = Math.floor(mins / 60), m = mins % 60;
    return (h ? h + ' h' : '') + (h && m ? ' ' : '') + (m ? m + ' min' : '');
  }
  function calIndex(c, days) {    // day → events on it (an event spanning days is on each)
    const on = {}, first = {};
    const inRange = new Set(days);
    (c.events || []).forEach((e) => {
      if (!ISO.test(e.date)) return;
      const end = lastDay(e);
      let firstSeen = null;
      for (let d = e.date, i = 0; d <= end && i < 62; d = addDays(d, 1), i++) {
        if (!inRange.has(d)) continue;
        (on[d] = on[d] || []).push(e);
        if (!firstSeen) { firstSeen = d; (first[d] = first[d] || []).push(e); }
      }
    });
    return { on, first };
  }
  function calItem(e) {
    const multi = lastDay(e) > e.date;
    const row = el('div', 'cal-item cal-c' + ((e.c | 0) % 6));
    const when = el('div', 'cal-when');
    if (multi && e.all_day) {
      when.append(el('span', 'cal-t1', fmtDay(e.date, { day: 'numeric', month: 'short' })),
                  el('span', 'cal-t2', 'to ' + fmtDay(lastDay(e), { day: 'numeric', month: 'short' })));
    } else if (e.all_day) {
      when.appendChild(el('span', 'cal-t1', 'All day'));
    } else {
      when.appendChild(el('span', 'cal-t1', fmtTime(e.time)));
      if (HM.test(e.end_time || '')) when.appendChild(el('span', 'cal-t2', (multi ? fmtDay(e.end_date, { day: 'numeric', month: 'short' }) + ', ' : '') + fmtTime(e.end_time)));
    }
    const what = el('div', 'cal-what');
    what.appendChild(el('div', 'cal-sum', e.summary));
    const meta = el('div', 'cal-meta');
    const src = el('span', 'cal-src'); src.appendChild(el('i', 'cal-dot')); src.appendChild(document.createTextNode(e.calendar || 'Calendar'));
    meta.appendChild(src);
    const dur = duration(e);
    if (dur) meta.appendChild(el('span', '', dur));
    if (multi) meta.appendChild(el('span', '', (Math.round((dayUTC(lastDay(e)) - dayUTC(e.date)) / DAY_MS) + 1) + ' days'));
    what.appendChild(meta);
    if (e.location) {
      const loc = el('div', 'cal-loc');
      const ns = 'http://www.w3.org/2000/svg';
      const svg = document.createElementNS(ns, 'svg'); svg.setAttribute('viewBox', '0 0 24 24');
      const p = document.createElementNS(ns, 'path'); p.setAttribute('d', 'M12 2a7 7 0 0 0-7 7c0 5.2 7 13 7 13s7-7.8 7-13a7 7 0 0 0-7-7zm0 9.5A2.5 2.5 0 1 1 12 6.5a2.5 2.5 0 0 1 0 5z');
      svg.appendChild(p); loc.appendChild(svg); loc.appendChild(document.createTextNode(e.location));
      what.appendChild(loc);
    }
    if (e.description) what.appendChild(el('div', 'cal-desc', e.description));
    row.append(when, what);
    return row;
  }
  function calDay(iso, events, today) {
    const day = el('div', 'cal-day' + (iso === today ? ' today' : '') + (iso < today ? ' past' : ''));
    day.dataset.day = iso;
    const head = el('div', 'cal-dayhead');
    head.appendChild(el('span', 'cal-dayname', fmtDay(iso, { weekday: 'long', day: 'numeric', month: 'long' })));
    if (iso === today) head.appendChild(el('span', 'cal-badge', 'Today'));
    else if (iso === addDays(today, 1)) head.appendChild(el('span', 'cal-badge soft', 'Tomorrow'));
    day.appendChild(head);
    if (!events.length) day.appendChild(el('div', 'cal-free', 'Nothing planned'));
    events.forEach((e) => day.appendChild(calItem(e)));
    return day;
  }
  function calendarEl(c) {
    const card = el('div', 'ec ec-calendar calv-' + c.view);
    const head = el('div', 'ec-head');
    const badge = el('div', 'ec-icon');
    badge.appendChild(icon('calendar'));
    const info = el('div', 'ec-info');
    info.append(el('div', 'ec-name', c.title || 'Calendar'), el('div', 'ec-sub', c.source || ''));
    head.append(badge, info);
    card.appendChild(head);
    if (!ISO.test(c.start || '')) return card;
    const days = [];
    for (let i = 0; i < Math.min(42, (c.days | 0) || 1); i++) days.push(addDays(c.start, i));
    const today = localToday();
    const idx = calIndex(c, days);

    const cals = new Map();
    (c.events || []).forEach((e) => { if (e.calendar && !cals.has(e.calendar)) cals.set(e.calendar, (e.c | 0) % 6); });
    if (cals.size > 1) {
      const legend = el('div', 'cal-legend');
      cals.forEach((ci, name) => { const k = el('span', 'cal-key cal-c' + ci); k.appendChild(el('i', 'cal-dot')); k.appendChild(document.createTextNode(name)); legend.appendChild(k); });
      card.appendChild(legend);
    }

    const agenda = el('div', 'cal-agenda');
    if (c.view === 'month') {
      const grid = el('div', 'cal-grid');
      for (let i = 0; i < 7; i++) grid.appendChild(el('div', 'cal-wd', fmtDay(isoOf(new Date(Date.UTC(2024, 0, 1 + i))), { weekday: 'short' })));
      const lead = (dayUTC(days[0]).getUTCDay() + 6) % 7;
      for (let i = 0; i < lead; i++) grid.appendChild(el('div', 'cal-cell blank'));
      days.forEach((iso) => {
        const list = idx.on[iso] || [];
        const cell = el('button', 'cal-cell' + (iso === today ? ' today' : '') + (iso < today ? ' past' : '') + (list.length ? ' has' : ''));
        cell.type = 'button';
        cell.appendChild(el('span', 'cal-num', String(Number(iso.slice(8)))));
        list.forEach((e) => {
          const chip = el('span', 'cal-chip cal-c' + ((e.c | 0) % 6));
          chip.appendChild(el('span', 'cal-chip-t', (e.all_day ? '' : fmtTime(e.time) + ' ') + e.summary));
          chip.title = e.summary;
          cell.appendChild(chip);
        });
        if (list.length) cell.addEventListener('click', () => {
          const target = agenda.querySelector('[data-day="' + iso + '"]');
          if (!target) return;
          agenda.querySelectorAll('.cal-day.flash').forEach((x) => x.classList.remove('flash'));
          target.classList.add('flash');
          target.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        });
        grid.appendChild(cell);
      });
      card.appendChild(grid);
      const withEvents = days.filter((d) => (idx.first[d] || []).length);
      if (!withEvents.length) agenda.appendChild(el('div', 'cal-free', 'Nothing planned this month'));
      withEvents.forEach((d) => agenda.appendChild(calDay(d, idx.first[d], today)));
    } else {
      // week and day: every day of the range, free ones too, events on each day they cover
      days.forEach((d) => agenda.appendChild(calDay(d, idx.on[d] || [], today)));
    }
    card.appendChild(agenda);
    return card;
  }

  // ---- bucket list: a card in replies + the header panel ----
  const PRIO = { 1: ['Soon', 'soon'], 3: ['Someday', 'someday'] };
  const CHECK = 'M9 16.2 4.8 12l-1.4 1.4L9 19 21 7l-1.4-1.4z';
  function checkSvg() {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg'); svg.setAttribute('viewBox', '0 0 24 24');
    const p = document.createElementNS(ns, 'path'); p.setAttribute('d', CHECK); svg.appendChild(p);
    return svg;
  }
  async function bucketToggle(item, row) {
    const was = item.status;
    item.status = was === 'done' ? 'open' : 'done';
    row.classList.toggle('done', item.status === 'done');
    row.querySelector('.bk-check').setAttribute('aria-pressed', String(item.status === 'done'));
    try {
      await api('PATCH', 'api/bucket/' + encodeURIComponent(item.id), { status: item.status });
      if (!$('bucket-panel').classList.contains('hidden')) loadBucketPanel();
    } catch (e) {
      item.status = was;
      row.classList.toggle('done', was === 'done');
      row.querySelector('.bk-check').setAttribute('aria-pressed', String(was === 'done'));
      toast(e.message, true);
    }
  }
  // attachments: shared links, photos and videos (media live on PAL, never third-party URLs)
  const MEDIA_NAME = /^[0-9a-f]{24}(-t)?\.(jpg|mp4|dat)$/;
  function bkMedia(name) { return MEDIA_NAME.test(name || '') ? 'api/bucket/media/' + name : ''; }
  function safeHttp(url) {
    try { const u = new URL(url); return (u.protocol === 'http:' || u.protocol === 'https:') ? u.href : ''; }
    catch (_) { return ''; }
  }
  function fmtDur(s) {
    s = Math.max(0, Math.round(Number(s) || 0));
    return Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
  }
  function attThumb(a) {
    const box = el('button', 'bk-att-thumb' + (a.kind === 'video' ? ' is-video' : ''));
    box.type = 'button';
    const thumb = bkMedia(a.thumb) || (a.kind === 'image' ? bkMedia(a.file) : '');
    if (a.kind === 'video' && a.status === 'processing') {
      box.classList.add('is-processing'); box.disabled = true;
      box.appendChild(el('span', 'bk-att-note', 'Processing video\u2026'));
      return box;
    }
    if (a.kind === 'video' && a.status === 'failed') {
      box.classList.add('is-failed'); box.disabled = true;
      box.appendChild(el('span', 'bk-att-note', 'Video couldn\u2019t be processed'));
      return box;
    }
    if (thumb) {
      const img = document.createElement('img');
      img.loading = 'lazy'; img.alt = ''; img.src = thumb;
      img.addEventListener('error', () => box.classList.add('is-broken'));
      box.appendChild(img);
    }
    if (a.kind === 'video') {
      box.setAttribute('aria-label', 'Play video');
      box.appendChild(el('span', 'bk-att-play', '\u25B6'));
      if (a.duration) box.appendChild(el('span', 'bk-att-dur', fmtDur(a.duration)));
      const src = bkMedia(a.file);
      if (src) box.addEventListener('click', (e) => { e.stopPropagation(); openViewer('video', src, thumb); });
    } else {
      box.setAttribute('aria-label', 'Open photo');
      const src = bkMedia(a.file) || thumb;
      if (src) box.addEventListener('click', (e) => { e.stopPropagation(); openViewer('image', src); });
    }
    return box;
  }
  function attLink(a) {
    const href = safeHttp(a.url);
    const card = el(href ? 'a' : 'div', 'bk-att-link');
    if (href) { card.href = href; card.target = '_blank'; card.rel = 'noopener noreferrer'; }
    const img = bkMedia(a.image);
    if (img) {
      const pic = document.createElement('img');
      pic.className = 'bk-att-link-img'; pic.loading = 'lazy'; pic.alt = ''; pic.src = img;
      pic.addEventListener('error', () => pic.remove());
      card.appendChild(pic);
    }
    const txt = el('div', 'bk-att-link-text');
    let site = a.site || '';
    if (!site && href) { try { site = new URL(href).hostname.replace(/^www\./, ''); } catch (_) {} }
    if (site) txt.appendChild(el('div', 'bk-att-site', site));
    txt.appendChild(el('div', 'bk-att-ltitle', a.title || site || a.url || 'Link'));
    if (a.description) txt.appendChild(el('div', 'bk-att-desc', a.description));
    card.appendChild(txt);
    card.addEventListener('click', (e) => e.stopPropagation());
    return card;
  }
  function attFile(a) {
    // Any other file: a download link (served as an attachment, never inline).
    const href = bkMedia(a.file);
    const card = el(href ? 'a' : 'div', 'bk-att-link bk-att-file');
    if (href) { card.href = href; card.download = a.name || 'file'; }
    card.appendChild(el('div', 'bk-att-file-icon', '▤'));
    const txt = el('div', 'bk-att-link-text');
    const n = Number(a.size) || 0;
    txt.appendChild(el('div', 'bk-att-ltitle', a.name || 'File'));
    txt.appendChild(el('div', 'bk-att-site', n >= 1048576 ? (n / 1048576).toFixed(1) + ' MB' : n >= 1024 ? Math.round(n / 1024) + ' KB' : n + ' bytes'));
    card.appendChild(txt);
    card.addEventListener('click', (e) => e.stopPropagation());
    return card;
  }
  function attStrip(atts, compact) {
    const box = el('div', 'bk-atts' + (compact ? ' compact' : ''));
    const links = atts.filter((a) => a && a.kind === 'link');
    const media = atts.filter((a) => a && (a.kind === 'image' || a.kind === 'video'));
    links.slice(0, compact ? 1 : links.length).forEach((a) => box.appendChild(attLink(a)));
    atts.filter((a) => a && a.kind === 'file').slice(0, compact ? 1 : 99).forEach((a) => box.appendChild(attFile(a)));
    if (media.length) {
      const strip = el('div', 'bk-att-strip');
      const max = compact ? 4 : media.length;
      media.slice(0, max).forEach((a, i) => {
        const t = attThumb(a);
        if (compact && i === max - 1 && media.length > max) {
          t.appendChild(el('span', 'bk-att-more', '+' + (media.length - max + 1)));
        }
        strip.appendChild(t);
      });
      box.appendChild(strip);
    }
    if (compact && links.length > 1) box.appendChild(el('div', 'bk-att-extra', '+' + (links.length - 1) + ' more link' + (links.length > 2 ? 's' : '')));
    return box;
  }
  function calendarNote(item) {
      // "In Family · Tue 27 Apr, 09:30" when a picture's date went into a calendar
      const atts = Array.isArray(item.attachments) ? item.attachments : [];
      const c = (atts.find((a) => a && a.calendar && (a.calendar.status === "added" || a.calendar.status === "exists")) || {}).calendar;
      if (!c) return "";
      const d = new Date(c.start);
      if (isNaN(d)) return `In ${c.name}`;
      const day = d.toLocaleDateString(undefined, { weekday: "short", day: "numeric", month: "short" });
      return `In ${c.name} · ${day}` + (c.all_day ? "" : `, ${d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" })}`);
  }
  function bucketRow(item, touched, extra) {
    const row = el('div', 'bk-item' + (item.status === 'done' ? ' done' : '') + (touched ? ' touched' : ''));
    row.dataset.id = item.id;
    const chk = el('button', 'bk-check');
    chk.type = 'button';
    chk.setAttribute('aria-label', 'Done');
    chk.setAttribute('aria-pressed', String(item.status === 'done'));
    chk.appendChild(checkSvg());
    chk.addEventListener('click', () => bucketToggle(item, row));
    const body = el('div', 'bk-body');
    const line = el('div', 'bk-line');
    line.appendChild(el('span', 'bk-title', item.title));
    const pr = PRIO[item.priority];
    if (pr && item.status !== 'done') line.appendChild(el('span', 'bk-prio ' + pr[1], pr[0]));
    if (item.new && item.status !== 'done') line.appendChild(el('span', 'bk-prio new', 'New'));
    if (item.private) line.appendChild(el('span', 'bk-prio private', 'Only you'));
    const cal = item.status !== 'done' ? calendarNote(item) : '';
    if (cal) line.appendChild(el('span', 'bk-prio calendar', cal));
    body.appendChild(line);
    if (item.details) body.appendChild(el('div', 'bk-details', item.details));
    const atts = Array.isArray(item.attachments) ? item.attachments.filter((a) => a && a.kind) : [];
    if (atts.length) body.appendChild(attStrip(atts, !extra));
    row.append(chk, body);
    if (extra) row.appendChild(extra(item, row, body));
    return row;
  }
  // groups for the panel (GET gives items in display order)
  function bucketGroups(items) {
    const groups = [], by = {};
    items.forEach((i) => {
      const name = i.status === 'done' ? 'Done' : (i.category || 'New');
      if (!by[name]) { by[name] = { name, items: [] }; groups.push(by[name]); }
      by[name].items.push(i);
    });
    return groups;
  }
  function bucketList(groups, touched, extra) {
    const box = el('div', 'bk-groups');
    groups.forEach((g) => {
      const sec = el('div', 'bk-group' + (g.name === 'Done' ? ' bk-done' : ''));
      if (g.name === 'Done') {
        const tog = el('button', 'bk-done-toggle', g.items.length + ' done');
        tog.type = 'button';
        tog.setAttribute('aria-expanded', 'false');
        const list = el('div', 'bk-items hidden');
        tog.addEventListener('click', () => {
          const open = list.classList.toggle('hidden') === false;
          tog.setAttribute('aria-expanded', String(open));
        });
        g.items.forEach((i) => list.appendChild(bucketRow(i, touched.has(i.id), extra)));
        sec.append(tog, list);
      } else {
        sec.appendChild(el('div', 'bk-cat', g.name));
        const list = el('div', 'bk-items');
        g.items.forEach((i) => list.appendChild(bucketRow(i, touched.has(i.id), extra)));
        sec.appendChild(list);
      }
      box.appendChild(sec);
    });
    return box;
  }
  function bucketEl(c) {
    const card = el('div', 'ec ec-bucket');
    const head = el('div', 'ec-head');
    const badge = el('div', 'ec-icon');
    badge.appendChild(icon('bucket'));
    const info = el('div', 'ec-info');
    info.append(el('div', 'ec-name', c.title || 'Bucket list'),
                el('div', 'ec-sub', (c.open | 0) + ' open · ' + (c.done | 0) + ' done'));
    head.append(badge, info);
    card.appendChild(head);
    if (c.summary) card.appendChild(el('div', 'bk-summary', c.summary));
    const groups = (c.categories || []).filter((g) => g && Array.isArray(g.items) && g.items.length);
    if (!groups.length) card.appendChild(el('div', 'bk-empty', 'Nothing on the list yet.'));
    else card.appendChild(bucketList(groups, new Set(c.touched || []), null));
    return card;
  }

  // the header panel: the live list, add / tick off / rename / delete
  let bucketSeq = 0;
  let bucketMe = null;          // {person, name}: whose browser this is (people)
  function bucketMenu(item, row, body) {
    const more = el('button', 'bk-more', '⋯');
    more.type = 'button';
    more.setAttribute('aria-label', 'More');
    more.addEventListener('click', () => {
      const open = row.querySelector('.bk-actions');
      if (open) { open.remove(); return; }
      $('bucket-panel').querySelectorAll('.bk-actions').forEach((x) => x.remove());
      const bar = el('div', 'bk-actions');
      const ren = el('button', 'ghost', 'Rename');
      const del = el('button', 'ghost danger', 'Delete');
      ren.type = del.type = 'button';
      const me = bucketMe && bucketMe.person;
      if (me && (!item.owner || item.owner === me)) {
        const priv = el('button', 'ghost', item.private ? 'Share with everyone' : 'Only me');
        priv.type = 'button';
        priv.addEventListener('click', async () => {
          try {
            await api('PATCH', 'api/bucket/' + encodeURIComponent(item.id), { private: !item.private });
            toast(item.private ? 'Shared with everyone' : 'Only you see it now');
          } catch (e) { toast(e.message, true); }
          loadBucketPanel();
        });
        bar.appendChild(priv);
      }
      ren.addEventListener('click', () => {
        bar.remove();
        const input = el('input', 'bk-edit');
        input.value = item.title;
        input.maxLength = 300;
        const title = body.querySelector('.bk-line');
        title.replaceWith(input);
        input.focus(); input.select();
        let done = false;
        const finish = async (save) => {
          if (done) return; done = true;
          const v = input.value.trim();
          if (save && v && v !== item.title) {
            try { await api('PATCH', 'api/bucket/' + encodeURIComponent(item.id), { title: v }); }
            catch (e) { toast(e.message, true); }
          }
          loadBucketPanel();
        };
        input.addEventListener('keydown', (e) => {
          if (e.key === 'Enter') { e.preventDefault(); finish(true); }
          else if (e.key === 'Escape') { e.preventDefault(); finish(false); }
        });
        input.addEventListener('blur', () => finish(true));
      });
      del.addEventListener('click', () => {
        if (!del.classList.contains('confirm')) {
          del.classList.add('confirm');
          del.textContent = 'Delete for good?';
          return;
        }
        api('DELETE', 'api/bucket/' + encodeURIComponent(item.id))
          .then(() => loadBucketPanel()).catch((e) => toast(e.message, true));
      });
      bar.append(ren, del);
      row.appendChild(bar);
    });
    return more;
  }
  async function loadBucketPanel() {
    const seq = ++bucketSeq;
    const box = $('bucket-list');
    let d;
    try { d = await api('GET', 'api/bucket'); }
    catch (e) {
      if (seq !== bucketSeq) return;
      if (e.message === 'signed out') return;
      const why = /^HTTP \d+$/.test(e.message) ? 'The bucket list isn\u2019t available right now' : cap(e.message);
      box.replaceChildren(el('div', 'bk-empty', why.replace(/\.?$/, '. Try again in a moment.')));
      return;
    }
    if (seq !== bucketSeq) return;
    bucketMe = d.me || null;
    const items = Array.isArray(d.items) ? d.items : [];
    const open = items.filter((i) => i.status === 'open').length;
    $('bucket-count').textContent = (bucketMe && bucketMe.name ? bucketMe.name + ' · ' : '')
      + open + ' open · ' + (items.length - open) + ' done';
    const sum = $('bucket-summary');
    sum.textContent = d.summary || '';
    sum.classList.toggle('hidden', !d.summary);
    if (!items.length) { box.replaceChildren(el('div', 'bk-empty', 'Nothing yet. Add the first thing you want to do one day.')); return; }
    box.replaceChildren(bucketList(bucketGroups(items), new Set(), bucketMenu));
  }
  function openBucket() {
    $('bucket-panel').classList.remove('hidden');
    $('bucket-scrim').classList.remove('hidden');
    document.body.classList.add('bucket-open');
    loadBucketPanel();
    if (window.matchMedia('(pointer: fine)').matches) $('bucket-add').focus();
  }
  function closeBucket() {
    $('bucket-panel').classList.add('hidden');
    $('bucket-scrim').classList.add('hidden');
    document.body.classList.remove('bucket-open');
  }
  async function addBucket() {
    const input = $('bucket-add');
    const text = input.value.trim();
    if (!text) return;
    input.disabled = true;
    try { await api('POST', 'api/bucket', { text }); input.value = ''; loadBucketPanel(); }
    catch (e) { toast(e.message, true); }
    input.disabled = false;
    input.focus();
  }

  // ---- entity cards are controls too: one tap / slide = one service call ----
  const MP_ICONS = {
    previous: 'M6 6h2v12H6V6zm3.5 6 8.5 6V6l-8.5 6z',
    next: 'M16 6h2v12h-2V6zM6 18l8.5-6L6 6v12z',
    play: 'M8 5v14l11-7L8 5z',
    pause: 'M6 5h4v14H6V5zm8 0h4v14h-4V5z',
    mute: 'M3 9v6h4l5 5V4L7 9H3zm13.6 3 2.7-2.7-1.4-1.4-2.7 2.7-2.7-2.7-1.4 1.4 2.7 2.7-2.7 2.7 1.4 1.4 2.7-2.7 2.7 2.7 1.4-1.4-2.7-2.7z',
    sound: 'M3 9v6h4l5 5V4L7 9H3zm13.5 3A4.5 4.5 0 0 0 14 8v8a4.5 4.5 0 0 0 2.5-4z',
  };
  function svgPath(d) {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg'); svg.setAttribute('viewBox', '0 0 24 24');
    const p = document.createElementNS(ns, 'path'); p.setAttribute('d', d);
    svg.appendChild(p);
    return svg;
  }
  function ctlBtn(cls, label, d) {
    const b = el('button', 'ec-btn ' + cls);
    b.type = 'button'; b.title = label; b.setAttribute('aria-label', label);
    if (d) b.appendChild(svgPath(d));
    return b;
  }
  function range(min, max, step, value, label, color) {
    const r = document.createElement('input');
    r.type = 'range'; r.className = 'ec-range';
    r.min = min; r.max = max; r.step = step; r.value = value;
    r.setAttribute('aria-label', label);
    if (color && HEX.test(color)) r.style.setProperty('--ec-c', color);
    const paint = () => r.style.setProperty('--ec-p', ((r.value - min) / (max - min) * 100) + '%');
    paint();
    r.addEventListener('input', paint);
    return r;
  }
  async function control(node, c, action, value) {
    if (node.classList.contains('busy')) return;
    node.classList.add('busy');
    try {
      const r = await api('POST', 'api/entity', { entity_id: c.entity_id, action, value });
      if (r.card) {
        document.querySelectorAll('.ec[data-entity]').forEach((n) => {
          if (n.dataset.entity === c.entity_id) n.replaceWith(cardEl(r.card));
        });
      }
    } catch (e) {
      toast(e.message, true);
    } finally {
      node.classList.remove('busy');
    }
  }

  function cardEl(c) {
    if (c.domain === 'calendar') return calendarEl(c);
    if (c.domain === 'bucket') return bucketEl(c);
    const card = el('div', 'ec ec-' + c.domain);
    if (c.entity_id) card.dataset.entity = c.entity_id;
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
      const pill = el('button', 'ec-pill' + (c.on ? ' on' : ''));
      pill.type = 'button';
      pill.setAttribute('role', 'switch');
      pill.setAttribute('aria-checked', c.on ? 'true' : 'false');
      pill.setAttribute('aria-label', (c.on ? 'Turn off ' : 'Turn on ') + c.name);
      pill.appendChild(el('span'));
      head.appendChild(pill);
      const toggle = () => control(card, c, 'toggle');
      pill.addEventListener('click', toggle);
      badge.classList.add('tap'); badge.addEventListener('click', toggle);
      if (c.domain === 'light' && c.on) {
        const color = HEX.test(c.color || '') ? c.color : '#ffd6a0';
        const pct = num(c.brightness);
        badge.style.color = color;
        badge.style.background = color + '2e';
        badge.style.boxShadow = '0 0 ' + Math.round(6 + (pct == null ? 60 : pct) * 0.22) + 'px ' + color + '88';
        sub.textContent = (pct != null ? pct + '%' : 'On') + (c.kelvin ? ' · ' + c.kelvin + ' K' : '');
        if (pct != null) {
          const r = range(1, 100, 1, pct, 'Brightness', color);
          r.addEventListener('input', () => { sub.textContent = r.value + '%' + (c.kelvin ? ' · ' + c.kelvin + ' K' : ''); });
          r.addEventListener('change', () => control(card, c, 'brightness', Number(r.value)));
          card.appendChild(r);
        }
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
      if (num(c.target) != null && c.mode !== 'off') {
        // − / + step the target; a short pause after the last tap sends it
        const step = num(c.step) || 0.5;
        const lo = num(c.min) != null ? c.min : 5, hi = num(c.max) != null ? c.max : 35;
        let want = c.target, timer = null;
        const t = el('div', 'ec-target ec-setter');
        const val = el('span', 'ec-setval', deg(want));
        const minus = ctlBtn('ec-step', 'Lower', 'M5 11h14v2H5z');
        const plus = ctlBtn('ec-step', 'Raise', 'M11 5h2v6h6v2h-6v6h-2v-6H5v-2h6z');
        const bump = (d) => {
          want = Math.max(lo, Math.min(hi, Math.round((want + d) / step) * step));
          val.textContent = deg(want);
          clearTimeout(timer);
          timer = setTimeout(() => { if (want !== c.target) control(card, c, 'target', want); }, 900);
        };
        minus.addEventListener('click', () => bump(-step));
        plus.addEventListener('click', () => bump(step));
        const row = el('div', 'ec-setrow');
        row.append(minus, val, plus);
        t.append(el('span', 'ec-label', 'Set to'), row);
        temps.appendChild(t);
      } else if (tgt) {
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
      if ((c.modes || []).length > 1) {
        const chips = el('div', 'ec-chips');
        c.modes.forEach((m) => {
          const b = el('button', 'ec-chip' + (m === c.mode ? ' on' : ''), cap(m));
          b.type = 'button';
          if (m !== c.mode) b.addEventListener('click', () => control(card, c, 'mode', m));
          chips.appendChild(b);
        });
        card.appendChild(chips);
      }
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
      const can = new Set(c.controls || []);
      const on = c.state !== 'off' && c.state !== 'standby';
      if (on && (can.has('previous') || can.has('play_pause') || can.has('next'))) {
        const row = el('div', 'ec-transport');
        if (can.has('previous')) { const b = ctlBtn('', 'Previous', MP_ICONS.previous); b.addEventListener('click', () => control(card, c, 'previous')); row.appendChild(b); }
        if (can.has('play_pause')) {
          const b = ctlBtn('main', playing ? 'Pause' : 'Play', playing ? MP_ICONS.pause : MP_ICONS.play);
          b.addEventListener('click', () => control(card, c, 'play_pause'));
          row.appendChild(b);
        }
        if (can.has('next')) { const b = ctlBtn('', 'Next', MP_ICONS.next); b.addEventListener('click', () => control(card, c, 'next')); row.appendChild(b); }
        card.appendChild(row);
      }
      if (num(c.volume) != null) {
        const v = el('div', 'ec-vol');
        const label = el('span', 'ec-label', c.muted ? 'Muted' : 'Volume ' + c.volume + '%');
        v.appendChild(label);
        const line = el('div', 'ec-volrow');
        if (can.has('mute')) {
          const m = ctlBtn('ec-mute', c.muted ? 'Unmute' : 'Mute', c.muted ? MP_ICONS.mute : MP_ICONS.sound);
          m.addEventListener('click', () => control(card, c, 'mute'));
          line.appendChild(m);
        }
        if (can.has('volume') && on) {
          const r = range(0, 100, 1, c.muted ? 0 : c.volume, 'Volume');
          r.addEventListener('input', () => { label.textContent = 'Volume ' + r.value + '%'; });
          r.addEventListener('change', () => control(card, c, 'volume', Number(r.value)));
          line.appendChild(r);
        } else {
          line.appendChild(bar(c.muted ? 0 : c.volume));
        }
        v.appendChild(line);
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
  $('viewer').addEventListener('click', closeViewer);
  $('new').addEventListener('click', async () => {
    try { await api('POST', 'api/clear'); emptyHint(); lastSeq = 0; } catch (e) { toast(e.message, true); }
  });
  $('bucket').addEventListener('click', () => {
    if ($('bucket-panel').classList.contains('hidden')) openBucket(); else closeBucket();
  });
  $('bucket-close').addEventListener('click', closeBucket);
  $('bucket-scrim').addEventListener('click', closeBucket);
  $('bucket-add').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); addBucket(); }
  });
  $('bucket-add-btn').addEventListener('click', addBucket);
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !$('viewer').classList.contains('hidden')) { closeViewer(); return; }
    if (e.key === 'Escape' && !BUCKET_ONLY && !$('bucket-panel').classList.contains('hidden') && !e.target.closest?.('.bk-edit')) closeBucket();
  });
  $('bucket-signout').addEventListener('click', async () => {
    try { await api('POST', 'api/logout'); } catch (_) {}
    showLogin();
  });
  document.addEventListener('visibilitychange', () => {
    if (BUCKET_ONLY && !document.hidden && !$('bucket-panel').classList.contains('hidden')) loadBucketPanel();
  });
  $('signout').addEventListener('click', async () => {
    try { await api('POST', 'api/logout'); } catch (_) {}
    showLogin();
  });

  fetch('api/me', { credentials: 'same-origin' }).then((r) => r.json()).then((d) => {
    if (d.signed_in) { $('browser').classList.toggle('hidden', !d.browser); signedIn(); } else showLogin();
  }).catch(() => showLogin());
})();
