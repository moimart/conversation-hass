import AVFoundation
import AppKit
import Foundation
import Network

/// PAL's HTTP API as this satellite uses it: pairing, commands, the bucket list,
/// the spoken reply. Home first (2 s), then the gateway, like the phone apps.
enum PALError: LocalizedError {
    case notPaired, http(Int, String), bad(String)
    var errorDescription: String? {
        switch self {
        case .notPaired: return "This Mac isn't paired with PAL yet."
        case .http(let c, let m): return m.isEmpty ? "PAL answered \(c)." : m
        case .bad(let m): return m
        }
    }
}

struct Attachment: Identifiable, Equatable {
    let id = UUID()
    var data: Data
    var name: String
    var mime: String
    var preview: NSImage?
}

final class PAL {
    static let shared = PAL()
    private let store = Store.shared
    private var activeBase: String?

    private func trimmed(_ s: String) -> String {
        var v = s.trimmingCharacters(in: .whitespaces)
        while v.hasSuffix("/") { v.removeLast() }
        return v
    }

    /// The reachable base: home when /health answers within 2 s, else the gateway.
    func base() async -> String? {
        let home = trimmed(store.home), gw = trimmed(store.gateway)
        if !home.isEmpty, let u = URL(string: home + "/health") {
            var r = URLRequest(url: u, timeoutInterval: 2)
            r.cachePolicy = .reloadIgnoringLocalCacheData
            if let (_, resp) = try? await URLSession.shared.data(for: r),
               (resp as? HTTPURLResponse)?.statusCode == 200 {
                activeBase = home
                return home
            }
        }
        activeBase = gw.isEmpty ? (home.isEmpty ? nil : home) : gw
        return activeBase
    }

    var lastBase: String? { activeBase }

    private func request(_ method: String, _ path: String, json: Any? = nil, body: Data? = nil,
                         headers: [String: String] = [:], auth: Bool = true, timeout: TimeInterval = 30,
                         base fixed: String? = nil) async throws -> (Data, Int) {
        var chosen = fixed
        if chosen == nil { chosen = await base() }
        guard let b = chosen, let url = URL(string: b + path) else { throw PALError.notPaired }
        var r = URLRequest(url: url, timeoutInterval: timeout)
        r.httpMethod = method
        if auth { r.setValue("Bearer " + store.token, forHTTPHeaderField: "Authorization") }
        if let json {
            r.httpBody = try JSONSerialization.data(withJSONObject: json)
            r.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        if let body { r.httpBody = body }
        for (k, v) in headers { r.setValue(v, forHTTPHeaderField: k) }
        let (data, resp) = try await URLSession.shared.data(for: r)
        let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
        if !(200..<300).contains(code) {
            let msg = (try? JSONSerialization.jsonObject(with: data) as? [String: Any])?["error"] as? String
            throw PALError.http(code, msg ?? "")
        }
        return (data, code)
    }

    // ---- pairing ----

    /// Ask PAL to show a pairing code on the hub (and the phones).
    func requestCode(home: String) async throws {
        _ = try await request("POST", "/api/pair/request", json: [:], auth: false, timeout: 8, base: trimmed(home))
    }

    func redeem(home: String, code: String) async throws {
        let (data, _) = try await request("POST", "/api/pair/redeem",
                                          json: ["code": code, "device_name": store.deviceName],
                                          auth: false, timeout: 10, base: trimmed(home))
        guard let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              let token = obj["token"] as? String else { throw PALError.bad("PAL didn't send a token.") }
        await MainActor.run {
            store.home = trimmed(home)
            store.gateway = (obj["gateway_url"] as? String) ?? ""
            store.setToken(token)
        }
    }

    func unpair() {
        store.setToken("")
    }

    // ---- commands ----

    /// Send a typed command. The reply comes back over the satellite socket
    /// (text, pictures, the spoken reply), like the phone apps.
    func command(_ text: String) async throws {
        _ = try await request("POST", "/api/command", json: ["text": text], timeout: 15)
    }

    // ---- bucket list ----

    /// Create the item (text and a link, if the text has one) and upload every
    /// attachment to it. Returns the item's title.
    func addToBucket(text: String, attachments: [Attachment]) async throws -> String {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        var body: [String: Any] = ["text": trimmed]
        if !attachments.isEmpty { body["media"] = attachments.count }
        let (data, _) = try await request("POST", "/api/bucket", json: body, timeout: 30)
        guard let item = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              let id = item["id"] as? String else { throw PALError.bad("PAL didn't create the item.") }
        for a in attachments {
            let name = a.name.addingPercentEncoding(withAllowedCharacters: .alphanumerics) ?? "file"
            _ = try await request("POST", "/api/bucket/\(id)/media", body: a.data,
                                  headers: ["Content-Type": a.mime, "X-Filename": name], timeout: 600)
        }
        return (item["title"] as? String) ?? trimmed
    }

    // ---- the spoken reply ----

    private var player: AVAudioPlayer?

    func playTTS(path: String) async {
        guard store.speakReplies,
              let (data, _) = try? await request("GET", path.hasPrefix("/") ? path : "/" + path,
                                                 timeout: 20, base: activeBase) else { return }
        await MainActor.run {
            player = try? AVAudioPlayer(data: data)
            player?.play()
        }
    }

    func stopAudio() {
        player?.stop()
    }
}

/// Finds PAL on the LAN (_pal._tcp), to prefill the address when pairing.
final class Discovery {
    private var browser: NWBrowser?

    func find(_ done: @escaping (String) -> Void) {
        let b = NWBrowser(for: .bonjourWithTXTRecord(type: "_pal._tcp", domain: nil), using: .tcp)
        browser = b
        b.browseResultsChangedHandler = { [weak self] results, _ in
            guard let r = results.first else { return }
            let conn = NWConnection(to: r.endpoint, using: .tcp)
            conn.stateUpdateHandler = { st in
                if case .ready = st, let ep = conn.currentPath?.remoteEndpoint,
                   case let .hostPort(host, port) = ep {
                    var h = "\(host)"
                    if let pct = h.firstIndex(of: "%") { h = String(h[..<pct]) }
                    if h.contains(":") { h = "[\(h)]" }
                    DispatchQueue.main.async { done("http://\(h):\(port)") }
                    conn.cancel()
                    self?.browser?.cancel()
                }
            }
            conn.start(queue: .main)
        }
        b.start(queue: .main)
        DispatchQueue.main.asyncAfter(deadline: .now() + 6) { [weak self] in self?.browser?.cancel() }
    }
}
