import AppKit
// Closes only the Chrome tabs the live test opened, each by its own close button.
// Built by converse_live_test.py with yap/Sources/AX.swift.
let mine = CommandLine.arguments.dropFirst()
for t in AX.chromeTabs() where mine.contains(where: { t.0 == $0 || t.0.hasPrefix($0 + " ") }) {
    if let close = AX.children(t.1).first(where: { AX.role($0) == "AXButton" }) {
        AXUIElementPerformAction(close, kAXPressAction as CFString)
        print("closed test tab:", t.0)
        usleep(300_000)
    }
}
