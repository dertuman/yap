# Pushkin Voice

Always-on, on-device voice front door for the door agent. Say "Pushkin", wait for the go
sound, speak, end with "over", "roger" or "end of instruction". The text lands in the door T3
thread as `Voice: ...`.

Changed your mind? End with "scratch that" (or "never mind"), with or without "Pushkin": the
message is discarded, a short falling run plays and the menu shows "Discarded". Only as the last
words: "scratch that line from the draft, over" is sent.

Pauses do not send. Every 5 s of quiet a soft tick means "still recording" (`--nudge`). After
1.5 s of quiet whisper rereads the last few seconds, so an end word or "scratch that" the live model
missed (say "Olva") still ends it. Auto-send is off by default (Yap: Pushkin > Send After a Pause):
nothing but the end word, a discard phrase or mute ends a message, except 2 minutes of quiet
(`--long-silence 120`), announced by a two-knock closing cue 10 s before (`--closing-warn`); then
what was said is sent. Auto-send on (`--auto-send`, `autosend on` on stdin): 8 s of quiet sends
(`--silence`), nothing said for 6 s cancels. Hard cap on one message: 10 minutes (`--max-len`).

    ./install.sh              set up the engine runtime; Yap hosts it (retires the standalone app, restarts Yap)
    ./install.sh --standalone old setup: ~/Applications/Pushkin Voice.app, run at login
    ./install.sh --uninstall

Yap hosts the engine (one app owns the mic). Yap sends `hold dictation` / `release dictation`
(and `hold call` during Call Copilot) on the engine's stdin: audio captured while held, and for
1 s after (`--hold-tail`), never reaches the wake detector, so "Pushkin" said mid-dictation does
not wake it. A hold during a recording drops that instruction. Inside Yap the engine uses Yap's
always-loaded whisper-server (port 8767, `PUSHKIN_WHISPER_EXTERNAL=1`) instead of its own.

Menu-bar ear icon. Ctrl-Option-Cmd-P or the menu mutes (the microphone closes). An instruction that is
only "cancel", "never mind" or "scratch that" is dropped too. Log: ~/Library/Logs/PushkinVoice.log (no transcripts).

Tests: `tests/make_corpus.py` (40 say clips), `tests/run_corpus.py` (file mode),
`tests/loop_test.py` (live via BlackHole), `tests/hold_test.py` (Yap interlock, file mode, `--control`
drops the holds to show the clips do wake), `tests/yap_live_test.py` (the installed Yap: trigger key
posted for real, speech into BlackHole, restores Yap after), `tests/tv_sweep.py`, `tests/abort_phrases.py`
(discard phrase accuracy), `tests/endpoint_test.py` (discard + pauses end to end, auto-send on), `tests/autosend_test.py` (auto-send off vs on), `tests/demo.sh` (records a demo
with the installed app and sends one real message). Numbers and research: REPORT.md.
