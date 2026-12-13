import UIKit
import UniformTypeIdentifiers
import AVFoundation
import ImageIO

/// Share sheet: "Bucket list" (with PAL's icon) in any app's share menu. Adds the
/// shared link, text, photos or videos to the bucket list without opening PAL —
/// the iPhone twin of Android's ShareActivity.
///
/// Flow: POST {base}/api/bucket {text, url, media} → the item; then each file is
/// sent to POST {base}/api/bucket/{id}/media (raw body + Content-Type). Base and
/// token come from PalShareStore (the app hands them over on every launch). Home
/// first (2 s /health probe, the same order the app uses), then the gateway.
final class ShareViewController: UIViewController, URLSessionTaskDelegate, UITextViewDelegate {

    private static let maxFiles = 10
    private static let maxText = 300

    private struct Media {
        let file: URL          // our own copy in the extension's tmp dir
        let mime: String
        let name: String
        var video: Bool { mime.hasPrefix("video/") }
        var size: Int64 {
            (try? FileManager.default.attributesOfItem(atPath: file.path)[.size] as? NSNumber)?.int64Value ?? -1
        }
    }

    private var media: [Media] = []
    private var link = ""
    private var sharedText = ""
    private var store = PalShareStore()

    // survives a retry so a failed upload doesn't create a second item
    private var createdId: String?
    private var uploadedCount = 0
    private var busy = false
    private var cancelled = false
    private var task: URLSessionTask?
    private lazy var session: URLSession = {
        let c = URLSessionConfiguration.default
        c.timeoutIntervalForRequest = 300
        c.timeoutIntervalForResource = 3600
        c.requestCachePolicy = .reloadIgnoringLocalCacheData
        return URLSession(configuration: c, delegate: self, delegateQueue: .main)
    }()
    private var progressPrefix = ""
    private var progressTotal: Int64 = 0

    // ---- views ----
    private let card = UIView()
    private let titleLabel = UILabel()
    private let thumbs = UIStackView()
    private let thumbsScroll = UIScrollView()
    private let linkBox = UIView()
    private let linkHost = UILabel()
    private let linkUrl = UILabel()
    private let longText = UILabel()
    private let note = UITextView()
    private let notePlaceholder = UILabel()
    private let errorLabel = UILabel()
    private let progressLabel = UILabel()
    private let progressBar = UIProgressView(progressViewStyle: .default)
    private let spinner = UIActivityIndicatorView(style: .medium)
    private let addButton = UIButton(type: .system)
    private let cancelButton = UIButton(type: .system)

    private let accent = UIColor(red: 0.95, green: 0.42, blue: 0.20, alpha: 1)

    override func viewDidLoad() {
        super.viewDidLoad()
        buildViews()
        store = PalShareStore.load()
        guard store.configured else { showNotPaired(); return }
        setBusy(true, label: "")
        spinner.startAnimating()
        readItems { [weak self] in
            guard let self = self else { return }
            self.spinner.stopAnimating()
            self.setBusy(false)
            if self.media.isEmpty && self.link.isEmpty && self.sharedText.isEmpty {
                self.showError("There is nothing here to add.")
                self.addButton.isEnabled = false
                self.note.isHidden = true
                self.notePlaceholder.isHidden = true
                return
            }
            self.render()
        }
    }

    override func viewWillDisappear(_ animated: Bool) {
        super.viewWillDisappear(animated)
        if isBeingDismissed || isMovingFromParent { cleanUp() }
    }

    // ---- what was shared ----------------------------------------------------------------------

    private func readItems(done: @escaping () -> Void) {
        let items = (extensionContext?.inputItems as? [NSExtensionItem]) ?? []
        let providers = items.flatMap { $0.attachments ?? [] }
        let titles = items.compactMap { $0.attributedContentText?.string ?? $0.attributedTitle?.string }
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }.filter { !$0.isEmpty }

        let group = DispatchGroup()
        var files = [Int: Media]()
        var urls = [String]()
        var texts = [String]()
        let lock = NSLock()

        for (i, p) in providers.enumerated() {
            if p.hasItemConformingToTypeIdentifier(UTType.movie.identifier) {
                group.enter()
                loadFile(p, type: .movie) { m in
                    if let m = m { lock.lock(); files[i] = m; lock.unlock() }
                    group.leave()
                }
            } else if p.hasItemConformingToTypeIdentifier(UTType.image.identifier) {
                group.enter()
                loadImage(p) { m in
                    if let m = m { lock.lock(); files[i] = m; lock.unlock() }
                    group.leave()
                }
            } else if p.hasItemConformingToTypeIdentifier(UTType.url.identifier) {
                group.enter()
                p.loadItem(forTypeIdentifier: UTType.url.identifier, options: nil) { item, _ in
                    var u: URL? = item as? URL
                    if u == nil, let d = item as? Data { u = URL(dataRepresentation: d, relativeTo: nil) }
                    if u == nil, let s = item as? String { u = URL(string: s) }
                    if let u = u, !u.isFileURL, let scheme = u.scheme?.lowercased(), scheme == "http" || scheme == "https" {
                        lock.lock(); urls.append(u.absoluteString); lock.unlock()
                    }
                    group.leave()
                }
            } else if p.hasItemConformingToTypeIdentifier(UTType.plainText.identifier) {
                group.enter()
                p.loadItem(forTypeIdentifier: UTType.plainText.identifier, options: nil) { item, _ in
                    var s = item as? String
                    if s == nil, let d = item as? Data { s = String(data: d, encoding: .utf8) }
                    if let s = s { lock.lock(); texts.append(s); lock.unlock() }
                    group.leave()
                }
            }
        }

        group.notify(queue: .main) {
            self.media = files.keys.sorted().compactMap { files[$0] }.prefix(Self.maxFiles).map { $0 }
            var text = texts.joined(separator: " ").trimmingCharacters(in: .whitespacesAndNewlines)
            if let u = urls.first {
                self.link = u
            } else if let r = Self.urlRange(in: text) {
                self.link = Self.trimUrl(String(text[r]))
                text.removeSubrange(r)
            }
            if !self.link.isEmpty {
                text = text.replacingOccurrences(of: self.link, with: " ")
            }
            self.sharedText = text.split(whereSeparator: { $0.isWhitespace }).joined(separator: " ")
            let subject = titles.first(where: { $0 != self.link }) ?? ""
            if !self.link.isEmpty || !self.media.isEmpty {
                self.note.text = Self.clip(!subject.isEmpty ? subject : self.sharedText)
            } else {
                self.note.text = Self.clip(!self.sharedText.isEmpty ? self.sharedText : subject)
            }
            self.notePlaceholder.isHidden = !self.note.text.isEmpty
            done()
        }
    }

    private func tmpDir() -> URL {
        let d = FileManager.default.temporaryDirectory.appendingPathComponent("pal-share", isDirectory: true)
        try? FileManager.default.createDirectory(at: d, withIntermediateDirectories: true)
        return d
    }

    /// Copy the provider's file into our tmp dir (the system deletes its copy when
    /// the callback returns).
    private func loadFile(_ p: NSItemProvider, type: UTType, done: @escaping (Media?) -> Void) {
        let ident = p.registeredTypeIdentifiers.first(where: { UTType($0)?.conforms(to: type) == true }) ?? type.identifier
        p.loadFileRepresentation(forTypeIdentifier: ident) { url, _ in
            guard let url = url else { done(nil); return }
            let ext = url.pathExtension.isEmpty ? (UTType(ident)?.preferredFilenameExtension ?? "bin") : url.pathExtension
            let dest = self.tmpDir().appendingPathComponent(UUID().uuidString + "." + ext)
            do {
                try FileManager.default.copyItem(at: url, to: dest)
            } catch { done(nil); return }
            let mime = UTType(filenameExtension: ext)?.preferredMIMEType
                ?? UTType(ident)?.preferredMIMEType
                ?? (type == .movie ? "video/mp4" : "image/jpeg")
            done(Media(file: dest, mime: mime, name: url.lastPathComponent))
        }
    }

    /// Photos: JPEG and PNG go as they are; anything else (HEIC from the camera,
    /// a picture handed over in memory) is re-encoded as JPEG here, since the
    /// server reads those two everywhere.
    private func loadImage(_ p: NSItemProvider, done: @escaping (Media?) -> Void) {
        loadFile(p, type: .image) { m in
            if let m = m {
                if m.mime == "image/jpeg" || m.mime == "image/png" || m.mime == "image/gif" { done(m); return }
                if let j = self.jpeg(fromFile: m.file, name: m.name) {
                    try? FileManager.default.removeItem(at: m.file)
                    done(j); return
                }
                done(m); return
            }
            // no file representation: an image object or raw data
            p.loadItem(forTypeIdentifier: UTType.image.identifier, options: nil) { item, _ in
                var data: Data?
                if let img = item as? UIImage { data = img.jpegData(compressionQuality: 0.9) }
                else if let d = item as? Data { data = UIImage(data: d)?.jpegData(compressionQuality: 0.9) }
                else if let u = item as? URL, let d = try? Data(contentsOf: u) { data = UIImage(data: d)?.jpegData(compressionQuality: 0.9) }
                guard let jpg = data else { done(nil); return }
                let dest = self.tmpDir().appendingPathComponent(UUID().uuidString + ".jpg")
                do { try jpg.write(to: dest) } catch { done(nil); return }
                done(Media(file: dest, mime: "image/jpeg", name: "photo.jpg"))
            }
        }
    }

    private func jpeg(fromFile url: URL, name: String) -> Media? {
        guard let src = CGImageSourceCreateWithURL(url as CFURL, nil) else { return nil }
        let dest = tmpDir().appendingPathComponent(UUID().uuidString + ".jpg")
        guard let out = CGImageDestinationCreateWithURL(dest as CFURL, UTType.jpeg.identifier as CFString, 1, nil)
        else { return nil }
        CGImageDestinationAddImageFromSource(out, src, 0, [kCGImageDestinationLossyCompressionQuality: 0.9] as CFDictionary)
        guard CGImageDestinationFinalize(out) else { return nil }
        let base = (name as NSString).deletingPathExtension
        return Media(file: dest, mime: "image/jpeg", name: (base.isEmpty ? "photo" : base) + ".jpg")
    }

    private static func urlRange(in s: String) -> Range<String.Index>? {
        s.range(of: "https?://[^\\s<>\"']+", options: [.regularExpression, .caseInsensitive])
    }

    private static func trimUrl(_ u: String) -> String {
        var s = u
        while let c = s.last, ".,;:!?)]}".contains(c) { s.removeLast() }
        return s
    }

    private static func clip(_ s: String) -> String {
        let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
        return t.count > maxText ? String(t.prefix(maxText)) : t
    }

    // ---- the sheet ------------------------------------------------------------------------------

    private func buildViews() {
        view.backgroundColor = UIColor.black.withAlphaComponent(0.35)
        let tap = UITapGestureRecognizer(target: self, action: #selector(scrimTapped(_:)))
        tap.cancelsTouchesInView = false
        view.addGestureRecognizer(tap)

        card.backgroundColor = .secondarySystemBackground
        card.layer.cornerRadius = 22
        card.layer.cornerCurve = .continuous
        card.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(card)

        titleLabel.text = "Add to the bucket list"
        titleLabel.font = .systemFont(ofSize: 19, weight: .semibold)
        titleLabel.numberOfLines = 0

        thumbs.axis = .horizontal
        thumbs.spacing = 8
        thumbs.translatesAutoresizingMaskIntoConstraints = false
        thumbsScroll.showsHorizontalScrollIndicator = false
        thumbsScroll.addSubview(thumbs)
        thumbsScroll.isHidden = true
        NSLayoutConstraint.activate([
            thumbs.leadingAnchor.constraint(equalTo: thumbsScroll.contentLayoutGuide.leadingAnchor),
            thumbs.trailingAnchor.constraint(equalTo: thumbsScroll.contentLayoutGuide.trailingAnchor),
            thumbs.topAnchor.constraint(equalTo: thumbsScroll.contentLayoutGuide.topAnchor),
            thumbs.bottomAnchor.constraint(equalTo: thumbsScroll.contentLayoutGuide.bottomAnchor),
            thumbs.heightAnchor.constraint(equalTo: thumbsScroll.frameLayoutGuide.heightAnchor),
        ])

        linkBox.backgroundColor = .tertiarySystemBackground
        linkBox.layer.cornerRadius = 12
        linkHost.font = .systemFont(ofSize: 15, weight: .semibold)
        linkUrl.font = .systemFont(ofSize: 12)
        linkUrl.textColor = .secondaryLabel
        linkUrl.lineBreakMode = .byTruncatingMiddle
        let linkStack = UIStackView(arrangedSubviews: [linkHost, linkUrl])
        linkStack.axis = .vertical
        linkStack.spacing = 2
        linkStack.translatesAutoresizingMaskIntoConstraints = false
        linkBox.addSubview(linkStack)
        NSLayoutConstraint.activate([
            linkStack.leadingAnchor.constraint(equalTo: linkBox.leadingAnchor, constant: 12),
            linkStack.trailingAnchor.constraint(equalTo: linkBox.trailingAnchor, constant: -12),
            linkStack.topAnchor.constraint(equalTo: linkBox.topAnchor, constant: 10),
            linkStack.bottomAnchor.constraint(equalTo: linkBox.bottomAnchor, constant: -10),
        ])
        linkBox.isHidden = true

        longText.font = .systemFont(ofSize: 14)
        longText.textColor = .secondaryLabel
        longText.numberOfLines = 6
        longText.isHidden = true

        note.font = .systemFont(ofSize: 16)
        note.backgroundColor = .tertiarySystemBackground
        note.layer.cornerRadius = 12
        note.textContainerInset = UIEdgeInsets(top: 10, left: 8, bottom: 10, right: 8)
        note.isScrollEnabled = true
        note.delegate = self
        note.heightAnchor.constraint(equalToConstant: 84).isActive = true
        notePlaceholder.text = "Add a note (optional)"
        notePlaceholder.font = .systemFont(ofSize: 16)
        notePlaceholder.textColor = .placeholderText
        notePlaceholder.translatesAutoresizingMaskIntoConstraints = false
        note.addSubview(notePlaceholder)
        NSLayoutConstraint.activate([
            notePlaceholder.leadingAnchor.constraint(equalTo: note.leadingAnchor, constant: 13),
            notePlaceholder.topAnchor.constraint(equalTo: note.topAnchor, constant: 10),
        ])

        errorLabel.font = .systemFont(ofSize: 14)
        errorLabel.textColor = .systemRed
        errorLabel.numberOfLines = 0
        errorLabel.isHidden = true

        progressLabel.font = .monospacedDigitSystemFont(ofSize: 13, weight: .regular)
        progressLabel.textColor = .secondaryLabel
        progressBar.progressTintColor = accent
        let progressStack = UIStackView(arrangedSubviews: [progressLabel, progressBar])
        progressStack.axis = .vertical
        progressStack.spacing = 6
        progressStack.isHidden = true
        progressStack.tag = 77

        cancelButton.setTitle("Cancel", for: .normal)
        cancelButton.titleLabel?.font = .systemFont(ofSize: 17)
        cancelButton.addTarget(self, action: #selector(cancelTapped), for: .touchUpInside)
        addButton.setTitle("Add to bucket list", for: .normal)
        addButton.titleLabel?.font = .systemFont(ofSize: 17, weight: .semibold)
        addButton.backgroundColor = accent
        addButton.setTitleColor(.white, for: .normal)
        addButton.setTitleColor(UIColor.white.withAlphaComponent(0.5), for: .disabled)
        addButton.layer.cornerRadius = 12
        addButton.contentEdgeInsets = UIEdgeInsets(top: 10, left: 18, bottom: 10, right: 18)
        addButton.addTarget(self, action: #selector(addTapped), for: .touchUpInside)
        let buttons = UIStackView(arrangedSubviews: [spinner, UIView(), cancelButton, addButton])
        buttons.axis = .horizontal
        buttons.spacing = 14
        buttons.alignment = .center

        let stack = UIStackView(arrangedSubviews: [titleLabel, thumbsScroll, linkBox, longText, note,
                                                   errorLabel, progressStack, buttons])
        stack.axis = .vertical
        stack.spacing = 14
        stack.translatesAutoresizingMaskIntoConstraints = false
        card.addSubview(stack)

        let cardBottom = card.bottomAnchor.constraint(equalTo: view.keyboardLayoutGuide.topAnchor, constant: -12)
        NSLayoutConstraint.activate([
            card.leadingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.leadingAnchor, constant: 12),
            card.trailingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.trailingAnchor, constant: -12),
            card.widthAnchor.constraint(lessThanOrEqualToConstant: 560),
            cardBottom,
            card.topAnchor.constraint(greaterThanOrEqualTo: view.safeAreaLayoutGuide.topAnchor, constant: 12),
            stack.leadingAnchor.constraint(equalTo: card.leadingAnchor, constant: 18),
            stack.trailingAnchor.constraint(equalTo: card.trailingAnchor, constant: -18),
            stack.topAnchor.constraint(equalTo: card.topAnchor, constant: 18),
            stack.bottomAnchor.constraint(equalTo: card.bottomAnchor, constant: -16),
        ])
    }

    private var progressStack: UIView? { card.viewWithTag(77) }

    private func render() {
        let videos = media.filter { $0.video }.count
        let photos = media.count - videos
        if !media.isEmpty {
            titleLabel.text = photos > 0 && videos > 0 ? "Add these to the bucket list"
                : videos > 0 ? (videos == 1 ? "Add this video" : "Add \(videos) videos")
                : (photos == 1 ? "Add this photo" : "Add \(photos) photos")
            showThumbs()
        } else if !link.isEmpty {
            titleLabel.text = "Add this link"
        }
        if !link.isEmpty {
            linkBox.isHidden = false
            linkHost.text = Self.host(link)
            linkUrl.text = link
        }
        if link.isEmpty && media.isEmpty && sharedText.count > Self.maxText {
            longText.isHidden = false
            longText.text = sharedText
        }
    }

    private static func host(_ url: String) -> String {
        guard let h = URL(string: url)?.host else { return url }
        return h.hasPrefix("www.") ? String(h.dropFirst(4)) : h
    }

    private func showThumbs() {
        thumbsScroll.isHidden = false
        let side: CGFloat = media.count == 1 ? 120 : 84
        thumbsScroll.heightAnchor.constraint(equalToConstant: side).isActive = true
        for m in media {
            let cell = UIImageView()
            cell.contentMode = .scaleAspectFill
            cell.clipsToBounds = true
            cell.layer.cornerRadius = 10
            cell.backgroundColor = .tertiarySystemBackground
            cell.translatesAutoresizingMaskIntoConstraints = false
            cell.widthAnchor.constraint(equalToConstant: side).isActive = true
            cell.heightAnchor.constraint(equalToConstant: side).isActive = true
            if m.video {
                let play = UIImageView(image: UIImage(systemName: "play.circle.fill"))
                play.tintColor = .white
                play.translatesAutoresizingMaskIntoConstraints = false
                cell.addSubview(play)
                NSLayoutConstraint.activate([
                    play.centerXAnchor.constraint(equalTo: cell.centerXAnchor),
                    play.centerYAnchor.constraint(equalTo: cell.centerYAnchor),
                    play.widthAnchor.constraint(equalToConstant: 30),
                    play.heightAnchor.constraint(equalToConstant: 30),
                ])
            }
            thumbs.addArrangedSubview(cell)
            DispatchQueue.global(qos: .userInitiated).async {
                let img = Self.thumb(m, side: side * UIScreen.main.scale)
                DispatchQueue.main.async { cell.image = img }
            }
        }
    }

    private static func thumb(_ m: Media, side: CGFloat) -> UIImage? {
        if m.video {
            let gen = AVAssetImageGenerator(asset: AVURLAsset(url: m.file))
            gen.appliesPreferredTrackTransform = true
            gen.maximumSize = CGSize(width: side, height: side)
            guard let cg = try? gen.copyCGImage(at: CMTime(seconds: 1, preferredTimescale: 600), actualTime: nil)
            else { return nil }
            return UIImage(cgImage: cg)
        }
        guard let src = CGImageSourceCreateWithURL(m.file as CFURL, nil) else { return nil }
        let opts: [CFString: Any] = [
            kCGImageSourceCreateThumbnailFromImageAlways: true,
            kCGImageSourceCreateThumbnailWithTransform: true,
            kCGImageSourceThumbnailMaxPixelSize: side,
        ]
        guard let cg = CGImageSourceCreateThumbnailAtIndex(src, 0, opts as CFDictionary) else { return nil }
        return UIImage(cgImage: cg)
    }

    private func showNotPaired() {
        titleLabel.text = "Open PAL and pair this phone first."
        note.isHidden = true
        notePlaceholder.isHidden = true
        addButton.setTitle("OK", for: .normal)
        addButton.removeTarget(self, action: #selector(addTapped), for: .touchUpInside)
        addButton.addTarget(self, action: #selector(cancelTapped), for: .touchUpInside)
        cancelButton.isHidden = true
    }

    private func showError(_ msg: String) {
        errorLabel.text = msg
        errorLabel.isHidden = msg.isEmpty
    }

    private func setBusy(_ b: Bool, label: String? = nil) {
        busy = b
        addButton.isEnabled = !b
        note.isEditable = !b
        progressStack?.isHidden = !(b && !media.isEmpty && label != "")
        if b, label == nil { addButton.setTitle("Adding…", for: .normal) }
    }

    func textViewDidChange(_ textView: UITextView) {
        notePlaceholder.isHidden = !textView.text.isEmpty
    }

    @objc private func scrimTapped(_ g: UITapGestureRecognizer) {
        if busy { return }
        if !card.frame.contains(g.location(in: view)) { cancelTapped() }
    }

    @objc private func cancelTapped() {
        cancelled = true
        task?.cancel()
        cleanUp()
        extensionContext?.cancelRequest(withError: NSError(domain: "PALShare", code: NSUserCancelledError))
    }

    private func finishDone() {
        cleanUp()
        titleLabel.text = "Added to your bucket list"
        progressStack?.isHidden = true
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.6) {
            self.extensionContext?.completeRequest(returningItems: nil)
        }
    }

    private func cleanUp() {
        try? FileManager.default.removeItem(at: tmpDir())
        session.invalidateAndCancel()
    }

    // ---- sending --------------------------------------------------------------------------------

    @objc private func addTapped() {
        if busy { return }
        view.endEditing(true)
        showError("")
        setBusy(true)
        let noteText = note.text.trimmingCharacters(in: .whitespacesAndNewlines)
        Task { @MainActor in
            let err = await self.send(noteText)
            if self.cancelled { return }
            if let err = err {
                self.setBusy(false)
                self.addButton.setTitle(self.createdId != nil ? "Try again" : "Add to bucket list", for: .normal)
                self.showError(err)
            } else {
                self.finishDone()
            }
        }
    }

    @MainActor
    private func send(_ noteText: String) async -> String? {
        let s = PalShareStore.load()
        if s.token.isEmpty { return "Open PAL and pair this phone first." }
        guard let base = await pickBase(s) else {
            return "Can't reach PAL right now. Check your connection and try again."
        }
        if createdId == nil {
            var text = noteText
            if text.isEmpty && link.isEmpty && media.isEmpty { text = Self.clip(sharedText) }
            var body: [String: Any] = ["text": text, "media": media.count]
            if !link.isEmpty { body["url"] = link }
            var req = request(base + "/api/bucket", token: s.token)
            req.httpMethod = "POST"
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            req.httpBody = try? JSONSerialization.data(withJSONObject: body)
            req.timeoutInterval = 30
            do {
                let (data, resp) = try await session.data(for: req)
                let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
                if code != 200 && code != 201 { return Self.errorText(code, data) }
                guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                      let id = obj["id"] as? String else { return "PAL sent back something unexpected." }
                createdId = id
            } catch {
                return cancelled ? nil : "Couldn't reach PAL (\((error as NSError).localizedDescription))."
            }
        }
        while uploadedCount < media.count {
            if cancelled { return nil }
            let m = media[uploadedCount]
            let n = uploadedCount + 1
            progressPrefix = media.count == 1
                ? (m.video ? "Uploading the video…" : "Uploading the photo…")
                : "Uploading \(n) of \(media.count)…"
            progressTotal = m.size
            progressStack?.isHidden = false
            showBytes(0)
            if let err = await upload(base: base, token: s.token, item: createdId!, m) { return err }
            uploadedCount = n
        }
        return nil
    }

    private func request(_ url: String, token: String) -> URLRequest {
        var r = URLRequest(url: URL(string: url)!)
        r.setValue("Bearer " + token, forHTTPHeaderField: "Authorization")
        return r
    }

    /// Home when its /health answers within 2 s, else the gateway.
    private func pickBase(_ s: PalShareStore) async -> String? {
        if !s.home.isEmpty, let u = URL(string: s.home + "/health") {
            var r = URLRequest(url: u)
            r.timeoutInterval = 2
            r.cachePolicy = .reloadIgnoringLocalCacheData
            if let (_, resp) = try? await URLSession.shared.data(for: r),
               (resp as? HTTPURLResponse)?.statusCode == 200 {
                return s.home
            }
        }
        if !s.gateway.isEmpty { return s.gateway }
        return s.home.isEmpty ? nil : s.home
    }

    private func upload(base: String, token: String, item: String, _ m: Media) async -> String? {
        var req = request(base + "/api/bucket/\(item)/media", token: token)
        req.httpMethod = "POST"
        req.setValue(m.mime, forHTTPHeaderField: "Content-Type")
        let fname = String(m.name.map { c -> Character in
            c.isASCII && (c.isLetter || c.isNumber || "._ -".contains(c)) ? c : "_"
        }.prefix(120))
        if !fname.isEmpty { req.setValue(fname, forHTTPHeaderField: "X-Filename") }
        req.timeoutInterval = 300
        return await withCheckedContinuation { (cont: CheckedContinuation<String?, Never>) in
            let t = session.uploadTask(with: req, fromFile: m.file) { data, resp, error in
                if let error = error {
                    cont.resume(returning: self.cancelled ? nil
                        : "The upload stopped (\((error as NSError).localizedDescription)). Try again.")
                    return
                }
                let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
                if (200..<300).contains(code) { cont.resume(returning: nil); return }
                if code == 413 {
                    let e = Self.errorBody(data ?? Data())
                    cont.resume(returning: (m.video ? "That video" : "That photo") + " is too big to send"
                        + (e.isEmpty ? "." : ": " + e))
                    return
                }
                if code == 415 { cont.resume(returning: "PAL can only keep photos and videos."); return }
                cont.resume(returning: Self.errorText(code, data ?? Data()))
            }
            task = t
            t.resume()
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didSendBodyData bytesSent: Int64,
                    totalBytesSent: Int64, totalBytesExpectedToSend: Int64) {
        showBytes(totalBytesSent)
    }

    private func showBytes(_ done: Int64) {
        if progressTotal > 0 {
            progressBar.progress = Float(min(done, progressTotal)) / Float(progressTotal)
            progressLabel.text = progressPrefix + "  " + Self.mb(done) + " / " + Self.mb(progressTotal)
        } else {
            progressLabel.text = progressPrefix + "  " + Self.mb(done)
        }
    }

    private static func mb(_ b: Int64) -> String {
        if b < 1024 * 1024 { return "\(max(1, b / 1024)) KB" }
        return String(format: "%.1f MB", Double(b) / (1024 * 1024))
    }

    private static func errorBody(_ data: Data) -> String {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return "" }
        return (obj["error"] as? String) ?? ""
    }

    private static func errorText(_ code: Int, _ data: Data) -> String {
        let e = errorBody(data)
        if !e.isEmpty { return e }
        switch code {
        case 401: return "PAL didn't recognise this phone. Open PAL and pair it again."
        case 403: return "This device isn't allowed to change the bucket list."
        case 404: return "This PAL doesn't have a bucket list yet. Update PAL and try again."
        default: return "PAL couldn't add it (error \(code))."
        }
    }
}
