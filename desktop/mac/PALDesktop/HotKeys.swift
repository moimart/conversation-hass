import AppKit
import Carbon.HIToolbox

/// A global shortcut (Carbon RegisterEventHotKey: no Accessibility permission).
struct HotKey: Codable, Equatable {
    var keyCode: UInt32
    var modifiers: UInt32       // Carbon modifier flags (cmdKey, optionKey, …)
    var label: String           // what it looks like, e.g. "⌥⌘B"

    static let defaultNote = HotKey(keyCode: UInt32(kVK_ANSI_B), modifiers: UInt32(optionKey | cmdKey), label: "⌥⌘B")
    static let defaultCommand = HotKey(keyCode: UInt32(kVK_ANSI_P), modifiers: UInt32(optionKey | cmdKey), label: "⌥⌘P")

    /// From a key-down event (the shortcut recorder). Needs at least one of ⌘ ⌥ ⌃.
    init?(event: NSEvent) {
        let f = event.modifierFlags.intersection(.deviceIndependentFlagsMask)
        guard f.contains(.command) || f.contains(.option) || f.contains(.control) else { return nil }
        var m: UInt32 = 0
        var s = ""
        if f.contains(.control) { m |= UInt32(controlKey); s += "⌃" }
        if f.contains(.option) { m |= UInt32(optionKey); s += "⌥" }
        if f.contains(.shift) { m |= UInt32(shiftKey); s += "⇧" }
        if f.contains(.command) { m |= UInt32(cmdKey); s += "⌘" }
        let key = (event.charactersIgnoringModifiers ?? "").uppercased()
        switch Int(event.keyCode) {
        case kVK_Space: s += "Space"
        case kVK_Return: s += "↩"
        default: s += key.isEmpty ? "#\(event.keyCode)" : key
        }
        self.init(keyCode: UInt32(event.keyCode), modifiers: m, label: s)
    }

    init(keyCode: UInt32, modifiers: UInt32, label: String) {
        self.keyCode = keyCode
        self.modifiers = modifiers
        self.label = label
    }
}

final class HotKeys {
    static let shared = HotKeys()
    private var refs: [UInt32: EventHotKeyRef] = [:]
    private var actions: [UInt32: () -> Void] = [:]
    private var handler: EventHandlerRef?

    private init() {
        var spec = EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed))
        InstallEventHandler(GetApplicationEventTarget(), { _, event, _ -> OSStatus in
            var id = EventHotKeyID()
            GetEventParameter(event, EventParamName(kEventParamDirectObject), EventParamType(typeEventHotKeyID),
                              nil, MemoryLayout<EventHotKeyID>.size, nil, &id)
            DispatchQueue.main.async { HotKeys.shared.actions[id.id]?() }
            return noErr
        }, 1, &spec, nil, &handler)
    }

    /// (Re)binds slot `id` to `key`. Returns false if macOS refused it (taken).
    @discardableResult
    func bind(_ id: UInt32, _ key: HotKey, action: @escaping () -> Void) -> Bool {
        if let old = refs[id] { UnregisterEventHotKey(old); refs[id] = nil }
        actions[id] = action
        var ref: EventHotKeyRef?
        let hkID = EventHotKeyID(signature: OSType(0x5041_4C21), id: id)   // "PAL!"
        let st = RegisterEventHotKey(key.keyCode, key.modifiers, hkID, GetApplicationEventTarget(), 0, &ref)
        if st == noErr, let ref { refs[id] = ref; return true }
        return false
    }
}
