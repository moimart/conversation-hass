import Foundation
import Capacitor
import UIKit

/// iOS side of "PalApps" (src/overlay/apps.ts): is the Home Assistant app
/// installed, and bring it up. Android asks by package name; here any
/// `io.homeassistant…` name maps to Home Assistant's URL scheme, which
/// Info.plist lists under LSApplicationQueriesSchemes so canOpenURL may ask.
@objc(PalAppsPlugin)
public class PalAppsPlugin: CAPPlugin, CAPBridgedPlugin {
    public let identifier = "PalAppsPlugin"
    public let jsName = "PalApps"
    public let pluginMethods: [CAPPluginMethod] = [
        CAPPluginMethod(name: "isInstalled", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "openApp", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "deviceModel", returnType: CAPPluginReturnPromise),
    ]

    /// The hardware model ("iPhone19,4" = iPhone Duo); the simulator reports
    /// the model it simulates.
    @objc func deviceModel(_ call: CAPPluginCall) {
        if let sim = ProcessInfo.processInfo.environment["SIMULATOR_MODEL_IDENTIFIER"] {
            call.resolve(["model": sim]); return
        }
        var info = utsname()
        uname(&info)
        let model = withUnsafeBytes(of: &info.machine) { raw in
            String(decoding: raw.prefix(while: { $0 != 0 }), as: UTF8.self)
        }
        call.resolve(["model": model])
    }

    private func url(for package: String) -> URL? {
        package.hasPrefix("io.homeassistant") ? URL(string: "homeassistant://navigate/") : nil
    }

    @objc func isInstalled(_ call: CAPPluginCall) {
        let pkg = call.getString("packageName") ?? ""
        DispatchQueue.main.async {
            let ok = self.url(for: pkg).map { UIApplication.shared.canOpenURL($0) } ?? false
            call.resolve(["installed": ok])
        }
    }

    @objc func openApp(_ call: CAPPluginCall) {
        guard let u = url(for: call.getString("packageName") ?? "") else {
            call.reject("unknown app"); return
        }
        DispatchQueue.main.async {
            UIApplication.shared.open(u) { ok in ok ? call.resolve() : call.reject("could not open") }
        }
    }
}
