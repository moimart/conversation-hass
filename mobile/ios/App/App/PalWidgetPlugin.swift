import Foundation
import Capacitor
import WidgetKit
import UIKit

/// Widget taps arrive as `palapp://open/<view>` (AppDelegate hands them here,
/// also on a cold launch before the bridge exists).
enum PalLaunch {
    static var pending = ""
    static let note = Notification.Name("PalLaunchAction")

    /// True when the URL was ours.
    static func handle(_ url: URL) -> Bool {
        guard url.scheme == "palapp", url.host == "open" else { return false }
        let view = url.path.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        guard ["notes", "bucket"].contains(view) else { return true }
        pending = view
        NotificationCenter.default.post(name: note, object: nil)
        return true
    }
}

/// iOS side of the "PalWidget" bridge (src/platform/widget.ts). `configure`
/// keeps the bases and token in the shared keychain item (PalShareStore) that
/// the share extension and the home-screen widgets (PALWidgets: voice notes,
/// bucket list) read; `refresh` asks WidgetKit to redraw them, as does the app
/// going to the background. Widget taps come back as "launchAction".
@objc(PalWidgetPlugin)
public class PalWidgetPlugin: CAPPlugin, CAPBridgedPlugin {
    public let identifier = "PalWidgetPlugin"
    public let jsName = "PalWidget"
    public let pluginMethods: [CAPPluginMethod] = [
        CAPPluginMethod(name: "configure", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "clear", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "refresh", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "takeLaunchAction", returnType: CAPPluginReturnPromise),
    ]

    public override func load() {
        NotificationCenter.default.addObserver(self, selector: #selector(launched),
                                               name: PalLaunch.note, object: nil)
        NotificationCenter.default.addObserver(self, selector: #selector(background),
                                               name: UIApplication.didEnterBackgroundNotification, object: nil)
    }

    @objc private func launched() {
        let a = PalLaunch.pending
        guard !a.isEmpty else { return }
        PalLaunch.pending = ""
        notifyListeners("launchAction", data: ["action": a])
    }

    @objc private func background() { reload() }

    private func reload() {
        if #available(iOS 14.0, *) { WidgetCenter.shared.reloadAllTimelines() }
    }

    @objc func configure(_ call: CAPPluginCall) {
        let s = PalShareStore(
            home: trim(call.getString("home")),
            gateway: trim(call.getString("gateway")),
            token: call.getString("token") ?? "")
        let old = PalShareStore.load()
        if s.token.isEmpty {
            PalShareStore.clear()
        } else {
            s.save()
        }
        if old.token != s.token || old.home != s.home || old.gateway != s.gateway { reload() }
        call.resolve()
    }

    @objc func clear(_ call: CAPPluginCall) {
        PalShareStore.clear()
        reload()
        call.resolve()
    }

    @objc func refresh(_ call: CAPPluginCall) {
        reload()
        call.resolve()
    }

    @objc func takeLaunchAction(_ call: CAPPluginCall) {
        let a = PalLaunch.pending
        PalLaunch.pending = ""
        call.resolve(["action": a])
    }

    private func trim(_ s: String?) -> String {
        var v = (s ?? "").trimmingCharacters(in: .whitespaces)
        while v.hasSuffix("/") { v.removeLast() }
        return v
    }
}
