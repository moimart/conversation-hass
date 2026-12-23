import AppKit
import WebKit

/// The PAL window: the phone app's satellite screen (orb, chat, bucket list,
/// voice notes, activity log, voice), bundled in the app (Resources/Web, built
/// from mobile/www) and served over palapp:// so it's a secure context (mic).
///
/// It is loaded at launch and stays loaded with its window hidden, because it
/// holds this Mac's one connection to PAL: replies, pictures and alarms reach
/// the popups through it (HALWs listener → "pal" message handler), and its
/// own audio speaks PAL's answers.
final class WebUI: NSObject, WKScriptMessageHandler, WKUIDelegate, WKNavigationDelegate, WKURLSchemeHandler {
    static let shared = WebUI()

    private(set) var window: NSWindow!
    private(set) var web: WKWebView!
    var onMessage: (([String: Any]) -> Void)?
    var onOpen: ((Bool) -> Void)?

    private let root: URL? = Bundle.main.resourceURL?.appendingPathComponent("Web", isDirectory: true)

    func load() {
        let store = Store.shared
        let cfg = WKWebViewConfiguration()
        cfg.setURLSchemeHandler(self, forURLScheme: "palapp")
        cfg.mediaTypesRequiringUserActionForPlayback = []
        if #available(macOS 14.0, *) {
            cfg.preferences.inactiveSchedulingPolicy = .none     // keep the socket + audio alive while hidden
        }
        let uc = cfg.userContentController
        uc.add(self, name: "pal")
        // Hand the page this Mac's pairing before the app boots (Capacitor's web
        // Preferences = localStorage "CapacitorStorage.<key>"), and tap the socket.
        let home = store.home, gw = store.gateway
        let config: [String: Any] = ["serverBaseUrl": home,
                                     "wsUrl": home.replacingOccurrences(of: "http", with: "ws", options: .anchored) + "/ws/ui",
                                     "gatewayBaseUrl": gw, "serverName": "PAL"]
        let cfgJSON = String(data: try! JSONSerialization.data(withJSONObject: config), encoding: .utf8)!
        let tokJSON = String(data: try! JSONSerialization.data(withJSONObject: [store.token]), encoding: .utf8)!
        let boot = """
        try {
          localStorage.setItem("CapacitorStorage.hal.config.v1", JSON.stringify(\(cfgJSON)));
          localStorage.setItem("CapacitorStorage.hal.device.token", \(tokJSON)[0]);
        } catch (e) {}
        (function tap() {
          if (window.HALWs && window.HALWs.listen) {
            window.HALWs.listen({
              onAny: (m) => window.webkit.messageHandlers.pal.postMessage({ kind: "msg", m: m }),
              onOpen: () => window.webkit.messageHandlers.pal.postMessage({ kind: "open" }),
            });
            window.webkit.messageHandlers.pal.postMessage({ kind: "open" });
          } else { setTimeout(tap, 300); }
        })();
        """
        uc.addUserScript(WKUserScript(source: boot, injectionTime: .atDocumentStart, forMainFrameOnly: true))

        web = WKWebView(frame: NSRect(x: 0, y: 0, width: 1100, height: 720), configuration: cfg)
        web.uiDelegate = self
        web.navigationDelegate = self
        web.setValue(false, forKey: "drawsBackground")
        if #available(macOS 13.3, *) { web.isInspectable = true }

        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1100, height: 720),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
                          backing: .buffered, defer: false)
        window.title = "PAL"
        window.titlebarAppearsTransparent = true
        window.isReleasedWhenClosed = false
        window.contentView = web
        window.setFrameAutosaveName("PALMainWindow")
        if !window.setFrameUsingName("PALMainWindow") { window.center() }
        web.load(URLRequest(url: URL(string: "palapp://app/index.html")!))
    }

    func reload() {
        if web == nil { load() } else { web.removeFromSuperview(); web = nil; window = nil; load() }
    }

    func show() {
        if window == nil { load() }
        NSApp.activate(ignoringOtherApps: true)
        window.makeKeyAndOrderFront(nil)
    }

    /// Send a JSON message on the page's socket (e.g. an alarm's Stop).
    func send(_ obj: [String: Any]) {
        guard let d = try? JSONSerialization.data(withJSONObject: obj), let s = String(data: d, encoding: .utf8) else { return }
        web?.evaluateJavaScript("window.HALWs && window.HALWs.send(\(s))")
    }

    // MARK: page → app

    func userContentController(_ c: WKUserContentController, didReceive message: WKScriptMessage) {
        guard let body = message.body as? [String: Any] else { return }
        if body["kind"] as? String == "open" { onOpen?(true) }
        if body["kind"] as? String == "msg", let m = body["m"] as? [String: Any] { onMessage?(m) }
    }

    // The mic (voice commands, voice notes): the app asks macOS once; the page may use it.
    func webView(_ webView: WKWebView, requestMediaCapturePermissionFor origin: WKSecurityOrigin,
                 initiatedByFrame frame: WKFrameInfo, type: WKMediaCaptureType,
                 decisionHandler: @escaping (WKPermissionDecision) -> Void) {
        decisionHandler(type == .camera ? .prompt : .grant)
    }

    // Links out of the app (web pages in the chat, bucket links) open in the browser.
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        if let u = action.request.url, let s = u.scheme, s == "http" || s == "https",
           action.navigationType == .linkActivated || action.targetFrame == nil {
            NSWorkspace.shared.open(u)
            decisionHandler(.cancel)
            return
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, createWebViewWith c: WKWebViewConfiguration, for action: WKNavigationAction,
                 windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let u = action.request.url { NSWorkspace.shared.open(u) }
        return nil
    }

    // Downloads the page starts (bucket list files): save to Downloads.
    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        let p = NSOpenPanel()
        p.allowsMultipleSelection = parameters.allowsMultipleSelection
        p.begin { completionHandler($0 == .OK ? p.urls : nil) }
    }

    // MARK: palapp:// — the bundled web app

    func webView(_ webView: WKWebView, start task: WKURLSchemeTask) {
        guard let url = task.request.url, let root else { task.didFailWithError(URLError(.badURL)); return }
        var path = url.path
        if path.isEmpty || path == "/" { path = "/index.html" }
        let file = root.appendingPathComponent(String(path.dropFirst())).standardizedFileURL
        guard file.path.hasPrefix(root.standardizedFileURL.path), let data = try? Data(contentsOf: file) else {
            task.didReceive(HTTPURLResponse(url: url, statusCode: 404, httpVersion: "HTTP/1.1", headerFields: [:])!)
            task.didFinish()
            return
        }
        let mime: String
        switch file.pathExtension.lowercased() {
        case "html": mime = "text/html"
        case "js", "mjs": mime = "text/javascript"
        case "css": mime = "text/css"
        case "json": mime = "application/json"
        case "svg": mime = "image/svg+xml"
        case "png": mime = "image/png"
        case "jpg", "jpeg": mime = "image/jpeg"
        case "woff2": mime = "font/woff2"
        case "woff": mime = "font/woff"
        case "ttf": mime = "font/ttf"
        case "mp4": mime = "video/mp4"
        case "webm": mime = "video/webm"
        case "wav": mime = "audio/wav"
        default: mime = "application/octet-stream"
        }
        task.didReceive(HTTPURLResponse(url: url, statusCode: 200, httpVersion: "HTTP/1.1",
                                        headerFields: ["Content-Type": mime, "Content-Length": "\(data.count)"])!)
        task.didReceive(data)
        task.didFinish()
    }

    func webView(_ webView: WKWebView, stop task: WKURLSchemeTask) {}
}
