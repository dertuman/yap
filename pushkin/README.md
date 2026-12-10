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

Conversation mode (Yap's default) ends a turn on a pause that sounds finished (`--turn-end smart`,
engine/turn.py): Silero VAD times the pause, Smart Turn v3 (on device, 8 MB) hears from the last 8 s
whether the thought is done, and whisper's text must not hang on "and", "the" or a comma. Sure after
1 s, likely after 1.5 s, any 5 s pause ends it. Keep talking within 3 s and it is one turn (the host
re-routes the whole text; a door send waits those 3 s, and until what they add ends). A lone "over" no longer ends anything; "over
and out", "roger", the send key and "scratch that" still do. Talking over the reply with something to
say (not "yeah", not a stop word) stops the voice and is the next turn. Old behaviour (only "over",
"roger" or the key ends a turn): Yap > Pushkin > Send After a Pause off, or
`runtime/.venv/bin/python runtime/engine/turn.py mode word`, or `PUSHKIN_TURN_END=word`.
Measured in REPORT.md "End of turn"; `tests/turn_eval.py` (real recordings), `tests/turn_end_test.py`.

    ./install.sh              set up the engine runtime; Yap hosts it (retires the standalone app, restarts Yap)
    ./install.sh --standalone old setup: ~/Applications/Pushkin Voice.app, run at login
    ./install.sh --uninstall

Yap hosts the engine (one app owns the mic). Yap sends `hold dictation` / `release dictation`
(and `hold call` during Call Copilot) on the engine's stdin: audio captured while held, and for
1 s after (`--hold-tail`), never reaches the wake detector, so "Pushkin" said mid-dictation does
not wake it. A hold during a recording drops that instruction. Inside Yap the engine uses Yap's
always-loaded whisper-server (port 8767, `PUSHKIN_WHISPER_EXTERNAL=1`) instead of its own.

Talk-back (Yap: Pushkin > Talk Back, `--talkback`, `talkback off|questions|all` on stdin). In
"Questions Only" (default) the door's reply is read aloud only when the voice message was a
question or asked for it ("tell me", "read it back", "what do you think"); "Everything" reads every
reply; routine Stop-hook acks never. The engine polls the door thread locally (`t3 thread show`, no
model cost) for the run its message started and speaks the first 1-3 sentences, with paths, ids,
URLs and markdown taken out (`engine/talkback.py summary`). Voice: Kokoro on device (`--voice`, six
voices in the menu), played in-process on the default output, so system volume and routing apply.
Engine `kokoro-mlx` (default): full-precision Kokoro on the Apple GPU (mlx-audio), a sentence in
0.15-0.3 s, read whole. `kokoro-int8`: the earlier sherpa-onnx voice (int8, CPU, slurred), also the
automatic fallback. Switch: `runtime/.venv/bin/python runtime/engine/talkback.py engine kokoro-int8`
(or `kokoro-mlx`) in ~/Library/Application Support/PushkinVoice, or `PUSHKIN_TTS`; the next reply uses it.
Names the owner says (`engine/names.py`, Izzy is IZ-ee) override both engines' pronunciation. While it speaks wake is held, and saying "stop", "quiet", "shh" or "enough"
stops it with the cancel cue: a burst louder than its own echo pauses it, whisper reads the burst,
anything else resumes. Said about as loud as the speakers it may be missed (loudness is the only
cue); dictation, mute and Pushkin > Stop Speaking also stop it. `bin/pushkin-say [--urgent] text`
queues an unprompted line: urgent ones are read in Questions Only, others only in Everything.
`tools/build_lexicon.py` builds the pronunciation lexicon (US + inflections + British + names).

Menu-bar ear icon. Ctrl-Option-Cmd-P or the menu mutes (the microphone closes). An instruction that is
only "cancel", "never mind" or "scratch that" is dropped too. Log: ~/Library/Logs/PushkinVoice.log (no transcripts).

Tests: `tests/make_corpus.py` (40 say clips), `tests/run_corpus.py` (file mode),
`tests/loop_test.py` (live via BlackHole), `tests/hold_test.py` (Yap interlock, file mode, `--control`
drops the holds to show the clips do wake), `tests/yap_live_test.py` (the installed Yap: trigger key
posted for real, speech into BlackHole, restores Yap after), `tests/tv_sweep.py`, `tests/abort_phrases.py`
(discard phrase accuracy), `tests/endpoint_test.py` (discard + pauses end to end, auto-send on), `tests/autosend_test.py` (auto-send off vs on), `tests/talkback_test.py` (when to speak, the spoken
summary, reply delivery end to end, stop over the echo), `tests/demo.sh` (records a demo
with the installed app and sends one real message). Numbers and research: REPORT.md.
