/* Bucket list overlay — the household's "one day" list, fetched from
   GET /api/bucket and rendered onto #bucket-root. Driven by show_bucket_list /
   hide_bucket_list / bucket_updated messages (and opened locally by the mobile
   app's bucket button via window.HALBucket).

   A sibling of notes.js: same 3D stage, same card/header chrome (.clog-*).

   mountBucket(root) -> { show(payload), update(payload), dismiss(reason),
   isShown(), refresh() }.

   Kiosk: read-only, auto-dismisses after duration_s (default 45s) of no
   interaction. Mobile (window.HAL_CONFIG present): no auto-dismiss, ✕ closes,
   and the list is editable — add, tick off, rename, delete, tidy up now. */

const REFRESH_DEBOUNCE_MS = 250;
const LONG_PRESS_MS = 550;

export function mountBucket(root) {
    if (!root) throw new Error("mountBucket: root is required");

    const HAL = window.HAL_CONFIG || null;   // present = mobile companion
    const isMobile = !!HAL;
    const BODY_CLASS = "show-bucket";

    let dismissTimer = null;
    let countdownRaf = null;
    let currentDuration = 45;
    let pendingDismissPromise = null;
    let pendingDismissResolve = null;
    let dismissSafetyTimeout = null;
    let dismissTransitionListener = null;
    let dismissTransitionTarget = null;

    let data = null;               // last GET /api/bucket
    let loadSeq = 0;
    let refreshTimer = null;
    let doneOpen = false;          // the Done group starts collapsed
    let editing = null;            // id of the item with an open menu / rename
    let editMode = "";             // "menu" | "rename" | "delete"
    let busy = false;              // a write is in flight
    let statusText = "";
    let statusErr = false;
    let statusTimer = null;

    root.innerHTML = "";
    const overlay = document.createElement("div");
    overlay.className = "clog-overlay bucket-overlay" + (isMobile ? " bucket-mobile" : " bucket-kiosk");
    overlay.innerHTML = `
        <div class="clog-header">
          <div class="clog-header-titles">
            <div class="clog-source">BUCKET LIST</div>
            <div class="clog-title"></div>
          </div>
          <div class="bucket-actions">
            <button class="bucket-tidy" style="display:none">Tidy up now</button>
            <button class="clog-close" aria-label="Close" style="display:none">&#x2715;</button>
          </div>
          <div class="clog-countdown-bar"></div>
        </div>
        <div class="clog-body"><div class="clog-scroll"></div></div>
    `;
    root.appendChild(overlay);

    const titleEl = overlay.querySelector(".clog-title");
    const bodyEl = overlay.querySelector(".clog-scroll");
    const countdownEl = overlay.querySelector(".clog-countdown-bar");
    const closeEl = overlay.querySelector(".clog-close");
    const tidyEl = overlay.querySelector(".bucket-tidy");

    if (isMobile) {
        closeEl.style.display = "";
        tidyEl.style.display = "";
        countdownEl.style.display = "none";
        closeEl.addEventListener("click", () => dismiss("close"));
        tidyEl.addEventListener("click", () => void tidy());
    }

    function base() {
        return (HAL && HAL.serverBaseUrl) ? HAL.serverBaseUrl.replace(/\/+$/, "") : "";
    }
    function authHeaders(extra) {
        const h = (HAL && HAL.token) ? { Authorization: `Bearer ${HAL.token}` } : {};
        return Object.assign(h, extra || {});
    }

    /* === attachments: shared links, photos, videos =========================
       Media live on PAL (names like <24 hex>.jpg / -t.jpg / .mp4), never on
       third-party hosts. Kiosk: same-origin through the hub proxy, display
       only. Mobile: fetched with the Bearer header into object URLs (like the
       conversation log's images — no token in URLs), tap to open full screen. */

    const MEDIA_NAME = /^[0-9a-f]{24}(-t)?\.(jpg|mp4|dat)$/;
    const blobUrls = new Map();          // name -> Promise<object URL>

    function mediaPath(name) {
        return MEDIA_NAME.test(name || "") ? `/api/bucket/media/${name}` : "";
    }
    function mediaUrl(name) {
        const path = mediaPath(name);
        if (!path) return Promise.resolve("");
        if (!isMobile) return Promise.resolve(path);
        if (!blobUrls.has(name)) {
            const p = fetch(`${base()}${path}`, { headers: authHeaders() })
                .then((r) => { if (!r.ok) throw new Error(`media ${r.status}`); return r.blob(); })
                .then((b) => URL.createObjectURL(b))
                .catch((e) => { blobUrls.delete(name); throw e; });
            blobUrls.set(name, p);
        }
        return blobUrls.get(name);
    }
    function releaseMedia() {
        for (const p of blobUrls.values()) p.then((u) => URL.revokeObjectURL(u)).catch(() => {});
        blobUrls.clear();
    }
    function setImg(img, name, onFail) {
        mediaUrl(name).then((u) => { if (u) img.src = u; else onFail(); }).catch(onFail);
    }
    function safeHttp(url) {
        try {
            const u = new URL(url);
            return (u.protocol === "http:" || u.protocol === "https:") ? u.href : "";
        } catch (_) { return ""; }
    }
    function fmtDur(s) {
        s = Math.max(0, Math.round(Number(s) || 0));
        return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
    }
    function span(cls, text) {
        const e = document.createElement("span");
        e.className = cls;
        e.textContent = text;
        return e;
    }

    function buildThumb(a) {
        const box = document.createElement(isMobile ? "button" : "div");
        box.className = "batt-thumb" + (a.kind === "video" ? " is-video" : "");
        if (isMobile) box.type = "button";
        if (a.kind === "video" && a.status === "processing") {
            box.classList.add("is-processing");
            box.appendChild(span("batt-note", "Processing video…"));
            if (isMobile) box.disabled = true;
            return box;
        }
        if (a.kind === "video" && a.status === "failed") {
            box.classList.add("is-failed");
            box.appendChild(span("batt-note", "Video couldn’t be processed"));
            if (isMobile) box.disabled = true;
            return box;
        }
        const thumb = a.thumb || (a.kind === "image" ? a.file : "");
        if (mediaPath(thumb)) {
            const img = document.createElement("img");
            img.alt = "";
            img.loading = "lazy";
            img.decoding = "async";
            setImg(img, thumb, () => box.classList.add("is-broken"));
            box.appendChild(img);
        }
        if (a.kind === "video") {
            box.appendChild(span("batt-play", "▶"));
            if (a.duration) box.appendChild(span("batt-dur", fmtDur(a.duration)));
        }
        if (isMobile) {
            box.setAttribute("aria-label", a.kind === "video" ? "Play video" : "Open photo");
            box.addEventListener("click", (e) => {
                e.stopPropagation();
                if (a.kind === "video") openLightbox("video", a.file, thumb);
                else openLightbox("image", a.file || thumb);
            });
        }
        return box;
    }

    function buildLink(a) {
        const href = safeHttp(a.url);
        const card = document.createElement(isMobile && href ? "button" : "div");
        card.className = "batt-link";
        if (card.tagName === "BUTTON") {
            card.type = "button";
            card.addEventListener("click", (e) => {
                e.stopPropagation();
                window.open(href, "_blank", "noopener");
            });
        }
        if (mediaPath(a.image)) {
            const img = document.createElement("img");
            img.className = "batt-link-img";
            img.alt = "";
            img.loading = "lazy";
            setImg(img, a.image, () => img.remove());
            card.appendChild(img);
        }
        const txt = document.createElement("div");
        txt.className = "batt-link-text";
        let site = a.site || "";
        if (!site && href) { try { site = new URL(href).hostname.replace(/^www\./, ""); } catch (_) {} }
        if (site) txt.appendChild(span("batt-site", site));
        txt.appendChild(span("batt-ltitle", a.title || site || a.url || "Link"));
        if (a.description) txt.appendChild(span("batt-desc", a.description));
        card.appendChild(txt);
        return card;
    }

    function fmtSize(n) {
        n = Number(n) || 0;
        if (n >= 1048576) return `${(n / 1048576).toFixed(1)} MB`;
        if (n >= 1024) return `${Math.round(n / 1024)} KB`;
        return `${n} bytes`;
    }

    // Any other file (a PDF, a document…): its name and size; on the apps a tap
    // saves / opens it (fetched with the token, so no token in a URL).
    function buildFile(a) {
        const card = document.createElement(isMobile ? "button" : "div");
        card.className = "batt-link batt-file";
        const icon = span("batt-file-icon", "▤");
        const txt = document.createElement("div");
        txt.className = "batt-link-text";
        txt.appendChild(span("batt-ltitle", a.name || "File"));
        txt.appendChild(span("batt-site", fmtSize(a.size)));
        card.append(icon, txt);
        if (isMobile) {
            card.type = "button";
            card.addEventListener("click", (e) => {
                e.stopPropagation();
                mediaUrl(a.file).then((u) => {
                    if (!u) return;
                    const link = document.createElement("a");
                    link.href = u;
                    link.download = a.name || "file";
                    document.body.appendChild(link);
                    link.click();
                    link.remove();
                }).catch(() => {});
            });
        }
        return card;
    }

    function buildAttachments(atts) {
        const box = document.createElement("div");
        box.className = "batt";
        const links = atts.filter((a) => a.kind === "link");
        const media = atts.filter((a) => a.kind === "image" || a.kind === "video");
        for (const a of links) box.appendChild(buildLink(a));
        for (const a of atts.filter((x) => x.kind === "file")) box.appendChild(buildFile(a));
        if (media.length) {
            const strip = document.createElement("div");
            strip.className = "batt-strip" + (media.length === 1 ? " is-single" : "");
            for (const a of media) {
                const t = buildThumb(a);
                const w = Number(a.width), h = Number(a.height);
                if (media.length === 1 && w > 0 && h > 0 && a.status !== "processing" && a.status !== "failed") {
                    t.style.aspectRatio = String(Math.min(1.9, Math.max(0.75, w / h)));
                }
                strip.appendChild(t);
            }
            box.appendChild(strip);
        }
        return box;
    }

    // Full-screen viewer (mobile only): a photo, or a video with controls.
    const lightbox = document.createElement("div");
    lightbox.className = "batt-lightbox";
    lightbox.addEventListener("click", (e) => { if (e.target === lightbox) closeLightbox(); });
    const lbClose = document.createElement("button");
    lbClose.className = "batt-lb-close";
    lbClose.setAttribute("aria-label", "Close");
    lbClose.innerHTML = "&#x2715;";
    lbClose.addEventListener("click", (e) => { e.stopPropagation(); closeLightbox(); });
    let lbSeq = 0;
    if (isMobile) overlay.appendChild(lightbox);

    function openLightbox(kind, name, posterName) {
        const seq = ++lbSeq;
        lightbox.replaceChildren(lbClose);
        const wait = span("batt-lb-wait", kind === "video" ? "Loading video…" : "Loading…");
        lightbox.appendChild(wait);
        lightbox.classList.add("visible");
        mediaUrl(name).then((u) => {
            if (seq !== lbSeq || !u) return;
            wait.remove();
            if (kind === "video") {
                const v = document.createElement("video");
                v.controls = true;
                v.playsInline = true;
                v.preload = "auto";
                if (mediaPath(posterName)) mediaUrl(posterName).then((p) => { if (p) v.poster = p; }).catch(() => {});
                v.src = u;
                lightbox.appendChild(v);
                v.play().catch(() => {});
            } else {
                const img = document.createElement("img");
                img.alt = "";
                img.src = u;
                lightbox.appendChild(img);
            }
        }).catch(() => {
            if (seq === lbSeq) wait.textContent = "Couldn’t load it. Tap to close.";
        });
    }
    function closeLightbox() {
        lbSeq++;
        lightbox.querySelectorAll("video").forEach((v) => { try { v.pause(); } catch (_) {} });
        lightbox.classList.remove("visible");
        lightbox.replaceChildren();
    }

    /* === timers (notes.js pattern) ======================================== */

    function clearTimers() {
        if (dismissTimer) { clearTimeout(dismissTimer); dismissTimer = null; }
        if (countdownRaf) { cancelAnimationFrame(countdownRaf); countdownRaf = null; }
    }

    function clearDismissState(reason) {
        if (dismissSafetyTimeout) { clearTimeout(dismissSafetyTimeout); dismissSafetyTimeout = null; }
        if (dismissTransitionTarget && dismissTransitionListener) {
            dismissTransitionTarget.removeEventListener("transitionend", dismissTransitionListener);
        }
        dismissTransitionTarget = null;
        dismissTransitionListener = null;
        if (pendingDismissResolve) {
            try { pendingDismissResolve(reason || "cleared"); } catch (_) {}
            pendingDismissResolve = null;
        }
        pendingDismissPromise = null;
    }

    function startCountdown(durationS) {
        const start = performance.now();
        const total = durationS * 1000;
        countdownEl.style.transform = "scaleX(1)";
        function step(now) {
            const remaining = Math.max(0, 1 - (now - start) / total);
            countdownEl.style.transform = `scaleX(${remaining})`;
            if (remaining > 0 && dismissTimer) countdownRaf = requestAnimationFrame(step);
        }
        countdownRaf = requestAnimationFrame(step);
    }

    function scheduleAutoDismiss(durationS) {
        if (isMobile) return;
        if (dismissTimer) clearTimeout(dismissTimer);
        if (countdownRaf) cancelAnimationFrame(countdownRaf);
        startCountdown(durationS);
        dismissTimer = setTimeout(() => dismiss("timeout"), durationS * 1000);
    }

    for (const evName of ["pointerdown", "wheel", "touchmove"]) {
        bodyEl.addEventListener(evName, () => {
            if (!isMobile && isShown()) scheduleAutoDismiss(currentDuration);
        }, { passive: true });
    }

    /* === data ============================================================== */

    async function request(method, path, body) {
        const res = await fetch(`${base()}${path}`, {
            method,
            headers: authHeaders(body ? { "Content-Type": "application/json" } : null),
            body: body ? JSON.stringify(body) : undefined,
            cache: "no-store",
        });
        let json = null;
        try { json = await res.json(); } catch (_) {}
        if (!res.ok) {
            const err = new Error((json && json.error) || `HTTP ${res.status}`);
            err.status = res.status;
            throw err;
        }
        return json;
    }

    async function load(attempt = 0) {
        const seq = ++loadSeq;
        if (!data) setNotice("", "Loading…");
        let d;
        try {
            d = await request("GET", "/api/bucket");
        } catch (e) {
            if (seq !== loadSeq) return;
            console.warn("[bucket] fetch failed:", e);
            if (attempt < 1 && isShown()) {
                setTimeout(() => { if (isShown() && seq === loadSeq) load(attempt + 1); }, 1500);
                return;
            }
            if (!data) setNotice("error", "Bucket list unavailable — tap to retry.", true);
            return;
        }
        if (seq !== loadSeq) return;
        data = d;
        render();
    }

    function refresh() {
        if (!isShown()) return;
        clearTimeout(refreshTimer);
        refreshTimer = setTimeout(() => {
            if (editing && (editMode === "rename")) return;   // don't yank the field away
            load();
        }, REFRESH_DEBOUNCE_MS);
    }

    function setStatus(text, err = false, ms = 6000) {
        statusText = text;
        statusErr = err;
        clearTimeout(statusTimer);
        const el = bodyEl.querySelector(".bucket-status");
        if (el) paintStatus(el);
        if (text && ms) statusTimer = setTimeout(() => setStatus(""), ms);
    }
    function paintStatus(el) {
        el.textContent = statusText;
        el.classList.toggle("err", statusErr);
        el.style.display = statusText ? "" : "none";
    }

    /* === writes (mobile) =================================================== */

    async function addItem(input) {
        const text = input.value.trim();
        if (!text || busy) return;
        busy = true;
        input.disabled = true;
        try {
            await request("POST", "/api/bucket", { text });
            input.value = "";
            setStatus("Added. It gets sorted into a category in the morning.");
            await load();
        } catch (e) {
            setStatus(e.message || "Couldn't add it.", true);
        } finally {
            busy = false;
            const fresh = bodyEl.querySelector(".bucket-add-input");
            if (fresh) { fresh.disabled = false; }
        }
    }

    async function toggleDone(item, rowEl) {
        if (busy) return;
        const to = item.status === "done" ? "open" : "done";
        rowEl.classList.toggle("is-done", to === "done");   // optimistic
        busy = true;
        try {
            await request("PATCH", `/api/bucket/${encodeURIComponent(item.id)}`, { status: to });
            if (to === "done") setStatus(`Ticked off: ${item.title}`);
            await load();
        } catch (e) {
            rowEl.classList.toggle("is-done", to !== "done");
            setStatus(e.message || "Couldn't update it.", true);
        } finally {
            busy = false;
        }
    }

    async function rename(item, title) {
        title = title.trim();
        editing = null; editMode = "";
        if (!title || title === item.title) { render(); return; }
        try {
            await request("PATCH", `/api/bucket/${encodeURIComponent(item.id)}`, { title });
        } catch (e) {
            setStatus(e.message || "Couldn't rename it.", true);
        }
        await load();
    }

    async function setPrivate(item, priv) {
        editing = null; editMode = "";
        try {
            await request("PATCH", `/api/bucket/${encodeURIComponent(item.id)}`, { private: priv });
            setStatus(priv ? `Only you see “${item.title}” now.` : `“${item.title}” is shared with everyone.`);
        } catch (e) {
            setStatus(e.message || "Couldn't change that.", true);
        }
        await load();
    }

    async function remove(item) {
        editing = null; editMode = "";
        try {
            await request("DELETE", `/api/bucket/${encodeURIComponent(item.id)}`);
            setStatus(`Removed: ${item.title}`);
        } catch (e) {
            if (e.status !== 404) setStatus(e.message || "Couldn't remove it.", true);
        }
        await load();
    }

    async function tidy() {
        if (tidyEl.disabled) return;
        tidyEl.disabled = true;
        tidyEl.textContent = "Tidying…";
        setStatus("Tidying up — this takes a few seconds…", false, 0);
        try {
            const r = await request("POST", "/api/bucket/organize");
            const n = (r.report && r.report.organized) || 0;
            const m = (r.report && r.report.merged) || 0;
            setStatus(`Tidied ${n} item${n === 1 ? "" : "s"}` + (m ? `, merged ${m} duplicate${m === 1 ? "" : "s"}` : "") + ".");
            data = { items: r.items, categories: r.categories, organized_at: r.organized_at, summary: r.summary };
            render();
        } catch (e) {
            setStatus(e.message || "Couldn't tidy it up right now.", true);
        } finally {
            tidyEl.disabled = false;
            tidyEl.textContent = "Tidy up now";
        }
    }

    /* === rendering ========================================================= */

    function setNotice(cls, text, retryable = false) {
        bodyEl.innerHTML = "";
        const el = document.createElement("div");
        el.className = `clog-empty ${cls || ""}`;
        el.textContent = text;
        if (retryable) {
            el.style.cursor = "pointer";
            el.addEventListener("click", () => load());
        }
        bodyEl.appendChild(el);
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

    function dayLabel(iso) {
        if (!iso) return "";
        return new Date(iso).toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
    }
    function organizedLabel(iso) {
        if (!iso) return "Not tidied up yet";
        const d = new Date(iso);
        const today = new Date();
        const sameDay = d.toDateString() === today.toDateString();
        const t = String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0");
        return sameDay ? `Tidied up today at ${t}`
            : `Tidied up ${d.toLocaleDateString(undefined, { weekday: "short", day: "numeric", month: "short" })}`;
    }

    function groups(items) {
        const out = [];
        const byName = new Map();
        for (const it of items) {
            const name = it.status === "done" ? "__done" : (it.category || "__new");
            if (!byName.has(name)) {
                const g = { name, items: [] };
                byName.set(name, g);
                out.push(g);
            }
            byName.get(name).items.push(it);
        }
        // keep New first and Done last whatever the server order
        out.sort((a, b) => (a.name === "__new" ? -1 : b.name === "__new" ? 1 : 0)
                         || (a.name === "__done" ? 1 : b.name === "__done" ? -1 : 0));
        return out;
    }

    const CHECK_SVG = '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><polyline points="5 12.5 10 17.5 19 7"/></svg>';
    const MORE_SVG = '<svg viewBox="0 0 24 24" width="18" height="18" fill="currentColor"><circle cx="5" cy="12" r="1.8"/><circle cx="12" cy="12" r="1.8"/><circle cx="19" cy="12" r="1.8"/></svg>';

    function buildItem(item) {
        const row = document.createElement("div");
        row.className = "bucket-item" + (item.status === "done" ? " is-done" : "")
            + (item.priority === 1 ? " is-soon" : "");
        row.dataset.id = item.id;

        const check = document.createElement(isMobile ? "button" : "span");
        check.className = "bucket-check";
        check.innerHTML = CHECK_SVG;
        if (isMobile) {
            check.setAttribute("aria-label", item.status === "done" ? "Mark as not done" : "Mark as done");
            check.addEventListener("click", (e) => { e.stopPropagation(); void toggleDone(item, row); });
        }
        row.appendChild(check);

        const main = document.createElement("div");
        main.className = "bucket-main";

        if (editing === item.id && editMode === "rename") {
            const input = document.createElement("input");
            input.className = "bucket-rename";
            input.value = item.title;
            input.setAttribute("enterkeyhint", "done");
            input.addEventListener("keydown", (e) => {
                if (e.key === "Enter") { e.preventDefault(); void rename(item, input.value); }
                else if (e.key === "Escape") { editing = null; editMode = ""; render(); }
            });
            input.addEventListener("blur", () => { if (editing === item.id) void rename(item, input.value); });
            main.appendChild(input);
            setTimeout(() => { input.focus(); input.select(); }, 0);
        } else {
            const title = document.createElement("div");
            title.className = "bucket-title";
            title.textContent = item.title;
            main.appendChild(title);
        }

        if (item.details && item.status !== "done") {
            const det = document.createElement("div");
            det.className = "bucket-details";
            det.textContent = item.details;
            main.appendChild(det);
        }


        const meta = [];
        if (item.status === "done" && item.done_at) meta.push(["bucket-when", `Done ${dayLabel(item.done_at)}`]);
        if (item.status === "open" && item.priority === 1) meta.push(["bucket-badge soon", "Soon"]);
        if (item.status === "open" && item.priority === 3) meta.push(["bucket-badge someday", "Someday"]);
        if (item.status === "open" && item.new) meta.push(["bucket-badge new", "New"]);
        if (item.private) meta.push(["bucket-badge private", "Only you"]);
        const cal = item.status === "open" ? calendarNote(item) : "";
        if (cal) meta.push(["bucket-badge calendar", cal]);
        if (item.merged && item.merged.length && item.status === "open") {
            meta.push(["bucket-when", `Added ${item.merged.length + 1}×`]);
        }
        if (meta.length) {
            const m = document.createElement("div");
            m.className = "bucket-meta";
            for (const [cls, text] of meta) {
                const s = document.createElement("span");
                s.className = cls;
                s.textContent = text;
                m.appendChild(s);
            }
            main.appendChild(m);
        }

        const atts = Array.isArray(item.attachments) ? item.attachments.filter((a) => a && a.kind) : [];
        if (atts.length) main.appendChild(buildAttachments(atts));
        row.appendChild(main);

        if (isMobile) {
            const more = document.createElement("button");
            more.className = "bucket-more";
            more.setAttribute("aria-label", "More");
            more.innerHTML = MORE_SVG;
            more.addEventListener("click", (e) => { e.stopPropagation(); openMenu(item); });
            row.appendChild(more);

            let pressTimer = null;
            row.addEventListener("pointerdown", (e) => {
                if (e.target.closest("button, input, .batt")) return;
                pressTimer = setTimeout(() => { pressTimer = null; openMenu(item); }, LONG_PRESS_MS);
            });
            for (const ev of ["pointerup", "pointerleave", "pointercancel", "pointermove"]) {
                row.addEventListener(ev, (e) => {
                    if (ev === "pointermove" && Math.abs(e.movementX) + Math.abs(e.movementY) < 4) return;
                    if (pressTimer) { clearTimeout(pressTimer); pressTimer = null; }
                });
            }
        }

        const wrap = document.createDocumentFragment();
        wrap.appendChild(row);
        if (isMobile && editing === item.id && (editMode === "menu" || editMode === "delete")) {
            wrap.appendChild(buildMenu(item));
        }
        return wrap;
    }

    function openMenu(item) {
        editing = editing === item.id && editMode === "menu" ? null : item.id;
        editMode = editing ? "menu" : "";
        render();
    }

    function buildMenu(item) {
        const bar = document.createElement("div");
        bar.className = "bucket-menu";
        const btn = (label, cls, fn) => {
            const b = document.createElement("button");
            b.className = cls;
            b.textContent = label;
            b.addEventListener("click", (e) => { e.stopPropagation(); fn(); });
            bar.appendChild(b);
        };
        if (editMode === "delete") {
            const q = document.createElement("span");
            q.className = "bucket-menu-q";
            q.textContent = "Remove it from the list?";
            bar.appendChild(q);
            btn("Remove", "danger", () => void remove(item));
            btn("Keep", "", () => { editMode = "menu"; render(); });
        } else {
            btn("Rename", "", () => { editMode = "rename"; render(); });
            const me = data && data.me && data.me.person;
            if (me && (!item.owner || item.owner === me)) {
                btn(item.private ? "Share with everyone" : "Only me", "", () => void setPrivate(item, !item.private));
            }
            btn(item.status === "done" ? "Not done yet" : "Done", "", () => {
                editing = null; editMode = "";
                const row = bodyEl.querySelector(`.bucket-item[data-id="${item.id}"]`);
                void toggleDone(item, row || document.createElement("div"));
            });
            btn("Remove", "danger", () => { editMode = "delete"; render(); });
            btn("Cancel", "ghost", () => { editing = null; editMode = ""; render(); });
        }
        return bar;
    }

    function buildGroup(g) {
        const sec = document.createElement("section");
        sec.className = "bucket-group" + (g.name === "__new" ? " is-new" : "") + (g.name === "__done" ? " is-donegroup" : "");
        const head = document.createElement(g.name === "__done" ? "button" : "div");
        head.className = "bucket-cat";
        const label = g.name === "__new" ? "New — sorted in the morning"
            : g.name === "__done" ? "Done" : g.name;
        head.innerHTML = `<span class="bucket-cat-name"></span><span class="bucket-cat-count"></span>`;
        head.querySelector(".bucket-cat-name").textContent = label;
        head.querySelector(".bucket-cat-count").textContent = String(g.items.length);
        sec.appendChild(head);

        const list = document.createElement("div");
        list.className = "bucket-list";
        for (const it of g.items) list.appendChild(buildItem(it));
        sec.appendChild(list);

        if (g.name === "__done") {
            sec.classList.toggle("collapsed", !doneOpen);
            head.setAttribute("aria-expanded", String(doneOpen));
            head.addEventListener("click", () => {
                doneOpen = !doneOpen;
                sec.classList.toggle("collapsed", !doneOpen);
                head.setAttribute("aria-expanded", String(doneOpen));
            });
        }
        return sec;
    }

    function render() {
        if (!data) return;
        const items = data.items || [];
        const open = items.filter((i) => i.status === "open").length;
        const done = items.length - open;
        titleEl.textContent = `${open} open · ${done} done`;

        const scroll = bodyEl.scrollTop;
        bodyEl.innerHTML = "";

        if (isMobile) {
            const form = document.createElement("form");
            form.className = "bucket-add";
            form.innerHTML = `<input class="bucket-add-input" type="text" maxlength="300"
                placeholder="Add to the bucket list…" autocomplete="off" enterkeyhint="send">
                <button type="submit" class="bucket-add-btn" aria-label="Add">+</button>`;
            const input = form.querySelector("input");
            form.addEventListener("submit", (e) => { e.preventDefault(); void addItem(input); });
            bodyEl.appendChild(form);
        }

        const status = document.createElement("div");
        status.className = "bucket-status";
        paintStatus(status);
        bodyEl.appendChild(status);

        if (data.summary && open) {
            const s = document.createElement("div");
            s.className = "bucket-summary";
            s.innerHTML = `<div class="bucket-summary-k"><span class="bucket-spark">✦</span> This morning</div><div class="bucket-summary-t"></div>`;
            s.querySelector(".bucket-summary-t").textContent = data.summary;
            bodyEl.appendChild(s);
        }

        if (!items.length) {
            const e = document.createElement("div");
            e.className = "clog-empty bucket-empty";
            e.innerHTML = `<div class="bucket-empty-big">Nothing on the list yet.</div>
                <div>${isMobile ? "Add something above, or" : "Say"} “add seeing the northern lights to my bucket list”.</div>`;
            bodyEl.appendChild(e);
        } else {
            const grid = document.createElement("div");
            grid.className = "bucket-groups";
            for (const g of groups(items)) grid.appendChild(buildGroup(g));
            bodyEl.appendChild(grid);
        }

        const foot = document.createElement("div");
        foot.className = "bucket-foot";
        foot.textContent = organizedLabel(data.organized_at);
        bodyEl.appendChild(foot);

        bodyEl.scrollTop = scroll;
    }

    /* === show / dismiss ==================================================== */

    function show(payload) {
        clearTimers();
        clearDismissState("cancelled");
        currentDuration = (payload && payload.duration_s) || 45;
        editing = null; editMode = "";
        document.body.classList.add(BODY_CLASS);
        scheduleAutoDismiss(currentDuration);
        load();
    }

    function update(payload) {
        currentDuration = (payload && payload.duration_s) || currentDuration;
        scheduleAutoDismiss(currentDuration);
        load();
    }

    function dismiss(reason = "explicit") {
        clearTimers();
        if (!document.body.classList.contains(BODY_CLASS)) {
            clearDismissState("already-hidden");
            return Promise.resolve(reason);
        }
        if (pendingDismissPromise) return pendingDismissPromise;
        if (document.activeElement && root.contains(document.activeElement)) document.activeElement.blur();
        editing = null; editMode = "";
        closeLightbox();
        setTimeout(() => { if (!isShown()) releaseMedia(); }, 1200);

        pendingDismissPromise = new Promise((resolve) => {
            pendingDismissResolve = resolve;
            const stage = root;
            const onEnd = (ev) => {
                if (ev && ev.propertyName && ev.propertyName !== "transform") return;
                clearDismissState(reason);
            };
            dismissTransitionListener = onEnd;
            dismissTransitionTarget = stage;
            stage.addEventListener("transitionend", onEnd);
            dismissSafetyTimeout = setTimeout(() => onEnd(null), 1000);
            document.body.classList.remove(BODY_CLASS);
        });
        return pendingDismissPromise;
    }

    function isShown() {
        return document.body.classList.contains(BODY_CLASS);
    }

    return { show, update, dismiss, isShown, refresh };
}
