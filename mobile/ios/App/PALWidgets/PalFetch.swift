import Foundation

/// How the widgets reach PAL: the bases and token the app left in the shared
/// keychain item (PalShareStore), home first with a short timeout, then the
/// gateway — the same order as the app and the Android widgets. The last good
/// answer per widget is cached in the extension's own defaults so the widget
/// still has something to show offline.
enum PalFetch {
    enum Failure: String { case setup, auth, offline }

    static func get(_ path: String) async -> Result<Data, FetchError> {
        let (s, missing) = PalShareStore.loadChecked()
        if missing { return .failure(FetchError(kind: .setup)) }
        // Couldn't read the keychain right now: keep the last list (offline), not "set up".
        guard s.configured else { return .failure(FetchError(kind: .offline)) }
        var status = 0
        let bases: [(String, TimeInterval)] = [(s.home, 2.5), (s.gateway, 8)]
        for (i, (base, timeout)) in bases.enumerated() {
            if base.isEmpty || (i == 1 && base == s.home) { continue }
            guard let url = URL(string: base + path) else { continue }
            var r = URLRequest(url: url)
            r.timeoutInterval = timeout
            r.cachePolicy = .reloadIgnoringLocalCacheData
            r.setValue("Bearer " + s.token, forHTTPHeaderField: "Authorization")
            do {
                let (data, resp) = try await URLSession.shared.data(for: r)
                status = (resp as? HTTPURLResponse)?.statusCode ?? 0
                if status == 200 { return .success(data) }
                if status == 401 || status == 403 { break }
            } catch {
                status = 0
            }
        }
        return .failure(FetchError(kind: status == 401 || status == 403 ? .auth : .offline))
    }

    struct FetchError: Error { let kind: Failure }

    // ---- cache ----

    static func cache(_ key: String, _ data: Data) {
        UserDefaults.standard.set(data, forKey: key)
        UserDefaults.standard.set(Date(), forKey: key + "_at")
    }

    static func cached(_ key: String) -> (Data, Date)? {
        guard let d = UserDefaults.standard.data(forKey: key) else { return nil }
        return (d, (UserDefaults.standard.object(forKey: key + "_at") as? Date) ?? Date.distantPast)
    }
}
