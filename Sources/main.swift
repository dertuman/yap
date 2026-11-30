import AppKit
import Carbon.HIToolbox

/// Pushkin Voice: menu-bar shell around engine/pushkin.py.
/// Owns the microphone permission (the engine runs as its child), shows the state,
/// and mutes with a global hotkey (Ctrl-Option-Cmd-P) that needs no Accessibility grant.
final class App: NSObject, NSApplicationDelegate {
    private let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    private let menu = NSMenu()
    private let stateLine = NSMenuItem(title: "Starting…", action: nil, keyEquivalent: "")
    private let lastLine = NSMenuItem(title: "Nothing sent yet", action: nil, keyEquivalent: "")
    private var muteItem: NSMenuItem!
    private var engine: Process?
    private var engineIn: FileHandle?
    private var state = "starting"
    private var muted = UserDefaults.standard.bool(forKey: "muted")
    private var muteUntil: Date?
    private var restarts: [Date] = []
    private var flashTimer: Timer?
    private var hotKeyRef: EventHotKeyRef?
    private let logURL = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Logs/PushkinVoice.log")

    private var root: URL {
        if let dir = Bundle.main.object(forInfoDictionaryKey: "PushkinRoot") as? String {
            return URL(fileURLWithPath: dir)
        }
        return URL(fileURLWithPath: FileManager.default.currentDirectoryPath)
    }

    func applicationDidFinishLaunching(_ note: Notification) {
        stateLine.isEnabled = false
        lastLine.isEnabled = false
        menu.addItem(stateLine)
        menu.addItem(lastLine)
        menu.addItem(.separator())
        muteItem = NSMenuItem(title: "Mute", action: #selector(toggleMute), keyEquivalent: "p")
        muteItem.keyEquivalentModifierMask = [.control, .option, .command]
        muteItem.target = self
        menu.addItem(muteItem)
        let hour = NSMenuItem(title: "Mute for 1 hour", action: #selector(muteHour), keyEquivalent: "")
        hour.target = self
        menu.addItem(hour)
        menu.addItem(.separator())
        let logItem = NSMenuItem(title: "Open log", action: #selector(openLog), keyEquivalent: "")
        logItem.target = self
        menu.addItem(logItem)
        let quit = NSMenuItem(title: "Quit Pushkin Voice", action: #selector(quit), keyEquivalent: "q")
        quit.target = self
        menu.addItem(quit)
        item.menu = menu
        registerHotKey()
        render()
        startEngine()
        Timer.scheduledTimer(withTimeInterval: 30, repeats: true) { [weak self] _ in
            guard let self, let until = self.muteUntil, Date() >= until else { return }
            self.muteUntil = nil
            self.setMuted(false)
        }
    }

    // MARK: engine

    private func startEngine() {
        let p = Process()
        p.executableURL = root.appendingPathComponent(".venv/bin/python")
        p.arguments = ["-u", root.appendingPathComponent("engine/pushkin.py").path]
        var env = ProcessInfo.processInfo.environment
        env["PATH"] = "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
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
            state = "error"
            render()
            return
        }
        engine = p
        engineIn = inp.fileHandleForWriting
        appendLog("engine started pid \(p.processIdentifier)\n")
        if muted { send("mute") }
    }

    private func engineEnded(_ status: Int32) {
        appendLog("engine exited \(status)\n")
        engine = nil
        restarts = restarts.filter { $0.timeIntervalSinceNow > -300 } + [Date()]
        if restarts.count > 5 {
            state = "error"
            stateLine.title = "Engine keeps crashing, see log"
            render()
            return
        }
        state = "starting"
        render()
        DispatchQueue.main.asyncAfter(deadline: .now() + 2) { [weak self] in self?.startEngine() }
    }

    private func send(_ command: String) {
        engineIn?.write((command + "\n").data(using: .utf8)!)
    }

    private func handle(_ line: Data) {
        guard let obj = try? JSONSerialization.jsonObject(with: line) as? [String: Any] else { return }
        if let s = obj["state"] as? String {
            state = s
            appendLog("state \(s)" + ((obj["error"] as? String).map { ": \($0)" } ?? "") + "\n")
            if let e = obj["error"] as? String { stateLine.title = e.count > 70 ? String(e.prefix(70)) + "…" : e }
        }
        switch obj["event"] as? String {
        case "sent":
            let text = obj["text"] as? String ?? ""
            lastLine.title = "Sent: " + (text.count > 60 ? String(text.prefix(60)) + "…" : text)
            let secs = obj["wake_to_sent"].map { "\($0)" } ?? "?"
            appendLog("sent (\(text.count) chars, \(secs)s after wake)\n")
            flash("Sent")
        case "cancelled":
            appendLog("cancelled: \(obj["reason"] ?? "")\n")
            flash("Cancelled")
        case "discarded":
            let f = DateFormatter()
            f.timeStyle = .short
            lastLine.title = "Discarded at \(f.string(from: Date())), nothing sent"
            appendLog("discarded (\(obj["reason"] ?? ""))\n")
            flash("Discarded")
        case "nudge":
            appendLog("nudge after \(obj["after"] ?? "?")s quiet\n")
            stateLine.title = "Still recording, end with “over”"
        case "notice":
            // Generic, so later engine changes can show text without rebuilding the app
            // (a rebuild can cost the microphone grant).
            if let t = obj["flash"] as? String { flash(t) }
            if let t = obj["last"] as? String { lastLine.title = t.count > 70 ? String(t.prefix(70)) + "…" : t }
            if let t = obj["log"] as? String { appendLog(t + "\n") }
        case "level":
            appendLog("input peak \(obj["peak_db"] ?? "?") dBFS (30 s)\n")
        case "rejected":
            appendLog("wake rejected by verifier\n")
        case "error":
            appendLog("error: \(obj["error"] ?? "")\n")
            flash("Not sent")
        default: break
        }
        render()
    }

    // MARK: UI

    private func render() {
        let (symbol, label, tint): (String, String, NSColor?) = {
            switch state {
            case "listening": return ("ear", "Listening for “Pushkin”", nil)
            case "awake": return ("mic.fill", "Recording, end with “over”", .systemRed)
            case "transcribing": return ("waveform", "Transcribing on this Mac", .systemOrange)
            case "sending": return ("paperplane.fill", "Sending to the door", .systemBlue)
            case "muted": return ("mic.slash", "Muted, microphone closed", nil)
            case "error": return ("exclamationmark.triangle", "Error, see log", .systemYellow)
            default: return ("ellipsis", "Starting…", nil)
            }
        }()
        if let button = item.button {
            let img = NSImage(systemSymbolName: symbol, accessibilityDescription: label)
            img?.isTemplate = tint == nil
            button.image = tint == nil ? img : img?.withSymbolConfiguration(.init(paletteColors: [tint!]))
            button.toolTip = "Pushkin Voice: \(label)"
        }
        if (state != "error" || stateLine.title.isEmpty) && !(state == "awake" && stateLine.title.hasPrefix("Still")) {
            stateLine.title = label
        }
        if let until = muteUntil, muted {
            let f = DateFormatter()
            f.timeStyle = .short
            stateLine.title = "Muted until \(f.string(from: until))"
        }
        muteItem.title = muted ? "Unmute" : "Mute"
    }

    private func flash(_ text: String) {
        item.button?.title = " " + text
        flashTimer?.invalidate()
        flashTimer = Timer.scheduledTimer(withTimeInterval: 3, repeats: false) { [weak self] _ in
            self?.item.button?.title = ""
        }
    }

    private func setMuted(_ value: Bool) {
        muted = value
        UserDefaults.standard.set(value, forKey: "muted")
        if !value { muteUntil = nil }
        send(value ? "mute" : "unmute")
        render()
    }

    @objc func toggleMute() { setMuted(!muted) }

    @objc func muteHour() {
        muteUntil = Date().addingTimeInterval(3600)
        setMuted(true)
    }

    @objc func openLog() { NSWorkspace.shared.open(logURL) }

    @objc func quit() {
        send("quit")
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
            self.engine?.terminate()
            NSApp.terminate(nil)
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

    // MARK: hotkey (Carbon: works without Accessibility)

    private func registerHotKey() {
        var spec = EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed))
        let me = Unmanaged.passUnretained(self).toOpaque()
        InstallEventHandler(GetApplicationEventTarget(), { _, _, ctx in
            guard let ctx else { return noErr }
            let app = Unmanaged<App>.fromOpaque(ctx).takeUnretainedValue()
            DispatchQueue.main.async { app.toggleMute() }
            return noErr
        }, 1, &spec, me, nil)
        let id = EventHotKeyID(signature: OSType(0x50534B4E), id: 1)  // 'PSKN'
        RegisterEventHotKey(UInt32(kVK_ANSI_P), UInt32(controlKey | optionKey | cmdKey), id,
                            GetApplicationEventTarget(), 0, &hotKeyRef)
    }
}

let app = NSApplication.shared
let delegate = App()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
