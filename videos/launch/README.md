# Yap X launch demo

24-second square HyperFrames composition, 1080 x 1080, 30 fps. Designed to read clearly muted in the X feed.

- 0 to 6.5 s: Real Yap Call Copilot bilingual transcript (scripted clinic call, Spanish + English), showing local whisper.cpp large-v3-turbo transcription (563 ms measured locally on Apple Silicon for 7.9 s of speech via Yap's 127.0.0.1:8766 API).
- 6.5 to 14.0 s: Real Yap Call Copilot decision cards transitioning live from orange Needs you to blue Working when approving agent tasks with Y.
- 14.0 to 20.0 s: Real Yap Call Copilot Topics and Home views, showing recorded decisions, active agent tasks, and custom vocabulary / Chat Style features.
- 20.0 to 24.0 s: Open-source end card (github.com/dertuman/yap).

All footage is captured from the real Yap Call Copilot web UI running against the public scripted clinic call from `callpilot/simulate.mjs`. No private client call data is included.

Render: `npx --yes hyperframes@0.9.12 render . -o output/yap-x.mp4 --workers 2 --fps 30 --quality looks --strict`

## Suggested X copy

Stop paying for cloud dictation to talk to your Mac.

I built Yap so voice is one tap and stays completely local:

1. Tap right Cmd, speak, tap again. Local whisper.cpp (large-v3-turbo) pastes into any app in about half a second, using your own repo names and vocabulary.
2. On client calls, Call Copilot transcribes both sides locally in Spanish and English, pulls out agreements as decision cards, and starts a coding agent when you press Y while you keep talking.

Free forever, MIT open source, no account, audio never leaves your Mac:
github.com/dertuman/yap
