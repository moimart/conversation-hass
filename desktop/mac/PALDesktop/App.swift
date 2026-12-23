import AppKit
import SwiftUI

@main
struct PALDesktopApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) var delegate

    var body: some Scene {
        MenuBarExtra("PAL", systemImage: "circle.hexagongrid.circle") {
            MenuContent(app: delegate)
        }
        Settings {
            SettingsView(app: delegate)
        }
    }
}

struct MenuContent: View {
    let app: AppDelegate
    @ObservedObject var store = Store.shared
    @ObservedObject var sat = Satellite.shared

    var body: some View {
        if store.paired {
            Button("Add to the bucket list  \(store.noteHotKey.label)") { app.showNote() }
            Button("Tell PAL…  \(store.commandHotKey.label)") { app.showCommand() }
            Divider()
            Text(sat.connected ? "Connected to PAL" : "Not connected")
        } else {
            Text("Not paired with PAL")
        }
        SettingsLink { Text("Settings…") }
        Divider()
        Button("Quit PAL") { NSApp.terminate(nil) }
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    let noteModel = NoteModel()
    private var notePanel: FloatingPanel?
    private var commandPanel: FloatingPanel?

    func applicationDidFinishLaunching(_ n: Notification) {
        bindHotKeys()
        Satellite.shared.onAttention = { [weak self] in self?.showCommand() }
        if Store.shared.paired {
            Satellite.shared.start()
        } else {
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) { self.openSettings() }
        }
    }

    func bindHotKeys() {
        let s = Store.shared
        HotKeys.shared.bind(1, s.noteHotKey) { [weak self] in self?.showNote() }
        HotKeys.shared.bind(2, s.commandHotKey) { [weak self] in self?.showCommand() }
    }

    func showNote() {
        guard Store.shared.paired else { openSettings(); return }
        if notePanel == nil {
            notePanel = FloatingPanel(title: "Bucket list", size: NSSize(width: 520, height: 300)) {
                NoteView(m: noteModel) { [weak self] in self?.notePanel?.close() }
            }
        }
        notePanel?.present()
    }

    func showCommand() {
        guard Store.shared.paired else { openSettings(); return }
        if commandPanel == nil {
            commandPanel = FloatingPanel(title: "PAL", size: NSSize(width: 560, height: 440)) {
                CommandView(sat: Satellite.shared)
            }
        }
        commandPanel?.present()
    }

    func openSettings() {
        NSApp.activate(ignoringOtherApps: true)
        if #available(macOS 14, *) {
            NSApp.sendAction(Selector(("showSettingsWindow:")), to: nil, from: nil)
        }
    }
}

// MARK: - Settings

struct SettingsView: View {
    let app: AppDelegate
    @ObservedObject var store = Store.shared
    @ObservedObject var sat = Satellite.shared
    @State private var address = ""
    @State private var code = ""
    @State private var status = ""
    @State private var working = false
    @State private var discovery = Discovery()

    var body: some View {
        Form {
            Section("PAL") {
                if store.paired {
                    LabeledContent("Paired as", value: store.deviceName)
                    LabeledContent("Home", value: store.home)
                    if !store.gateway.isEmpty { LabeledContent("Away", value: store.gateway) }
                    LabeledContent("Connection", value: sat.connected ? "Connected" : "Not connected")
                    Button("Unpair this Mac", role: .destructive) {
                        Satellite.shared.stop()
                        PAL.shared.unpair()
                    }
                } else {
                    TextField("Name for this Mac", text: $store.deviceName)
                    HStack {
                        TextField("PAL address, e.g. http://192.168.1.20:8765", text: $address)
                        Button("Find") { discovery.find { address = $0 } }
                    }
                    HStack {
                        Button("Show a code on PAL") { showCode() }.disabled(address.isEmpty || working)
                        TextField("6-digit code", text: $code).frame(width: 110)
                        Button("Pair") { pair() }.disabled(code.count < 6 || address.isEmpty || working)
                            .buttonStyle(.borderedProminent)
                    }
                    if !status.isEmpty { Text(status).font(.callout).foregroundStyle(.secondary) }
                }
            }
            Section("Shortcuts") {
                ShortcutRow(title: "Add to the bucket list", key: $store.noteHotKey) { app.bindHotKeys() }
                ShortcutRow(title: "Tell PAL", key: $store.commandHotKey) { app.bindHotKeys() }
            }
            Section("Replies") {
                Toggle("Say PAL's answers out loud", isOn: $store.speakReplies)
            }
        }
        .formStyle(.grouped)
        .frame(width: 520)
        .padding(.vertical, 8)
        .onAppear {
            address = store.home
            if address.isEmpty { discovery.find { if address.isEmpty { address = $0 } } }
        }
    }

    private func showCode() {
        working = true
        status = "Asking PAL…"
        Task {
            do {
                try await PAL.shared.requestCode(home: address)
                status = "Type the code PAL shows on the hub (or on your phone)."
            } catch {
                status = error.localizedDescription
            }
            working = false
        }
    }

    private func pair() {
        working = true
        status = "Pairing…"
        Task {
            do {
                try await PAL.shared.redeem(home: address, code: code.filter(\.isNumber))
                status = "Paired."
                code = ""
                Satellite.shared.start()
            } catch {
                status = "That didn't work: \(error.localizedDescription)"
            }
            working = false
        }
    }
}

/// Click, then press the new shortcut (needs ⌘, ⌥ or ⌃). Esc cancels.
struct ShortcutRow: View {
    let title: String
    @Binding var key: HotKey
    var changed: () -> Void
    @State private var recording = false
    @State private var monitor: Any?

    var body: some View {
        LabeledContent(title) {
            Button(recording ? "Press the shortcut…" : key.label) { recording ? stop() : start() }
                .frame(minWidth: 150)
        }
    }

    private func start() {
        recording = true
        monitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { e in
            if e.keyCode == 53 { stop(); return nil }          // Esc
            if let k = HotKey(event: e) {
                key = k
                changed()
                stop()
                return nil
            }
            return e
        }
    }

    private func stop() {
        recording = false
        if let m = monitor { NSEvent.removeMonitor(m) }
        monitor = nil
    }
}
