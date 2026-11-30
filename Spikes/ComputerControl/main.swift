import AVFoundation
import AppKit
import ApplicationServices

// yap-control: spike for driving the Mac by voice through the Accessibility (AX) tree.
//
// Voice (mic or a wav) -> Yap's whisper-server (127.0.0.1:8767) -> a loop where Claude
// Opus 5.5 (medium effort, through the local `claude` CLI) reads a compact AX snapshot of
// the front window and answers with one action per turn. Actions run through AXUIElement
// (press, set value, menu paths), with keystrokes only for Return and shortcuts.
// No screenshots. Separate target: nothing here is compiled into Yap.
//
//   yap-control "open Safari and go to ahorita.co.uk"   text command
//   yap-control --wav command.wav                        transcribe, then run
//   yap-control --listen 6                               record 6 s from the mic, then run
//   yap-control --snapshot Safari                        print the AX snapshot only
//   yap-control --speak ...                              say the result aloud

// MARK: output

let t0 = Date()
func log(_ s: String) {
    let t = String(format: "%6.2f", Date().timeIntervalSince(t0))
    FileHandle.standardError.write(Data("[\(t)s] \(s)\n".utf8))
}

// MARK: AX helpers

func attr(_ el: AXUIElement, _ name: String) -> AnyObject? {
    var v: AnyObject?
    return AXUIElementCopyAttributeValue(el, name as CFString, &v) == .success ? v : nil
}

func str(_ el: AXUIElement, _ name: String) -> String? {
    guard let v = attr(el, name) else { return nil }
    if let s = v as? String { return s }
    if let n = v as? NSNumber { return n.stringValue }
    return nil
}

func children(_ el: AXUIElement) -> [AXUIElement] {
    (attr(el, kAXChildrenAttribute) as? [AXUIElement]) ?? []
}

func actions(_ el: AXUIElement) -> [String] {
    var names: CFArray?
    guard AXUIElementCopyActionNames(el, &names) == .success else { return [] }
    return (names as? [String]) ?? []
}

func frame(_ el: AXUIElement) -> CGRect? {
    guard let p = attr(el, kAXPositionAttribute), let s = attr(el, kAXSizeAttribute) else { return nil }
    var point = CGPoint.zero, size = CGSize.zero
    AXValueGetValue(p as! AXValue, .cgPoint, &point)
    AXValueGetValue(s as! AXValue, .cgSize, &size)
    return CGRect(origin: point, size: size)
}

func clip(_ s: String, _ n: Int = 60) -> String {
    let one = s.replacingOccurrences(of: "\n", with: " ")
    return one.count > n ? String(one.prefix(n)) + "..." : one
}

/// The real front app. NSWorkspace.frontmostApplication goes stale in a CLI with no run loop.
func frontApp() -> NSRunningApplication? {
    let sys = AXUIElementCreateSystemWide()
    if let v = attr(sys, kAXFocusedApplicationAttribute) {
        var pid: pid_t = 0
        AXUIElementGetPid(v as! AXUIElement, &pid)
        if let app = NSRunningApplication(processIdentifier: pid) { return app }
    }
    return NSWorkspace.shared.frontmostApplication
}

/// Bring an app forward. NSRunningApplication.activate is refused for a background CLI on
/// recent macOS; `open -a` goes through LaunchServices and is honoured.
func activate(_ app: NSRunningApplication) {
    if let url = app.bundleURL {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/open")
        p.arguments = [url.path]
        try? p.run()
        p.waitUntilExit()
    }
    AXUIElementSetAttributeValue(AXUIElementCreateApplication(app.processIdentifier), kAXFrontmostAttribute as CFString, kCFBooleanTrue)
    for _ in 0..<20 where frontApp()?.processIdentifier != app.processIdentifier { usleep(50_000) }
}

func runningApp(_ name: String) -> NSRunningApplication? {
    let n = name.lowercased()
    return NSWorkspace.shared.runningApplications.first {
        ($0.localizedName?.lowercased() == n) || ($0.bundleIdentifier?.lowercased() == n)
    } ?? NSWorkspace.shared.runningApplications.first {
        $0.activationPolicy == .regular && ($0.localizedName?.lowercased().contains(n) ?? false)
    }
}

/// Chromium and Electron apps (Chrome, T3, Slack) build their web AX tree only when asked.
func wakeWebAccessibility(_ app: AXUIElement) {
    AXUIElementSetAttributeValue(app, "AXManualAccessibility" as CFString, kCFBooleanTrue)
    AXUIElementSetAttributeValue(app, "AXEnhancedUserInterface" as CFString, kCFBooleanTrue)
}

// MARK: snapshot

/// Roles worth showing the model. Containers are walked but not printed.
let actionable: Set<String> = [
    "AXButton", "AXTextField", "AXTextArea", "AXSearchField", "AXComboBox", "AXLink",
    "AXCheckBox", "AXRadioButton", "AXPopUpButton", "AXMenuButton", "AXMenuItem", "AXTab",
    "AXDisclosureTriangle", "AXSlider", "AXIncrementor", "AXRow", "AXTabButton",
]
let context: Set<String> = ["AXStaticText", "AXHeading", "AXImage"]

final class Snapshot {
    var refs: [String: AXUIElement] = [:]
    var lines: [String] = []
    var count = 0
    let maxNodes: Int
    let started = Date()

    init(maxNodes: Int = 350) { self.maxNodes = maxNodes }

    func add(_ el: AXUIElement, role: String, depth: Int) {
        let title = str(el, kAXTitleAttribute) ?? ""
        let desc = str(el, kAXDescriptionAttribute) ?? ""
        let value = str(el, kAXValueAttribute) ?? ""
        let help = str(el, kAXPlaceholderValueAttribute) ?? ""
        var label = (desc.isEmpty || desc == title) ? title : (title.isEmpty ? desc : "\(title) / \(desc)")
        // Rows (sidebars, mail lists, tables) carry their text in descendants: inline it.
        if role == "AXRow", label.isEmpty { label = clip(rowText(el), 100) }
        if context.contains(role) {
            let text = label.isEmpty ? value : label
            guard !text.trimmingCharacters(in: .whitespaces).isEmpty else { return }
            lines.append(String(repeating: " ", count: min(depth, 8)) + "- \(role.dropFirst(2)) \"\(clip(text, 80))\"")
            return
        }
        count += 1
        let ref = "e\(count)"
        refs[ref] = el
        var line = String(repeating: " ", count: min(depth, 8)) + "\(ref) \(role.dropFirst(2))"
        if !label.isEmpty { line += " \"\(clip(label))\"" }
        if !value.isEmpty, value != label { line += " value=\"\(clip(value, 80))\"" }
        if !help.isEmpty { line += " placeholder=\"\(clip(help))\"" }
        if ["AXTextField", "AXTextArea", "AXSearchField", "AXComboBox"].contains(role),
           (attr(el, kAXFocusedAttribute) as? Bool) == true { line += " [focused]" }
        if role == "AXRow", (attr(el, kAXSelectedAttribute) as? Bool) == true { line += " [selected]" }
        if (attr(el, kAXEnabledAttribute) as? Bool) == false { line += " [disabled]" }
        lines.append(line)
    }

    func walk(_ el: AXUIElement, depth: Int) {
        guard count < maxNodes, depth < 40, Date().timeIntervalSince(started) < 4 else { return }
        let role = str(el, kAXRoleAttribute) ?? ""
        if role == "AXMenuBar" { return }  // menus are reached with the menu action
        if actionable.contains(role) || context.contains(role) {
            add(el, role: role, depth: depth)
            if role == "AXTextArea" || role == "AXTextField" || role == "AXRow" { return }
        }
        // Rows in big tables or web lists: cap the fan-out so one list cannot eat the budget.
        for child in children(el).prefix(120) { walk(child, depth: depth + 1) }
    }
}

func rowText(_ el: AXUIElement, depth: Int = 0) -> String {
    guard depth < 4 else { return "" }
    var parts: [String] = []
    for c in children(el).prefix(12) {
        let role = str(c, kAXRoleAttribute) ?? ""
        if role == "AXStaticText" || role == "AXTextField" {
            if let v = str(c, kAXValueAttribute), !v.isEmpty { parts.append(v) }
        } else {
            let t = rowText(c, depth: depth + 1)
            if !t.isEmpty { parts.append(t) }
        }
    }
    return parts.joined(separator: " | ")
}

func snapshot(appName: String?) -> (String, Snapshot, pid_t?) {
    let snap = Snapshot()
    guard let app = appName.flatMap(runningApp) ?? frontApp() else {
        return ("no app", snap, nil)
    }
    let axApp = AXUIElementCreateApplication(app.processIdentifier)
    wakeWebAccessibility(axApp)
    var header = "App: \(app.localizedName ?? "?") (frontmost: \(frontApp()?.localizedName ?? "?"))\n"
    let windows = (attr(axApp, kAXWindowsAttribute) as? [AXUIElement]) ?? []
    let focused = attr(axApp, kAXFocusedWindowAttribute).map { $0 as! AXUIElement }
    header += "Windows: " + windows.map { "\"\(clip(str($0, kAXTitleAttribute) ?? "untitled", 40))\"" }.joined(separator: ", ") + "\n"
    if let win = focused ?? windows.first {
        header += "Focused window: \"\(str(win, kAXTitleAttribute) ?? "")\"\n"
        snap.walk(win, depth: 0)
    }
    // Sheets and dialogs can sit outside the window tree.
    if let sheet = attr(axApp, kAXFocusedUIElementAttribute), snap.count == 0 {
        snap.walk(sheet as! AXUIElement, depth: 0)
    }
    var body = snap.lines.joined(separator: "\n")
    if snap.count >= snap.maxNodes { body += "\n(truncated at \(snap.maxNodes) elements)" }
    return (header + body, snap, app.processIdentifier)
}

// MARK: actions

func press(_ el: AXUIElement) -> String {
    let names = actions(el)
    for a in [kAXPressAction, kAXConfirmAction, kAXPickAction, "AXOpen"] where names.contains(a as String) {
        if AXUIElementPerformAction(el, a as CFString) == .success { return "pressed (\(a))" }
    }
    // Rows, cells and some web nodes have no press action: select, then fall back to a real click.
    if AXUIElementSetAttributeValue(el, kAXSelectedAttribute as CFString, kCFBooleanTrue) == .success {
        return "selected"
    }
    if let f = frame(el) {
        click(at: CGPoint(x: f.midX, y: f.midY))
        return "clicked at center (no AX press action)"
    }
    return "failed: no press action and no frame"
}

func click(at p: CGPoint) {
    let src = CGEventSource(stateID: .hidSystemState)
    for type in [CGEventType.leftMouseDown, .leftMouseUp] {
        CGEvent(mouseEventSource: src, mouseType: type, mouseCursorPosition: p, mouseButton: .left)?.post(tap: .cghidEventTap)
        usleep(40_000)
    }
}

func setValue(_ el: AXUIElement, _ text: String) -> String {
    AXUIElementSetAttributeValue(el, kAXFocusedAttribute as CFString, kCFBooleanTrue)
    let r = AXUIElementSetAttributeValue(el, kAXValueAttribute as CFString, text as CFString)
    if r == .success { return "value set" }
    // Some web fields reject AXValue: focus and type instead.
    typeText(text)
    return "typed (AXValue rejected: \(r.rawValue))"
}

let keyCodes: [String: CGKeyCode] = [
    "return": 36, "enter": 36, "tab": 48, "space": 49, "delete": 51, "escape": 53, "esc": 53,
    "left": 123, "right": 124, "down": 125, "up": 126,
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9, "b": 11,
    "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "o": 31, "u": 32, "i": 34, "p": 35,
    "l": 37, "j": 38, "k": 40, "n": 45, "m": 46, ",": 43, ".": 47, "/": 44,
    "1": 18, "2": 19, "3": 20, "4": 21, "5": 23, "6": 22, "7": 26, "8": 28, "9": 25, "0": 29,
]

func key(_ combo: String) -> String {
    let parts = combo.lowercased().split(separator: "+").map(String.init)
    guard let last = parts.last, let code = keyCodes[last] else { return "unknown key \(combo)" }
    var flags = CGEventFlags()
    for m in parts.dropLast() {
        switch m {
        case "cmd", "command": flags.insert(.maskCommand)
        case "shift": flags.insert(.maskShift)
        case "alt", "option", "opt": flags.insert(.maskAlternate)
        case "ctrl", "control": flags.insert(.maskControl)
        default: return "unknown modifier \(m)"
        }
    }
    let src = CGEventSource(stateID: .hidSystemState)
    for down in [true, false] {
        let e = CGEvent(keyboardEventSource: src, virtualKey: code, keyDown: down)
        e?.flags = flags
        e?.post(tap: .cghidEventTap)
        usleep(30_000)
    }
    return "sent \(combo)"
}

func typeText(_ text: String) {
    let src = CGEventSource(stateID: .hidSystemState)
    for ch in text.utf16 {
        var c = ch
        for down in [true, false] {
            let e = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: down)
            e?.keyboardSetUnicodeString(stringLength: 1, unicodeString: &c)
            e?.post(tap: .cghidEventTap)
        }
        usleep(8_000)
    }
}

func openApp(_ name: String) -> String {
    if let app = runningApp(name) {
        activate(app)
        return "activated \(app.localizedName ?? name)"
    }
    let p = Process()
    p.executableURL = URL(fileURLWithPath: "/usr/bin/open")
    p.arguments = ["-a", name]
    try? p.run()
    p.waitUntilExit()
    for _ in 0..<40 where runningApp(name) == nil { usleep(100_000) }
    return p.terminationStatus == 0 ? "launched \(name)" : "could not open app \(name)"
}

/// Walks the app's menu bar by titles, e.g. ["File", "New Window"]. Pure AX, no clicks.
func menu(_ appName: String?, _ path: [String]) -> String {
    guard let app = appName.flatMap(runningApp) ?? frontApp() else { return "no app" }
    var node = AXUIElementCreateApplication(app.processIdentifier)
    guard let bar = attr(node, kAXMenuBarAttribute) else { return "no menu bar" }
    node = bar as! AXUIElement
    for (i, title) in path.enumerated() {
        let items = children(node).flatMap { c -> [AXUIElement] in
            (str(c, kAXRoleAttribute) == "AXMenu") ? children(c) : [c]
        }
        guard let hit = items.first(where: { (str($0, kAXTitleAttribute) ?? "").lowercased() == title.lowercased() })
            ?? items.first(where: { (str($0, kAXTitleAttribute) ?? "").lowercased().hasPrefix(title.lowercased()) })
        else {
            let have = items.compactMap { str($0, kAXTitleAttribute) }.filter { !$0.isEmpty }.prefix(30)
            return "menu item \"\(title)\" not found; have: \(have.joined(separator: ", "))"
        }
        if i == path.count - 1 {
            AXUIElementPerformAction(hit, kAXPressAction as CFString)
            return "menu \(path.joined(separator: " > ")) pressed"
        }
        node = hit
    }
    return "empty menu path"
}

// MARK: model

let system = """
You control a Mac for the user through the macOS Accessibility tree. Each turn you get the \
user's spoken command (transcribed, may be noisy), what you have done so far, and a snapshot of \
the target app's focused window: one line per element, `eN Role "label" value=... [focused]`. \
Answer with ONE JSON object and nothing else:
{"action": "...", ...args, "why": "<short>"}
Actions:
- {"action":"open_app","app":"Safari"}            launch or bring to front
- {"action":"snapshot","app":"Mail"}              look at another app's window instead
- {"action":"press","ref":"e12"}                   AXPress a button, link, menu item, tab, row
- {"action":"set_value","ref":"e3","text":"...","submit":true}  fill a text field (replaces it); submit presses return after
- {"action":"key","combo":"return"}               keystroke to the front app (return, escape, cmd+l, cmd+n, tab)
- {"action":"type","text":"..."}                  type into the focused element
- {"action":"menu","app":"Finder","path":["Go","Downloads"]}  menu bar by titles
- {"action":"done","say":"<one short sentence for the user>"}
- {"action":"fail","say":"<why, one sentence>"}
Rules: prefer press/set_value/menu over keys and typing. For address and search fields use \
set_value with submit true. The app is brought to the front for you before keys. Refs change every turn: only use refs from the latest snapshot. \
Never send email, delete, buy or post unless the command explicitly says so. When the command \
is done (check the snapshot), answer done. Keep "why" under 12 words.
"""

func ask(_ prompt: String) -> [String: Any]? {
    let p = Process()
    p.executableURL = URL(fileURLWithPath: NSString(string: "~/.local/bin/claude").expandingTildeInPath)
    p.arguments = ["-p", "--model", "claude-opus-5-5", "--effort", "medium", "--tools", "",
                   "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence",
                   "--system-prompt", system]
    p.currentDirectoryURL = FileManager.default.temporaryDirectory
    let input = Pipe(), output = Pipe()
    p.standardInput = input
    p.standardOutput = output
    p.standardError = FileHandle.nullDevice
    do { try p.run() } catch { log("claude failed to start: \(error)"); return nil }
    input.fileHandleForWriting.write(Data(prompt.utf8))
    input.fileHandleForWriting.closeFile()
    let data = output.fileHandleForReading.readDataToEndOfFile()
    p.waitUntilExit()
    let text = String(decoding: data, as: UTF8.self)
    guard let start = text.firstIndex(of: "{"), let end = text.lastIndex(of: "}") else {
        log("model said: \(clip(text, 200))")
        return nil
    }
    return try? JSONSerialization.jsonObject(with: Data(text[start...end].utf8)) as? [String: Any]
}

// MARK: loop

func run(command: String, maxSteps: Int = 14) -> String {
    log("command: \(command)")
    var history: [String] = []
    var target: String? = nil
    var snap = Snapshot()
    var launched = Set<String>()
    for step in 1...maxSteps {
        let s0 = Date()
        let (text, s, _) = snapshot(appName: target)
        snap = s
        let snapMs = Int(Date().timeIntervalSince(s0) * 1000)
        log("step \(step): snapshot \(snap.count) refs, \(text.count) chars, \(snapMs) ms")
        let prompt = """
        Command: \(command)
        Names the user often says (speech-to-text garbles them, so a near miss of one of these, in a name or a domain, means that one): \(Vocabulary.load().terms.joined(separator: ", "))

        Done so far:
        \(history.isEmpty ? "(nothing)" : history.enumerated().map { "\($0.offset + 1). \($0.element)" }.joined(separator: "\n"))

        Snapshot:
        \(text)
        """
        let m0 = Date()
        guard let a = ask(prompt), let action = a["action"] as? String else {
            history.append("(model reply unreadable)")
            continue
        }
        let modelMs = Int(Date().timeIntervalSince(m0) * 1000)
        let why = a["why"] as? String ?? ""
        let ref = a["ref"] as? String
        var result: String
        switch action {
        case "open_app":
            let name = a["app"] as? String ?? ""
            // Never launch an app the user did not have open more than once per command.
            if runningApp(name) == nil, launched.contains(name.lowercased()) {
                result = "refused: \(name) was already launched once this command and has quit"
            } else {
                if runningApp(name) == nil { launched.insert(name.lowercased()) }
                result = openApp(name)
            }
            target = name
            usleep(900_000)
        case "snapshot":
            target = a["app"] as? String
            result = "now looking at \(target ?? "front app")"
        case "press":
            if let ref, let el = snap.refs[ref] { result = press(el) } else { result = "unknown ref \(ref ?? "-")" }
            usleep(700_000)
        case "set_value":
            if let ref, let el = snap.refs[ref] { result = setValue(el, a["text"] as? String ?? "") } else { result = "unknown ref \(ref ?? "-")" }
            if (a["submit"] as? Bool) == true {
                if let t = target, let app = runningApp(t), frontApp()?.processIdentifier != app.processIdentifier { activate(app) }
                result += ", " + key("return")
                usleep(1_200_000)
            } else { usleep(200_000) }
        case "key":
            if let t = target, let app = runningApp(t), frontApp()?.processIdentifier != app.processIdentifier { activate(app) }
            result = key(a["combo"] as? String ?? "")
            usleep(900_000)
        case "type":
            if let t = target, let app = runningApp(t), frontApp()?.processIdentifier != app.processIdentifier { activate(app) }
            typeText(a["text"] as? String ?? "")
            result = "typed"
        case "menu":
            let name = a["app"] as? String ?? target
            result = menu(name, a["path"] as? [String] ?? [])
            if let name { target = name }
            usleep(700_000)
        case "done", "fail":
            let say = a["say"] as? String ?? action
            log("\(action.uppercased()) after \(step) steps: \(say)  (model \(modelMs) ms)")
            return say
        default:
            result = "unknown action"
        }
        let desc = "\(action) \(ref ?? "") \(a["app"] as? String ?? "") \(a["text"] as? String ?? "") \(a["combo"] as? String ?? "") \((a["path"] as? [String])?.joined(separator: ">") ?? "")"
            .split(separator: " ").joined(separator: " ")
        log("step \(step): \(desc) -> \(result)  (model \(modelMs) ms; \(why))")
        history.append("\(desc) -> \(result)")
    }
    return "Stopped after \(maxSteps) steps."
}

// MARK: voice

let whisper = URL(string: "http://127.0.0.1:8767/inference")!

func transcribe(_ wav: URL) -> String? {
    guard let audio = try? Data(contentsOf: wav) else { return nil }
    var req = URLRequest(url: whisper)
    req.httpMethod = "POST"
    let b = "yapctl-\(UUID().uuidString)"
    req.setValue("multipart/form-data; boundary=\(b)", forHTTPHeaderField: "Content-Type")
    var body = Data()
    let vocab = Vocabulary.load()
    for (k, v) in [("temperature", "0.0"), ("response_format", "json"), ("language", "en"), ("prompt", vocab.prompt())] where !v.isEmpty {
        body.append(Data("--\(b)\r\nContent-Disposition: form-data; name=\"\(k)\"\r\n\r\n\(v)\r\n".utf8))
    }
    body.append(Data("--\(b)\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.wav\"\r\nContent-Type: audio/wav\r\n\r\n".utf8))
    body.append(audio)
    body.append(Data("\r\n--\(b)--\r\n".utf8))
    req.httpBody = body
    let sem = DispatchSemaphore(value: 0)
    var out: String?
    URLSession.shared.dataTask(with: req) { data, _, _ in
        if let data, let j = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            out = (j["text"] as? String).map { vocab.apply($0.replacingOccurrences(of: "\n", with: " ")).trimmingCharacters(in: .whitespacesAndNewlines) }
        }
        sem.signal()
    }.resume()
    sem.wait()
    return out
}

func record(seconds: Double) -> URL? {
    let url = FileManager.default.temporaryDirectory.appendingPathComponent("yap-control.wav")
    let settings: [String: Any] = [AVFormatIDKey: kAudioFormatLinearPCM, AVSampleRateKey: 16000,
                                   AVNumberOfChannelsKey: 1, AVLinearPCMBitDepthKey: 16]
    guard let rec = try? AVAudioRecorder(url: url, settings: settings) else { return nil }
    log("listening \(seconds) s...")
    rec.record(forDuration: seconds)
    Thread.sleep(forTimeInterval: seconds + 0.3)
    rec.stop()
    return url
}

func speak(_ s: String) {
    let p = Process()
    p.executableURL = URL(fileURLWithPath: "/usr/bin/say")
    p.arguments = [s]
    try? p.run()
    p.waitUntilExit()
}

// MARK: main

var args = Array(CommandLine.arguments.dropFirst())
guard AXIsProcessTrusted() else {
    log("Accessibility permission missing for this process (System Settings > Privacy > Accessibility).")
    exit(2)
}
let shouldSpeak = args.contains("--speak")
args.removeAll { $0 == "--speak" }

var command: String?
switch args.first {
case "--snapshot":
    let (text, _, _) = snapshot(appName: args.dropFirst().first)
    print(text)
    exit(0)
case "--wav":
    command = transcribe(URL(fileURLWithPath: args[1]))
    log("heard: \(command ?? "(nothing)")")
case "--listen":
    if let wav = record(seconds: Double(args.dropFirst().first ?? "6") ?? 6) {
        command = transcribe(wav)
        log("heard: \(command ?? "(nothing)")")
    }
case .some:
    command = args.joined(separator: " ")
case .none:
    print("usage: yap-control \"command\" | --wav file.wav | --listen [seconds] | --snapshot [App]  [--speak]")
    exit(1)
}
guard let command, !command.isEmpty else { log("no command"); exit(1) }
let result = run(command: command)
print(result)
if shouldSpeak { speak(result) }
