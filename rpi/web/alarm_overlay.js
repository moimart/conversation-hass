// Alarm screen: shown while an alarm rings for this device (server pushes
// `alarm_ringing`, then `alarm_stopped` once anyone stops / snoozes it or it
// rings out). Big Stop button + Snooze; both answer with
// {type: "alarm_stop", alarm_id, action: "stop" | "snooze"}. Several alarms
// can ring at once: the newest is shown, the others queue behind it.

export function mountAlarmOverlay(send) {
    const root = document.createElement("div");
    root.className = "alarm-layer";
    root.hidden = true;
    root.innerHTML = `
        <div class="alarm-card" role="alertdialog" aria-live="assertive">
            <div class="alarm-bell" aria-hidden="true">⏰</div>
            <div class="alarm-time"></div>
            <div class="alarm-label"></div>
            <button class="alarm-stop" type="button">Stop</button>
            <button class="alarm-snooze" type="button"></button>
        </div>`;
    // Inside the orientation wrapper, so it turns with a portrait-mounted hub.
    (document.getElementById("orientation-wrapper") || document.body).appendChild(root);
    const timeEl = root.querySelector(".alarm-time");
    const labelEl = root.querySelector(".alarm-label");
    const snoozeBtn = root.querySelector(".alarm-snooze");
    const ringing = new Map();   // alarm_id -> msg (insertion order = age)

    function render() {
        const all = [...ringing.values()];
        const cur = all[all.length - 1];
        if (!cur) {
            root.hidden = true;
            document.body.classList.remove("show-alarm");
            return;
        }
        timeEl.textContent = cur.time || "";
        labelEl.textContent = cur.label || "Alarm";
        snoozeBtn.textContent = `Snooze ${cur.snooze_min || 9} min`;
        root.dataset.alarmId = cur.alarm_id;
        root.hidden = false;
        document.body.classList.add("show-alarm");
    }

    function act(action) {
        const id = root.dataset.alarmId;
        if (!id) return;
        send({ type: "alarm_stop", alarm_id: id, action });
        ringing.delete(id);          // hide at once; the server's alarm_stopped confirms
        render();
    }
    root.querySelector(".alarm-stop").addEventListener("click", (e) => { e.stopPropagation(); act("stop"); });
    snoozeBtn.addEventListener("click", (e) => { e.stopPropagation(); act("snooze"); });

    return {
        show(msg) {
            if (!msg || !msg.alarm_id) return;
            ringing.delete(msg.alarm_id);
            ringing.set(msg.alarm_id, msg);
            render();
        },
        dismiss(alarmId) {
            if (alarmId) ringing.delete(alarmId); else ringing.clear();
            render();
        },
        isShown: () => !root.hidden,
    };
}
