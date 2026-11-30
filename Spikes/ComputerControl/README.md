# yap-control (spike)

Voice to Mac actions through the Accessibility (AX) tree. No screenshots. Separate binary:
nothing here is compiled into Yap.app, dictation is untouched.

```
Spikes/ComputerControl/build.sh
.build/yap-control "in Chrome open a new tab and go to ahorita.co.uk"
.build/yap-control --wav command.wav      # Yap's whisper-server (127.0.0.1:8767) + Yap vocabulary
.build/yap-control --listen 6 --speak     # mic, then say the result
.build/yap-control --snapshot "Google Chrome"
```

Loop: AX snapshot of the target app's focused window (one line per actionable element, ref
`eN`) -> Claude Opus 5.5 medium via the local `claude` CLI (subscription, no API key) answers
one JSON action -> AXPress / AXValue / menu-bar path / keystroke -> fresh snapshot. Max 14
steps. An app it launched is never relaunched in the same command. Chromium and Electron apps
get `AXManualAccessibility` so their web content shows up.

## Measured (2026-11-30, this Mac)

| Run | Steps | Wall time | Result |
| --- | --- | --- | --- |
| Finder: "open my Downloads folder" (voice) | 3 | 16 s | done, via menu Go > Downloads |
| Chrome: new tab, ahorita.co.uk, open the FAQ (voice) | 7 | 37 s | done: new tab button, omnibox, Support link, FAQs link |
| Safari: ahorita.co.uk, pricing page (voice) | 5 | 39 s | done (no pricing page exists; it said so) |

Snapshot cost: 10-350 ms (Chrome 0.17 s, T3 0.11 s, Mail 4 s on a 52k-message inbox).
Model turn: 3-7 s each through the CLI, which dominates. Whisper: 0.3 s.

Pitfalls seen: whisper mishears names from TTS ("ahororart"), fixed by passing Yap's
vocabulary terms to the model; Chrome omnibox autocomplete rewrote a typed domain once (the
model recovered); `NSRunningApplication.activate` is refused for a background CLI, so
activation goes through `open` + `AXFrontmost`.

## Options compared

| | Vercel agent-desktop | Roll our own AX in Swift (this spike) | AX MCP servers (Peekaboo, Macbeth, macos-mcp) | Local model via Ollama ("Omachi"?) |
| --- | --- | --- | --- | --- |
| What | Rust CLI + C lib, snapshot/ref/act, 60 commands, Apache-2.0 (Oct 31 2026, v1.1 Nov 3) | ~600 lines Swift in Yap's process, same snapshot/ref/act idea | MCP tools wrapping AX + screenshot/OCR fallback | Replaces the LLM step, not the AX layer |
| Latency | Process spawn per command, plus the model | In-process AX, 10-350 ms per snapshot | MCP round trip plus the model | Prefill of a 5-20k char snapshot on a local 8-14B model is several seconds; no faster than Claude |
| Reliability | Ref re-identification across snapshots (better than ours today) | Good on Finder, Chrome, Safari, T3; Mail slow on huge lists | Varies by project, screenshot fallback helps canvas apps | Weaker at multi-step planning, the hard part |
| Cost per action | Free tool, model cost separate | Free; model via subscription CLI | Free tool | Free, local |
| Fit with Yap/Pushkin | Extra binary to ship and call from Swift | Native: same AX grant Yap already has, same whisper, same vocabulary | Fits agents, not a voice app | Could be a fallback for simple commands |

Recommendation: keep the AX layer native in Yap (this spike), borrow agent-desktop's ideas
(stable refs, `find`/`is` checks, its snapshot format) rather than shipping its binary. Route
Pushkin commands that start with "computer" (or a Yap hotkey) into it. Cut latency next by
calling the Anthropic API directly with a persistent session instead of a CLI process per
turn, and by letting the model return several actions per turn.
