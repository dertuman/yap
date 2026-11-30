#!/usr/bin/env python3
"""Pushkin voice engine: local wake word -> record -> local transcription -> door thread.

Nothing leaves this process before the wake word. Audio lives in RAM only (a few seconds
of ring buffer plus the current instruction) and is dropped after transcription.

  pushkin.py                         listen on the default mic, deliver to the door thread
  pushkin.py --device "BlackHole 2ch" --dry-run out.jsonl
  pushkin.py --file clip.wav [--realtime]   run a WAV through the same pipeline

Events go to stdout as JSON lines ({"state": ...} / {"event": ...}) for the menu-bar shell.
Commands come on stdin, one per line: mute, unmute, toggle, quit.
"""
import argparse
import io
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
import wave
from collections import deque
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
RATE = 16000
CHUNK = 1600  # 100 ms
SUPPORT = Path.home() / "Library/Application Support/PushkinVoice"
HOME_REPO = Path.home() / "Documents/GitHub"
T3_BIN = os.environ.get("T3_BIN") or str(Path.home() / ".t3/bin/t3")
WHISPER_SERVER = "/opt/homebrew/bin/whisper-server"
WHISPER_CLI = "/opt/homebrew/bin/whisper-cli"
WHISPER_PORT = int(os.environ.get("PUSHKIN_WHISPER_PORT", "8791"))
WHISPER_MODELS = [
    Path.home() / ".cache/whisper-models/ggml-large-v3-turbo-q5_0.bin",
    Path.home() / "Library/Application Support/Yap/models/ggml-large-v3-turbo-q5_0.bin",
]
VOSK_MODEL = ROOT / ".models/vosk-model-small-en-us-0.15"
# Second opinion on every candidate wake: a bigger model, same grammar, only run on the
# last couple of seconds when the small model fires. Cuts false wakes without a cloud call.
VERIFY_MODEL = ROOT / ".models/vosk-model-en-us-0.22-lgraph"

# The wake grammar: "pushkin" plus look-alikes, so near misses land on a distractor
# instead of being forced onto the wake word. Measured 16/20 wakes, 0/20 false (REPORT.md).
WAKE_GRAMMAR = ["pushkin", "push", "pushing", "in", "kick", "kin", "cushion", "question", "pocket",
                "put", "skin", "bush", "putin", "pumpkin", "cousin", "hey", "[unk]"]
END_PHRASES = ["end of instructions", "end of instruction", "and of instruction", "and of instructions",
               "end instruction", "over and out", "roger that", "roger", "over"]
CANCEL_RE = re.compile(r"^(cancel|never ?mind|forget it|scratch that|ignore that)\b", re.I)
WAKE_PREFIX_RE = re.compile(
    r"^\W*(?:(?:hey|hi|okay|ok|oi)\W+)?(?:[pbgkq]u[sz]?h?[\s-]?k[ie]ns?|push[\s-]?in|pushkin\w*|question)\b\W*",
    re.I)
END_SUFFIX_RE = re.compile(
    r"\W*\b(?:(?:end|and) of (?:the )?instructions?|end instruction|over and out|roger(?: that)?|over)\W*$", re.I)


def emit(**obj):
    obj.setdefault("t", round(time.time(), 3))
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def log(msg):
    sys.stderr.write(time.strftime("%H:%M:%S ") + msg + "\n")
    sys.stderr.flush()


def door_thread():
    """Env, then the installed config (install.sh copies the id, so the app never reads
    ~/Documents), then the home repo's door file when running from a checkout."""
    if os.environ.get("PUSHKIN_THREAD"):
        return os.environ["PUSHKIN_THREAD"]
    try:
        tid = json.loads((ROOT / "config.json").read_text()).get("thread")
        if tid:
            return tid
    except (OSError, ValueError):
        pass
    try:
        files = sorted((HOME_REPO / "memory/door").glob("*/thread"), key=lambda p: p.stat().st_mtime)
        return files[-1].read_text().strip() if files else None
    except OSError:
        return None


def clean_transcript(text):
    text = " ".join(text.replace("\n", " ").split())
    # whisper marks non-speech as [BLANK_AUDIO], (music) and the like
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)", "", text).strip()
    for _ in range(2):
        text = WAKE_PREFIX_RE.sub("", text).strip()
    for _ in range(2):
        text = END_SUFFIX_RE.sub("", text).strip()
    text = text.strip(" ,;:-")
    if text and text[-1] not in ".?!":
        text += "."
    return text[:1].upper() + text[1:]


def ends_with_end_phrase(words):
    tail = " ".join(words[-4:])
    return any(tail == p or tail.endswith(" " + p) for p in END_PHRASES)


class Cues:
    def __init__(self, device=None, enabled=True):
        self.dir = ROOT / "assets"
        self.enabled = enabled
        self.device = device

    def play(self, name):
        if not self.enabled:
            return
        path = self.dir / f"{name}.wav"
        if not path.exists():
            return
        device = self.device or self.audible_device()
        if device is None:
            subprocess.Popen(["afplay", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        threading.Thread(target=self._play_on, args=(path, device), daemon=True).start()

    @staticmethod
    def audible_device():
        """None = system default. A virtual default output (BlackHole, a recorder's loopback)
        would swallow the cue, so then use the built-in speakers."""
        try:
            import sounddevice as sd
            default = sd.query_devices(kind="output")["name"]
            if not re.search(r"blackhole|loopback|soundflower|virtual", default, re.I):
                return None
            for d in sd.query_devices():
                if d["max_output_channels"] > 0 and re.search(r"speakers", d["name"], re.I):
                    return d["name"]
        except Exception:
            pass
        return None

    @staticmethod
    def _play_on(path, device):
        try:
            import sounddevice as sd
            with wave.open(str(path)) as w:
                a = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768
                rate = w.getframerate()
            sd.play(a, rate, device=device, blocking=True)
        except Exception as e:
            log(f"cue failed: {e}")


class Whisper:
    """whisper-server started on wake (it loads while you talk), stopped after idle."""

    def __init__(self, idle_stop=600):
        self.model = next((m for m in WHISPER_MODELS if m.exists()), None)
        self.proc = None
        self.last_use = 0
        self.idle_stop = idle_stop
        self.lock = threading.Lock()

    def warm(self):
        with self.lock:
            self.last_use = time.time()
            if self.proc and self.proc.poll() is None:
                return
            if not self.model or not Path(WHISPER_SERVER).exists():
                return
            self.proc = subprocess.Popen(
                [WHISPER_SERVER, "-m", str(self.model), "--host", "127.0.0.1", "--port", str(WHISPER_PORT),
                 "-l", "auto", "-nt", "-t", "4"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def maybe_stop(self):
        with self.lock:
            if self.proc and self.proc.poll() is None and time.time() - self.last_use > self.idle_stop:
                self.proc.terminate()
                self.proc = None

    def stop(self):
        with self.lock:
            if self.proc:
                self.proc.terminate()
                self.proc = None

    def transcribe(self, pcm16, languages=("en", "es")):
        """pcm16: int16 numpy array at 16 kHz. Returns text. Audio never touches disk.

        Auto language first. Accented English sometimes detects as Polish or Czech, so a
        language outside `languages` is redone in the likeliest allowed one."""
        text, probs = self._infer(pcm16, "auto")
        if probs:
            best = max(probs, key=probs.get)
            if best not in languages:
                text, _ = self._infer(pcm16, max(languages, key=lambda l: probs.get(l, 0)))
        return text

    def _infer(self, pcm16, language):
        self.warm()
        fields = {"response_format": "verbose_json", "temperature": "0.0", "language": language,
                  "prompt": "Pushkin, Ahorita, Voks."}
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(pcm16.tobytes())
        audio = buf.getvalue()
        boundary = "pushkin-" + uuid.uuid4().hex
        body = b""
        for k, v in fields.items():
            body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.wav\"\r\n"
                 "Content-Type: audio/wav\r\n\r\n").encode() + audio + f"\r\n--{boundary}--\r\n".encode()
        deadline = time.time() + 60
        while True:
            try:
                req = urllib.request.Request(f"http://127.0.0.1:{WHISPER_PORT}/inference", data=body,
                                             headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
                with urllib.request.urlopen(req, timeout=60) as r:
                    self.last_use = time.time()
                    j = json.loads(r.read().decode())
                    return j.get("text", "").strip(), j.get("language_probabilities")
            except Exception as e:  # server still loading
                if time.time() > deadline or (self.proc and self.proc.poll() is not None):
                    raise RuntimeError(f"whisper failed: {e}")
                time.sleep(0.15)


class Deliver:
    def __init__(self, dry_run=None):
        self.dry_run = dry_run
        self.outbox = SUPPORT / "outbox.jsonl"

    def send(self, text):
        msg = f"Voice: {text}"
        if self.dry_run:
            with open(self.dry_run, "a") as f:
                f.write(json.dumps({"t": time.time(), "text": msg}) + "\n")
            return None
        thread = door_thread()
        if not thread:
            return "no door thread found"
        try:
            done = subprocess.run([T3_BIN, "thread", "send", thread, "-"], input=msg, capture_output=True,
                                  text=True, timeout=60)
            if done.returncode == 0:
                return None
            err = (done.stderr or done.stdout).strip()[:200]
        except Exception as e:
            err = str(e)
        SUPPORT.mkdir(parents=True, exist_ok=True)
        with open(self.outbox, "a") as f:
            f.write(json.dumps({"t": time.time(), "text": msg}) + "\n")
        return err

    def retry_outbox(self):
        if self.dry_run or not self.outbox.exists():
            return
        items = [json.loads(l) for l in self.outbox.read_text().splitlines() if l.strip()]
        self.outbox.unlink()
        for it in items:
            if self.send(it["text"].removeprefix("Voice: ")):
                break  # send() re-queued it; try again later


class Engine:
    def __init__(self, args):
        from vosk import Model, KaldiRecognizer, SetLogLevel
        SetLogLevel(-1)
        self.K = KaldiRecognizer
        self.args = args
        self.model = Model(str(args.vosk_model))
        self.verify_model = Model(str(args.verify_model)) if args.verify and args.verify_model.exists() else None
        self.cues = Cues(device=args.cue_device, enabled=not args.no_cues)
        self.whisper = Whisper()
        self.deliver = Deliver(args.dry_run)
        self.q = queue.Queue()
        self.muted = False
        self.running = True
        self.stream = None
        self.pos = 0  # samples processed
        self.ring = deque(maxlen=int(args.preroll * RATE / CHUNK))
        self.reset_wake()
        self.state = None
        self.set_state("listening")

    # ---- state ----
    def set_state(self, s, **extra):
        if s != self.state:
            self.state = s
            emit(state=s, **extra)

    def reset_wake(self):
        self.wake = self.K(self.model, RATE, json.dumps(WAKE_GRAMMAR))
        self.wake.SetWords(True)
        self.wake_partial_seen = 0

    # ---- audio in ----
    def open_mic(self):
        import sounddevice as sd

        def cb(indata, frames, t, status):
            self.q.put(indata[:, 0].copy())

        self.stream = sd.InputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=CHUNK,
                                     device=self.args.device, callback=cb)
        self.stream.start()

    def close_mic(self):
        if self.stream:
            self.stream.stop()
            self.stream.close()
            self.stream = None
        with self.q.mutex:
            self.q.queue.clear()
        self.ring.clear()

    def set_muted(self, muted):
        if muted == self.muted:
            return
        self.muted = muted
        if self.args.file:
            return
        if muted:
            self.close_mic()
            self.set_state("muted")
        else:
            self.reset_wake()
            self.open_mic()
            self.set_state("listening")

    def commands(self):
        for line in sys.stdin:
            c = line.strip().lower()
            if c == "mute":
                self.set_muted(True)
            elif c == "unmute":
                self.set_muted(False)
            elif c == "toggle":
                self.set_muted(not self.muted)
            elif c == "quit":
                self.running = False
                break
        else:
            if not self.args.file:
                self.running = False

    def chunks(self):
        if self.args.file:
            with wave.open(str(self.args.file)) as w:
                assert w.getframerate() == RATE and w.getnchannels() == 1
                a = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
            a = np.concatenate([a, np.zeros(RATE * 6, dtype=np.int16)])  # trailing room to finish
            for i in range(0, len(a), CHUNK):
                if self.args.realtime:
                    time.sleep(CHUNK / RATE)
                yield a[i:i + CHUNK]
            return
        self.open_mic()
        while self.running:
            try:
                yield self.q.get(timeout=0.5)
            except queue.Empty:
                if self.muted:
                    self.whisper.maybe_stop()
                continue

    # ---- main loop ----
    def run(self):
        threading.Thread(target=self.commands, daemon=True).start()
        last_housekeeping = time.time()
        source = self.chunks()
        for chunk in source:
            if not self.running:
                break
            self.pos += len(chunk)
            if self.muted:
                continue
            self.ring.append(chunk)
            self.health(chunk)
            if self.detect_wake(chunk):
                self.capture_instruction(source)
                self.reset_wake()
                self.set_state("listening")
            if time.time() - last_housekeeping > 60:
                last_housekeeping = time.time()
                self.whisper.maybe_stop()
                threading.Thread(target=self.deliver.retry_outbox, daemon=True).start()
        self.close_mic()
        self.whisper.stop()

    def health(self, chunk):
        """Every 30 s log the loudest 100 ms (a level, never audio). All-zero input for 15 s
        means macOS is withholding the microphone: say so instead of silently never waking."""
        peak = int(np.abs(chunk).max()) if len(chunk) else 0
        self.hpeak = max(getattr(self, "hpeak", 0), peak)
        self.hcount = getattr(self, "hcount", 0) + 1
        if peak:
            self.zero_since = None
        elif getattr(self, "zero_since", None) is None:
            self.zero_since = self.pos
        if self.zero_since is not None and self.pos - self.zero_since > 15 * RATE and not self.args.file:
            if self.state != "error":
                self.set_state("error", error="microphone gives only silence: allow Pushkin Voice in System "
                                              "Settings > Privacy & Security > Microphone")
        elif self.state == "error":
            self.set_state("listening")
        if self.hcount >= 300:
            emit(event="level", peak_db=round(20 * np.log10(self.hpeak / 32768 + 1e-9), 1))
            self.hpeak, self.hcount = 0, 0

    def verify(self):
        """Re-decode the ring buffer with the big model. Returns (ok, conf)."""
        if not self.verify_model:
            return True, None
        rec = self.K(self.verify_model, RATE, json.dumps(WAKE_GRAMMAR))
        rec.SetWords(True)
        words = []
        for c in list(self.ring):
            if rec.AcceptWaveform(c.tobytes()):
                words += json.loads(rec.Result()).get("result", [])
        words += json.loads(rec.FinalResult()).get("result", [])
        confs = [w["conf"] for w in words if w["word"] == "pushkin"]
        return bool(confs) and max(confs) >= self.args.verify_conf, max(confs, default=0)

    def detect_wake(self, chunk):
        hit = self._detect_wake(chunk)
        if not hit:
            return False
        ok, vconf = self.verify()
        self.wake_info["verify"] = vconf
        if ok:
            return True
        emit(event="rejected", at=round(self.pos / RATE, 2), **self.wake_info)
        self.reset_wake()
        return False

    def _detect_wake(self, chunk):
        data = chunk.tobytes()
        if self.wake.AcceptWaveform(data):
            res = json.loads(self.wake.Result())
            hits = [w for w in res.get("result", []) if w["word"] == "pushkin" and w["conf"] >= self.args.conf]
            if hits:
                self.wake_info = {"how": "final", "conf": hits[0]["conf"], "word_end": hits[0]["end"]}
                return True
            return False
        if self.args.wake_on == "partial":
            p = json.loads(self.wake.PartialResult()).get("partial", "")
            if "pushkin" in p.split():
                # a single partial can flicker; two in a row is stable enough
                self.wake_partial_seen += 1
                if self.wake_partial_seen >= self.args.partial_hits:
                    self.wake_info = {"how": "partial", "conf": None}
                    return True
            else:
                self.wake_partial_seen = 0
        return False

    def capture_instruction(self, source):
        t_wake = time.time()
        wake_pos = self.pos / RATE
        self.cues.play("go")
        self.whisper.warm()
        self.set_state("awake", at=round(wake_pos, 2), **self.wake_info)
        # Keep the preroll: "Pushkin, add milk" said in one breath must not lose "add milk".
        audio = list(self.ring)
        rec = self.K(self.model, RATE)
        rec.SetWords(False)
        words, last_word_change, heard_speech = [], wake_pos, False
        noise = None
        last_loud = wake_pos
        end_reason = None
        for chunk in source:
            if not self.running or self.muted:
                return
            self.pos += len(chunk)
            now = self.pos / RATE
            audio.append(chunk)
            rms = float(np.sqrt(np.mean((chunk.astype(np.float32) / 32768) ** 2)) + 1e-9)
            db = 20 * np.log10(rms)
            # noise floor: drops fast, rises slowly, so steady background (fan, TV hum) is not speech
            noise = db if noise is None else (db if db < noise else noise + 0.01 * (db - noise))
            if db > max(noise + 12, -50):
                last_loud = now
            if rec.AcceptWaveform(chunk.tobytes()):
                text = json.loads(rec.Result()).get("text", "")
                cur = words + text.split()
                words = cur
                partial = []
            else:
                partial = json.loads(rec.PartialResult()).get("partial", "").split()
            seen = words + partial
            if len(seen) != getattr(self, "_seen_len", -1):
                self._seen_len = len(seen)
                last_word_change = now
                if seen:
                    heard_speech = True
            silent_for = now - max(last_loud, last_word_change)
            # strip the wake word itself from what counts as instruction speech
            body = [w for w in seen if w not in ("pushkin", "hey")]
            if body and ends_with_end_phrase(seen) and now - last_word_change >= 0.6:
                end_reason = "phrase"
                break
            if (heard_speech or body) and silent_for >= self.args.silence:
                end_reason = "silence"
                break
            if not body and now - wake_pos >= self.args.no_speech:
                end_reason = "nothing said"
                break
            if now - wake_pos >= self.args.max_len:
                end_reason = "max length"
                break
        if end_reason is None:
            end_reason = "eof"
        t_end = time.time()
        self.set_state("transcribing", reason=end_reason)
        if end_reason == "nothing said":
            self.cues.play("cancel")
            emit(event="cancelled", reason=end_reason)
            return
        pcm = np.concatenate(audio)
        audio.clear()
        try:
            raw = self.whisper.transcribe(pcm)
        except Exception as e:
            self.cues.play("cancel")
            emit(event="error", error=str(e))
            return
        del pcm  # instruction audio is gone from here on
        t_text = time.time()
        text = clean_transcript(raw)
        if not text or CANCEL_RE.match(text) or len(re.sub(r"\W", "", text)) < 2:
            self.cues.play("cancel")
            emit(event="cancelled", reason="cancel phrase or empty", raw=raw)
            return
        self.set_state("sending")
        err = self.deliver.send(text)
        t_sent = time.time()
        if err:
            self.cues.play("cancel")
            emit(event="error", error=f"delivery failed, kept in outbox: {err}", text=text)
            return
        self.cues.play("sent")
        emit(event="sent", text=text, raw=raw, reason=end_reason, wake_at=round(wake_pos, 2),
             end_at=round(self.pos / RATE, 2), endpoint_to_text=round(t_text - t_end, 2),
             text_to_sent=round(t_sent - t_text, 2), wake_to_sent=round(t_sent - t_wake, 2))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--device", default=os.environ.get("PUSHKIN_DEVICE") or None, help="input device name")
    ap.add_argument("--file", type=Path, help="16 kHz mono WAV to run instead of the mic")
    ap.add_argument("--realtime", action="store_true", help="feed --file at real speed")
    ap.add_argument("--dry-run", help="append deliveries to this JSONL file instead of the door thread")
    ap.add_argument("--no-cues", action="store_true")
    ap.add_argument("--cue-device", default=os.environ.get("PUSHKIN_CUE_DEVICE") or None,
                    help="output device for cues (default: system output, or speakers if that is virtual)")
    ap.add_argument("--wake-on", choices=["partial", "final"], default="partial")
    ap.add_argument("--partial-hits", type=int, default=2)
    ap.add_argument("--conf", type=float, default=0.0, help="min Vosk word confidence on final results")
    ap.add_argument("--preroll", type=float, default=2.5, help="seconds kept before the wake")
    ap.add_argument("--silence", type=float, default=4.0, help="stop after this much silence")
    ap.add_argument("--no-speech", type=float, default=6.0, help="cancel if nothing said after wake")
    ap.add_argument("--max-len", type=float, default=120.0)
    ap.add_argument("--vosk-model", type=Path, default=VOSK_MODEL)
    ap.add_argument("--verify-model", type=Path, default=VERIFY_MODEL)
    ap.add_argument("--no-verify", dest="verify", action="store_false")
    ap.add_argument("--verify-conf", type=float, default=0.5)
    args = ap.parse_args()
    # A server left by a killed engine would hold the port and ~750 MB forever.
    subprocess.run(["pkill", "-f", f"whisper-server.*--port {WHISPER_PORT}"], stderr=subprocess.DEVNULL)
    engine = Engine(args)

    def on_term(signum, frame):
        engine.whisper.stop()
        os._exit(0)

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    engine.run()


if __name__ == "__main__":
    main()
