import AppKit
import ApplicationServices

/// The Accessibility layer Pushkin acts through: a pruned text snapshot of a window with refs
/// (`e12`) the model can name, and actions on those refs. No screenshots, no blind clicks at
/// coordinates, no typing into something that is not a focused text field. Everything here runs
/// off the main thread (a big window can take seconds to walk).
enum AX {
    static func attr(_ el: AXUIElement, _ name: String) -> AnyObject? {
        var v: AnyObject?
        return AXUIElementCopyAttributeValue(el, name as CFString, &v) == .success ? v : nil
    }

    static func str(_ el: AXUIElement, _ name: String) -> String? {
        guard let v = attr(el, name) else { return nil }
        if let s = v as? String { return s }
        if let n = v as? NSNumber { return n.stringValue }
        return nil
    }

    static func children(_ el: AXUIElement) -> [AXUIElement] {
        (attr(el, kAXChildrenAttribute) as? [AXUIElement]) ?? []
    }

    static func actions(_ el: AXUIElement) -> [String] {
        var names: CFArray?
        guard AXUIElementCopyActionNames(el, &names) == .success else { return [] }
        return (names as? [String]) ?? []
    }

    static func frame(_ el: AXUIElement) -> CGRect? {
        guard let p = attr(el, kAXPositionAttribute), let s = attr(el, kAXSizeAttribute),
              CFGetTypeID(p) == AXValueGetTypeID(), CFGetTypeID(s) == AXValueGetTypeID() else { return nil }
        var point = CGPoint.zero, size = CGSize.zero
        AXValueGetValue(p as! AXValue, .cgPoint, &point)
        AXValueGetValue(s as! AXValue, .cgSize, &size)
        return CGRect(origin: point, size: size)
    }

    static func role(_ el: AXUIElement) -> String { str(el, kAXRoleAttribute) ?? "" }

    static func label(_ el: AXUIElement) -> String {
        let title = str(el, kAXTitleAttribute) ?? ""
        let desc = str(el, kAXDescriptionAttribute) ?? ""
        if desc.isEmpty || desc == title { return title }
        return title.isEmpty ? desc : "\(title) / \(desc)"
    }

    static func clip(_ s: String, _ n: Int = 60) -> String {
        let one = s.replacingOccurrences(of: "\n", with: " ")
        return one.count > n ? String(one.prefix(n)) + "..." : one
    }

    // MARK: apps

    /// The real front app, from the system-wide AX focus.
    static func frontApp() -> NSRunningApplication? {
        let sys = AXUIElementCreateSystemWide()
        if let v = attr(sys, kAXFocusedApplicationAttribute), CFGetTypeID(v) == AXUIElementGetTypeID() {
            var pid: pid_t = 0
            AXUIElementGetPid(v as! AXUIElement, &pid)
            if let app = NSRunningApplication(processIdentifier: pid) { return app }
        }
        return NSWorkspace.shared.frontmostApplication
    }

    static func runningApp(_ name: String) -> NSRunningApplication? {
        let n = name.lowercased()
        let apps = NSWorkspace.shared.runningApplications
        return apps.first { $0.localizedName?.lowercased() == n || $0.bundleIdentifier?.lowercased() == n }
            ?? apps.first { $0.activationPolicy == .regular && ($0.localizedName?.lowercased().contains(n) ?? false) }
    }

    /// Bring an app forward and wait until AX agrees it is in front.
    @discardableResult
    static func activate(_ app: NSRunningApplication) -> Bool {
        app.activate()
        AXUIElementSetAttributeValue(AXUIElementCreateApplication(app.processIdentifier),
                                     kAXFrontmostAttribute as CFString, kCFBooleanTrue)
        for _ in 0..<30 {
            if frontApp()?.processIdentifier == app.processIdentifier { return true }
            usleep(50_000)
        }
        if let url = app.bundleURL {
            NSWorkspace.shared.openApplication(at: url, configuration: NSWorkspace.OpenConfiguration())
            for _ in 0..<20 {
                if frontApp()?.processIdentifier == app.processIdentifier { return true }
                usleep(50_000)
            }
        }
        return false
    }

    /// Chromium and Electron apps build their web AX tree only when asked.
    static func wakeWeb(_ app: AXUIElement) {
        AXUIElementSetAttributeValue(app, "AXManualAccessibility" as CFString, kCFBooleanTrue)
    }

    static let chromeID = "com.google.Chrome"

    static var chromeURL: URL? { NSWorkspace.shared.urlForApplication(withBundleIdentifier: chromeID) }

    /// Installed apps by lowercased name (Safari left out: Pushkin never opens it).
    static let installedApps: [String: URL] = {
        var out: [String: URL] = [:]
        let fm = FileManager.default
        let dirs = ["/Applications", "/System/Applications", "/System/Applications/Utilities",
                    "/Applications/Utilities", NSHomeDirectory() + "/Applications"]
        for d in dirs {
            for f in (try? fm.contentsOfDirectory(atPath: d)) ?? [] where f.hasSuffix(".app") {
                let name = String(f.dropLast(4)).lowercased()
                if name == "safari" { continue }
                out[name] = out[name] ?? URL(fileURLWithPath: d).appendingPathComponent(f)
            }
        }
        return out
    }()

    // MARK: snapshot

    static let actionable: Set<String> = [
        "AXButton", "AXTextField", "AXTextArea", "AXSearchField", "AXComboBox", "AXLink", "AXCheckBox",
        "AXRadioButton", "AXPopUpButton", "AXMenuButton", "AXMenuItem", "AXTab", "AXDisclosureTriangle",
        "AXSlider", "AXIncrementor", "AXRow", "AXCell", "AXSecureTextField",
    ]
    static let context: Set<String> = ["AXStaticText", "AXHeading", "AXImage"]
    static let textRoles: Set<String> = ["AXTextField", "AXTextArea", "AXSearchField", "AXComboBox"]

    final class Snapshot {
        var refs: [String: AXUIElement] = [:]
        var lines: [String] = []
        var count = 0
        var chars = 0
        var truncated = false
        var app = ""
        var pid: pid_t = 0
        var window = ""
        var text = ""
        var ms = 0
        let maxNodes: Int
        let maxChars: Int
        let deadline: Date
        var bounds: CGRect?

        init(maxNodes: Int = 260, maxChars: Int = 12000, seconds: Double = 2.5) {
            self.maxNodes = maxNodes
            self.maxChars = maxChars
            self.deadline = Date().addingTimeInterval(seconds)
        }

        func add(_ el: AXUIElement, role: String, depth: Int) {
            let indent = String(repeating: " ", count: min(depth, 8))
            var label = AX.label(el)
            if role == "AXRow" || role == "AXCell", label.isEmpty { label = AX.clip(AX.rowText(el), 100) }
            if AX.context.contains(role) {
                let value = role == "AXImage" ? "" : (AX.str(el, kAXValueAttribute) ?? "")
                let text = label.isEmpty ? value : label
                guard !text.trimmingCharacters(in: .whitespaces).isEmpty else { return }
                append(indent + "- \(role.dropFirst(2)) \"\(AX.clip(text, 200))\"")
                return
            }
            count += 1
            let ref = "e\(count)"
            refs[ref] = el
            var line = indent + "\(ref) \(role.dropFirst(2))"
            if !label.isEmpty { line += " \"\(AX.clip(label))\"" }
            if role == "AXSecureTextField" {
                line += " [secure, never read or typed]"
            } else {
                let value = AX.str(el, kAXValueAttribute) ?? ""
                let cap = role == "AXTextArea" ? 1500 : 100
                if !value.isEmpty, value != label { line += " value=\"\(AX.clip(value, cap))\"" }
            }
            if let help = AX.str(el, kAXPlaceholderValueAttribute), !help.isEmpty { line += " placeholder=\"\(AX.clip(help))\"" }
            if AX.textRoles.contains(role), (AX.attr(el, kAXFocusedAttribute) as? Bool) == true { line += " [focused]" }
            if role == "AXRow" || role == "AXRadioButton" || role == "AXTab",
               (AX.attr(el, kAXSelectedAttribute) as? Bool) == true || (AX.str(el, kAXValueAttribute) == "1" && role == "AXRadioButton") {
                line += " [selected]"
            }
            if (AX.attr(el, kAXEnabledAttribute) as? Bool) == false { line += " [disabled]" }
            append(line)
        }

        func append(_ line: String) {
            guard chars + line.count < maxChars else { truncated = true; return }
            lines.append(line)
            chars += line.count + 1
        }

        func walk(_ el: AXUIElement, depth: Int) {
            guard count < maxNodes, !truncated, depth < 40, Date() < deadline else { truncated = true; return }
            let role = AX.role(el)
            if role == "AXMenuBar" { return }  // menus go through the menu action
            // Offscreen parts of long lists and web pages: skip, the model can scroll.
            if let b = bounds, let f = AX.frame(el), f.width > 0, f.height > 0, !f.intersects(b.insetBy(dx: -40, dy: -40)) {
                return
            }
            if AX.actionable.contains(role) || AX.context.contains(role) {
                add(el, role: role, depth: depth)
                if role == "AXTextArea" || role == "AXTextField" || role == "AXRow" || role == "AXSecureTextField" { return }
            }
            for child in AX.children(el).prefix(150) { walk(child, depth: depth + 1) }
        }
    }

    static func rowText(_ el: AXUIElement, depth: Int = 0) -> String {
        guard depth < 4 else { return "" }
        var parts: [String] = []
        for c in children(el).prefix(12) {
            let r = role(c)
            if r == "AXStaticText" || r == "AXTextField" {
                if let v = str(c, kAXValueAttribute), !v.isEmpty { parts.append(v) }
            } else {
                let t = rowText(c, depth: depth + 1)
                if !t.isEmpty { parts.append(t) }
            }
        }
        return parts.joined(separator: " | ")
    }

    /// The front window of `app` (or the front app) as text, sheets and dialogs first.
    static func snapshot(app: NSRunningApplication?, maxChars: Int = 12000) -> Snapshot {
        let t0 = Date()
        let snap = Snapshot(maxChars: maxChars)
        guard let app = app ?? frontApp() else { snap.text = "No app in front."; return snap }
        snap.app = app.localizedName ?? "?"
        snap.pid = app.processIdentifier
        let axApp = AXUIElementCreateApplication(app.processIdentifier)
        AXUIElementSetMessagingTimeout(axApp, 1.5)
        if app.bundleIdentifier == chromeID || isElectron(app) { wakeWeb(axApp) }
        let windows = (attr(axApp, kAXWindowsAttribute) as? [AXUIElement]) ?? []
        var focused: AXUIElement?
        if let w = attr(axApp, kAXFocusedWindowAttribute), CFGetTypeID(w) == AXUIElementGetTypeID() { focused = (w as! AXUIElement) }
        var header = "App: \(snap.app)\(frontApp()?.processIdentifier == app.processIdentifier ? " (in front)" : " (not in front)")\n"
        header += "Windows: " + windows.prefix(8).map { "\"\(clip(str($0, kAXTitleAttribute) ?? "untitled", 50))\"" }.joined(separator: ", ") + "\n"
        if let win = focused ?? windows.first {
            snap.window = str(win, kAXTitleAttribute) ?? ""
            snap.bounds = frame(win)
            header += "Focused window: \"\(snap.window)\"\n"
            // A sheet or dialog in front gets read first: it is what needs answering.
            for c in children(win) where ["AXSheet", "AXDialog"].contains(role(c)) { snap.walk(c, depth: 0) }
            snap.walk(win, depth: 0)
        } else {
            header += "No window open.\n"
        }
        var body = snap.lines.joined(separator: "\n")
        if snap.truncated { body += "\n(cut short: \(snap.count) elements shown; scroll or name a part to see more)" }
        snap.text = header + body
        snap.ms = Int(Date().timeIntervalSince(t0) * 1000)
        return snap
    }

    static func isElectron(_ app: NSRunningApplication) -> Bool {
        guard let url = app.bundleURL else { return false }
        return FileManager.default.fileExists(atPath: url.appendingPathComponent("Contents/Frameworks/Electron Framework.framework").path)
    }

    // MARK: actions

    static func press(_ el: AXUIElement) -> String {
        let names = actions(el)
        for a in [kAXPressAction as String, kAXConfirmAction as String, kAXPickAction as String, "AXOpen"] where names.contains(a) {
            if AXUIElementPerformAction(el, a as CFString) == .success { return "pressed" }
        }
        if AXUIElementSetAttributeValue(el, kAXSelectedAttribute as CFString, kCFBooleanTrue) == .success { return "selected" }
        return "failed: no press action on this element (try its parent row, a menu, or a key)"
    }

    static func focus(_ el: AXUIElement) -> String {
        AXUIElementSetAttributeValue(el, kAXFocusedAttribute as CFString, kCFBooleanTrue) == .success ? "focused" : "failed to focus"
    }

    static func setValue(_ el: AXUIElement, _ text: String) -> String {
        let r = role(el)
        if r == "AXSecureTextField" { return "refused: secure field" }
        AXUIElementSetAttributeValue(el, kAXFocusedAttribute as CFString, kCFBooleanTrue)
        if AXUIElementSetAttributeValue(el, kAXValueAttribute as CFString, text as CFString) == .success {
            // Some web fields accept the value but never see an input event: check, else type.
            usleep(60_000)
            if (str(el, kAXValueAttribute) ?? "") == text { return "value set" }
        }
        guard (attr(el, kAXFocusedAttribute) as? Bool) == true, textRoles.contains(r) else {
            return "failed: field did not take the value and is not focused"
        }
        _ = key("cmd+a")
        typeText(text)
        return "typed"
    }

    static func scroll(_ el: AXUIElement?, down: Bool) -> String {
        if let el, actions(el).contains("AXScrollToVisible") {
            AXUIElementPerformAction(el, "AXScrollToVisible" as CFString)
            return "scrolled to element"
        }
        let src = CGEventSource(stateID: .hidSystemState)
        let e = CGEvent(scrollWheelEvent2Source: src, units: .line, wheelCount: 1, wheel1: down ? -12 : 12, wheel2: 0, wheel3: 0)
        e?.post(tap: .cghidEventTap)
        return "scrolled \(down ? "down" : "up")"
    }

    static let keyCodes: [String: CGKeyCode] = [
        "return": 36, "enter": 36, "tab": 48, "space": 49, "delete": 51, "backspace": 51, "escape": 53, "esc": 53,
        "left": 123, "right": 124, "down": 125, "up": 126, "pageup": 116, "pagedown": 121, "home": 115, "end": 119,
        "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9, "b": 11,
        "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "o": 31, "u": 32, "i": 34, "p": 35,
        "l": 37, "j": 38, "k": 40, "n": 45, "m": 46, ",": 43, ".": 47, "/": 44, "[": 33, "]": 30, "=": 24, "-": 27,
        "1": 18, "2": 19, "3": 20, "4": 21, "5": 23, "6": 22, "7": 26, "8": 28, "9": 25, "0": 29,
    ]

    static func key(_ combo: String) -> String {
        let parts = combo.lowercased().replacingOccurrences(of: " ", with: "").split(separator: "+").map(String.init)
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
            usleep(25_000)
        }
        return "sent \(combo)"
    }

    static func typeText(_ text: String) {
        let src = CGEventSource(stateID: .hidSystemState)
        for ch in text.utf16 {
            var c = ch
            for down in [true, false] {
                let e = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: down)
                e?.keyboardSetUnicodeString(stringLength: 1, unicodeString: &c)
                e?.post(tap: .cghidEventTap)
            }
            usleep(6_000)
        }
    }

    /// The focused element of the front app, if it is a text field: typing goes nowhere else.
    static func focusedTextElement() -> AXUIElement? {
        let sys = AXUIElementCreateSystemWide()
        guard let v = attr(sys, kAXFocusedUIElementAttribute), CFGetTypeID(v) == AXUIElementGetTypeID() else { return nil }
        let el = v as! AXUIElement
        let r = role(el)
        if r == "AXSecureTextField" { return nil }
        return textRoles.contains(r) || r == "AXWebArea" ? el : nil
    }

    /// The menu bar by titles, e.g. ["File", "New Window"]. Returns the item it would press.
    static func menuItem(_ app: NSRunningApplication, _ path: [String]) -> (AXUIElement?, String) {
        var node = AXUIElementCreateApplication(app.processIdentifier)
        guard let bar = attr(node, kAXMenuBarAttribute) else { return (nil, "no menu bar") }
        node = bar as! AXUIElement
        for (i, title) in path.enumerated() {
            let items = children(node).flatMap { c -> [AXUIElement] in role(c) == "AXMenu" ? children(c) : [c] }
            let t = title.lowercased()
            func name(_ e: AXUIElement) -> String { (str(e, kAXTitleAttribute) ?? "").lowercased().replacingOccurrences(of: "\u{2026}", with: "...") }
            guard let hit = items.first(where: { name($0) == t }) ?? items.first(where: { name($0).hasPrefix(t) })
                ?? items.first(where: { name($0).contains(t) })
            else {
                let have = items.compactMap { str($0, kAXTitleAttribute) }.filter { !$0.isEmpty }.prefix(40)
                return (nil, "menu item \"\(title)\" not found; have: \(have.joined(separator: ", "))")
            }
            if i == path.count - 1 { return (hit, str(hit, kAXTitleAttribute) ?? title) }
            node = hit
        }
        return (nil, "empty menu path")
    }

    // MARK: Chrome

    /// Chrome's tabs across its windows: (title, the tab element, its window).
    static func chromeTabs() -> [(String, AXUIElement, AXUIElement)] {
        guard let chrome = NSRunningApplication.runningApplications(withBundleIdentifier: chromeID).first else { return [] }
        let app = AXUIElementCreateApplication(chrome.processIdentifier)
        AXUIElementSetMessagingTimeout(app, 1.0)
        var out: [(String, AXUIElement, AXUIElement)] = []
        for win in (attr(app, kAXWindowsAttribute) as? [AXUIElement]) ?? [] {
            func walk(_ el: AXUIElement, _ depth: Int) {
                guard depth < 9 else { return }
                let r = role(el)
                if r == "AXTabGroup" {
                    for c in children(el) where ["AXRadioButton", "AXTab"].contains(role(c)) || str(c, kAXSubroleAttribute) == "AXTabButton" {
                        // Chrome appends its hover-card text: "Title - Memory usage - 39 MB".
                        let full = str(c, kAXTitleAttribute) ?? str(c, kAXDescriptionAttribute) ?? ""
                        let title = full.components(separatedBy: " - Memory usage").first ?? full
                        if !title.isEmpty { out.append((title, c, win)) }
                    }
                    return
                }
                if r == "AXWebArea" { return }
                for c in children(el) { walk(c, depth + 1) }
            }
            walk(win, 0)
        }
        return out
    }

    /// The address bar text of Chrome's front window (to verify what opened).
    static func chromeAddress() -> String? {
        guard let chrome = NSRunningApplication.runningApplications(withBundleIdentifier: chromeID).first else { return nil }
        let app = AXUIElementCreateApplication(chrome.processIdentifier)
        guard let w = attr(app, kAXFocusedWindowAttribute), CFGetTypeID(w) == AXUIElementGetTypeID() else { return nil }
        var found: String?
        func walk(_ el: AXUIElement, _ depth: Int) {
            guard found == nil, depth < 12 else { return }
            let r = role(el)
            if r == "AXTextField", let v = str(el, kAXValueAttribute) { found = v; return }
            if r == "AXWebArea" { return }
            for c in children(el) { walk(c, depth + 1) }
        }
        walk(w as! AXUIElement, 0)
        return found
    }

    static func chromeWindowTitle() -> String? {
        guard let chrome = NSRunningApplication.runningApplications(withBundleIdentifier: chromeID).first else { return nil }
        let app = AXUIElementCreateApplication(chrome.processIdentifier)
        guard let w = attr(app, kAXFocusedWindowAttribute), CFGetTypeID(w) == AXUIElementGetTypeID() else { return nil }
        return str(w as! AXUIElement, kAXTitleAttribute)
    }

    /// Open a URL in Chrome, never another browser.
    static func openInChrome(_ url: URL) -> Bool {
        guard let chrome = chromeURL else { return false }
        let cfg = NSWorkspace.OpenConfiguration()
        cfg.activates = true
        NSWorkspace.shared.open([url], withApplicationAt: chrome, configuration: cfg)
        return true
    }
}
