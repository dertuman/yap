import AppKit
// Records only Yap's Pushkin overlay panel (never the rest of the screen): one PNG per frame,
// named by wall time, while the overlay is on screen, until <dir>/stop exists.
//   overlay_rec <dir>
let dir = URL(fileURLWithPath: CommandLine.arguments[1])
try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
while !FileManager.default.fileExists(atPath: dir.appendingPathComponent("stop").path) {
    let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly], kCGNullWindowID) as? [[String: Any]] ?? []
    let panel = list.first {
        ($0[kCGWindowOwnerName as String] as? String) == "Yap" && ($0[kCGWindowLayer as String] as? Int ?? 0) > 0
            && (($0[kCGWindowBounds as String] as? [String: Double])?["Width"] ?? 0) == 380
    }
    if let id = panel?[kCGWindowNumber as String] as? Int {
        let f = dir.appendingPathComponent(String(format: "%.2f.png", Date().timeIntervalSince1970))
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/sbin/screencapture")
        p.arguments = ["-x", "-o", "-l", "\(id)", f.path]
        try? p.run()
        p.waitUntilExit()
    }
    usleep(150_000)
}
