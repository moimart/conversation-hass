import AppKit
import SwiftUI
import UniformTypeIdentifiers

/// A floating panel above every window and Space; it takes the keyboard so you
/// can type at once, and Esc closes it.
final class FloatingPanel: NSPanel {
    init<V: View>(title: String, size: NSSize, @ViewBuilder content: () -> V) {
        super.init(contentRect: NSRect(origin: .zero, size: size),
                   styleMask: [.titled, .closable, .fullSizeContentView, .resizable],
                   backing: .buffered, defer: false)
        self.title = title
        titleVisibility = .hidden
        titlebarAppearsTransparent = true
        isMovableByWindowBackground = true
        level = .floating
        collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        isReleasedWhenClosed = false
        hidesOnDeactivate = false
        standardWindowButton(.miniaturizeButton)?.isHidden = true
        standardWindowButton(.zoomButton)?.isHidden = true
        let host = NSHostingView(rootView: content())
        contentView = host
        minSize = NSSize(width: 380, height: 220)
    }

    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { true }

    override func cancelOperation(_ sender: Any?) { close() }

    /// Bring it to the front with the keyboard, centred a little above the middle
    /// of the screen the pointer is on.
    func present() {
        if !isVisible {
            let screen = NSScreen.screens.first { NSMouseInRect(NSEvent.mouseLocation, $0.frame, false) } ?? NSScreen.main
            if let f = screen?.visibleFrame {
                setFrameOrigin(NSPoint(x: f.midX - frame.width / 2, y: f.midY - frame.height / 2 + f.height * 0.12))
            }
        }
        NSApp.activate(ignoringOtherApps: true)
        makeKeyAndOrderFront(nil)
    }
}

// MARK: - Bucket note

/// Turns pasted / dropped things into attachments.
enum Pasteboard {
    static func attachments(from pb: NSPasteboard) -> [Attachment] {
        var out: [Attachment] = []
        if let urls = pb.readObjects(forClasses: [NSURL.self], options: [.urlReadingFileURLsOnly: true]) as? [URL] {
            for u in urls { if let a = file(u) { out.append(a) } }
            if !out.isEmpty { return out }
        }
        if let img = NSImage(pasteboard: pb), let png = img.pngData() {
            out.append(Attachment(data: png, name: "Pasted image.png", mime: "image/png", preview: img))
        }
        return out
    }

    static func file(_ u: URL) -> Attachment? {
        guard let data = try? Data(contentsOf: u) else { return nil }
        let type = UTType(filenameExtension: u.pathExtension)
        let mime = type?.preferredMIMEType ?? "application/octet-stream"
        let preview = (type?.conforms(to: .image) ?? false) ? NSImage(data: data) : nil
        return Attachment(data: data, name: u.lastPathComponent, mime: mime, preview: preview)
    }
}

extension NSImage {
    func pngData() -> Data? {
        guard let tiff = tiffRepresentation, let rep = NSBitmapImageRep(data: tiff) else { return nil }
        return rep.representation(using: .png, properties: [:])
    }
}

/// A text view whose ⌘V takes pictures and files as attachments (text pastes
/// as text), and that sends on ⌘↩.
struct NoteEditor: NSViewRepresentable {
    @Binding var text: String
    var onAttach: ([Attachment]) -> Void
    var onSend: () -> Void

    final class TV: NSTextView {
        var onAttach: (([Attachment]) -> Void)?
        var onSend: (() -> Void)?
        override func paste(_ sender: Any?) {
            // Files (copied in Finder) and pictures become attachments; text is text.
            let pb = NSPasteboard.general
            let hasFiles = pb.availableType(from: [.fileURL]) != nil
            let hasText = pb.string(forType: .string) != nil
            if hasFiles || !hasText {
                let atts = Pasteboard.attachments(from: pb)
                if !atts.isEmpty { onAttach?(atts); return }
            }
            pasteAsPlainText(sender)
        }
        override func keyDown(with e: NSEvent) {
            if e.keyCode == 36, e.modifierFlags.contains(.command) { onSend?(); return }
            super.keyDown(with: e)
        }
    }

    func makeNSView(context: Context) -> NSScrollView {
        let scroll = TV.scrollableTextView()
        let tv = TV(frame: .zero)
        tv.isRichText = false
        tv.allowsUndo = true
        tv.font = .systemFont(ofSize: 15)
        tv.textContainerInset = NSSize(width: 6, height: 8)
        tv.delegate = context.coordinator
        tv.onAttach = onAttach
        tv.onSend = onSend
        tv.isAutomaticQuoteSubstitutionEnabled = false
        tv.autoresizingMask = [.width]
        scroll.documentView = tv
        scroll.drawsBackground = false
        tv.drawsBackground = false
        DispatchQueue.main.async { tv.window?.makeFirstResponder(tv) }
        return scroll
    }

    func updateNSView(_ v: NSScrollView, context: Context) {
        guard let tv = v.documentView as? TV else { return }
        if tv.string != text { tv.string = text }
        tv.onAttach = onAttach
        tv.onSend = onSend
    }

    func makeCoordinator() -> Coordinator { Coordinator(self) }

    final class Coordinator: NSObject, NSTextViewDelegate {
        var parent: NoteEditor
        init(_ p: NoteEditor) { parent = p }
        func textDidChange(_ n: Notification) {
            if let tv = n.object as? NSTextView { parent.text = tv.string }
        }
    }
}

final class NoteModel: ObservableObject {
    @Published var text = ""
    @Published var attachments: [Attachment] = []
    @Published var sending = false
    @Published var message: String?
    @Published var error = false
}

struct NoteView: View {
    @ObservedObject var m: NoteModel
    var close: () -> Void
    @State private var dropping = false

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Image(systemName: "list.star").foregroundStyle(.tint)
                Text("Add to the bucket list").font(.headline)
                Spacer()
                Text("Paste or drop pictures and files").font(.caption).foregroundStyle(.secondary)
            }
            NoteEditor(text: $m.text, onAttach: { m.attachments += $0 }, onSend: send)
                .frame(minHeight: 90)
                .padding(6)
                .background(RoundedRectangle(cornerRadius: 10).fill(Color(nsColor: .textBackgroundColor).opacity(0.6)))
                .overlay(RoundedRectangle(cornerRadius: 10).stroke(dropping ? Color.accentColor : .clear, lineWidth: 2))
            if !m.attachments.isEmpty {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 8) {
                        ForEach(m.attachments) { a in chip(a) }
                    }
                }
            }
            HStack {
                Button { pickFiles() } label: { Label("Attach…", systemImage: "paperclip") }
                if let msg = m.message {
                    Text(msg).font(.callout).foregroundStyle(m.error ? .red : .secondary).lineLimit(2)
                }
                Spacer()
                Button("Cancel", action: close).keyboardShortcut(.cancelAction)
                Button(action: send) {
                    if m.sending { ProgressView().controlSize(.small) } else { Text("Add") }
                }
                .keyboardShortcut(.return, modifiers: .command)
                .buttonStyle(.borderedProminent)
                .disabled(m.sending || (m.text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && m.attachments.isEmpty))
            }
        }
        .padding(16)
        .onDrop(of: [.fileURL, .image], isTargeted: $dropping) { providers in
            for p in providers {
                if p.canLoadObject(ofClass: URL.self) {
                    _ = p.loadObject(ofClass: URL.self) { u, _ in
                        if let u, let a = Pasteboard.file(u) { DispatchQueue.main.async { m.attachments.append(a) } }
                    }
                } else if p.canLoadObject(ofClass: NSImage.self) {
                    _ = p.loadObject(ofClass: NSImage.self) { img, _ in
                        if let img = img as? NSImage, let png = img.pngData() {
                            DispatchQueue.main.async {
                                m.attachments.append(Attachment(data: png, name: "Image.png", mime: "image/png", preview: img))
                            }
                        }
                    }
                }
            }
            return true
        }
    }

    private func chip(_ a: Attachment) -> some View {
        HStack(spacing: 6) {
            if let img = a.preview {
                Image(nsImage: img).resizable().scaledToFill().frame(width: 34, height: 34).clipShape(RoundedRectangle(cornerRadius: 6))
            } else {
                Image(systemName: "doc").frame(width: 34, height: 34)
            }
            Text(a.name).lineLimit(1).frame(maxWidth: 140, alignment: .leading)
            Button { m.attachments.removeAll { $0.id == a.id } } label: { Image(systemName: "xmark.circle.fill") }
                .buttonStyle(.plain).foregroundStyle(.secondary)
        }
        .padding(6)
        .background(Capsule().fill(Color.secondary.opacity(0.15)))
    }

    private func pickFiles() {
        let p = NSOpenPanel()
        p.allowsMultipleSelection = true
        p.canChooseDirectories = false
        if p.runModal() == .OK {
            m.attachments += p.urls.compactMap { Pasteboard.file($0) }
        }
    }

    private func send() {
        guard !m.sending else { return }
        let text = m.text, atts = m.attachments
        guard !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || !atts.isEmpty else { return }
        m.sending = true
        m.message = atts.isEmpty ? "Adding…" : "Adding and uploading \(atts.count)…"
        m.error = false
        Task {
            do {
                let title = try await PAL.shared.addToBucket(text: text, attachments: atts)
                await MainActor.run {
                    m.sending = false
                    m.text = ""
                    m.attachments = []
                    m.message = title.isEmpty ? "Added." : "Added: \(title)"
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.9) { close(); m.message = nil }
                }
            } catch {
                await MainActor.run {
                    m.sending = false
                    m.error = true
                    m.message = error.localizedDescription
                }
            }
        }
    }
}

// MARK: - Command

struct CommandView: View {
    @ObservedObject var sat: Satellite
    @State private var text = ""
    @FocusState private var focused: Bool

    var body: some View {
        VStack(spacing: 10) {
            if let a = sat.alarm {
                VStack(spacing: 8) {
                    Text(a.time).font(.system(size: 44, weight: .light))
                    Text(a.label.isEmpty ? "Alarm" : a.label).foregroundStyle(.secondary)
                    HStack {
                        Button("Snooze 9 min") { sat.answerAlarm(snooze: true) }
                        Button("Stop") { sat.answerAlarm(snooze: false) }
                            .buttonStyle(.borderedProminent).keyboardShortcut(.defaultAction)
                    }
                }
                .frame(maxWidth: .infinity)
                .padding(14)
                .background(RoundedRectangle(cornerRadius: 12).fill(Color.accentColor.opacity(0.15)))
            }
            ScrollViewReader { proxy in
                ScrollView {
                    VStack(alignment: .leading, spacing: 10) {
                        if sat.lines.isEmpty {
                            Text("Ask PAL anything. The answer shows here and PAL says it.")
                                .foregroundStyle(.secondary).frame(maxWidth: .infinity).padding(.top, 20)
                        }
                        ForEach(sat.lines) { l in bubble(l).id(l.id) }
                        if sat.busy {
                            HStack(spacing: 6) { ProgressView().controlSize(.small); Text("PAL is thinking…").foregroundStyle(.secondary) }
                        }
                    }
                    .padding(.horizontal, 4)
                }
                .onChange(of: sat.lines) { _, l in
                    if let last = l.last { withAnimation { proxy.scrollTo(last.id, anchor: .bottom) } }
                }
            }
            HStack {
                Image(systemName: "sparkles").foregroundStyle(.tint)
                TextField("Tell PAL…", text: $text)
                    .textFieldStyle(.plain)
                    .font(.system(size: 17))
                    .focused($focused)
                    .onSubmit { sat.ask(text); text = "" }
                if !sat.connected {
                    Image(systemName: "wifi.exclamationmark").foregroundStyle(.secondary).help("Not connected to PAL")
                }
            }
            .padding(10)
            .background(RoundedRectangle(cornerRadius: 10).fill(Color(nsColor: .textBackgroundColor).opacity(0.6)))
        }
        .padding(16)
        .onAppear { focused = true }
    }

    @ViewBuilder private func bubble(_ l: Line) -> some View {
        HStack {
            if l.who == .me { Spacer(minLength: 40) }
            VStack(alignment: .leading, spacing: 6) {
                if let img = l.image {
                    Image(nsImage: img).resizable().scaledToFit().frame(maxHeight: 260).clipShape(RoundedRectangle(cornerRadius: 8))
                }
                if !l.text.isEmpty {
                    Text(l.text).textSelection(.enabled)
                        .foregroundStyle(l.who == .note ? Color.red : Color.primary)
                }
            }
            .padding(10)
            .background(RoundedRectangle(cornerRadius: 12).fill(l.who == .me ? Color.accentColor.opacity(0.22) : Color.secondary.opacity(0.13)))
            if l.who != .me { Spacer(minLength: 40) }
        }
    }
}
