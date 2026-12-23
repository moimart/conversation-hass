import Foundation
import Security

/// Where PAL is and who we are: the home + gateway bases and the device name in
/// UserDefaults, the pairing token in the Keychain.
final class Store: ObservableObject {
    static let shared = Store()

    @Published var home: String { didSet { d.set(home, forKey: "home") } }
    @Published var gateway: String { didSet { d.set(gateway, forKey: "gateway") } }
    @Published var deviceName: String { didSet { d.set(deviceName, forKey: "deviceName") } }
    @Published var speakReplies: Bool { didSet { d.set(speakReplies, forKey: "speakReplies") } }
    @Published var noteHotKey: HotKey { didSet { save(noteHotKey, "noteHotKey") } }
    @Published var commandHotKey: HotKey { didSet { save(commandHotKey, "commandHotKey") } }
    @Published private(set) var token: String

    private let d = UserDefaults.standard

    private init() {
        home = d.string(forKey: "home") ?? ""
        gateway = d.string(forKey: "gateway") ?? ""
        deviceName = d.string(forKey: "deviceName") ?? (Host.current().localizedName ?? "Mac")
        speakReplies = d.object(forKey: "speakReplies") as? Bool ?? true
        noteHotKey = Store.load("noteHotKey") ?? HotKey.defaultNote
        commandHotKey = Store.load("commandHotKey") ?? HotKey.defaultCommand
        token = Keychain.read() ?? ""
    }

    var paired: Bool { !token.isEmpty && !(home.isEmpty && gateway.isEmpty) }

    func setToken(_ t: String) {
        token = t
        if t.isEmpty { Keychain.delete() } else { Keychain.write(t) }
    }

    private func save(_ k: HotKey, _ key: String) {
        if let data = try? JSONEncoder().encode(k) { d.set(data, forKey: key) }
    }

    private static func load(_ key: String) -> HotKey? {
        guard let data = UserDefaults.standard.data(forKey: key) else { return nil }
        return try? JSONDecoder().decode(HotKey.self, from: data)
    }
}

enum Keychain {
    private static let service = "sh.martinez.pal.desktop"
    private static let account = "pairing-token"

    private static var base: [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: service,
         kSecAttrAccount as String: account]
    }

    static func read() -> String? {
        var q = base
        q[kSecReturnData as String] = true
        q[kSecMatchLimit as String] = kSecMatchLimitOne
        var out: AnyObject?
        guard SecItemCopyMatching(q as CFDictionary, &out) == errSecSuccess,
              let data = out as? Data else { return nil }
        return String(data: data, encoding: .utf8)
    }

    static func write(_ value: String) {
        let data = Data(value.utf8)
        let st = SecItemUpdate(base as CFDictionary, [kSecValueData as String: data] as CFDictionary)
        if st == errSecItemNotFound {
            var add = base
            add[kSecValueData as String] = data
            add[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
            SecItemAdd(add as CFDictionary, nil)
        }
    }

    static func delete() { SecItemDelete(base as CFDictionary) }
}
