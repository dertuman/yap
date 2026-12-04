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
