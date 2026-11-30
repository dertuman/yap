# Pushkin Voice

Always-on, on-device voice front door for the door agent. Say "Pushkin", wait for the go
sound, speak, end with "over", "roger" or "end of instruction" (or pause 4 s). The text lands
in the door T3 thread as `Voice: ...`.

    ./install.sh              set up, install ~/Applications/Pushkin Voice.app, run at login
    ./install.sh --uninstall

Menu-bar ear icon. Ctrl-Option-Cmd-P or the menu mutes (the microphone closes). Saying "cancel"
or "never mind" as the instruction drops it. Log: ~/Library/Logs/PushkinVoice.log (no transcripts).

Tests: `tests/make_corpus.py` (40 say clips), `tests/run_corpus.py` (file mode),
`tests/loop_test.py` (live via BlackHole), `tests/tv_sweep.py`, `tests/demo.sh` (records a demo
with the installed app and sends one real message). Numbers and research: REPORT.md.
