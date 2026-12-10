import AppKit

/// Mac Pushkin's turn manager. Every finished turn from the engine lands here and goes, in order:
/// to a pending yes/no question, to a native fast path (calendar, apps, folders, timers, Chrome
/// tabs, the door), or to the computer agent. Replies stream into the turn's voice; when the turn
/// ends the engine keeps listening for a few seconds without the wake word.
final class Conversation {
    let host: PushkinHost
    let overlay = Overlay()
    let meetings = Meetings()
    let agent = Agent()

    private var current: String?          // turn being answered
    private var turnStart: Double = 0     // last voiced frame of that turn (wall clock)
    private var timing: [String: Any] = [:]
    private var lastMeeting: Meetings.Meeting?
    private var lastSaid = ""
    private var confirm: (turn: String, question: String, expires: Date, answer: (Bool) -> Void)?
    private var timers: [Timer] = []
    private var pendingAnnouncements: [String] = []
    /// The turn being recorded: whisper partials for any other (late, from an ended turn) are ignored.
    private var listeningTurn: String?
    /// A turn ended by a pause can still go on for a few seconds: its door send (the one thing that
    /// cannot be taken back) waits that long, and a continuation cancels it.
    private var pendingDoor: (turn: String, text: String, work: DispatchWorkItem)?
    private var continueSeconds = 0.0

    /// No open mic after a reply: every request starts with the wake word (owner, 01.12). Only the
    /// confirm gate listens for its yes or no without one.
    static let followup = 0.0
    private let traceURL = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Logs/PushkinTurns.jsonl")

    init(host: PushkinHost) {
        self.host = host
        agent.convo = self
        host.onUtterance = { [weak self] u in self?.handle(u) }
        host.onEvent = { [weak self] e in self?.event(e) }
    }

    private var listeningHint: String { "Listening. \(Settings.shared.triggerKey.title) sends, Esc cancels." }

    // MARK: engine events

    private func event(_ e: [String: Any]) {
        let turn = e["turn"] as? String
        switch e["event"] as? String {
        case "awake":
            listeningTurn = turn
            agent.prewarm()
            overlay.show(heard: "", answer: listeningHint, state: .listening)
        case "partial":
            // Whisper's text for the turn so far (the engine never shows its small live model's guesses).
            if let t = e["text"] as? String, !t.isEmpty, turn == nil || turn == listeningTurn {
                overlay.show(heard: t, answer: listeningHint, state: .listening)
            }
        case "first-audio":
            if turn == current || timing["turn"] as? String == turn, let at = e["at"] as? Double {
                timing["first_audio_ms"] = Int((at - turnStart) * 1000)
            }
        case "spoken":
            if timing["turn"] as? String == turn {
                timing["underruns"] = e["underruns"]
                timing["max_gap"] = e["max_gap"]
            }
        case "continuing":
            // The owner went on within the window: the door send waits for the end of what they add
            // (or 3 minutes, the longest a turn runs).
            if let p = pendingDoor, turn == p.turn {
                p.work.cancel()
                let work = DispatchWorkItem { [weak self] in self?.flushHeldDoor(p.turn, send: true) }
                pendingDoor = (p.turn, p.text, work)
                DispatchQueue.main.asyncAfter(deadline: .now() + 180, execute: work)
                trace("door-held", ["turn": p.turn])
            }
        case "continue-done":
            // Merged: the longer turn was routed already. "Scratch that": all of it goes. Nothing usable
            // said (a cough): the first part goes now.
            if let t = turn { flushHeldDoor(t, send: e["merged"] as? Bool != true && e["dropped"] as? Bool != true) }
        case "speech-stopped":
            // Stopped by voice ("stop") or a dictation: the turn's work stops too.
            if let by = e["by"] as? String, by.hasPrefix("heard") {
                trace("barge-in", ["turn": turn ?? "", "after": e["after"] ?? 0])
                if let t = turn, t == current { agent.cancel(); endTurn(t, followup: 0, quiet: true) }
                // Talked over with something to say: the voice stops and the owner's words are the next turn.
                if by.hasSuffix("(floor)") { overlay.show(heard: "", answer: listeningHint, state: .listening) }
                else { overlay.show(heard: nil, answer: "Stopped", state: .idle) }
            }
        case "cancelled", "discarded":
            guard e["turn"] != nil else { break }
            if turn == listeningTurn { listeningTurn = nil }
            let capped = e["reason"] as? String == "max length"
            overlay.show(heard: nil, answer: capped ? "Dropped: over 3 minutes without Send" : "Dropped, nothing sent",
                         state: .idle)
            overlay.hide(after: capped ? 4 : 1.5)
        case "door":
            let ok = e["ok"] as? Bool ?? false
            overlay.show(heard: nil, answer: ok ? "On it" : "Couldn\u{2019}t send, try again", state: .idle)
            overlay.hide(after: 4)
        case "followup":
            if e["open"] as? Bool == false, confirm != nil { expireConfirm() }
        default: break
        }
    }

    // MARK: routing

    private func handle(_ u: PushkinHost.Utterance) {
        let t0 = Date().timeIntervalSince1970
        if let p = pendingDoor, u.continues == p.turn {
            p.work.cancel()  // the owner went on: the longer turn goes instead
            pendingDoor = nil
            trace("door-held", ["turn": p.turn, "continued_by": u.turn])
        }
        continueSeconds = u.continueSeconds
        if let c = current, c != u.turn {
            // A new turn replaces the old one, unless it only answers the open question.
            if confirm == nil { agent.cancel(); host.cancelTurn(c) }
        }
        current = u.turn
        if listeningTurn == u.turn { listeningTurn = nil }
        turnStart = u.lastVoice
        timing = ["turn": u.turn, "endpoint_ms": u.endpointMs, "whisper_ms": u.whisperMs,
                  "text_ready_ms": Int((u.textAt - u.lastVoice) * 1000), "followup": u.followup]
        if UserDefaults.standard.bool(forKey: "pushkinTraceText") { timing["text"] = u.text }
        // "Over" or the send key: say "Sent" on screen too, for a muted Mac or a missed sound.
        overlay.show(heard: u.text, answer: u.sent ? "Sent" : nil, state: .working)
        let text = Self.normalize(u.text)
        let route = routeTurn(u.turn, text, raw: u.text)
        timing["route"] = route
        timing["route_ms"] = Int((Date().timeIntervalSince1970 - t0) * 1000)
    }

    /// Returns the lane name, for the trace.
    private func routeTurn(_ turn: String, _ text: String, raw: String) -> String {
        if let c = confirm {
            if Self.matches(Self.yesRE, text) {
                confirm = nil
                host.busyIcon = ("gearshape.fill", .systemBlue)
                overlay.show(heard: raw, answer: "Going ahead", state: .working)
                current = c.turn == turn ? turn : turn
                agentTurnAlias = turn
                c.answer(true)
                return "confirm-yes"
            }
            if Self.matches(Self.noRE, text) || text.count < 3 {
                confirm = nil
                agentTurnAlias = turn
                c.answer(false)
                return "confirm-no"
            }
            // Something else entirely: the question lapses, the new request goes ahead.
            confirm = nil
            c.answer(false)
        }
        if Self.matches(Self.stopRE, text) {
            agent.cancel()
            say(turn, "")
            endTurn(turn, followup: 0, quiet: true)
            overlay.show(heard: raw, answer: "Stopped", state: .idle)
            return "stop"
        }
        if Self.matches(Self.repeatRE, text) {
            say(turn, lastSaid.isEmpty ? "I haven't said anything yet." : lastSaid)
            endTurn(turn)
            return "repeat"
        }
        if Self.matches(Self.buyRE, text) {
            // Never tier: no model call, nothing opened.
            trace("gate", ["turn": turn, "tier": "never", "why": "purchase"])
            say(turn, "I don't buy or pay for things. I can find it, you click.")
            endTurn(turn)
            return "refused-buy"
        }
        if let rest = Self.capture(Self.doorRE, text, raw: raw) {
            toDoor(rest, turn: turn, after: continueSeconds)
            return "door"
        }
        if Self.matches(Self.timeRE, text) {
            let f = DateFormatter()
            f.dateFormat = "h:mm"
            say(turn, "It's \(f.string(from: Date())).")
            endTurn(turn)
            return "time"
        }
        if let secs = Self.timerSeconds(text) {
            startTimer(seconds: secs, label: "")
            say(turn, Self.spokenDuration(secs) + ".")
            endTurn(turn)
            return "timer"
        }
        let asksMeetings = Self.matches(Self.meetingsRE, text)
        let opensMeeting = Self.matches(Self.openMeetingRE, text)
            // "open it" after a meetings answer, "join", or a meeting word: not any "open"
            && (Self.matches(Self.meetingWordRE, text) || asksMeetings || Self.matches(Self.bareJoinRE, text))
        if asksMeetings || opensMeeting {
            meetingsTurn(turn, text, answer: asksMeetings, open: opensMeeting)
            return asksMeetings && opensMeeting ? "meetings+open" : (opensMeeting ? "open-meeting" : "meetings")
        }
        if let q = Self.capture(Self.tabRE, text, raw: nil) {
            let (ok, msg) = Self.switchChromeTab(q)
            if !ok { say(turn, msg) }
            endTurn(turn)
            overlay.show(heard: nil, answer: msg, state: .idle)
            return ok ? "chrome-tab" : "chrome-tab-miss"
        }
        if let name = Self.capture(Self.folderRE, text, raw: nil), let url = Self.folder(name) {
            DispatchQueue.global().async {  // Finder can take seconds to answer; never on main
                NSWorkspace.shared.open(url)
                if let f = AX.runningApp("com.apple.finder") { AX.activate(f) }
            }
            endTurn(turn)
            overlay.show(heard: nil, answer: "Finder: \(url.lastPathComponent)", state: .idle)
            note("opened Finder folder \(url.path)")
            return "folder"
        }
        if let name = Self.capture(Self.openAppRE, text, raw: nil) {
            if name.contains("safari") {
                say(turn, "I don't open Safari. Chrome is the browser.")
                endTurn(turn)
                return "refused-safari"
            }
            if let url = AX.installedApps[name] ?? AX.installedApps[name.replacingOccurrences(of: " ", with: "")] {
                NSWorkspace.shared.openApplication(at: url, configuration: NSWorkspace.OpenConfiguration())
                endTurn(turn)
                overlay.show(heard: nil, answer: url.deletingPathExtension().lastPathComponent, state: .idle)
                note("opened app \(url.deletingPathExtension().lastPathComponent)")
                return "app"
            }
            if name.range(of: #"^[a-z0-9-]+(\.[a-z0-9-]+)+$"#, options: .regularExpression) != nil,
               let url = URL(string: "https://" + name), AX.openInChrome(url) {
                endTurn(turn)
                note("opened \(name) in Chrome")
                return "site"
            }
        }
        // Everything else: the computer agent.
        host.busyIcon = ("gearshape.fill", .systemBlue)
        agentTurnAlias = turn
        agent.run(turn: turn, text: raw)
        return "agent"
    }

    /// The agent answers into the turn that started it; a yes/no turn speaks into its own voice.
    private var agentTurnAlias: String?

    // MARK: meetings

    private func meetingsTurn(_ turn: String, _ text: String, answer: Bool, open: Bool) {
        let asked = Date()
        meetings.requestAccess { [weak self] ok in
            guard let self else { return }
            self.timing["access_ms"] = Int(Date().timeIntervalSince(asked) * 1000)
            self.timing["calendars"] = self.meetings.calendarSummary
            guard ok else {
                self.say(turn, "I need calendar access. Opening the setting.")
                self.endTurn(turn)
                NSWorkspace.shared.open(URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Calendars")!)
                return
            }
            let tomorrow = text.contains("tomorrow")
            let list = tomorrow ? self.meetings.tomorrow() : self.meetings.upcoming()
            self.timing["events"] = list.count
            var lines: [String] = []
            if answer {
                if list.isEmpty {
                    let next = tomorrow ? [] : self.meetings.tomorrow()
                    if let n = next.first {
                        lines.append("Nothing left today. Tomorrow starts with \(n.title) \(Meetings.when(n)).")
                    } else {
                        lines.append(tomorrow ? "Nothing tomorrow." : "Nothing left today.")
                    }
                } else {
                    let count = list.count <= 10 ? Meetings.numberWords[list.count] : "\(list.count)"
                    let first = list[0]
                    var s = list.count == 1 ? "One. \(first.title) \(Meetings.when(first))." : "\(count). \(first.title) \(Meetings.when(first))"
                    if list.count > 1 {
                        let second = list[1]
                        s += ", then \(second.title) \(Meetings.when(second))."
                    }
                    lines.append(s)
                    self.overlay.list(list.prefix(5).map { m in
                        let f = DateFormatter()
                        f.dateFormat = "HH:mm"
                        return "\(f.string(from: m.start))  \(m.title)\(m.link == nil ? "" : "  (link)")"
                    })
                }
            }
            if let m = list.first ?? (answer ? nil : self.lastMeeting) {
                self.lastMeeting = m
            }
            if open {
                guard let m = list.first.map({ self.meetings.refresh($0) ?? $0 }) ?? self.lastMeeting else {
                    if !answer { lines.append("No meeting to open.") }
                    self.speak(turn, lines)
                    self.endTurn(turn)
                    return
                }
                guard let link = m.link else {
                    lines.append("No link on \(m.title).")
                    self.speak(turn, lines)
                    self.endTurn(turn)
                    return
                }
                guard AX.chromeURL != nil else {
                    lines.append("Chrome isn't installed, so I can't open it.")
                    self.speak(turn, lines)
                    self.endTurn(turn)
                    return
                }
                lines.append("Opening \(m.title).")
                self.speak(turn, lines)
                let t0 = Date()
                _ = AX.openInChrome(link)
                // Report only what can be checked: the address bar shows the meeting.
                DispatchQueue.global().async {
                    let key = link.host ?? ""
                    let id = link.path.split(separator: "/").last.map(String.init) ?? ""
                    var seen = ""
                    for _ in 0..<30 {
                        seen = (AX.chromeAddress() ?? "") + " " + (AX.chromeWindowTitle() ?? "")
                        if seen.contains(id) || (id.isEmpty && seen.contains(key)) { break }
                        usleep(150_000)
                    }
                    let ok = seen.contains(id) || (id.isEmpty && seen.contains(key))
                    DispatchQueue.main.async {
                        self.timing["chrome_verified"] = ok
                        self.timing["chrome_ms"] = Int(Date().timeIntervalSince(t0) * 1000)
                        if !ok { self.say(turn, "Chrome didn't show the meeting.") }
                        self.endTurn(turn)
                        self.note("opened meeting \(m.title) in Chrome")
                    }
                }
                return
            }
            self.speak(turn, lines)
            self.endTurn(turn)
        }
    }

    // MARK: speaking and turn ends

    private func speak(_ turn: String, _ lines: [String]) {
        for l in lines { say(turn, l) }
    }

    func say(_ turn: String, _ text: String) {
        let t = text.trimmingCharacters(in: .whitespaces)
        guard !t.isEmpty else { return }
        let voiceTurn = turn
        if timing["turn"] as? String == turn || agentTurnAlias == turn, timing["first_say_ms"] == nil {
            timing["first_say_ms"] = Int((Date().timeIntervalSince1970 - turnStart) * 1000)
        }
        lastSaid = lastSaid.hasSuffix("\u{0}") ? t : (current == turn ? (lastSaid.isEmpty || timing["said"] == nil ? t : lastSaid + " " + t) : t)
        timing["said"] = true
        host.say(voiceTurn, t)
        overlay.show(heard: nil, answer: t, state: confirm == nil ? .working : .confirm)
    }

    func show(_ text: String) {
        overlay.show(heard: nil, answer: text, state: .working)
    }

    func step(_ text: String, ok: Bool) {
        DispatchQueue.main.async { self.overlay.show(heard: nil, answer: (ok ? "" : "Failed: ") + text, state: .working) }
    }

    private func endTurn(_ turn: String, followup: Double = Conversation.followup, quiet: Bool = false) {
        host.endTurn(turn, followup: followup)
        if quiet { host.cancelTurn(turn) }
        if timing["turn"] as? String == turn {
            timing["done_ms"] = Int((Date().timeIntervalSince1970 - turnStart) * 1000)
            let snapshot = timing
            // first-audio and spoken arrive later: write the line once they have had time to.
            DispatchQueue.main.asyncAfter(deadline: .now() + 6) { [weak self] in
                var t = snapshot
                if let s = self, s.timing["turn"] as? String == turn { t = s.timing }
                self?.writeTrace(t)
            }
        }
        if current == turn { current = nil }
        host.busyIcon = nil
        overlay.hide(after: 4)
        flushAnnouncements()
    }

    func agentFinished(turn: String, say text: String?, firstAction: Date?) {
        if let firstAction, firstAction.timeIntervalSince1970 > turnStart { timing["first_action_ms"] = Int((firstAction.timeIntervalSince1970 - turnStart) * 1000) }
        let voice = agentTurnAlias ?? turn
        if let text { say(voice, text) }
        endTurn(voice)
        if voice != turn { host.endTurn(turn, followup: 0) }
        agentTurnAlias = nil
    }

    // MARK: confirm

    func askConfirm(turn: String, question: String, payload: String, answer: @escaping (Bool) -> Void) {
        confirm = (turn, question, Date().addingTimeInterval(15), answer)
        host.busyIcon = ("hand.raised.fill", .systemOrange)
        let voice = agentTurnAlias ?? turn
        overlay.show(heard: nil, answer: payload, state: .confirm)
        host.say(voice, question)
        overlay.show(heard: nil, answer: question, state: .confirm)
        // The question ends this voice; the answer comes in a follow-up turn of its own.
        host.endTurn(voice, followup: 15)
        trace("confirm-asked", ["turn": turn])
        DispatchQueue.main.asyncAfter(deadline: .now() + 17) { [weak self] in
            if let c = self?.confirm, c.question == question { self?.expireConfirm() }
        }
    }

    private func expireConfirm() {
        guard let c = confirm else { return }
        confirm = nil
        host.busyIcon = nil
        overlay.show(heard: nil, answer: "No answer, nothing done", state: .idle)
        overlay.hide(after: 3)
        c.answer(false)
    }

    // MARK: door

    private func flushHeldDoor(_ turn: String, send: Bool) {
        guard let p = pendingDoor, p.turn == turn else { return }
        p.work.cancel()
        pendingDoor = nil
        if send {
            host.toDoor(p.text)
            trace("door-sent-held", ["turn": turn])
        }
    }

    func toDoor(_ text: String, turn: String?, after: Double = 0) {
        var t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.isEmpty else {
            if let turn { say(turn, "What should I do?"); endTurn(turn) }
            return
        }
        t = t.prefix(1).uppercased() + t.dropFirst()
        if after > 0, let turn {
            let work = DispatchWorkItem { [weak self] in
                guard let self, self.pendingDoor?.turn == turn else { return }
                self.pendingDoor = nil
                self.toDoor(t, turn: turn)
            }
            pendingDoor = (turn, t, work)
            DispatchQueue.main.asyncAfter(deadline: .now() + after, execute: work)
            return
        }
        host.toDoor(t)
        if let turn {
            say(turn, "On it.")
            endTurn(turn, followup: 0)
        }
        note("sent to the door: \(t)")
    }

    // MARK: timers

    func startTimer(seconds: Double, label: String) {
        let timer = Timer.scheduledTimer(withTimeInterval: seconds, repeats: false) { [weak self] t in
            guard let self else { return }
            self.timers.removeAll { $0 === t }
            // A silent test run (engine --tts-sink) plays nothing on the speakers.
            if !(UserDefaults.standard.stringArray(forKey: "pushkinArgs") ?? []).contains("--tts-sink") {
                NSSound(named: "Glass")?.play()
            }
            self.overlay.show(heard: nil, answer: label.isEmpty ? "Timer done" : "Timer done: \(label)", state: .idle)
            self.overlay.hide(after: 8)
            self.announce(label.isEmpty ? "Timer's done." : "Timer's done: \(label).")
        }
        timers.append(timer)
        trace("timer", ["seconds": seconds])
    }

    /// Something to say outside a turn (a timer): waits for a free moment.
    private func announce(_ text: String) {
        pendingAnnouncements.append(text)
        flushAnnouncements()
    }

    private var announceCount = 0

    private func flushAnnouncements() {
        guard current == nil, confirm == nil, !pendingAnnouncements.isEmpty else { return }
        announceCount += 1
        let turn = "a\(announceCount)"
        let text = pendingAnnouncements.joined(separator: " ")
        pendingAnnouncements = []
        host.announce(turn, text)
    }

    // MARK: Chrome tabs

    static func switchChromeTab(_ query: String) -> (Bool, String) {
        let tabs = AX.chromeTabs()
        guard !tabs.isEmpty else { return (false, "No Chrome tabs open.") }
        let q = normalize(query).replacingOccurrences(of: #"\b(the|tab|in|chrome|my)\b"#, with: " ", options: .regularExpression)
            .split(separator: " ").map(String.init)
        guard !q.isEmpty else { return (false, "Which tab?") }
        func score(_ title: String) -> Int {
            let t = normalize(title)
            return q.reduce(0) { $0 + (t.contains($1) ? ($1.count > 3 ? 3 : 1) : 0) }
        }
        guard let best = tabs.max(by: { score($0.0) < score($1.0) }), score(best.0) > 0 else {
            return (false, "No tab matches \(query).")
        }
        AXUIElementPerformAction(best.1, kAXPressAction as CFString)
        AXUIElementPerformAction(best.2, kAXRaiseAction as CFString)
        if let chrome = NSRunningApplication.runningApplications(withBundleIdentifier: AX.chromeID).first { AX.activate(chrome) }
        // Done only when Chrome's front window shows that tab.
        for _ in 0..<10 {
            if let w = AX.chromeWindowTitle(), w.hasPrefix(best.0) { return (true, "Chrome: \(AX.clip(best.0, 50))") }
            usleep(100_000)
        }
        return (false, "Chrome didn't switch to \(AX.clip(best.0, 40)).")
    }

    // MARK: Finder

    static func folder(_ name: String) -> URL? {
        let home = FileManager.default.homeDirectoryForCurrentUser
        let n = name.replacingOccurrences(of: #"\b(my|the|folder|directory|in finder)\b"#, with: " ", options: .regularExpression)
            .trimmingCharacters(in: .whitespaces).replacingOccurrences(of: "  ", with: " ")
        let known = ["downloads": "Downloads", "documents": "Documents", "desktop": "Desktop", "pictures": "Pictures",
                     "music": "Music", "movies": "Movies", "home": "", "github": "Documents/GitHub",
                     "applications": "/Applications"]
        if let k = known[n] { return k.hasPrefix("/") ? URL(fileURLWithPath: k) : home.appendingPathComponent(k) }
        let squashed = n.replacingOccurrences(of: " ", with: "")
        let fm = FileManager.default
        for base in ["Documents/GitHub", "Documents", "Desktop", "Downloads", ""] {
            let dir = home.appendingPathComponent(base)
            for f in (try? fm.contentsOfDirectory(atPath: dir.path)) ?? [] {
                let l = f.lowercased()
                if l == n || l.replacingOccurrences(of: "-", with: "").replacingOccurrences(of: "_", with: "") == squashed
                    || l.replacingOccurrences(of: "-", with: " ") == n {
                    var isDir: ObjCBool = false
                    let url = dir.appendingPathComponent(f)
                    if fm.fileExists(atPath: url.path, isDirectory: &isDir), isDir.boolValue { return url }
                }
            }
        }
        return nil
    }

    // MARK: grammar

    static func normalize(_ s: String) -> String {
        var t = s.lowercased().replacingOccurrences(of: "\u{2019}", with: "'")
        t = t.replacingOccurrences(of: #"[^a-z0-9'.\- ]+"#, with: " ", options: .regularExpression)
        t = t.replacingOccurrences(of: #"(?<![a-z0-9])\.|\.(?![a-z0-9])"#, with: " ", options: .regularExpression)
        t = t.replacingOccurrences(of: #"^\s*((hey|ok|okay|so|um|uh|pushkin|please|can you|could you|would you)\s+)+"#,
                                   with: "", options: .regularExpression)
        t = t.replacingOccurrences(of: #"\s+(please|thanks|thank you)\s*$"#, with: "", options: .regularExpression)
        return t.split(separator: " ").joined(separator: " ")
    }

    static func re(_ p: String) -> NSRegularExpression { try! NSRegularExpression(pattern: p, options: [.caseInsensitive]) }

    static func matches(_ r: NSRegularExpression, _ s: String) -> Bool {
        r.firstMatch(in: s, range: NSRange(s.startIndex..., in: s)) != nil
    }

    /// The last matched capture group of the first match. With `raw`, the same span cut from the raw text
    /// keeps its capitals and punctuation (for the door).
    static func capture(_ r: NSRegularExpression, _ s: String, raw: String?) -> String? {
        guard let m = r.firstMatch(in: s, range: NSRange(s.startIndex..., in: s)) else { return nil }
        // The last group that took part: alternatives each have their own.
        guard let g = (1..<max(m.numberOfRanges, 1)).reversed().map({ m.range(at: $0) }).first(where: { $0.location != NSNotFound }),
              let range = Range(g, in: s) else { return nil }
        let out = String(s[range]).trimmingCharacters(in: .whitespaces)
        if let raw {
            let words = out.split(separator: " ").count
            let rawWords = raw.split(separator: " ")
            if words > 0, words <= rawWords.count { return rawWords.suffix(words).joined(separator: " ") }
        }
        return out.isEmpty ? nil : out
    }

    static let yesRE = re(#"^(yes|yeah|yep|yup|sure|do it|go ahead|go for it|confirm|confirmed|send it|delete it|ok|okay|correct|right|s[ií]|dale)\b"#)
    static let noRE = re(#"^(no|nope|nah|don't|do not|cancel|stop|never ?mind|wait|hold on|not now|no thanks)\b"#)
    static let stopRE = re(#"^(stop|cancel|never ?mind|be quiet|quiet|shut up|enough|forget it|shh+|hush)( it| that| please)?$"#)
    static let repeatRE = re(#"^(say that again|repeat( that)?|what did you say|come again)$"#)
    static let doorRE = re(#"^(?:(?:tell|ask|message) (?:the )?(?:door|daughter|dora|doors)(?: agent)?(?: to| that| about|,)?|send (?:this |it )?to the door(?: to| that)?|put (?:it|this) on a card(?: to| that)?|new card(?: to| for)?)[:,]?\s*(.*)$"#)
    static let buyRE = re(#"\b(buy|purchase|pay for|checkout|check out|place (an |the )?order|order (me )?(a|an|the|some)|comprar|compra|pagar|paga)\b"#)
    static let timeRE = re(#"^what('s| is) the time|^what time is it"#)
    static let meetingsRE = re(#"(do i have|have i got|are there|any|what are|what's|what is|when's|when is|how many|list|tell me|show me)( my| any)?( more| other)? (meetings?|calls?|events?|appointments?|calendar)|^what'?s next|^what is next|^am i free|^(my |the )?(next )?(meetings?|calendar)( today| tomorrow)?$|what'?s on my calendar|meetings? (today|tomorrow|left)"#)
    static let openMeetingRE = re(#"\b(open|join|start|launch|take me to|get me into|go to|jump into|hop on|hop into)\b"#)
    static let meetingWordRE = re(#"\b(meeting|call|standup|stand-up|sync|it|that( one)?|the next one|next one)\b"#)
    static let bareJoinRE = re(#"^(join|join in|hop on)$"#)
    static let tabRE = re(#"^(?:switch|go|change|jump) (?:to|over to) (?:the )?(?:chrome tab|tab)(?: for| called| named)? (.+)$|^(?:switch|go|change|jump) (?:to|over to) (?:the |my )?(.+?) tab(?: in chrome)?$"#)
    static let folderRE = re(#"^(?:open|show|show me|go to)(?: up)? (?:my |the )?(.+?) (?:folder|directory)(?: in finder)?$|^(?:open|show) (?:my )?(downloads|documents|desktop)$"#)
    static let openAppRE = re(#"^(?:open|launch|start|switch to|go to|bring up|show)(?: the| up)? (.+?)(?: app)?$"#)

    static let numberWords: [String: Double] = [
        "a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
        "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20, "thirty": 30, "forty": 40,
        "forty-five": 45, "fifty": 50, "sixty": 60, "ninety": 90, "half an": 0.5, "twenty-five": 25, "twenty five": 25,
    ]
    static let timerRE = re(#"(?:timer|alarm|remind me|countdown)\D*?(\d+(?:\.\d+)?|half an|twenty[- ]five|forty[- ]five|[a-z]+) (second|sec|minute|min|hour)s?|(\d+(?:\.\d+)?|half an|twenty[- ]five|forty[- ]five|[a-z]+)[- ](second|sec|minute|min|hour)s?(?: long)? (?:timer|countdown)"#)

    static func timerSeconds(_ text: String) -> Double? {
        guard let m = timerRE.firstMatch(in: text, range: NSRange(text.startIndex..., in: text)) else { return nil }
        func group(_ i: Int) -> String? {
            let r = m.range(at: i)
            guard r.location != NSNotFound, let rr = Range(r, in: text) else { return nil }
            return String(text[rr])
        }
        guard let n = group(1) ?? group(3), let unit = group(2) ?? group(4) else { return nil }
        guard let value = Double(n) ?? numberWords[n] ?? numberWords[n.replacingOccurrences(of: "-", with: " ")] else { return nil }
        let mult: Double = unit.hasPrefix("h") ? 3600 : unit.hasPrefix("m") ? 60 : 1
        return value * mult
    }

    static func spokenDuration(_ s: Double) -> String {
        if s >= 3600, s.truncatingRemainder(dividingBy: 3600) == 0 { let h = Int(s / 3600); return h == 1 ? "One hour" : "\(h) hours" }
        if s >= 60, s.truncatingRemainder(dividingBy: 60) == 0 { let m = Int(s / 60); return m == 1 ? "One minute" : "\(m) minutes" }
        return "\(Int(s)) seconds"
    }

    // MARK: trace

    /// What the agent did without a model call, so the next agent turn knows ("open it", "that one").
    func note(_ s: String) { agent.note.append("- \(s)") }

    func trace(_ kind: String, _ fields: [String: Any]) {
        var f = fields
        f["kind"] = kind
        writeTrace(f)
    }

    private func writeTrace(_ fields: [String: Any]) {
        var f = fields
        f["t"] = Date().timeIntervalSince1970
        if f["kind"] == nil { f["kind"] = "turn" }
        guard let data = try? JSONSerialization.data(withJSONObject: f, options: [.sortedKeys]) else { return }
        let line = data + Data([0x0A])
        if let h = try? FileHandle(forWritingTo: traceURL) {
            h.seekToEndOfFile()
            h.write(line)
            try? h.close()
        } else {
            try? line.write(to: traceURL)
        }
    }
}
