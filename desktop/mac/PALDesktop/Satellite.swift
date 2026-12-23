import AppKit
import Foundation

/// One line of the command panel's conversation.
struct Line: Identifiable, Equatable {
    enum Who { case me, pal, note }
    let id = UUID()
    var who: Who
    var text: String
    var image: NSImage?
}

/// What reaches this Mac from PAL: replies, pictures, alarms. The PAL window
/// (WebUI, the satellite screen) holds the one connection; its messages come
/// here so the popups show them too. The window's page speaks the replies.
@MainActor
final class Satellite: ObservableObject {
    static let shared = Satellite()

    @Published var lines: [Line] = []
    @Published var busy = false               // waiting for PAL's answer
    @Published var connected = false
    @Published var alarm: (id: String, time: String, label: String)?

    /// Called whenever something arrives that the user should see (the app
    /// brings the command panel forward, unless the PAL window is in front).
    var onAttention: (() -> Void)?

    func start() {
        let web = WebUI.shared
        web.onOpen = { [weak self] up in Task { @MainActor in self?.connected = up } }
        web.onMessage = { [weak self] m in Task { @MainActor in self?.handle(m) } }
        web.reload()
    }

    func stop() {
        connected = false
    }

    func send(_ obj: [String: Any]) {
        WebUI.shared.send(obj)
    }

    private func handle(_ m: [String: Any]) {
        guard let type = m["type"] as? String else { return }
        switch type {
        case "response":
            let text = (m["text"] as? String) ?? ""
            guard !text.isEmpty else { return }
            let mine = busy
            busy = false
            lines.append(Line(who: .pal, text: text))
            if mine { onAttention?() }      // an answer to a popup question comes forward
        case "show_camera":
            if busy || !lines.isEmpty, let b64 = m["image"] as? String, let data = Data(base64Encoded: b64),
               let img = NSImage(data: data) {
                lines.append(Line(who: .pal, text: "", image: img))
            }
        case "alarm_ringing":
            alarm = ((m["alarm_id"] as? String) ?? "", (m["time"] as? String) ?? "", (m["label"] as? String) ?? "")
            onAttention?()
        case "alarm_stopped":
            if let id = m["alarm_id"] as? String, alarm?.id == id { alarm = nil }
        default:
            break
        }
    }

    // ---- actions ----

    func ask(_ text: String) {
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.isEmpty else { return }
        lines.append(Line(who: .me, text: t))
        busy = true
        Task {
            do {
                try await PAL.shared.command(t)
            } catch {
                await MainActor.run {
                    self.busy = false
                    self.lines.append(Line(who: .note, text: error.localizedDescription))
                }
            }
        }
    }

    func answerAlarm(snooze: Bool) {
        guard let a = alarm else { return }
        send(["type": "alarm_stop", "alarm_id": a.id, "action": snooze ? "snooze" : "stop"])
        alarm = nil
    }
}
