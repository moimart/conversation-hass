import WidgetKit
import SwiftUI
import AppIntents

// Home-screen widgets: the latest voice notes and what's open on the bucket
// list — the iPhone twins of Android's NotesWidgetProvider / BucketWidgetProvider.
// Tapping opens the app on that view (palapp://open/notes|bucket); the round
// button refreshes. They refresh about every 30 min and whenever the app
// changes its connection or goes to the background.

@main
struct PALWidgets: WidgetBundle {
    var body: some Widget {
        BucketWidget()
        NotesWidget()
    }
}

let palAccent = Color(red: 0.95, green: 0.42, blue: 0.20)

struct RefreshIntent: AppIntent {
    static var title: LocalizedStringResource = "Refresh"
    static var isDiscoverable = false
    func perform() async throws -> some IntentResult { .result() }
}

// ---- shared model ----------------------------------------------------------------

struct Row: Hashable {
    let title: String
    let meta: String
}

struct PalEntry: TimelineEntry {
    let date: Date
    let rows: [Row]
    let count: Int            // open items (bucket) / notes shown
    let error: PalFetch.Failure?
    let haveData: Bool
    let placeholder: Bool
}

protocol Source {
    static var key: String { get }
    static var path: String { get }
    static func rows(_ data: Data) -> (rows: [Row], count: Int)?
    static var sample: [Row] { get }
}

struct PalProvider<S: Source>: TimelineProvider {
    func placeholder(in context: Context) -> PalEntry {
        PalEntry(date: Date(), rows: S.sample, count: S.sample.count, error: nil, haveData: true, placeholder: true)
    }

    func getSnapshot(in context: Context, completion: @escaping (PalEntry) -> Void) {
        if context.isPreview { completion(placeholder(in: context)); return }
        Task { completion(await load()) }
    }

    func getTimeline(in context: Context, completion: @escaping (Timeline<PalEntry>) -> Void) {
        Task {
            let e = await load()
            // A failed refresh tries again in 5 min instead of leaving stale/empty for 30.
            let next: TimeInterval = e.error == nil ? 30 * 60 : 5 * 60
            completion(Timeline(entries: [e], policy: .after(Date().addingTimeInterval(next))))
        }
    }

    private func load() async -> PalEntry {
        switch await PalFetch.get(S.path) {
        case .success(let data):
            if let r = S.rows(data) {
                PalFetch.cache(S.key, data)
                return PalEntry(date: Date(), rows: r.rows, count: r.count, error: nil, haveData: true, placeholder: false)
            }
            return fromCache(.offline)
        case .failure(let e):
            return fromCache(e.kind)
        }
    }

    private func fromCache(_ err: PalFetch.Failure) -> PalEntry {
        if err != .setup, err != .auth, let (d, _) = PalFetch.cached(S.key), let r = S.rows(d) {
            return PalEntry(date: Date(), rows: r.rows, count: r.count, error: err, haveData: true, placeholder: false)
        }
        return PalEntry(date: Date(), rows: [], count: 0, error: err, haveData: false, placeholder: false)
    }
}

// ---- the look ----------------------------------------------------------------------

struct PalWidgetView: View {
    @Environment(\.widgetFamily) var family
    let entry: PalEntry
    let title: String
    let icon: String
    let view: String
    let empty: String
    let status: String

    var maxRows: Int {
        switch family {
        case .systemSmall: return 1
        case .systemMedium: return 2
        default: return 5
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: family == .systemSmall ? 6 : 8) {
            HStack(spacing: 6) {
                Image(systemName: icon).foregroundStyle(palAccent).font(.system(size: 14, weight: .semibold))
                Text(title).font(.system(size: 15, weight: .semibold)).lineLimit(1)
                Spacer(minLength: 4)
                if family != .systemSmall, !status.isEmpty {
                    Text(status).font(.system(size: 12)).foregroundStyle(.secondary).lineLimit(1)
                }
                Button(intent: RefreshIntent()) {
                    Image(systemName: "arrow.clockwise")
                        .font(.system(size: 12, weight: .semibold))
                        .frame(width: 26, height: 26)
                        .background(Circle().fill(palAccent.opacity(0.18)))
                }
                .buttonStyle(.plain)
                .foregroundStyle(palAccent)
            }
            if entry.rows.isEmpty {
                Spacer(minLength: 0)
                Text(emptyText)
                    .font(.system(size: 13))
                    .foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, alignment: family == .systemSmall ? .leading : .center)
                    .multilineTextAlignment(family == .systemSmall ? .leading : .center)
                Spacer(minLength: 0)
            } else {
                ForEach(Array(entry.rows.prefix(maxRows)), id: \.self) { r in
                    VStack(alignment: .leading, spacing: 2) {
                        Text(r.title)
                            .font(.system(size: 14))
                            .lineLimit(family == .systemLarge ? 2 : (family == .systemSmall ? 3 : 1))
                        if !r.meta.isEmpty {
                            Text(r.meta).font(.system(size: 11)).foregroundStyle(.secondary).lineLimit(1)
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, family == .systemSmall ? 0 : 10)
                    .padding(.vertical, family == .systemSmall ? 0 : 7)
                    .background(family == .systemSmall ? nil
                                : RoundedRectangle(cornerRadius: 12, style: .continuous).fill(.fill.tertiary))
                }
                if family == .systemSmall, !status.isEmpty {
                    Spacer(minLength: 0)
                    Text(status).font(.system(size: 11)).foregroundStyle(.secondary)
                }
                Spacer(minLength: 0)
            }
        }
        .redacted(reason: entry.placeholder ? .placeholder : [])
        .containerBackground(for: .widget) { Color(uiColor: .systemBackground) }
        .widgetURL(URL(string: "palapp://open/" + view))
    }

    var emptyText: String {
        switch entry.error {
        case .setup: return "Open PAL once to connect this widget"
        case .auth: return "This phone isn't paired with PAL any more"
        case .offline where !entry.haveData: return "Can't reach PAL right now"
        default: return entry.haveData ? empty : "Loading…"
        }
    }
}

func statusLine(_ e: PalEntry, ok: String) -> String {
    if !e.haveData { return "" }
    switch e.error {
    case .offline: return "Offline"
    case .auth: return "Not paired"
    default: return ok
    }
}

// ---- bucket list -------------------------------------------------------------------

enum BucketSource: Source {
    static let key = "bucket"
    static let path = "/api/bucket"
    static let sample = [
        Row(title: "See the northern lights in Tromsø", meta: "Travel · Soon"),
        Row(title: "Learn to make fresh pasta", meta: "At home"),
        Row(title: "Take the kids to the planetarium", meta: "Days out"),
    ]

    static func rows(_ data: Data) -> (rows: [Row], count: Int)? {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let items = obj["items"] as? [[String: Any]] else { return nil }
        let open = items.filter { ($0["status"] as? String) == "open" }
        let rows = open.prefix(5).map { it -> Row in
            var title = ((it["title"] as? String) ?? "").trimmingCharacters(in: .whitespaces)
            if title.isEmpty { title = ((it["text"] as? String) ?? "").trimmingCharacters(in: .whitespaces) }
            var meta: [String] = []
            let cat = ((it["category"] as? String) ?? "").trimmingCharacters(in: .whitespaces)
            meta.append(cat.isEmpty ? "New" : cat)
            switch it["priority"] as? Int {
            case 1: meta.append("Soon")
            case 3: meta.append("Someday")
            default: break
            }
            if (it["private"] as? Bool) == true { meta.append("Only you") }
            let att = (it["attachments"] as? [[String: Any]]) ?? []
            let kinds = att.map { ($0["kind"] as? String) ?? "" }
            let photos = kinds.filter { $0 == "image" }.count
            let videos = kinds.filter { $0 == "video" }.count
            if kinds.count > photos + videos { meta.append("Link") }
            if photos > 0 { meta.append(photos == 1 ? "Photo" : "\(photos) photos") }
            if videos > 0 { meta.append(videos == 1 ? "Video" : "\(videos) videos") }
            return Row(title: title.isEmpty ? "(untitled)" : title, meta: meta.joined(separator: " · "))
        }
        return (Array(rows), open.count)
    }
}

struct BucketWidget: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: "PALBucket", provider: PalProvider<BucketSource>()) { e in
            PalWidgetView(entry: e, title: "Bucket list", icon: "list.bullet", view: "bucket",
                          empty: "Nothing on the bucket list yet. Share a link or photo to PAL, or just tell PAL.",
                          status: statusLine(e, ok: e.count > 0 ? "\(e.count) open" : ""))
        }
        .configurationDisplayName("Bucket list")
        .description("What's still on your PAL bucket list.")
        .supportedFamilies([.systemSmall, .systemMedium, .systemLarge])
    }
}

// ---- voice notes -------------------------------------------------------------------

enum NotesSource: Source {
    static let key = "notes"
    static let path = "/api/notes?limit=5"
    static let sample = [
        Row(title: "Buy oat milk and the good coffee on the way home", meta: "12 min ago · 0:06"),
        Row(title: "Idea: put the hallway lights on a motion sensor after sunset", meta: "09:41 · 0:11"),
        Row(title: "Call the dentist on Monday about the appointment", meta: "Yesterday 18:20 · 0:04"),
    ]

    static func rows(_ data: Data) -> (rows: [Row], count: Int)? {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let list = obj["rows"] as? [[String: Any]] else { return nil }
        // the page is oldest → newest; the widget lists newest first
        let rows = list.reversed().map { n -> Row in
            let text = ((n["text"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            var meta = when((n["ts"] as? String) ?? "")
            let d = (n["duration_s"] as? Double) ?? Double((n["duration_s"] as? Int) ?? 0)
            if d >= 1 {
                let s = Int(d.rounded())
                meta += (meta.isEmpty ? "" : " · ") + String(format: "%d:%02d", s / 60, s % 60)
            }
            return Row(title: text.isEmpty ? "(no words)" : text, meta: meta)
        }
        return (rows, rows.count)
    }

    /// "Just now", "12 min ago", "14:05", "Yesterday 14:05", "Mon 14:05", "12 Nov".
    static func when(_ iso: String) -> String {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        var date = f.date(from: iso)
        if date == nil { f.formatOptions = [.withInternetDateTime]; date = f.date(from: iso) }
        guard let d = date else { return "" }
        let diff = Date().timeIntervalSince(d)
        if diff < 60 { return "Just now" }
        if diff < 3600 { return "\(Int(diff / 60)) min ago" }
        let cal = Calendar.current
        let time = d.formatted(date: .omitted, time: .shortened)
        if cal.isDateInToday(d) { return time }
        if cal.isDateInYesterday(d) { return "Yesterday " + time }
        if diff < 6 * 86400 { return d.formatted(.dateTime.weekday(.abbreviated)) + " " + time }
        if cal.component(.year, from: d) == cal.component(.year, from: Date()) {
            return d.formatted(.dateTime.day().month(.abbreviated))
        }
        return d.formatted(.dateTime.day().month(.abbreviated).year())
    }
}

struct NotesWidget: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: "PALNotes", provider: PalProvider<NotesSource>()) { e in
            PalWidgetView(entry: e, title: "Voice notes", icon: "mic.fill", view: "notes",
                          empty: "No voice notes yet. Record one with the note button in the app.",
                          status: statusLine(e, ok: ""))
        }
        .configurationDisplayName("Voice notes")
        .description("Your latest PAL voice notes.")
        .supportedFamilies([.systemSmall, .systemMedium, .systemLarge])
    }
}
