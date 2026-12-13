import Foundation
import Capacitor

/// iOS side of the "PalWidget" bridge (src/platform/widget.ts). Android uses it
/// for the notes home-screen widget; on the iPhone there is no widget yet, but
/// the share extension needs the same hand-over: the bases and the token, which
/// `configure` keeps in the shared keychain item (PalShareStore). `refresh` and
/// `takeLaunchAction` are no-ops here.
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

    @objc func configure(_ call: CAPPluginCall) {
        let s = PalShareStore(
            home: trim(call.getString("home")),
            gateway: trim(call.getString("gateway")),
            token: call.getString("token") ?? "")
        if s.token.isEmpty {
            PalShareStore.clear()
        } else {
            s.save()
        }
        call.resolve()
    }

    @objc func clear(_ call: CAPPluginCall) {
        PalShareStore.clear()
        call.resolve()
    }

    @objc func refresh(_ call: CAPPluginCall) { call.resolve() }

    @objc func takeLaunchAction(_ call: CAPPluginCall) { call.resolve(["action": ""]) }

    private func trim(_ s: String?) -> String {
        var v = (s ?? "").trimmingCharacters(in: .whitespaces)
        while v.hasSuffix("/") { v.removeLast() }
        return v
    }
}
