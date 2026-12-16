import Foundation
import Security

/// Where the app leaves the home + gateway bases and the pairing token for its
/// share extension (the iPhone's "Bucket list" share sheet). One generic-password
/// item in a keychain access group both targets carry, so the token never sits
/// in a plain file. The group name (with the team prefix) comes from the
/// `PALKeychainGroup` key in each target's Info.plist.
struct PalShareStore {
    var home: String = ""
    var gateway: String = ""
    var token: String = ""

    var configured: Bool { !token.isEmpty && !(home.isEmpty && gateway.isEmpty) }

    private static let service = "sh.martinez.pal.share"
    private static let account = "pairing"

    private static var group: String? {
        let g = Bundle.main.object(forInfoDictionaryKey: "PALKeychainGroup") as? String
        return (g?.isEmpty == false && g?.contains("$(") == false) ? g : nil
    }

    private static func query() -> [String: Any] {
        var q: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ]
        if let g = group { q[kSecAttrAccessGroup as String] = g }
        return q
    }

    static func load() -> PalShareStore { loadChecked().store }

    /// The stored bases + token, and whether an empty result is real (`missing`:
    /// the app never set it up, or it was cleared) or a read that failed for now
    /// (e.g. the keychain isn't readable yet after a restart). The widgets keep
    /// their last list on a failed read instead of going blank.
    static func loadChecked() -> (store: PalShareStore, missing: Bool) {
        var q = query()
        q[kSecReturnData as String] = true
        q[kSecMatchLimit as String] = kSecMatchLimitOne
        var out: AnyObject?
        let st = SecItemCopyMatching(q as CFDictionary, &out)
        if st == errSecItemNotFound { return (PalShareStore(), true) }
        guard st == errSecSuccess,
              let data = out as? Data,
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: String]
        else { return (PalShareStore(), false) }
        let s = PalShareStore(home: obj["home"] ?? "", gateway: obj["gateway"] ?? "", token: obj["token"] ?? "")
        return (s, !s.configured)
    }

    @discardableResult
    func save() -> Bool {
        guard let data = try? JSONSerialization.data(withJSONObject: [
            "home": home, "gateway": gateway, "token": token,
        ]) else { return false }
        let q = PalShareStore.query()
        let attrs: [String: Any] = [
            kSecValueData as String: data,
            kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
        ]
        let st = SecItemUpdate(q as CFDictionary, attrs as CFDictionary)
        if st == errSecItemNotFound {
            var add = q
            for (k, v) in attrs { add[k] = v }
            return SecItemAdd(add as CFDictionary, nil) == errSecSuccess
        }
        return st == errSecSuccess
    }

    static func clear() {
        SecItemDelete(query() as CFDictionary)
    }
}
