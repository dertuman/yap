# Pushkin always-on voice: report

**TLDR:**
- Working on this Mac: say "Pushkin", hear a two-note "go", talk, end with "over", "roger" or "end of instruction" (or stop talking for 4 s), hear "sent". The transcript shows up in the door thread as `Voice: ...`. Menu-bar ear icon, mute with Ctrl-Option-Cmd-P, starts at login.
- Fully on-device, no accounts, no paid APIs. Audio stays in RAM: about 2.5 s of rolling buffer plus the current instruction, thrown away right after transcription. No audio is ever written to disk.
- Measured with synthetic voices: 16/20 wakes and 0/20 false wakes, both offline and live through a loopback device. Clean speech woke 15/15; the misses were all clips with loud TV talking over the wake word. Delivery lands 1.8 s (median) after you stop talking. Idle cost is 2.5% of one CPU core.
- Phone (Android): plan below. The same Vosk wake grammar ports directly, inside a foreground service with a permanent notification. Main limit: after a reboot, Android 15 makes you open the app once.

## 1. Wake-word options (custom word "Pushkin")

| Option | Custom word | Cost/account | Result here |
|---|---|---|---|
| Picovoice Porcupine | yes, trained in their console | free tier needs an account + AccessKey, and the free licence is personal-use with a monthly active-user cap | not tried: needs the owner to sign up. Best published accuracy and very low CPU, so it is the upgrade path if the misses below matter |
| openWakeWord custom model | yes, trained on synthetic Piper TTS clips | free | not trained: a few hours of GPU-style training plus several GB of negative features. Worth doing later for the phone |
| sherpa-onnx open-vocabulary KWS (gigaspeech 3.3M) | yes, no training (BPE tokens) | free | **1/20** wakes at every threshold: it only caught "Hey Pushkin", never "Pushkin" on its own. Rejected |
| Apple SpeechAnalyzer / SpeechTranscriber (macOS 26, on-device) | no keyword mode, so it means spotting the word in a live transcript | free | 11/20 exact "Pushkin" and 0 false wakes, but it often hears "Question", "Kushkin" or "Push in". Contextual strings had no effect |
| whisper.cpp streaming (base / turbo) | spotting the word in a transcript | free | drops the lone leading "Pushkin" (base 13/20, turbo 2/20) and costs a lot of CPU when always on. Used for the instruction text only |
| **Vosk small-en, grammar = "pushkin" + 15 look-alikes, then a second check by Vosk lgraph** | yes, no training | free, Apache-2 | **16/20 wakes, 0/20 false**. Picked |

Why the look-alike grammar works: with only `["pushkin", "[unk]"]`, Vosk forces near misses onto the wake word ("push, kick" and "don't push in" woke it: 17/20 wakes, 2/20 false). Adding distractors (push, in, kin, cushion, question, pumpkin, putin, cousin, ...) gives those sounds somewhere else to land. A second, bigger model (lgraph, same grammar) re-checks the last 2.5 s only when the small one fires, which removed the last false wake.

## 2. What was built (Mac)

- `engine/pushkin.py` (Python, Vosk + sounddevice):
  - listens for the wake word (partial results, 2 hits in a row, then the lgraph check), plays `go`, and starts whisper-server (large-v3-turbo q5) so it loads while you talk;
  - records until it hears the end phrase plus 0.6 s of quiet, or 4 s of silence; gives up with the cancel sound after 6 s of nothing, and caps an instruction at 120 s;
  - transcribes locally (auto language; accented English that gets detected as Polish or Czech is redone in en/es), strips "Pushkin" and the end phrase, and sends `Voice: <text>` with `t3 thread send <door thread>`;
  - if the transcript starts with "cancel" or "never mind", nothing is sent;
  - a failed send goes to an outbox (text only) and is retried every minute;
  - whisper-server stops after 10 idle minutes;
  - if the mic delivers only silence for 15 s (permission withheld), the menu says so.
- `Sources/main.swift`: the menu-bar app "Pushkin Voice".
  - It owns the microphone permission (the engine runs as its child) and shows the state: ear = listening, red mic = recording, waveform = transcribing, paper plane = sending, mic with a slash = muted (the mic is closed, so the orange dot goes away). "Sent" or "Cancelled" flashes next to the icon.
  - Menu: last message sent, Mute, Mute for 1 hour, Open log, Quit.
  - Ctrl-Option-Cmd-P hotkey (Carbon, so no Accessibility permission).
  - Restarts the engine if it crashes.
  - The log (`~/Library/Logs/PushkinVoice.log`) holds states and input levels only. Transcripts are never written there.
- Cues: `assets/go.wav`, `sent.wav`, `cancel.wav`, rendered with the Ahorita Sound Suite mallet model (`tools/make_cues.py` imports `answers.py`).
- `install.sh`: sets up the venv and models, copies the runtime to `~/Library/Application Support/PushkinVoice/runtime`, installs `~/Applications/Pushkin Voice.app`, and adds the LaunchAgent `com.talkartech.pushkin-voice` (runs at login, restarts on crash, Quit stays quit).
  - The runtime sits outside ~/Documents because a protected folder makes macOS ask for file access.
  - The app is rebuilt only when its Swift sources change: it is signed ad-hoc, and every new signature makes macOS ask for the microphone again.

## 3. Measurements (all run 2026-11-30, M5 Pro)

Corpus (`tests/make_corpus.py`): 40 clips from macOS `say`.
- 20 positives: 19 voices (UK, US, AU, IE, IN, ZA, two Spanish-accent voices). Five have a TV news voice mixed in at -10 dB.
- 20 negatives: push it in, cushion, pumpkin, Putin, pushing, bush, "push, kick", ketchup, "roger that, over and out", "cousin coming over", news, "don't push in", "put some skin cream", Spanish table talk, a TV news paragraph.

| Test | Wakes | False wakes | Notes |
|---|---|---|---|
| Offline, engine in file mode (`tests/run_corpus.py`) | 16/20 | 0/20 | misses: pos06, 11, 14, 19 (4 of the 5 TV-mixed clips) |
| Live, installed engine on BlackHole loopback in real time (`tests/loop_test.py`) | 16/20 | 0/20 | same misses |
| Wake rate vs TV loudness, 10 clean positives (`tests/tv_sweep.py`) | none 10/10, -26 dB 10/10, -20 dB 9/10, -14 dB 8/10, -10 dB 7/10 | | |

Latency (live loopback):
- The go sound comes 0.98 s (median) after you start saying "Pushkin", about 0.45 s after you finish the word.
- From the end of speech to delivered: median 1.8 s, made of 0.6 s end-phrase hold, about 0.7 s turbo transcription and the t3 send. When the end phrase is missed, the 4 s silence timer applies, so delivery takes up to 8 s.

Transcript quality: the 15 clean positives came out word-perfect or close ("Check whether the Ahorita build finished.", "Send Isabel the photos from Sunday."). Errors were on robotic voices ("Varks" for Voks, "bill" for build) and the Spanish-accent TTS voice (unintelligible even to people).

Cost while listening:
- Engine: 2.5% of one core (1.47 s CPU per 60 s), 545 MB RSS (both Vosk models). The menu-bar app takes 60 MB.
- whisper-server: 763 MB, only from a wake until 10 idle minutes later.

End to end: the installed app, fed one spoken clip, sent `Voice: This is a test of the new voice front door. No action needed.` to the door thread, 7.0 s after the wake (that includes speaking it). Demo: `demo/pushkin-demo.mp4`.

Real-voice check still owed: all numbers above are synthetic voices. Real human speech usually spots better than robotic TTS, but the owner's own accent is the real test (see open items).

## 4. Privacy

- Before the wake word, audio exists only as a 2.5 s ring buffer in RAM, and only the local Vosk models see it. Nothing is sent anywhere and nothing is logged.
- After the wake: the instruction stays in RAM. It goes over localhost (127.0.0.1) to whisper-server, a WAV built in memory, never a file, and is then dropped. Only the text leaves the process, to the local T3 server.
- Mute closes the microphone completely, which also turns off macOS's orange dot. Mute for 1 hour is there for lunch.
- The go sound is the signal that it is recording. Without that sound, nothing is being kept.

## 5. Phone (Android) plan

Recommended: a small Kotlin app, "Pushkin Phone".
- **Wake:** `vosk-android` (Apache-2, about 40 MB small-en model) with the same look-alike grammar, so the Mac tuning carries over. Check every wake with a second decode before acting. Later, swap in a trained openWakeWord model (TFLite, lower battery) built from the same synthetic corpus.
- **Background:** a foreground service with `foregroundServiceType="microphone"` and a permanent notification (Android requires it, and it is also the visible indicator). The notification has a Mute action.
- **After the wake:** record to RAM. Two delivery choices:
  - (a) on-phone text via `SpeechRecognizer.createOnDeviceSpeechRecognizer` (Android 12+, no network), then POST the text;
  - (b) POST the audio over Tailscale to the Mac and let the Mac transcribe (turbo, best accuracy) and deliver. This needs one small HTTP endpoint in the engine with a token.
  - Both end with `t3 thread send` on the Mac. Start with (a), it has fewer moving parts.
- **Limits to accept:**
  - Android 14+ only lets a microphone foreground service start while the app is in the foreground. Android 15 blocks it from `BOOT_COMPLETED`, so after a reboot you open the app once.
  - Some OEM battery savers (Samsung, Xiaomi) kill services: exempt the app from battery optimisation.
  - While another app records (calls, voice notes), the phone hands the mic over, so Pushkin goes deaf until it ends.
  - Expected drain for continuous mic plus Vosk is roughly 3-6% per hour (a published estimate, not measured). That is fine plugged in or for a lunch, heavy for a whole day. openWakeWord or Porcupine roughly halve it.
- **iOS** (for reference): no third-party always-on wake word in the background. An app can keep listening only while it is foreground or holding an audio session, and Apple rejects listen-forever apps. Not viable beyond "keep the app open on the table".
- **Status:** the Android SDK is on this Mac but no phone was attached, so no APK was built or measured.

## 6. Open items
- Owner real-voice test: say "Pushkin ... over" 10 times across the room, plus 10 minutes of normal table talk. Count wakes and false wakes, then tune `--partial-hits`, `--verify-conf`, or add a distractor word if something false-wakes.
- If TV-heavy rooms matter: Porcupine (needs a free account) or a trained openWakeWord model.
- The default output on this Mac is BlackHole 2ch (a virtual device), so cues go to the built-in speakers instead. `PUSHKIN_CUE_DEVICE` overrides.
- Android app (plan above).

## 7. End of turn and barge-in in conversation mode (2026-12-10)

**TLDR:**
- A turn now ends on a pause that sounds finished, not on the word "over". On device and free: Silero VAD times the pause, Smart Turn v3.2 (pipecat-ai, BSD-2, 8 MB ONNX, ~25 ms on CPU) judges the last 8 s, whisper's text must not hang on "and", "the", a comma.
- On 188 of the owner's own recordings (62 min of Yap dictation, each a finished turn ended by the key): the old "over" method never ends a turn without the word; plain silence at 1.5 s cuts 23% of turns mid-thought; the new method cuts 10.2% at the same 1.5 s median delay, 2.7% once speech within 3 s continues the turn.
- Synthetic end to end (18 cases x clean/room, real engine): "over" 6/34 whole, 5 cut ("Start it." from "Start it over, but..."), 23 never ended; smart 33/34 whole (14 of them rescued by the continue window), 1 cut (a 4 s pause after "I noticed one thing,"), 0 never ended. Median end 1.4 s after the last word.
- Talking over a reply with something to say ("Wait, what about the iOS build?") now stops the voice and becomes the next turn, no stop word needed. Backchannels ("yeah", "right, right", "mm-hmm") and the voice's own echo do not.
- Old behaviour: Yap > Pushkin > Send After a Pause off (Conversation Mode), or `runtime/.venv/bin/python runtime/engine/turn.py mode word`, or `PUSHKIN_TURN_END=word`.

### What ends a turn now (`--turn-end smart`, default)
- Pause (Silero VAD, not loudness) of 1.0 s and Smart Turn P >= 0.98, or 1.5 s and P >= 0.2, and whisper's speculative text does not end open (`TURN_DANGLING`, trailing comma or dash). Any 5 s pause ends it. Rechecked every 0.2 s of the pause. `--turn-fast/-hi/-slow/-lo/-cap`.
- "Over and out", "roger", the send key: at once, as before. A lone "over" is only stripped when set apart ("..., over."), so "Move the meeting over." keeps it. "Scratch that" still drops.
- Continue window (`--continue-window 3`): speech within 3 s of an auto-ended turn, before the voice answers, is the same turn; the engine sends the whole text with `continues=<turn>` and Yap re-routes it (the old turn's agent and voice are cancelled). A door send from an auto-ended turn waits those 3 s, and once the owner goes on (`continuing` event) until what they add has ended (`continue-done`), so only the full text reaches the door. Door turns ("tell the door ...") end the same way; before, a short one ended on any 1.5 s pause. After the voice has answered the window closes (no open mic after a reply, owner 01.12).

### Real recordings (`tests/turn_eval.py`)
188 clips from `~/Library/Application Support/Yap/history` (local only, never committed), 457 mid-turn pauses of 0.5 s or more, 8 s of the clip's own room tone after the last word. Tuned on odd clips, checked on even ones (test column), then all.

| method | cut mid-thought | never ends | median / p90 delay | cut with 3 s continue |
|---|---|---|---|---|
| old: "over" (Vosk + whisper tail) | 0% | 100% (needs the word) | - | - |
| silence 1.0 s | 38.5% | 0% | 1.0 / 1.0 s | 3.7% |
| silence 1.5 s | 23.0% | 0% | 1.5 / 1.5 s | 3.2% |
| silence 2.0 s | 11.8% | 0% | 2.0 / 2.0 s | 2.1% |
| **smart (engine)** | **10.2%** (test half 9.6%) | 0% | 1.5 / 5.0 s | **2.7%** |
| smart, slow 2.0 s | 6.4% | 0% | 2.0 / 5.0 s | 1.6% |

At equal delay Smart Turn roughly halves the cut-offs of plain silence (1.2 s: 18% vs 34%; 1.5 s: 10% vs 23%; 2.0 s: 6% vs 12%). The clips are dictations (long, thinking pauses), harder than most spoken commands.

### Synthetic end to end (`tests/turn_end_test.py`, real engine in file mode, say voices, clean + room)
| | whole turn | rescued by continue | cut | never ended | median end |
|---|---|---|---|---|---|
| old "over" | 6/34 | - | 5 | 23 | 0.6 s (when it ends) |
| smart | 19/34 | 14 | 1 | 0 | 1.4 s |
"Scratch that" dropped 2/2 in both.

### Barge-in (`tests/talkback_test.py` part 4, simulated echo paths, real whisper)
- Same as the committed engine on stop words: 86/89 both (the same 3 misses: a quiet "Shh", "Quiet" and "Okay, stop" only 6 dB over room echo, where the loudness detector never fires). Voice never cut itself off: 50/50.
- New: talking over it takes the floor, 11/12 and 10/12 on two runs (the misses are the same detector limit: in room echo the loudness detector never fires for some voices). Backchannels carry on 12/12. Full suite 129/133 and 128/133.

### Live in Yap (`tests/converse_live_test.py`, installed app, speech into BlackHole, replies to a silent sink)
- 13 scenarios: 11/13 on the first pass. The two failures were real bugs, now fixed: a short "tell the door ..." turn still ended on a plain 1.5 s pause (no continue window, so the door got half the message), and in streaming mode a floor take left the old voice's "speech" hold unreleased and its stop unreported (wake could stay deaf if the new turn had no reply). After the fixes: the five end-of-turn and floor scenarios 5/5 (mid-thought pause kept, finished pause sent by turn, going on gives one door send, talking over takes the floor, door handoff).

### Researched, not built
- Apple VPIO (voice processing I/O): would duck all other audio by about 8 dB on this Mac, and VolKnob plays everything (D201). Not used.
- WebRTC AEC3 (`pywebrtc-audio`, Apache-2.0, free): measured on the four simulated echo paths, 22 to 43 dB of echo removed. It would let barge-in hear the owner at speaker volume (the remaining misses above). Needs the voice process to hand the engine its exact samples and one supervised live check at normal volume (self-cut-offs are the risk), so it is the next step, not shipped.
- Streaming STT with semantic end of turn (Kyutai stt-1b MLX), Parakeet, Moonshine v2: larger swap of the recogniser; Smart Turn gets most of the gain on the current stack.
- Local full-duplex models (Moshi and similar): not good enough as the front end; the cascade (VAD + turn model + STT + agent + TTS with barge-in) is the right design.
- LiveKit's turn detector: licence forbids use outside LiveKit.
