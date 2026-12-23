//@ pragma UseQApplication
// PAL for Linux: a Quickshell add-on next to your shell (its own config, `qs -c pal`).
// Two popups over the desktop, Material You in caelestia's colours:
//   note     add something to PAL's bucket list: text, pasted pictures, files
//   command  tell PAL something; the reply (and its pictures) comes back here,
//            focused, and PAL says it
// Shortcuts: the Hyprland global shortcuts pal:note / pal:command, or
// `qs -c pal ipc call pal note|command|settings` from any keybind.
import QtQuick
import Quickshell
import Quickshell.Io
import Quickshell.Wayland
import Quickshell.Hyprland

ShellRoot {
    id: root

    // "" (hidden) | "note" | "command" | "settings"
    property string mode: ""
    property bool paired: false
    property bool connected: false
    property string deviceName: ""
    property string home: ""
    property string gateway: ""
    property bool speak: true
    property var lines: []              // [{who: "me"|"pal"|"note", text, image}]
    property bool busy: false
    property var alarm: null            // {alarm_id, time, label, snooze_min}
    signal result(string op, bool ok, string message)
    signal found(string home)

    function show(m: string): void {
        mode = (!paired && m !== "") ? "settings" : m;
    }

    function openWindow(): void {
        if (!paired) {
            mode = "settings";
            return;
        }
        mode = "";
        send({ op: "window" });
    }

    function send(obj: var): void {
        bridge.write(JSON.stringify(obj) + "\n");
    }

    function ask(text: string): void {
        const t = text.trim();
        if (!t)
            return;
        lines = lines.concat([{ who: "me", text: t, image: "" }]);
        busy = true;
        send({ op: "command", text: t });
    }

    function handle(line: string): void {
        let m;
        try {
            m = JSON.parse(line);
        } catch (e) {
            return;
        }
        switch (m.type) {
        case "status":
            paired = m.paired;
            connected = m.connected;
            deviceName = m.name;
            home = m.home;
            gateway = m.gateway;
            speak = m.speak;
            break;
        case "response":
            busy = false;
            lines = lines.concat([{ who: "pal", text: m.text, image: "" }]);
            mode = "command";            // the answer comes forward, focused
            break;
        case "image":
            lines = lines.concat([{ who: "pal", text: "", image: "file://" + m.path }]);
            mode = "command";
            break;
        case "alarm_ringing":
            alarm = m;
            mode = "command";
            break;
        case "alarm_stopped":
            if (alarm && alarm.alarm_id === m.alarm_id)
                alarm = null;
            break;
        case "found":
            found(m.home);
            break;
        case "result":
            if (m.op === "window" && !m.ok) {
                lines = lines.concat([{ who: "note", text: m.message, image: "" }]);
                mode = "command";
            }
            if (m.op === "command" && !m.ok) {
                busy = false;
                lines = lines.concat([{ who: "note", text: m.message, image: "" }]);
            }
            result(m.op, m.ok, m.message);
            break;
        }
    }

    // ---- colours: caelestia's scheme (Material You), live ----
    QtObject {
        id: c
        property color surface: "#141218"
        property color surfaceContainer: "#211f26"
        property color surfaceContainerHigh: "#2b2930"
        property color surfaceContainerHighest: "#36343b"
        property color fgSurface: "#e6e0e9"
        property color fgSurfaceVariant: "#cac4d0"
        property color outline: "#938f99"
        property color outlineVariant: "#49454f"
        property color primary: "#d0bcff"
        property color fgPrimary: "#381e72"
        property color primaryContainer: "#4f378b"
        property color fgPrimaryContainer: "#eaddff"
        property color secondaryContainer: "#4a4458"
        property color fgSecondaryContainer: "#e8def8"
        property color err: "#f2b8b5"          // the scheme's "error" (a property can't be called that here)
        property color scrim: "#000000"
    }

    FileView {
        path: Quickshell.env("HOME") + "/.local/state/caelestia/scheme.json"
        watchChanges: true
        onFileChanged: reload()
        onLoaded: {
            try {
                const cols = JSON.parse(text()).colours || {};
                for (const k of Object.keys(cols)) {
                    // QML reads "onX" as a signal handler, so the scheme's onSurface is fgSurface here
                    const key = k === "error" ? "err" : k.replace(/^on([A-Z])/, "fg$1");
                    if (c.hasOwnProperty(key))
                        c[key] = "#" + cols[k];
                }
            } catch (e) {}
        }
    }

    // ---- the link to PAL ----
    Process {
        id: bridge
        running: true
        command: ["python3", "-I", Quickshell.shellDir + "/pal-bridge.py"]
        stdinEnabled: true
        stdout: SplitParser {
            onRead: line => root.handle(line)
        }
        stderr: SplitParser {
            onRead: line => console.warn("pal-bridge:", line)
        }
        onExited: restart.start()
    }
    Timer {
        id: restart
        interval: 3000
        onTriggered: bridge.running = true
    }

    // ---- shortcuts ----
    GlobalShortcut {
        appid: "pal"
        name: "note"
        description: "PAL: add to the bucket list"
        onPressed: root.show(root.mode === "note" ? "" : "note")
    }
    GlobalShortcut {
        appid: "pal"
        name: "command"
        description: "PAL: tell PAL something"
        onPressed: root.show(root.mode === "command" ? "" : "command")
    }
    GlobalShortcut {
        appid: "pal"
        name: "window"
        description: "PAL: open the PAL window (chat, bucket list, notes…)"
        onPressed: root.openWindow()
    }
    IpcHandler {
        target: "pal"
        function window(): void { root.openWindow(); }
        function note(): void { root.show("note"); }
        function command(): void { root.show("command"); }
        function settings(): void { root.mode = "settings"; }
        function hide(): void { root.mode = ""; }
    }

    // ---- the overlay ----
    LazyLoader {
        active: root.mode !== ""

        PanelWindow {
            id: win
            screen: Quickshell.screens.find(s => s.name === Hyprland.focusedMonitor?.name) ?? Quickshell.screens[0]
            color: "transparent"
            WlrLayershell.namespace: "pal"
            WlrLayershell.layer: WlrLayer.Overlay
            WlrLayershell.keyboardFocus: WlrKeyboardFocus.Exclusive
            exclusionMode: ExclusionMode.Ignore
            anchors {
                top: true
                bottom: true
                left: true
                right: true
            }

            Rectangle {               // scrim: a click outside closes
                anchors.fill: parent
                color: Qt.rgba(0, 0, 0, 0.32)
                MouseArea {
                    anchors.fill: parent
                    onClicked: root.mode = ""
                }
            }

            Rectangle {
                id: card
                anchors.horizontalCenter: parent.horizontalCenter
                y: parent.height * 0.22
                width: Math.min(parent.width - 48, 640)
                height: Math.min(parent.height * 0.62, content.implicitHeight + 40)
                radius: 28
                color: c.surfaceContainer
                border.color: Qt.alpha(c.outlineVariant, 0.6)
                border.width: 1
                MouseArea { anchors.fill: parent }   // clicks on the card stay on the card

                Loader {
                    id: content
                    anchors.fill: parent
                    anchors.margins: 20
                    focus: true
                    sourceComponent: root.mode === "note" ? notePanel : root.mode === "command" ? commandPanel : settingsPanel
                }
            }

            Component {
                id: notePanel
                NotePanel { theme: c; app: root }
            }
            Component {
                id: commandPanel
                CommandPanel { theme: c; app: root }
            }
            Component {
                id: settingsPanel
                SettingsPanel { theme: c; app: root }
            }
        }
    }
}
