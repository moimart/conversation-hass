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

/// The satellite socket (/ws/ui?token=): PAL's replies, pictures, announcements
/// and alarms for this Mac. Reconnects by itself.
@MainActor
final class Satellite: ObservableObject {
    static let shared = Satellite()

    @Published var lines: [Line] = []
    @Published var busy = false               // waiting for PAL's answer
    @Published var connected = false
    @Published var alarm: (id: String, time: String, label: String)?

    /// Called whenever something arrives that the user should see (the app
    /// brings the command panel forward).
    var onAttention: (() -> Void)?

    private var task: URLSessionWebSocketTask?
    private var pinger: Timer?
    private var retry: TimeInterval = 2

    func start() {
        stop()
        Task { await connect() }
    }

    func stop() {
        pinger?.invalidate()
        task?.cancel(with: .goingAway, reason: nil)
        task = nil
        connected = false
    }

    private func connect() async {
        let store = Store.shared
        guard store.paired, let base = await PAL.shared.base() else { return }
        var ws = base.replacingOccurrences(of: "https://", with: "wss://")
            .replacingOccurrences(of: "http://", with: "ws://")
        ws += "/ws/ui?token=" + (store.token.addingPercentEncoding(withAllowedCharacters: .alphanumerics) ?? "")
        guard let url = URL(string: ws) else { return }
        let t = URLSession.shared.webSocketTask(with: url)
        task = t
        t.resume()
        connected = true
        retry = 2
        pinger = Timer.scheduledTimer(withTimeInterval: 20, repeats: true) { [weak self] _ in
            Task { @MainActor in self?.send(["type": "ping"]) }
        }
        receive(t)
    }

    private func receive(_ t: URLSessionWebSocketTask) {
        t.receive { [weak self] result in
            Task { @MainActor in
                guard let self, self.task === t else { return }
                switch result {
                case .success(let m):
                    if case .string(let s) = m { self.handle(s) }
                    self.receive(t)
                case .failure:
                    self.connected = false
                    self.pinger?.invalidate()
                    let wait = self.retry
                    self.retry = min(self.retry * 2, 60)
                    DispatchQueue.main.asyncAfter(deadline: .now() + wait) { [weak self] in
                        guard let self, self.task === t else { return }
                        Task { await self.connect() }
                    }
                }
            }
        }
    }

    func send(_ obj: [String: Any]) {
        guard let t = task, let d = try? JSONSerialization.data(withJSONObject: obj),
              let s = String(data: d, encoding: .utf8) else { return }
        t.send(.string(s)) { _ in }
    }

    private func handle(_ s: String) {
        guard let d = s.data(using: .utf8),
              let m = try? JSONSerialization.jsonObject(with: d) as? [String: Any],
              let type = m["type"] as? String else { return }
        switch type {
        case "response":
            let text = (m["text"] as? String) ?? ""
            guard !text.isEmpty else { return }
            busy = false
            lines.append(Line(who: .pal, text: text))
            onAttention?()
        case "tts_play":
            if let url = m["url"] as? String {
                Task { await PAL.shared.playTTS(path: url) }
            }
        case "show_camera":
            if let b64 = m["image"] as? String, let data = Data(base64Encoded: b64), let img = NSImage(data: data) {
                lines.append(Line(who: .pal, text: "", image: img))
                onAttention?()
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
        if task == nil || !connected { start() }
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
        PAL.shared.stopAudio()
        alarm = nil
    }
}
