import AppKit

// Started by an agent (`open -a Yap`, pushkin/install.sh from a T3 thread), Yap inherits that
// agent's session: T3CODE_THREAD_ID and friends. Every child then acts as that agent, and the t3
// CLI sent Pushkin's messages into the agent's context instead of the door ("Thread mcp:launch:...
// was not found", 06.12). Yap is the owner's app: drop them before anything starts.
for key in ProcessInfo.processInfo.environment.keys
where (key.hasPrefix("T3CODE_") && key != "T3CODE_HOME") || key.hasPrefix("CLAUDE_CODE_") || key == "CLAUDECODE" {
    unsetenv(key)
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.run()
