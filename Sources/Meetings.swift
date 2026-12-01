import AppKit
import EventKit

/// Pushkin's calendar fast path: no model, nothing leaves the Mac. EventKit reads the calendars
/// macOS Calendar already syncs (Google, iCloud, Exchange).
final class Meetings {
    struct Meeting {
        let id: String
        let title: String
        let start: Date
        let end: Date
        let link: URL?
        var inProgress: Bool { start <= Date() && end > Date() }
    }

    private let store = EKEventStore()

    var authorized: Bool {
        EKEventStore.authorizationStatus(for: .event) == .fullAccess
    }

    /// Asks once (macOS shows its own prompt). Completion on the main queue.
    func requestAccess(_ done: @escaping (Bool) -> Void) {
        if authorized { done(true); return }
        store.requestFullAccessToEvents { ok, _ in DispatchQueue.main.async { done(ok) } }
    }

    /// Timed events still ahead (or running) from now to the end of `days` days, accepted or
    /// pending, earliest first, in-progress ones first of all.
    func upcoming(days: Int = 1, from: Date = Date()) -> [Meeting] {
        guard authorized else { return [] }
        var extra: [Meeting] = []
        // Test seam for the live harness: "minutes|title|url" adds one meeting without writing
        // to the owner's synced calendars. Unset in normal use.
        if let t = UserDefaults.standard.string(forKey: "pushkinTestMeeting")?.split(separator: "|", maxSplits: 2),
           t.count == 3, let mins = Double(t[0]) {
            let start = Date().addingTimeInterval(mins * 60)
            if start > from, start < Calendar.current.date(byAdding: .day, value: days, to: Calendar.current.startOfDay(for: from))! {
                extra.append(Meeting(id: "test", title: String(t[1]), start: start, end: start.addingTimeInterval(1800), link: URL(string: String(t[2]))))
            }
        }
        let cal = Calendar.current
        let end = cal.date(byAdding: .day, value: days, to: cal.startOfDay(for: from))!
        let pred = store.predicateForEvents(withStart: from.addingTimeInterval(-6 * 3600), end: end, calendars: nil)
        let found = store.events(matching: pred)
            .filter { !$0.isAllDay && $0.endDate > from && $0.status != .canceled && !declined($0) }
            .map { Meeting(id: $0.calendarItemIdentifier + "@" + String($0.startDate.timeIntervalSince1970),
                           title: Self.cleanTitle($0.title), start: $0.startDate, end: $0.endDate, link: Self.link(in: $0)) }
            + extra
        return found.sorted { ($0.inProgress ? 0 : 1, $0.start) < ($1.inProgress ? 0 : 1, $1.start) }
    }

    /// For the trace: how many event calendars macOS gives us, by account type.
    var calendarSummary: String {
        guard authorized else { return "no access" }
        let cals = store.calendars(for: .event)
        let kinds = Dictionary(grouping: cals) { $0.source.sourceType.rawValue }.map { "t\($0.key):\($0.value.count)" }
        return "\(cals.count) (\(kinds.sorted().joined(separator: " ")))"
    }

    func tomorrow() -> [Meeting] {
        let cal = Calendar.current
        let start = cal.date(byAdding: .day, value: 1, to: cal.startOfDay(for: Date()))!
        return upcoming(days: 1, from: start)
    }

    /// Re-read one meeting before acting on it: the link may have changed since it was named.
    func refresh(_ m: Meeting) -> Meeting? {
        upcoming(days: 2, from: Date().addingTimeInterval(-3600)).first { $0.id == m.id } ?? m
    }

    private func declined(_ e: EKEvent) -> Bool {
        e.attendees?.contains { $0.isCurrentUser && $0.participantStatus == .declined } ?? false
    }

    private static func cleanTitle(_ t: String?) -> String {
        let s = (t ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        return s.isEmpty ? "Untitled event" : s
    }

    /// Only a recognised HTTPS meeting link: Meet, Zoom, Teams, Webex, Whereby, Around.
    static let linkPattern = try! NSRegularExpression(
        pattern: #"https://(?:meet\.google\.com/[a-z]{3,4}-[a-z]{4}-[a-z]{3,4}|[\w.-]*zoom\.us/(?:j|my|w)/[\w?=&.%-]+|teams\.microsoft\.com/l/meetup-join/[\w%./?=&~-]+|teams\.live\.com/meet/[\w?=&%-]+|[\w-]+\.webex\.com/[\w./?=&%-]+|whereby\.com/[\w-]+|around\.co/[\w-]+)"#,
        options: [.caseInsensitive])

    static func link(in e: EKEvent) -> URL? {
        let fields = [e.url?.absoluteString, e.location, e.notes].compactMap { $0 }
        for f in fields {
            let r = NSRange(f.startIndex..., in: f)
            if let m = linkPattern.firstMatch(in: f, range: r), let range = Range(m.range, in: f) {
                return URL(string: String(f[range]))
            }
        }
        return nil
    }

    // MARK: speech

    /// "In 40 minutes", "at 5", "at 3:30", "tomorrow at 9", "started 10 minutes ago".
    static func when(_ m: Meeting, now: Date = Date()) -> String {
        if m.inProgress {
            let mins = Int(now.timeIntervalSince(m.start) / 60)
            return mins < 2 ? "starting now" : "started \(mins) minutes ago"
        }
        let mins = Int((m.start.timeIntervalSince(now) / 60).rounded(.up))
        if mins <= 1 { return "starting now" }
        if mins < 60 { return "in \(mins) minutes" }
        let cal = Calendar.current
        let h = cal.component(.hour, from: m.start), mi = cal.component(.minute, from: m.start)
        let h12 = h % 12 == 0 ? 12 : h % 12
        let clock = mi == 0 ? "\(h12)" : String(format: "%d:%02d", h12, mi)
        let ampm = (h < 12) != (cal.component(.hour, from: now) < 12) || !cal.isDate(m.start, inSameDayAs: now)
            ? (h < 12 ? " a m" : " p m") : ""
        let day = cal.isDate(m.start, inSameDayAs: now) ? "" : (cal.isDateInTomorrow(m.start) ? "tomorrow " : "")
        return "\(day)at \(clock)\(ampm)"
    }

    static let numberWords = ["No", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten"]
}
