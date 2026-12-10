import AppKit
import Carbon.HIToolbox

/// Pushkin, the always-on voice front door, hosted inside Yap so one app owns the microphone.
///
/// Runs the Pushkin engine (yap/pushkin, installed to Application Support by its
/// install.sh) as a child process. Being Yap's child, it uses Yap's microphone grant and Yap's
/// already-loaded whisper-server. While Yap dictates (or captures a call) the engine is held:
/// audio from then until a second after the release never reaches the wake detector, so
/// "Pushkin" said mid-dictation does not wake it. Everything else (end words, "scratch that",
/// nudge and send timing, cues that follow the output volume, delivery to the door thread)
/// is the engine's, unchanged.
final class PushkinHost {
    enum State: String {
        case off, starting, listening, paused, awake, transcribing, sending, muted, error
        case followUp = "follow-up"
    }

    /// One finished turn in conversation mode, as the engine heard it.
    struct Utterance {
        let turn: String
        let text: String
        let followup: Bool
        let lastVoice: Double   // wall clock of the last voiced frame
        let textAt: Double      // wall clock the final transcript was ready
        let endpointMs: Int
        let whisperMs: Int
        let reason: String      // what ended it: "turn" (a pause that sounded finished), "phrase", "key", "endpoint"...
        /// The earlier turn this one goes on from (the owner spoke again right after a pause ended it):
        /// it replaces that turn.
        let continues: String?
        /// Ended by a pause: speech in the next this-many seconds still continues it (0 otherwise).
        let continueSeconds: Double
        /// Ended by the owner (a finished-sounding pause, "over and out", the send key): a request was sent.
        var sent: Bool { reason == "turn" || reason == "phrase" || reason == "key" }
    }

    private(set) var state = State.off
    private(set) var detail = ""
    private(set) var lastTitle = "Nothing sent yet"
    private(set) var flashText: String?
    private(set) var muteUntil: Date?
    var onChange: (() -> Void)?
    /// Conversation mode: the engine hands every finished turn here instead of to the door.
    var onUtterance: ((Utterance) -> Void)?
    /// Every engine event in conversation mode (partial text, first audio, spoken, door...).
    var onEvent: (([String: Any]) -> Void)?
    /// A request left: "over" or the send key in conversation mode, delivered in door mode.
    var onSent: ((String) -> Void)?
    /// The door thread has the message (true), or it never showed up there (false).
    var onDelivered: ((Bool, String) -> Void)?
    /// A dropped turn's words, transcribed after the drop: nothing was sent.
    var onDropped: ((String) -> Void)?

    private var engine: Process?
    private var engineIn: FileHandle?
    private var holds = Set<String>()
    private var restarts: [Date] = []
    private var flashTimer: Timer?
    private var hotKeyRef: EventHotKeyRef?
    private var stopping = false
    private let defaults = UserDefaults.standard
    private let logURL = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Logs/PushkinVoice.log")

    /// The engine runtime outside ~/Documents (reading Documents would make macOS ask).
    private var root: URL {
        if let dir = defaults.string(forKey: "pushkinRoot") {
            return URL(fileURLWithPath: NSString(string: dir).expandingTildeInPath)
        }
        return FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/PushkinVoice/runtime")
    }

    var installed: Bool {
        FileManager.default.isExecutableFile(atPath: root.appendingPathComponent(".venv/bin/python").path)
    }

    var muted: Bool { defaults.bool(forKey: "pushkinMuted") }

    /// Off (default): a pause never ends a message, only "over", a discard phrase, mute or two
    /// minutes of quiet (announced by the closing cue). On: 8 s of quiet sends.
    var autoSend: Bool {
        get { defaults.bool(forKey: "pushkinAutoSend") }
        set {
            defaults.set(newValue, forKey: "pushkinAutoSend")
            send("autosend \(newValue ? "on" : "off")")
            onChange?()
        }
    }

    /// Conversation mode: a pause that sounds finished ends the turn (the "smart" end, default), or only
    /// "over", "roger" and the send key do (the old "word" end). Same as `turn_end` in the engine's config.json.
    var turnOnPause: Bool {
        get { defaults.string(forKey: "pushkinTurnEnd") != "word" }
        set {
            defaults.set(newValue ? "smart" : "word", forKey: "pushkinTurnEnd")
            send("turnend \(newValue ? "smart" : "word")")
            onChange?()
        }
    }

    /// Talk-back: "off", "questions" (default: replies to questions or "tell me" are read aloud)
    /// or "all" (every reply). Spoken on-device with Kokoro, stopped by saying "stop".
    static let talkbackModes = [("off", "Off"), ("questions", "Questions Only"), ("all", "Everything")]
    var talkback: String {
        get { defaults.string(forKey: "pushkinTalkback") ?? "questions" }
        set {
            defaults.set(newValue, forKey: "pushkinTalkback")
            send("talkback \(newValue)")
            onChange?()
        }
    }

    /// Kokoro speaker ids (engine/talkback.py VOICES).
    static let voices = [(3, "Heart"), (2, "Bella"), (16, "Michael"), (14, "Fenrir"),
                         (21, "Emma (British)"), (26, "George (British)")]
    var voice: Int {
        get { defaults.object(forKey: "pushkinVoice") as? Int ?? 3 }
        set {
            defaults.set(newValue, forKey: "pushkinVoice")
            send("voice \(newValue)")
            onChange?()
        }
    }

    private(set) var speaking = false

    /// On (default): "Pushkin" starts a conversation turn that Yap answers (fast paths, the
    /// computer agent, "tell the door"). Off: every message goes to the door, ended by "over".
    var conversation: Bool {
        get { defaults.object(forKey: "pushkinConversation") as? Bool ?? true }
        set {
            defaults.set(newValue, forKey: "pushkinConversation")
            send("mode \(newValue ? "converse" : "door")")
            onChange?()
        }
    }

    // MARK: conversation commands

    /// Text for this turn's voice. Whole sentences: each starts rendering as it arrives.
    func say(_ turn: String, _ text: String) {
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.isEmpty, let json = try? JSONSerialization.data(withJSONObject: [t]),
              var arr = String(data: json, encoding: .utf8) else { return }
        arr.removeFirst(); arr.removeLast()  // the bare JSON string
        send("speak \(turn) \(arr)")
    }

    func endTurn(_ turn: String, followup: Double) {
        send("speak-end \(turn)")
        if followup > 0 { send("followup \(followup)") }
    }

    func cancelTurn(_ turn: String) { send("cancel \(turn)") }

    /// Ends the turn being recorded and sends it, like saying "go ahead" (the Yap hotkey).
    func sendNow() { send("send") }

    /// Throws away the turn being recorded (Escape, the panel's X). `by` names which, for the log.
    func dropTurn(by: String) { send("drop \(by)") }

    /// The last dropped turn's words, if they are still kept (a day): "Send Dropped Words".
    private(set) var lastDropped: String?

    /// Sends the last dropped turn's words to the door after all.
    func resendDropped() {
        lastDropped = nil
        send("resend")
        onChange?()
    }


    /// Speech outside a turn (a timer going off): the engine's one-shot voice.
    func announce(_ turn: String, _ text: String) { send("say " + text.replacingOccurrences(of: "\n", with: " ")) }

    func toDoor(_ text: String) { send("door " + text.replacingOccurrences(of: "\n", with: " ")) }

    func stopSpeaking() { send("stop") }

    // MARK: lifecycle

    func start() {
        guard installed else {
            state = .off
            detail = "Not installed: run yap/pushkin/install.sh"
            onChange?()
            return
        }
        registerHotKey()
        Timer.scheduledTimer(withTimeInterval: 30, repeats: true) { [weak self] _ in
            guard let self, let until = self.muteUntil, Date() >= until else { return }
            self.setMuted(false)
        }
        startEngine()
    }

    func stop() {
        stopping = true
        send("quit")
        let p = engine
        DispatchQueue.global().asyncAfter(deadline: .now() + 0.5) { p?.terminate() }
        Thread.sleep(forTimeInterval: 0.6)
    }

    // MARK: interlock

    /// Something else owns the microphone's meaning now (a dictation, a call).
    func hold(_ who: String) {
        guard holds.insert(who).inserted else { return }
        send("hold \(who)")
    }

    func release(_ who: String) {
        guard holds.remove(who) != nil else { return }
        send("release \(who)")
    }

    // MARK: mute

    func setMuted(_ value: Bool) {
        defaults.set(value, forKey: "pushkinMuted")
        if !value { muteUntil = nil }
        send(value ? "mute" : "unmute")
        onChange?()
    }

    func toggleMute() { setMuted(!muted) }

    func muteForAnHour() {
        muteUntil = Date().addingTimeInterval(3600)
        setMuted(true)
    }

    func openLog() { NSWorkspace.shared.open(logURL) }

    // MARK: presentation

    var title: String {
        if !installed { return "Pushkin: not installed" }
        if muted {
            if let until = muteUntil {
                let f = DateFormatter()
                f.timeStyle = .short
                return "Pushkin: muted until \(f.string(from: until))"
            }
            return "Pushkin: muted"
        }
        switch state {
        case .listening: return "Pushkin: listening"
        case .paused: return "Pushkin: paused while you dictate"
        case .awake:
            if conversation { return "Pushkin: listening to you" }
            return detail.isEmpty ? "Pushkin: recording, end with \u{201C}over\u{201D}" : "Pushkin: \(detail)"
        case .followUp: return "Pushkin: listening, no wake word needed"
        case .transcribing: return "Pushkin: transcribing"
        case .sending: return "Pushkin: sending"
        case .muted: return "Pushkin: muted"
        case .error: return "Pushkin: \(detail.isEmpty ? "error, see log" : detail)"
        case .starting: return "Pushkin: starting\u{2026}"
        case .off: return "Pushkin: \(detail.isEmpty ? "off" : detail)"
        }
    }

    /// Menu bar icon while Yap itself is idle; nil keeps Yap's own.
    var icon: (String, NSColor?)? {
        if speaking { return ("speaker.wave.2.fill", .systemBlue) }
        if let busy = busyIcon { return busy }
        switch state {
        case .awake: return ("ear", .systemRed)
        case .followUp: return ("ear", .systemBlue)
        case .transcribing: return ("waveform", .systemOrange)
        case .sending: return ("paperplane.fill", .systemBlue)
        case .error: return ("exclamationmark.triangle", .systemYellow)
        default: return nil
        }
    }

    /// Set by the conversation while it works or waits for a yes.
    var busyIcon: (String, NSColor?)? { didSet { onChange?() } }

    // MARK: engine

    private func startEngine() {
        if standaloneRunning() {
            state = .error
            detail = "quit the old Pushkin Voice app (pushkin/install.sh retires it)"
            appendLog("standalone Pushkin Voice is running; not starting a second listener\n")
            onChange?()
            DispatchQueue.main.asyncAfter(deadline: .now() + 30) { [weak self] in self?.startEngine() }
            return
        }
        let p = Process()
        p.executableURL = root.appendingPathComponent(".venv/bin/python")
        p.arguments = ["-u", root.appendingPathComponent("engine/pushkin.py").path]
            + (defaults.stringArray(forKey: "pushkinArgs") ?? [])
        var env = ProcessInfo.processInfo.environment
        env["PATH"] = "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        // Yap's whisper-server (Transcriber) is always loaded: no second 750 MB copy.
        env["PUSHKIN_WHISPER_PORT"] = "8767"
        env["PUSHKIN_WHISPER_EXTERNAL"] = "1"
        env["PUSHKIN_AUTO_SEND"] = autoSend ? "1" : "0"
        env["PUSHKIN_TALKBACK"] = talkback
        env["PUSHKIN_VOICE"] = String(voice)
        env["PUSHKIN_MODE"] = conversation ? "converse" : "door"
        if let end = defaults.string(forKey: "pushkinTurnEnd") { env["PUSHKIN_TURN_END"] = end }
        // Yap plays the sent sound (its own setting and volume), so the engine skips its own.
        env["PUSHKIN_HOST_SENT_CUE"] = "1"
        if let device = defaults.string(forKey: "pushkinDevice") { env["PUSHKIN_DEVICE"] = device }
        p.environment = env
        let out = Pipe(), err = Pipe(), inp = Pipe()
        p.standardOutput = out
        p.standardError = err
        p.standardInput = inp
        var buffer = Data()
        out.fileHandleForReading.readabilityHandler = { [weak self] h in
            let d = h.availableData
            guard !d.isEmpty else { return }
            buffer.append(d)
            while let nl = buffer.firstIndex(of: 0x0A) {
                let line = buffer.subdata(in: buffer.startIndex..<nl)
                buffer.removeSubrange(buffer.startIndex...nl)
                DispatchQueue.main.async { self?.handle(line) }
            }
        }
        err.fileHandleForReading.readabilityHandler = { [weak self] h in
            let d = h.availableData
            if !d.isEmpty { self?.appendLog(String(decoding: d, as: UTF8.self)) }
        }
        p.terminationHandler = { [weak self] proc in
            DispatchQueue.main.async { self?.engineEnded(proc.terminationStatus) }
        }
        do {
            try p.run()
        } catch {
            appendLog("engine failed to start: \(error)\n")
            state = .error
            onChange?()
            return
        }
        engine = p
        engineIn = inp.fileHandleForWriting
        state = .starting
        appendLog("engine started in Yap, pid \(p.processIdentifier)\n")
        if muted { send("mute") }
        for who in holds { send("hold \(who)") }
        onChange?()
    }

    private func standaloneRunning() -> Bool {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/pgrep")
        p.arguments = ["-f", "Pushkin Voice.app/Contents/MacOS/PushkinVoice"]
        p.standardOutput = FileHandle.nullDevice
        try? p.run()
        p.waitUntilExit()
        return p.terminationStatus == 0
    }

    private func engineEnded(_ status: Int32) {
        appendLog("engine exited \(status)\n")
        engine = nil
        engineIn = nil
        if stopping { return }
        restarts = restarts.filter { $0.timeIntervalSinceNow > -300 } + [Date()]
        if restarts.count > 5 {
            state = .error
            detail = "engine keeps crashing, see log"
            onChange?()
            return
        }
        state = .starting
        onChange?()
        DispatchQueue.main.asyncAfter(deadline: .now() + 2) { [weak self] in self?.startEngine() }
    }

    private func send(_ command: String) {
        guard let engineIn, let data = (command + "\n").data(using: .utf8) else { return }
        try? engineIn.write(contentsOf: data)
    }

    private func handle(_ line: Data) {
        guard let obj = try? JSONSerialization.jsonObject(with: line) as? [String: Any] else { return }
        if let s = obj["state"] as? String {
            state = State(rawValue: s) ?? .starting
            detail = obj["error"] as? String ?? ""
            appendLog("state \(s)" + (detail.isEmpty ? "" : ": \(detail)")
                + ((obj["by"] as? [String]).map { " (\($0.joined(separator: ", ")))" } ?? "") + "\n")
        }
        let event = obj["event"] as? String
        if conversation, let event, Self.conversationEvents.contains(event) {
            if event == "utterance" {
                let u = Utterance(turn: obj["turn"] as? String ?? "?", text: obj["text"] as? String ?? "",
                                  followup: obj["followup"] as? Bool ?? false,
                                  lastVoice: obj["last_voice"] as? Double ?? Date().timeIntervalSince1970,
                                  textAt: obj["text_at"] as? Double ?? Date().timeIntervalSince1970,
                                  endpointMs: obj["endpoint_ms"] as? Int ?? 0, whisperMs: obj["whisper_ms"] as? Int ?? 0,
                                  reason: obj["reason"] as? String ?? "",
                                  continues: obj["continues"] as? String,
                                  continueSeconds: obj["continue_s"] as? Double ?? 0)
                appendLog("turn \(u.turn) heard (\(u.text.count) chars, endpoint \(u.endpointMs) ms, whisper \(u.whisperMs) ms, by \(u.reason))\n")
                if u.sent { requestSent(u.text) }
                onUtterance?(u)
            }
            if event != "partial" && event != "utterance" {
                appendLog("conv \(event) \(obj["turn"] as? String ?? "")"
                    + (event == "door" ? " ok=\(obj["ok"] as? Bool ?? false)"
                        + ((obj["error"] as? String).map { " error=\($0)" } ?? "") : "")
                    + (event == "followup" ? " open=\(obj["open"] as? Bool ?? false)" : "")
                    + (event == "speech-stopped" ? " by=\(obj["by"] as? String ?? "")" : "") + "\n")
            }
            onEvent?(obj)
        }
        if event == "awake" || obj["state"] as? String == "awake" { onEvent?(["event": "awake"]) }
        switch event {
        case "sent":
            let text = obj["text"] as? String ?? ""
            lastTitle = "Sent: " + (text.count > 60 ? String(text.prefix(60)) + "\u{2026}" : text)
            appendLog("sent (\(text.count) chars, \(obj["wake_to_sent"] ?? "?")s after wake)\n")
            requestSent(text)
        case "cancelled":
            appendLog("cancelled: \(obj["reason"] ?? "")\n")
            // The phone already delivered it: still a send, as far as the owner is concerned.
            if (obj["reason"] as? String)?.hasPrefix("duplicate") == true { requestSent(obj["text"] as? String ?? "") }
            // Dictation taking over is not news: Yap's own start sound already says so.
            if obj["reason"] as? String != "dictation started" { flash("Cancelled") }
        case "discarded":
            let f = DateFormatter()
            f.timeStyle = .short
            lastTitle = "Discarded at \(f.string(from: Date())), nothing sent"
            let by = obj["by"] as? String ?? ""
            appendLog("discarded (\(obj["reason"] ?? ""))" + (by.isEmpty ? "" : " by \(by)") + "\n")
            flash("Discarded")
        case "door" where obj["ok"] as? Bool == false:
            // Conversation mode's hand-off to the door failed (kept in the outbox, retried later).
            lastTitle = "NOT sent to Pushkin: " + (obj["error"] as? String ?? "")
            flash("Not sent")
            onDelivered?(false, obj["text"] as? String ?? "")
        case "dropped-text":
            let text = obj["text"] as? String ?? ""
            lastDropped = text
            let f = DateFormatter()
            f.timeStyle = .short
            lastTitle = "Dropped at \(f.string(from: Date())): " + (text.count > 50 ? String(text.prefix(50)) + "\u{2026}" : text)
            appendLog("dropped turn \(obj["turn"] ?? "") kept (\(text.count) chars, by \(obj["by"] ?? ""))\n")
            onDropped?(text)
        case "delivered":
            let ok = obj["ok"] as? Bool ?? false
            let text = (obj["text"] as? String ?? "")
            let short = text.count > 50 ? String(text.prefix(50)) + "\u{2026}" : text
            let f = DateFormatter()
            f.timeStyle = .short
            appendLog("delivered \(obj["status"] ?? "") after \(obj["after_s"] ?? "?")s (\(text.count) chars)\n")
            lastTitle = (ok ? "Pushkin has it, \(f.string(from: Date())): " : "NOT in Pushkin's thread: ") + short
            flash(ok ? "Delivered" : "Not delivered")
            onDelivered?(ok, text)
        case "nudge":
            appendLog("nudge after \(obj["after"] ?? "?")s quiet\n")
            detail = "still recording, end with \u{201C}over\u{201D}"
        case "closing":
            appendLog("closing cue after \(obj["after"] ?? "?")s quiet\n")
            detail = "long quiet, closing soon unless you speak"
        case "notice":
            if let t = obj["flash"] as? String { flash(t) }
            if let t = obj["last"] as? String { lastTitle = t.count > 70 ? String(t.prefix(70)) + "\u{2026}" : t }
            if let t = obj["log"] as? String { appendLog(t + "\n") }
        case "hold", "release":
            appendLog("\(obj["event"]!) \(obj["who"] ?? "")\n")
        case "level":
            appendLog("input peak \(obj["peak_db"] ?? "?") dBFS (30 s)\n")
        case "rejected":
            appendLog("wake rejected by verifier\n")
        case "awaiting":
            appendLog("waiting for the reply to read aloud (\(obj["why"] ?? ""))\n")
        case "speaking":
            speaking = true
            let text = obj["text"] as? String ?? ""
            lastTitle = "Said: " + (text.count > 60 ? String(text.prefix(60)) + "\u{2026}" : text)
            appendLog("speaking (\(obj["why"] ?? ""), voice \(obj["voice"] ?? "")): \(text)\n")
        case "spoken":
            speaking = false
            appendLog("spoken (\(obj["took"] ?? "?")s, \(obj["barge_ins"] ?? 0) pauses)\n")
        case "speech-stopped":
            speaking = false
            appendLog("speech stopped by \(obj["by"] ?? "?") after \(obj["after"] ?? "?")s\n")
        case "barge-in":
            appendLog("barge-in, listening for stop (level \(obj["level"] ?? "?"), echo \(obj["echo"] ?? "?"))\n")
        case "barge-in-resumed":
            appendLog("resumed, heard: \(obj["heard"] ?? "")\n")
        case "error":
            let err = obj["error"] as? String ?? ""
            appendLog("error: \(err)\n")
            if err.hasPrefix("talk-back") { speaking = false } else {
                flash("Not sent")
                if err.hasPrefix("delivery failed") { onDelivered?(false, obj["text"] as? String ?? "") }
            }
        default: break
        }
        onChange?()
    }

    private static let conversationEvents: Set<String> = [
        "utterance", "partial", "first-audio", "voice-ready", "spoken", "speech-stopped", "followup", "door",
        "voice-done", "cancelled", "discarded", "speaking", "continuing", "continue-done",
    ]

    /// Sound (if on and audible) and the "Sent" flash, on every send. The sound plays after
    /// recording stopped; a short "cue" hold keeps it away from the wake detector all the same.
    private func requestSent(_ text: String) {
        flash("Sent")
        hold("cue")
        let outcome = SentCue.shared.play()
        switch outcome {
        case .played(let volume): appendLog(String(format: "sent sound played, volume %.2f\n", volume))
        case .off: appendLog("sent sound off\n")
        case .silentOutput(let why): appendLog("sent sound skipped: \(why), showing Sent only\n")
        case .testSink: appendLog("sent sound to test sink, not played\n")
        case .failed: appendLog("sent sound failed to play\n")
        }
        var wait = 0.0
        if case .played = outcome { wait = SentCue.shared.duration + 0.05 }
        DispatchQueue.main.asyncAfter(deadline: .now() + wait) { [weak self] in self?.release("cue") }
        onSent?(text)
    }

    private func flash(_ text: String) {
        flashText = text
        flashTimer?.invalidate()
        flashTimer = Timer.scheduledTimer(withTimeInterval: 3, repeats: false) { [weak self] _ in
            self?.flashText = nil
            self?.onChange?()
        }
    }

    private func appendLog(_ s: String) {
        let stamp = ISO8601DateFormatter().string(from: Date())
        let lines = s.split(separator: "\n").map { "\(stamp) \($0)\n" }.joined()
        guard let data = lines.data(using: .utf8) else { return }
        if let h = try? FileHandle(forWritingTo: logURL) {
            h.seekToEndOfFile()
            h.write(data)
            try? h.close()
        } else {
            try? data.write(to: logURL)
        }
    }

    // MARK: hotkey (Carbon: needs no Accessibility)

    /// Ctrl-Option-Cmd-P mutes and unmutes, the same chord the standalone app used.
    private func registerHotKey() {
        guard hotKeyRef == nil else { return }
        var spec = EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed))
        let me = Unmanaged.passUnretained(self).toOpaque()
        InstallEventHandler(GetApplicationEventTarget(), { _, _, ctx in
            guard let ctx else { return noErr }
            let host = Unmanaged<PushkinHost>.fromOpaque(ctx).takeUnretainedValue()
            DispatchQueue.main.async { host.toggleMute() }
            return noErr
        }, 1, &spec, me, nil)
        let id = EventHotKeyID(signature: OSType(0x50534B4E), id: 1)  // 'PSKN'
        RegisterEventHotKey(UInt32(kVK_ANSI_P), UInt32(controlKey | optionKey | cmdKey), id,
                            GetApplicationEventTarget(), 0, &hotKeyRef)
    }
}
