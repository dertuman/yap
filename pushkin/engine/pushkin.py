#!/usr/bin/env python3
"""Pushkin voice engine: local wake word -> record -> local transcription -> door thread.

Nothing leaves this process before the wake word. Audio lives in RAM only (a few seconds
of ring buffer plus the current instruction) and is dropped after transcription.

  pushkin.py                         listen on the default mic, deliver to the door thread
  pushkin.py --device "BlackHole 2ch" --dry-run out.jsonl
  pushkin.py --file clip.wav [--realtime]   run a WAV through the same pipeline

Events go to stdout as JSON lines ({"state": ...} / {"event": ...}) for the host app (Yap).
Commands come on stdin, one per line: mute, unmute, toggle, quit, cues normal|quiet|off,
hold <who>, release <who>, autosend on|off, talkback off|questions|all, voice <sid>, stop, say <text>,
mode converse|door, speak <turn> <json text>, speak-end <turn>, cancel <turn>, followup <seconds>,
door <text>.

Conversation mode (--mode converse, Yap's default): after the wake word a turn ends on a short
pause (--endpoint 0.7 s, longer after a dangling "and", "the", "to"), "over" ends it at once and
"scratch that" discards it. The text goes to the host as {"event": "utterance", "turn": n} instead
of to the door; the host answers with speak lines (streamed into a voice that was started, and
warmed, at the wake word) and asks for a follow-up window, during which speech needs no wake word.
A turn that starts "tell the door" keeps the door rules (end word, long pauses allowed).

Talk-back (engine/talkback.py): when the owner's message was a question or asked to be told
("tell me", "read it"), Pushkin waits for the door thread's reply and reads its first 1 to 3
sentences aloud with an on-device voice. --talkback all reads every reply to a voice message,
off none. Urgent items from `bin/pushkin-say --urgent` are read in questions and all. While it
speaks the engine holds itself ("speech"), so its own voice can never wake it; "stop", "shh",
"quiet" or "Pushkin" said over it stops it (cancel cue), so does dictating, a call or mute.

Auto-send (off by default, the owner's choice): a pause never ends a message. It ends on the end
word, a discard phrase, mute, or --long-silence (120 s) of quiet, announced by the "closing" cue
--closing-warn (10 s) before. The soft tick repeats every --nudge (5 s) of quiet either way. With
auto-send on, --silence (8 s) of quiet sends and nothing said for --no-speech (6 s) cancels.

Hold: while anything holds the engine (Yap dictating, a call being captured) no audio reaches
the wake detector, so "Pushkin" said mid-dictation never wakes it. Audio is judged by when it
was captured, not when it is processed, and stays ignored for --hold-tail seconds after the
last release. A hold that lands while an instruction is being recorded drops that instruction.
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

import talkback
import turn as turnmod

ROOT = Path(__file__).resolve().parent.parent
RATE = 16000
CHUNK = 1600  # 100 ms
SUPPORT = Path.home() / "Library/Application Support/PushkinVoice"
HOME_REPO = Path.home() / "Documents/GitHub"
T3_BIN = os.environ.get("T3_BIN") or str(Path.home() / ".t3/bin/t3")


def t3_env():
    """The owner's environment for the t3 CLI: never an agent session's (T3CODE_THREAD_ID and
    the like, inherited when an agent restarted Yap), which sends into that agent's context."""
    return {k: v for k, v in os.environ.items()
            if not ((k.startswith("T3CODE_") and k != "T3CODE_HOME") or k.startswith("CLAUDE_CODE_")
                    or k == "CLAUDECODE")}
WHISPER_SERVER = "/opt/homebrew/bin/whisper-server"
WHISPER_CLI = "/opt/homebrew/bin/whisper-cli"
WHISPER_PORT = int(os.environ.get("PUSHKIN_WHISPER_PORT", "8791"))
# Set by Yap: use the whisper-server Yap already keeps loaded instead of starting a second one.
WHISPER_EXTERNAL = os.environ.get("PUSHKIN_WHISPER_EXTERNAL") == "1"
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
# The whole instruction is only one of these: drop it. A full match, never a prefix, so
# "cancel the subscription, over" is sent.
CANCEL_RE = re.compile(r"^(?:cancel|never ?mind|forget it|scratch that|ignore that|discard)[.!]?$", re.I)
WAKE_PREFIX_RE = re.compile(
    r"^\W*(?:(?:hey|hi|okay|ok|oi)\W+)?(?:[pbgkq]u[sz]?h?[\s-]?k[ie]ns?|push[\s-]?in|pushkin\w*|question)\b\W*",
    re.I)
# Whisper's spelling of a spoken "over" at the very end: heard as "Olva", "Ova", "Over." ...
# Anchored to the end of the transcript, so "turn it over to me" keeps its "over".
OVER_WORD = r"(?:over|ova|ovah|ovar|olva|olver|olvah|oava|ovuh)"
END_SUFFIX_RE = re.compile(
    r"[\s,;:-]*\b(?:(?:end|and) of (?:the )?instructions?|end instruction|" + OVER_WORD +
    r"(?:[\s,.!-]+and out)?|roger(?: that)?)[\s.!?,]*$", re.I)
SMART_SUFFIX_RE = re.compile(
    r"(?:[,;:.!?-]\s*\b(?:" + OVER_WORD + r"|roger(?: that)?)|[\s,;:.-]*\b" + OVER_WORD +
    r"[\s,.!-]+and out|[\s,;:.-]*\broger(?: that)?)[\s.!?,]*$", re.I)


# Discard: said as the last words ("..., scratch that"), the message is thrown away instead
# of sent. Not the bare word "cancel", which turns up in real instructions. Accuracy of each
# candidate on synthesized clips: tests/abort_phrases.py, REPORT.md.
DISCARD_PHRASES = ["scratch that", "never mind"]
# How whisper and Vosk spell each candidate (lowercase, punctuation already removed).
DISCARD_FORMS = {
    "scratch that": r"scratch(?:ed)? (?:that|dat|dad|this)",
    "never mind": r"never ?mind|nevermind|never mine",
    "strike that": r"strike (?:that|this)",
    "delete that": r"delete (?:that|this)",
    "discard": r"discard(?: (?:that|it|this))?",
    "forget it": r"forget (?:it|that)",
    "abort": r"abort",
    "don't send": r"don'?t send(?: (?:it|that|this))?",
}
# "Pushkin" as whisper and the small Vosk model (no such word in its vocabulary) render it.
PUSHKIN_WORD = r"(?:[pbk]ushkin\w*|push ?kin|pushing|bushkin|cushion|question|pocket)"
END_WORD = r"(?:" + OVER_WORD + r"(?: and out)?|roger(?: that)?|(?:end|and) of (?:the )?instructions?|end instruction)"


def _norm(text):
    return " ".join(re.sub(r"[^a-z0-9']+", " ", text.lower().replace("\u2019", "'")).split())


def _discard_re(phrases):
    alt = "|".join(DISCARD_FORMS[p] for p in phrases)
    # optional "Pushkin" around it and an end word after it: "never mind, Pushkin, over"
    return re.compile(r"(?:^|\s)(?:" + alt + r")(?: " + PUSHKIN_WORD + r")?(?: " + END_WORD + r")?$")


DISCARD_RE = _discard_re(DISCARD_PHRASES)


def discard_phrase(text, phrases=None):
    """True when the transcript ends with a discard phrase."""
    rx = _discard_re(phrases) if phrases else DISCARD_RE
    return bool(rx.search(_norm(re.sub(r"\[[^\]]*\]|\([^)]*\)", "", text))))


def ends_with_discard_phrase(words, phrases=None):
    """Live check on the small Vosk model's words. It has no "Pushkin" and turns a trailing one
    into anything, so one unknown last word is allowed; whisper confirms afterwards."""
    return discard_phrase(" ".join(words[-6:]), phrases) or discard_phrase(" ".join(words[-6:-1]), phrases)


# One spoken instruction, one message in the door. The phone (command-android) hears the owner too
# and its copy reaches the door through `door-push relay`. Both sides write here: the engine its
# state and what it sent, the relay what it delivered from the phone. The relay holds the phone's
# copy while this engine is mid-instruction and drops it when this engine sent the same words;
# this engine skips its own copy when the phone's already went (rare: it woke late).
LEDGER = SUPPORT / "voice-ledger.jsonl"
STATE_FILE = SUPPORT / "voice-state.json"
# Words of dropped conversation turns (Escape, the panel's X, "scratch that", the length cap),
# kept a day so a turn dropped by mistake can still be sent. Never sent on their own.
DROPPED = SUPPORT / "dropped.jsonl"
DROPPED_KEEP_S = 86400
VOICE_STOP = set("the and you that this for with have are but not was what like just know don't i'm it's can "
                 "about there they them then would could should because really think want also all any some "
                 "your our out get got one how why when where which who will from into very can't".split())
SAME_WINDOW_S = 150
SAME_OVERLAP = 0.5


def voice_words(text):
    return {w for w in re.findall(r"[a-z0-9']+", text.lower()) if len(w) >= 3 and w not in VOICE_STOP}


def same_words(a, b):
    """Share of the shorter transcript's words found in the other: 0.67 to 0.94 for the same
    utterance heard by both devices, 0.1 to 0.53 for different ones (owner.log 2026-12-01)."""
    A, B = voice_words(a), voice_words(b)
    return bool(A and B) and len(A & B) / min(len(A), len(B)) >= SAME_OVERLAP


def ledger_add(src, text):
    try:
        SUPPORT.mkdir(parents=True, exist_ok=True)
        now = time.time()
        rows = [json.loads(l) for l in LEDGER.read_text().splitlines() if l.strip()] if LEDGER.exists() else []
        rows = [x for x in rows if now - x.get("t", 0) < 3600] + [{"src": src, "t": round(now, 3), "text": text}]
        tmp = LEDGER.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in rows))
        tmp.replace(LEDGER)
    except Exception as e:  # never block a send on the ledger
        log(f"ledger write failed: {e}")


def ledger_has(src, text, window=SAME_WINDOW_S):
    try:
        now = time.time()
        for line in LEDGER.read_text().splitlines():
            x = json.loads(line) if line.strip() else {}
            if x.get("src") == src and now - x.get("t", 0) <= window and same_words(x.get("text", ""), text):
                return True
    except (OSError, ValueError):
        pass
    return False


_emit_lock = threading.Lock()


def emit(**obj):
    obj.setdefault("t", round(time.time(), 3))
    line = json.dumps(obj, ensure_ascii=False) + "\n"
    with _emit_lock:  # live partials come from a worker thread: one whole line at a time
        sys.stdout.write(line)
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
        # This Mac's folder (scripts/door names it after the hardware UUID), never another machine's.
        mid = os.environ.get("DOOR_MACHINE")
        if not mid:
            out = subprocess.run(["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"], capture_output=True,
                                 text=True, timeout=5).stdout
            m = re.search(r'"IOPlatformUUID" = "([0-9A-F-]+)"', out)
            mid = m.group(1)[:8].lower() if m else None
        f = HOME_REPO / "memory/door" / mid / "thread" if mid else None
        return f.read_text().strip() if f and f.exists() else None
    except (OSError, subprocess.SubprocessError):
        return None


def clean_transcript(text, smart=False):
    """smart: the turn ended on a pause, so a last "over" is an end word only when set apart
    ("..., over.", "Over and out."): "Move the meeting over." keeps it."""
    text = " ".join(text.replace("\n", " ").split())
    # whisper marks non-speech as [BLANK_AUDIO], (music) and the like
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)", "", text).strip()
    for _ in range(2):
        text = WAKE_PREFIX_RE.sub("", text).strip()
    # once: "hand it over, over" must keep the first "over"
    text = (SMART_SUFFIX_RE if smart else END_SUFFIX_RE).sub("", text, count=1).strip()
    text = text.strip(" ,;:-")
    if text and text[-1] not in ".?!":
        text += "."
    return text[:1].upper() + text[1:]


def live_text(raw):
    """Whisper's text for the turn so far, as shown while the owner talks: cleaned like the final."""
    if not raw:
        return ""
    text = clean_transcript(raw)
    return text if len(re.sub(r"\W", "", text)) >= 2 else ""


# Conversation mode: a turn that starts like this is a message for the door and keeps the door's
# rules (end word, pauses allowed), unless it is short.
DOOR_PREFIX_RE = re.compile(r"^(?:\S+ ){0,3}(?:(?:tell|ask|message|send (?:it |this )?to|for) (?:the )?(?:door|"
                            r"daughter|dora|doors)|put (?:it|this) on a card|new card)\b")
DANGLING = {"and", "or", "but", "the", "a", "an", "to", "of", "with", "then", "so", "if", "my", "for", "in", "on",
            "at", "from", "into", "that", "is", "are", "because", "about", "um", "uh"}
# What a finished sentence almost never ends on (whisper's comma after a filler is caught separately).
# Narrower than DANGLING: "turn it on", "what is that", "I think so" are finished.
TURN_DANGLING = {"and", "or", "but", "the", "a", "an", "to", "of", "because", "um", "uh", "my", "your", "our",
                 "their", "if", "from", "into", "than", "whether", "which", "i", "we", "just", "also", "basically",
                 "these", "those", "via", "plus"}


def ends_with_end_phrase(words):
    tail = " ".join(words[-4:])
    return any(tail == p or tail.endswith(" " + p) for p in END_PHRASES)


# How a conversation turn ends (owner, 10.12: "over" is hard for whisper and common in speech).
#   smart: a pause ends it when Smart Turn (on device, engine/turn.py) hears a finished thought and
#          whisper's text does not hang on "and", "the", a comma...; unsure, it waits longer. "Over and
#          out" or "roger" still send at once, the key still sends, "scratch that" still drops. Speech
#          within --continue-window s after an auto-ended turn continues it (the host re-routes the
#          whole text), and talking over the reply takes the floor.
#   word:  the old way: only "over" (or "roger", "over and out"), the key, or "scratch that".
# Chosen by --turn-end, else PUSHKIN_TURN_END, else "turn_end" in the runtime config.json, else smart;
# re-read on every turn, so `python engine/turn.py mode word` switches back without a restart.
TURN_END_MODES = ("smart", "word")
# Tuned on the owner's own recordings (tests/turn_eval.py, 10.12): see REPORT.md "End of turn".
TURN_POLICY = {"fast": 1.0, "hi": 0.98, "slow": 1.5, "lo": 0.2, "cap": 5.0, "continue": 3.0}
SMART_END_PHRASES = ["over and out", "roger that", "roger"]
RARE_END_RE = re.compile(r"[\s,;:-]*\b(?:" + OVER_WORD + r"[\s,.!-]+and out|roger(?: that)?)[\s.!?,]*$", re.I)
# Talking over the voice: these take the floor even alone ("Wait"); alone, nothing is sent.
FLOOR_WORDS = r"(?:wait|hold on|hang on|no|nope|actually|sorry|stop|pushkin)"
FLOOR_ONLY_RE = re.compile(r"(?:" + FLOOR_WORDS + r"\s*)+")


def runtime_config():
    try:
        return json.loads((ROOT / "config.json").read_text())
    except (OSError, ValueError):
        return {}


def ends_with_phrase(words, phrases):
    tail = " ".join(words[-4:])
    return any(tail == p or tail.endswith(" " + p) for p in phrases)


def text_open(text):
    """Whisper's text so far reads unfinished: a trailing comma, dash or ellipsis, or a last word that
    needs more ("and", "the", "to", "because"...)."""
    t = re.sub(r"\[[^\]]*\]|\([^)]*\)", "", text or "").strip()
    if not t:
        return False
    if re.search(r"(,|-|\.\.\.|\u2026)\s*$", t):
        return True
    words = re.findall(r"[a-z']+", t.lower().replace("\u2019", "'"))
    return bool(words) and words[-1] in TURN_DANGLING


class Output:
    """The current default output device, read fresh from CoreAudio on every call, so a
    switch to AirPods or a display mid-session is picked up without a restart."""
    import ctypes as C
    _ca = C.CDLL("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")
    _cf = C.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    _cf.CFStringGetCString.argtypes = [C.c_void_p, C.c_char_p, C.c_long, C.c_uint32]
    _cf.CFRelease.argtypes = [C.c_void_p]

    class _Addr(C.Structure):
        import ctypes as C
        _fields_ = [("sel", C.c_uint32), ("scope", C.c_uint32), ("elem", C.c_uint32)]

    @staticmethod
    def _cc(code):
        return int.from_bytes(code.encode(), "big")

    @classmethod
    def _get(cls, obj, sel, ctype, scope="glob", elem=0):
        C = cls.C
        addr = cls._Addr(cls._cc(sel), cls._cc(scope), elem)
        if not cls._ca.AudioObjectHasProperty(C.c_uint32(obj), C.byref(addr)):
            return None
        val = ctype()
        size = C.c_uint32(C.sizeof(val))
        err = cls._ca.AudioObjectGetPropertyData(C.c_uint32(obj), C.byref(addr), 0, None,
                                                 C.byref(size), C.byref(val))
        return None if err else val.value

    @classmethod
    def state(cls):
        """{'name', 'virtual', 'muted', 'volume' (0..1, None if the device has no software
        volume, like HDMI/DisplayPort speakers that use their own knob)}."""
        C = cls.C
        dev = cls._get(1, "dOut", C.c_uint32)  # 1 = kAudioObjectSystemObject
        if not dev:
            return None
        name = ""
        ref = cls._get(dev, "lnam", C.c_void_p)
        if ref:
            buf = C.create_string_buffer(256)
            if cls._cf.CFStringGetCString(ref, buf, 256, 0x08000100):
                name = buf.value.decode()
            cls._cf.CFRelease(ref)
        vol = cls._get(dev, "vmvc", C.c_float, "outp")  # virtual main volume (what the menu bar shows)
        if vol is None:
            chans = [cls._get(dev, "volm", C.c_float, "outp", e) for e in (0, 1, 2)]
            chans = [v for v in chans if v is not None]
            vol = max(chans) if chans else None
        mute = cls._get(dev, "mute", C.c_uint32, "outp")
        return {"name": name, "virtual": cls._get(dev, "tran", C.c_uint32) == cls._cc("virt"),
                "muted": bool(mute), "volume": vol}


def alert_volume():
    """System Settings > Sound > Alert volume (0..1). System sounds play at this times the
    output volume, so cues scaled by it are never louder than an ordinary alert."""
    try:
        out = subprocess.run(["defaults", "read", "-g", "com.apple.sound.beep.volume"],
                             capture_output=True, text=True, timeout=1).stdout.strip()
        return min(1.0, max(0.0, float(out))) if out else 1.0
    except (OSError, ValueError, subprocess.SubprocessError):
        return 1.0


class Cues:
    """Start/stop sounds. Always on the current default output, so the owner's volume key,
    mute and device choice apply exactly as they do to every other sound on the Mac.

    Level: the files peak at -8 dBFS; LEVELS scales them so "normal" sits at the loudness of
    the stock Tink alert (RMS about -28 dBFS) and "quiet" 8 dB under that. Then times the
    alert volume. Muted or zero-volume output plays nothing at all."""
    LEVELS = {"normal": 0.5, "quiet": 0.2, "off": 0.0}

    def __init__(self, device=None, enabled=True, level=None):
        self.dir = ROOT / "assets"
        self.enabled = enabled
        self.device = device  # explicit override only (tests); None = system default output
        self.level = level or os.environ.get("PUSHKIN_CUE_LEVEL") or "normal"
        self._warned = None

    def set_level(self, level):
        if level in self.LEVELS:
            self.level = level
            log(f"cue level {level}")

    def plan(self, name):
        """(path, gain, why) for a cue right now; gain 0 means stay silent."""
        path = self.dir / f"{name}.wav"
        if not self.enabled or not path.exists():
            return path, 0.0, "disabled"
        gain = self.LEVELS.get(self.level, 0.5)
        if gain <= 0:
            return path, 0.0, "cues off"
        if self.device is None:
            try:
                out = Output.state()
            except Exception as e:  # CoreAudio unreachable: still respect the volume (afplay does)
                out = None
                log(f"cue: output query failed: {e}")
            if out:
                if out["muted"]:
                    return path, 0.0, f"{out['name']} muted"
                if out["volume"] is not None and out["volume"] <= 0.001:
                    return path, 0.0, f"{out['name']} at zero volume"
                if out["virtual"] and self._warned != out["name"]:
                    self._warned = out["name"]
                    log(f"cue: default output is {out['name']} (virtual), cues go there too")
        gain *= alert_volume()
        return path, gain, "ok"

    def play(self, name):
        if name == "sent" and os.environ.get("PUSHKIN_HOST_SENT_CUE") == "1":
            return  # the host (Yap) plays its own sent sound, with its own setting and volume
        if os.environ.get("PUSHKIN_TTS_SINK"):
            # Test sink: no sound anywhere, the cue is only logged.
            with open(Path(os.environ["PUSHKIN_TTS_SINK"]) / "cues.log", "a") as f:
                f.write(f"{time.time():.3f} {name}\n")
            return
        path, gain, why = self.plan(name)
        if gain <= 0:
            if why not in ("disabled", "cues off"):
                log(f"cue {name} skipped: {why}")
            return
        if self.device is None:
            # afplay opens the default device fresh each time and the OS applies its volume.
            subprocess.Popen(["afplay", "-v", f"{gain:.4f}", str(path)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        threading.Thread(target=self._play_on, args=(path, self.device, gain), daemon=True).start()

    @staticmethod
    def _play_on(path, device, gain):
        try:
            import sounddevice as sd
            with wave.open(str(path)) as w:
                a = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768
                rate = w.getframerate()
            sd.play(a * gain, rate, device=device, blocking=True)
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
            if WHISPER_EXTERNAL:
                return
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
                  "prompt": vocab_prompt()}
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
                    return vocab_apply(j.get("text", "").strip()), j.get("language_probabilities")
            except Exception as e:  # server still loading
                if time.time() > deadline or (self.proc and self.proc.poll() is not None):
                    raise RuntimeError(f"whisper failed: {e}")
                time.sleep(0.15)


# One vocabulary for every voice path: Yap's words.txt and repos.txt, read through the
# home repo's scripts/vocab (same rules as Yap). Read on every take, so edits apply at once.
VOCAB_SCRIPT = Path.home() / "Documents/GitHub/scripts/vocab"
_vocab_mod = None


def _vocab():
    global _vocab_mod
    if _vocab_mod is None:
        try:
            import importlib.machinery
            import importlib.util
            loader = importlib.machinery.SourceFileLoader("vocab", str(VOCAB_SCRIPT))
            spec = importlib.util.spec_from_loader("vocab", loader)
            mod = importlib.util.module_from_spec(spec)
            loader.exec_module(mod)
            _vocab_mod = mod
        except Exception:
            _vocab_mod = False
    return _vocab_mod or None


def vocab_prompt():
    """Whisper's prompt: the owner's names, Pushkin always among them (the wake word)."""
    v = _vocab()
    p = v.prompt() if v else ""
    if not p:
        return "Pushkin, Ahorita, VOKS."
    return p if "Pushkin" in p else "Pushkin. " + p


def vocab_apply(text):
    v = _vocab()
    return v.apply(text) if v and text else text


# The door's own housekeeping after a turn (Stop-hook memory notes) is not the answer.
ROUTINE_REPLY_RE = re.compile(r"^(?:nothing (?:new )?to record|recorded\b|memory (?:saved|recorded|updated)|"
                              r"saved (?:to )?memory|no memory)", re.I)


class Deliver:
    def __init__(self, dry_run=None):
        self.dry_run = dry_run
        self.outbox = SUPPORT / "outbox.jsonl"

    def await_reply(self, text, timeout, stop=lambda: False):
        """The door's reply to the message `text` was sent as, or None. Polls the thread's local
        state (no model calls): finds the message, its run, waits for the run to finish (or to
        ask the owner something), then takes the run's last real assistant message."""
        msg = f"Voice: {text}"
        thread = door_thread()
        if not thread:
            return None
        end, run = time.time() + timeout, None
        while time.time() < end and not stop():
            time.sleep(2.0)
            try:
                out = subprocess.run([T3_BIN, "thread", "show", "--json", "--messages", "40", thread],
                                     capture_output=True, text=True, timeout=30, env=t3_env())
                j = json.loads(out.stdout)
            except Exception as e:
                log(f"talkback: thread show failed: {e}")
                continue
            msgs, th = j.get("messages") or [], j.get("thread") or {}
            if run is None:
                mine = [m for m in msgs if m.get("role") == "user" and (m.get("text") or "").strip() == msg.strip()]
                run = mine[-1].get("runId") if mine else None
                if run is None:
                    continue  # not picked up yet (the door is busy with an earlier turn)
            active = th.get("activeRunId") == run
            if active and not th.get("pendingRequestCount"):
                continue
            replies = [m.get("text") or "" for m in msgs if m.get("role") == "assistant" and m.get("runId") == run]
            replies = [r for r in replies if r.strip() and not ROUTINE_REPLY_RE.match(r.strip())]
            return replies[-1] if replies else None
        return None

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
                                  text=True, timeout=60, env=t3_env())
            if done.returncode == 0:
                return None
            err = (done.stderr or done.stdout).strip()[:200]
        except Exception as e:
            err = str(e)
        SUPPORT.mkdir(parents=True, exist_ok=True)
        with open(self.outbox, "a") as f:
            f.write(json.dumps({"t": time.time(), "text": msg}) + "\n")
        return err

    def confirm(self, text, timeout=900, stop=lambda: False):
        """Watches the door thread until the message `text` was sent as is in it. Returns
        "started" (the door took it up), "queued" (in the thread, the door is busy with an earlier
        turn: it gets it next) or None (never showed up within `timeout`). Local state only."""
        msg = f"Voice: {text}".strip()
        thread = door_thread()
        if self.dry_run or not thread:
            return None
        end, wait = time.time() + timeout, 1.0
        while time.time() < end and not stop():
            time.sleep(wait)
            wait = min(wait * 1.5, 15.0)
            try:
                out = subprocess.run([T3_BIN, "thread", "show", "--json", "--messages", "40", thread],
                                     capture_output=True, text=True, timeout=30, env=t3_env())
                msgs = json.loads(out.stdout).get("messages") or []
            except Exception as e:
                log(f"confirm: thread show failed: {e}")
                continue
            mine = [m for m in msgs if m.get("role") == "user" and (m.get("text") or "").strip() == msg]
            if mine:
                return "started" if mine[-1].get("runId") else "queued"
        return None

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
        self.talkback = args.talkback
        self.voice = args.voice
        self.talker = Talker(self)
        self.q = queue.Queue()
        self.muted = False
        self.running = True
        self.auto_send = args.auto_send
        self.mode = args.mode
        self.turn = 0
        self.followup_until = 0.0     # capture time until which speech needs no wake word
        self.followup_pending = 0.0   # seconds of follow-up to open once the voice finishes
        self.send_now = False         # the host's "send" (Yap hotkey, panel Send) ends the turn being recorded
        self.drop_now = False         # the host's "drop" (Escape, panel X) throws it away
        self.drop_by = ""             # which of them: logged, so a lost turn can be traced
        self.fu = None                # free recognizer listening during a follow-up window
        self.turn_models = None       # (SmartTurn, Vad factory) once a smart turn needs them, False if unavailable
        self.cont = None              # an auto-ended turn that speech can still continue: turn, raw, until
        # Holds: who -> start time while held; spans: (start, end) of past holds, end + tail
        # still suppresses. Live times are capture wall clock, file mode is file seconds.
        self.hold_lock = threading.Lock()
        self.holds = {}
        self.spans = [tuple(map(float, h.split("-"))) for h in (args.hold or [])]
        self.was_held = False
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
            if not self.args.dry_run:
                try:
                    SUPPORT.mkdir(parents=True, exist_ok=True)
                    STATE_FILE.write_text(json.dumps({"state": s, "t": round(time.time(), 3), "pid": os.getpid()}))
                except OSError:
                    pass

    def reset_wake(self):
        self.wake = self.K(self.model, RATE, json.dumps(WAKE_GRAMMAR))
        self.wake.SetWords(True)
        self.wake_partial_seen = 0

    # ---- audio in ----
    def open_mic(self):
        import sounddevice as sd

        def cb(indata, frames, t, status):
            self.q.put((time.time(), indata[:, 0].copy()))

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
            self.talker.stop("muted", cue=False)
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
            elif c.startswith("hold"):
                self.hold(c[4:].strip() or "host")
            elif c.startswith("release"):
                self.release(c[7:].strip() or "host")
            elif c.startswith("autosend "):
                self.auto_send = c.split()[1] == "on"
                emit(event="notice", log=f"auto-send {'on' if self.auto_send else 'off'}")
            elif c.startswith("turnend ") and c.split()[1] in TURN_END_MODES:
                self.args.turn_end = c.split()[1]
                emit(event="notice", log=f"end of turn {self.turn_end_mode()}")
            elif c.startswith("cues "):
                self.cues.set_level(c.split()[1])
            elif c.startswith("talkback ") and c.split()[1] in talkback.MODES:
                self.talkback = c.split()[1]
                if self.talkback == "off":
                    self.talker.stop("talk-back off", cue=False)
                emit(event="notice", log=f"talk-back {self.talkback}")
            elif c.startswith("voice ") and c.split()[1].isdigit():
                self.voice = int(c.split()[1])
                emit(event="notice", log=f"voice {self.voice}")
            elif c.startswith("mode ") and c.split()[1] in ("converse", "door"):
                self.mode = c.split()[1]
                emit(event="notice", log=f"mode {self.mode}")
            elif c == "send":
                self.send_now = True
            elif c == "drop" or c.startswith("drop "):
                self.drop_by = c[5:].strip() or "host"
                self.drop_now = True
            elif c == "resend":
                threading.Thread(target=self.resend_dropped, daemon=True).start()
            elif c.startswith("speak-end "):
                self.talker.stream_end(c.split()[1])
            elif c.startswith("speak "):
                _, turn, payload = line.strip().split(" ", 2)
                try:
                    self.talker.stream_text(turn, json.loads(payload))
                except ValueError:
                    pass
            elif c.startswith("cancel "):
                self.talker.stream_cancel(c.split()[1])
            elif c.startswith("followup "):
                self.open_followup(float(c.split()[1]))
            elif c.startswith("door "):
                text = line.strip()[5:].strip()
                threading.Thread(target=self.to_door, args=(text,), daemon=True).start()
            elif c == "stop":
                self.talker.stop("stop speaking")
            elif c.startswith("say "):
                self.talker.submit(line.strip()[4:], "say", summarize=False)
            elif c == "quit":
                self.running = False
                break
        else:
            if not self.args.file:
                self.running = False

    # ---- holds ----
    def hold(self, who, at=None):
        with self.hold_lock:
            self.holds.setdefault(who, time.time() if at is None else at)
        if who not in ("speech", "cue"):
            # The owner started dictating or a call is being captured: never talk over that.
            self.talker.stop(f"{who} started", cue=False)
        emit(event="hold", who=who)

    def release(self, who, at=None):
        with self.hold_lock:
            start = self.holds.pop(who, None)
            if start is not None:
                # Pushkin's own voice leaves a short room tail; a dictation or call, the full one.
                # In a conversation the owner answers within a second ("No."): the tail after the
                # voice must not swallow it.
                # The host's short sent sound ("cue") gets the same short tail.
                tail = min(self.args.hold_tail, self.args.speech_tail) if who in ("speech", "cue") \
                    else self.args.hold_tail
                self.spans.append((start, time.time() if at is None else at, tail, who))
                self.spans = self.spans[-20:] if not self.args.file else self.spans
        emit(event="release", who=who)

    def held_at(self, t, dur=CHUNK / RATE, skip=()):
        """True when audio captured over [t - dur, t] overlaps a hold or its tail. `skip`: holds that
        do not count (Pushkin's own voice, for the owner talking over it)."""
        with self.hold_lock:
            if any(start <= t for who, start in self.holds.items() if who not in skip):
                return True
            return any(start <= t and t - dur <= end + (span[2] if len(span) > 2 else self.args.hold_tail)
                       for span in self.spans for start, end in [span[:2]]
                       if not (len(span) > 3 and span[3] in skip))

    def chunks(self):
        if self.args.file:
            with wave.open(str(self.args.file)) as w:
                assert w.getframerate() == RATE and w.getnchannels() == 1
                a = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
            # room for the silence end (and the long-silence close when auto-send is off)
            pad = self.args.file_pad if self.args.file_pad is not None else \
                10 if self.auto_send else self.args.long_silence + 5
            a = np.concatenate([a, np.zeros(int(RATE * pad), dtype=np.int16)])
            for i in range(0, len(a), CHUNK):
                if self.args.realtime:
                    time.sleep(CHUNK / RATE)
                yield (i + CHUNK) / RATE, a[i:i + CHUNK]
            return
        if self.args.inbox:
            yield from self.inbox_chunks()
            return
        self.open_mic()
        last = time.time()
        while self.running:
            try:
                item = self.q.get(timeout=0.5)
                last = time.time()
                yield item
            except queue.Empty:
                if self.muted:
                    self.whisper.maybe_stop()
                    last = time.time()
                elif time.time() - last > self.args.mic_stall:
                    # The input stream can die without an error (device change, coreaudiod restart):
                    # no callbacks at all, so Pushkin goes deaf. Reopen it on the current device.
                    last = time.time()
                    self.reopen_mic()
                continue

    def inbox_chunks(self):
        """Test input, silent: no microphone, no audio device. WAVs (16 kHz mono 16-bit) dropped in
        --inbox are fed at real speed, quiet in between, through the same wake, recording and
        transcription as the mic."""
        inbox = Path(self.args.inbox)
        inbox.mkdir(parents=True, exist_ok=True)
        log(f"test input: reading WAVs from {inbox}, no microphone")
        quiet = np.zeros(CHUNK, dtype=np.int16)
        pending, step, nxt = [], CHUNK / RATE, time.time()
        while self.running:
            if not pending:
                for f in sorted(inbox.glob("*.wav")):
                    try:
                        with wave.open(str(f)) as w:
                            assert w.getframerate() == RATE and w.getnchannels() == 1 and w.getsampwidth() == 2
                            a = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
                        emit(event="test-input", file=f.name, seconds=round(len(a) / RATE, 2))
                        pending += [a[i:i + CHUNK] for i in range(0, len(a), CHUNK)]
                    except Exception as e:
                        log(f"test input {f.name} skipped: {e}")
                    f.unlink(missing_ok=True)
                    break
            chunk = pending.pop(0) if pending else quiet
            if len(chunk) < CHUNK:
                chunk = np.concatenate([chunk, np.zeros(CHUNK - len(chunk), dtype=np.int16)])
            nxt += step
            time.sleep(max(0.0, nxt - time.time()))
            yield time.time(), chunk

    def reopen_mic(self):
        import sounddevice as sd
        log(f"mic stalled: no audio for {self.args.mic_stall:.0f} s, reopening")
        try:
            if self.stream:
                self.stream.abort()
                self.stream.close()
        except Exception as e:
            log(f"mic close failed: {e}")
        self.stream = None
        try:
            sd._terminate()  # re-scan devices: the old default may be gone
            sd._initialize()
            self.open_mic()
            log("mic reopened")
        except Exception as e:
            log(f"mic reopen failed: {e}")

    # ---- main loop ----
    def run(self):
        threading.Thread(target=self.commands, daemon=True).start()
        if not self.args.file:
            threading.Thread(target=self.spool_loop, daemon=True).start()
        last_housekeeping = time.time()
        source = self.chunks()
        for t, chunk in source:
            if not self.running:
                break
            self.pos += len(chunk)
            if self.muted:
                continue
            if self.talker.proc:
                self.talker.listen(t, chunk)  # the owner talking over it; wake stays held
            floor = self.talker.take_floor()
            if floor is not None:
                # The owner talked over the voice with something to say: that is the next turn, from
                # the moment they started. Right after a turn a pause ended (the voice answering what
                # was half a thought) it continues that turn instead.
                cont = self.cont if self.cont and t <= self.cont["until"] + 3.0 else None
                self.cont, self.fu = None, None
                self.wake_info = {"how": "floor", "conf": None}
                self.capture_continuing(source, cont, preroll=floor, floor=True)
                self.reset_wake()
                self.ring.clear()
                if not self.was_held:
                    self.set_state("listening")
                continue
            # Right after an auto-ended turn the host's sent sound must not hide the owner going on.
            if self.held_at(t, skip=("cue",) if self.cont else ()):
                # Dictation (or a call) owns this audio: nothing of it may reach the detector.
                if not self.was_held:
                    self.was_held = True
                    self.ring.clear()
                    self.set_state("paused", by=sorted(self.holds) or ["tail"])
                continue
            if self.was_held:
                # The recognizer and the preroll may hold the end of the dictation: start clean.
                self.was_held = False
                self.reset_wake()
                self.ring.clear()
                self.set_state("listening")
            self.ring.append(chunk)
            self.health(chunk)
            woke = self.detect_wake(chunk)
            if not woke and self.followup_heard(t, chunk):
                woke = "followup"
            if not woke and self.cont_heard(t, chunk):
                woke = "cont"
            if woke == "cont":
                cont, self.cont = self.cont, None
                self.capture_continuing(source, cont, preroll=list(self.ring))
                self.reset_wake()
                self.ring.clear()  # it still holds this turn's start: never the next one's preroll
                if not self.was_held:
                    self.set_state("listening")
            elif woke:
                self.cont = None
                self.capture_instruction(source, followup=woke == "followup")
                self.reset_wake()
                self.ring.clear()
                if not self.was_held:
                    self.set_state("follow-up" if self.followup_until > time.time() else "listening")
            if time.time() - last_housekeeping > 60:
                last_housekeeping = time.time()
                self.whisper.maybe_stop()
                threading.Thread(target=self.deliver.retry_outbox, daemon=True).start()
        if self.args.file:
            self.talker.drain(self.args.reply_timeout + 60)
            if self.talker.sturn:
                self.talker.stream_cancel(self.talker.sturn)
        self.talker.stop("quit", cue=False)
        self.close_mic()
        self.whisper.stop()

    # ---- conversation ----
    def open_followup(self, seconds):
        """No wake word needed for `seconds`: now, or once the voice has finished."""
        if self.mode != "converse" or seconds <= 0:
            self.followup_until = 0.0
            return
        if self.talker.proc or self.talker.streaming():
            self.followup_pending = seconds
            return
        self.followup_pending = 0.0
        # the hold tail after the voice still drops audio: the window starts after it
        self.followup_until = time.time() + min(self.args.hold_tail, self.args.speech_tail) + seconds
        self.fu = None
        emit(event="followup", open=True, seconds=seconds)
        if self.state == "listening":
            self.set_state("follow-up")

    def capture_continuing(self, source, cont, **kw):
        """Capture a turn that may continue `cont`. The host holds what it would send for the earlier turn
        (a door message) from "continuing" until "continue-done": the going on can outlast the window."""
        if not cont:
            return self.capture_instruction(source, **kw)
        self.cap_end, self.cap_continued = None, None
        emit(event="continuing", turn=cont["turn"])
        try:
            self.capture_instruction(source, cont=cont, **kw)
        finally:
            emit(event="continue-done", turn=cont["turn"], merged=self.cap_continued == cont["turn"],
                 dropped=self.cap_end in ("dropped", "max length"))

    def cont_heard(self, t, chunk):
        """Speech within --continue-window s of an auto-ended turn: the owner was not done."""
        if not self.cont or self.mode != "converse" or self.followup_until:
            return False
        if t > self.cont["until"]:
            self.cont, self.fu = None, None
            return False
        if self.talker.proc:
            return False  # the voice is talking: only the barge-in check can tell the owner from it
        if getattr(self.talker, "t_speak", 0) > self.cont["made"]:
            self.cont, self.fu = None, None  # it has answered: no open mic after a reply (owner, 01.12)
            return False
        return self.speech_started(t, chunk)

    def speech_started(self, t, chunk):
        """A word heard over two chunks, with real loudness among them: not a cough, not the fan."""
        if self.fu is None:
            self.fu = self.K(self.model, RATE)
            self.fu_hits = 0
        rms = float(np.sqrt(np.mean((chunk.astype(np.float32) / 32768) ** 2)) + 1e-9)
        if self.fu.AcceptWaveform(chunk.tobytes()):
            words = json.loads(self.fu.Result()).get("text", "").split()
        else:
            words = json.loads(self.fu.PartialResult()).get("partial", "").split()
        if rms > 0.004:
            self.fu_loud_at = t
        recent = t - getattr(self, "fu_loud_at", -9) <= 0.6  # Vosk names a word a few chunks late
        self.fu_hits = self.fu_hits + 1 if words and words != ["the"] and recent else 0
        if self.fu_hits >= 2:
            self.fu = None
            self.wake_info = {"how": "continue", "conf": None}
            return True
        return False

    def followup_heard(self, t, chunk):
        """Speech inside the follow-up window starts a turn as the wake word would."""
        if self.mode != "converse" or not self.followup_until:
            return False
        if t > self.followup_until:
            self.followup_until = 0.0
            self.fu = None
            emit(event="followup", open=False)
            if self.state == "follow-up":
                self.set_state("listening")
            return False
        if self.fu is None:
            self.fu = self.K(self.model, RATE)
            self.fu_hits = 0
        rms = float(np.sqrt(np.mean((chunk.astype(np.float32) / 32768) ** 2)) + 1e-9)
        if self.fu.AcceptWaveform(chunk.tobytes()):
            words = json.loads(self.fu.Result()).get("text", "").split()
        else:
            words = json.loads(self.fu.PartialResult()).get("partial", "").split()
        # A word heard over two chunks, with real loudness among them: not a cough, not the fan.
        # A one-syllable answer ("No.", "Yes.") is loud for a chunk or two, so the loudness
        # may come from just before.
        if rms > 0.004:
            self.fu_loud_at = t
        recent = t - getattr(self, "fu_loud_at", -9) <= 0.6  # Vosk names a word a few chunks late
        self.fu_hits = self.fu_hits + 1 if words and words != ["the"] and recent else 0
        if self.fu_hits >= 2:
            self.followup_until = 0.0
            self.fu = None
            self.wake_info = {"how": "followup", "conf": None}
            return True
        return False

    def to_door(self, text):
        if not text:
            return
        if not self.args.dry_run and ledger_has("phone", text):
            emit(event="door", ok=True, text=text, note="the phone already sent it")
            return
        err = self.deliver.send(text)
        if err:
            emit(event="door", ok=False, error=err, text=text)
            return
        if not self.args.dry_run:
            ledger_add("mac", text)
        emit(event="door", ok=True, text=text)
        self.confirm_later(text)
        why = None if self.talkback == "off" else talkback.wants_reply(text) or \
            ("all" if self.talkback == "all" else None)
        if why and not self.args.dry_run:
            self.talker.await_reply(text, why)

    def confirm_later(self, text):
        """The owner sees when a message reached the door, or that it did not (event "delivered")."""
        if self.args.dry_run:
            return

        def run():
            t0 = time.time()
            got = self.deliver.confirm(text, self.args.confirm_timeout, stop=lambda: not self.running)
            if self.running:
                emit(event="delivered", ok=got is not None, status=got or "missing", text=text,
                     after_s=round(time.time() - t0, 1))
        threading.Thread(target=run, daemon=True).start()

    def keep_dropped(self, pcm, turn, by):
        try:
            text = clean_transcript(self.whisper.transcribe(pcm))
        except Exception as e:
            emit(event="notice", log=f"dropped turn {turn}: transcription failed: {e}")
            return
        if len(re.sub(r"\W", "", text)) < 2:
            return
        try:
            SUPPORT.mkdir(parents=True, exist_ok=True)
            now = time.time()
            rows = [json.loads(l) for l in DROPPED.read_text().splitlines() if l.strip()] if DROPPED.exists() else []
            rows = [x for x in rows if now - x.get("t", 0) < DROPPED_KEEP_S][-19:]
            rows.append({"t": round(now, 3), "turn": turn, "by": by, "text": text})
            DROPPED.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in rows))
        except OSError as e:
            log(f"dropped: write failed: {e}")
        emit(event="dropped-text", turn=turn, by=by, text=text)

    def resend_dropped(self):
        """The last dropped turn's words go to the door after all (menu: Send Dropped Words)."""
        try:
            rows = [json.loads(l) for l in DROPPED.read_text().splitlines() if l.strip()]
        except (OSError, ValueError):
            rows = []
        rows = [x for x in rows if time.time() - x.get("t", 0) < DROPPED_KEEP_S and not x.get("resent")]
        if not rows:
            emit(event="notice", log="resend: no dropped words to send", flash="Nothing to send")
            return
        last = rows[-1]
        try:
            all_rows = [json.loads(l) for l in DROPPED.read_text().splitlines() if l.strip()]
            for x in all_rows:
                if x.get("t") == last["t"]:
                    x["resent"] = round(time.time(), 3)
            DROPPED.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in all_rows))
        except (OSError, ValueError):
            pass
        emit(event="notice", log=f"resend: dropped turn {last.get('turn')} ({len(last['text'])} chars)")
        self.to_door(last["text"])

    def speculate(self, spec, pcm):
        """Whisper on the turn so far. Shown live as the partial text (the same engine, prompt and
        vocabulary as the final), and reused as the final text when nothing was said after it."""
        try:
            spec["text"] = self.whisper.transcribe(pcm)
        except Exception:
            spec["text"] = None
        spec["done"].set()
        text = live_text(spec["text"])
        if text and not spec.get("stale") and spec.get("turn"):
            emit(event="partial", turn=spec["turn"], text=text, source="whisper",
                 ms=int((time.time() - spec["at"]) * 1000), audio_s=round(len(pcm) / RATE, 1))

    def free(self):
        """Nothing else owns the moment: not recording, not dictating, no call, not muted."""
        with self.hold_lock:
            others = [w for w in self.holds if w != "speech"]
        return (not self.muted and not others and self.state in ("listening", "paused", "follow-up")
                and not self.talker.streaming())

    def spool_loop(self):
        """Items from bin/pushkin-say: urgent ones are read in questions and all, the rest in all."""
        path = self.args.spool
        while self.running:
            time.sleep(1.0)
            if not path.exists():
                continue
            taken = path.with_suffix(".reading")
            try:
                path.rename(taken)
                lines = taken.read_text().splitlines()
                taken.unlink()
            except OSError:
                continue
            for line in lines:
                try:
                    it = json.loads(line)
                except ValueError:
                    continue
                urgent = bool(it.get("urgent"))
                if time.time() - float(it.get("t", 0)) > 600:
                    emit(event="notice", log="talk-back: spool item too old, not read")
                elif self.talkback == "all" or (self.talkback == "questions" and urgent):
                    self.talker.submit(it.get("text", ""), "urgent" if urgent else "spool")
                else:
                    emit(event="notice", log=f"talk-back {self.talkback}: spool item not read")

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
        if self.zero_since is not None and self.pos - self.zero_since > 15 * RATE and not self.args.file \
                and not self.args.inbox:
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

    def tail_says_end(self, audio, silent_for, rare_only=False):
        """Whisper on the last speech plus a little quiet: 'phrase', 'discard phrase' or None."""
        n = min(len(audio), int((self.args.tail_window + silent_for) * RATE / CHUNK))
        quiet = max(0, int((silent_for - 0.8) * RATE / CHUNK))
        seg = audio[-n:len(audio) - quiet] if quiet else audio[-n:]
        if not seg:
            return None
        try:
            text = self.whisper.transcribe(np.concatenate(seg))
        except Exception as e:
            log(f"tail check failed: {e}")
            return None
        text = re.sub(r"\[[^\]]*\]|\([^)]*\)", "", text).strip()
        if discard_phrase(text):
            return "discard phrase"
        if (RARE_END_RE if rare_only else END_SUFFIX_RE).search(text):
            return "phrase"
        return None

    def turn_end_mode(self):
        """smart or word, read fresh each turn (see TURN_END_MODES). smart needs onnxruntime and the models
        in .models/smart-turn-v3; without them it is word, logged once."""
        m = self.args.turn_end or runtime_config().get("turn_end") or "smart"
        if m == "smart" and self.turn_models is None:
            self.turn_models = turnmod.load() or False
            if not self.turn_models:
                log("smart end of turn unavailable (no onnxruntime or models): end word and key only")
        return "smart" if m == "smart" and self.turn_models else "word"

    @staticmethod
    def turn_text(spec, mark):
        """Whisper's text of the whole turn for the pause check: the speculative run, when it covers all
        the speech so far (waits up to 1.5 s for it to finish), else None (no text check)."""
        if spec and spec["mark"] == mark and spec["done"].wait(1.5):
            return spec.get("text")
        return None

    def capture_instruction(self, source, followup=False, preroll=None, floor=False, cont=None):
        """Record one instruction. followup: a confirm answer (no wake word, short answers end on a
        pause). preroll: the audio that started it when that was not the wake word: the owner talking
        over the voice (floor) or going on after an auto-ended turn (cont, merged into that turn)."""
        t_wake = time.time()
        wake_pos = self.pos / RATE
        converse = self.mode == "converse"
        turn = None
        if converse:
            self.turn += 1
            turn = str(self.turn)
            self.talker.stream_open(turn)  # the voice loads while the owner talks
        if not followup and preroll is None:
            self.cues.play("go")
        self.whisper.warm()
        self.set_state("awake", at=round(wake_pos, 2), turn=turn, **self.wake_info)
        last_voice_wall = time.time()
        # Keep the preroll: "Pushkin, add milk" said in one breath must not lose "add milk".
        audio = list(self.ring) if preroll is None else list(preroll)
        rec = self.K(self.model, RATE)
        rec.SetWords(False)
        words, last_word_change, heard_speech = [], wake_pos, False
        # Smart end of turn: Silero VAD times the pause, Smart Turn judges it (turn.py).
        smart = converse and self.turn_end_mode() == "smart"
        vad = self.turn_models[1]() if smart else None
        vad_last, st_next, st_prob = wake_pos, 0.0, None
        if vad is not None:
            for c in audio:
                vad.speech(c)
        quick_start = followup or preroll is not None
        skip_holds = ("speech", "cue") if preroll is not None else ()
        if followup or preroll is not None:
            # The follow-up began inside the preroll ("No."): the recognizer hears it too.
            for c in audio:
                if rec.AcceptWaveform(c.tobytes()):
                    words += json.loads(rec.Result()).get("text", "").split()
        noise = None
        last_loud = wake_pos
        end_reason = None
        next_tick = self.args.nudge  # quiet seconds before the next "still recording" tick
        warned = False
        tail_checked = False
        echo_until = 0.0  # our own cue, heard back by the mic, is not the owner talking
        spec = None  # converse: whisper started early on a short pause, used if nothing follows
        self.send_now = self.drop_now = False
        self.drop_by, drop_by = "", ""
        last_t = None
        for t, chunk in source:
            if not self.running or self.muted:
                return
            last_t = t
            if self.held_at(t, skip=skip_holds):
                # The owner started dictating: that is not an instruction. Drop it quietly
                # (Yap plays its own start sound).
                self.pos += len(chunk)
                audio.clear()
                self.was_held = True
                self.ring.clear()
                emit(event="cancelled", reason="dictation started")
                self.set_state("paused", by=sorted(self.holds) or ["tail"])
                return
            self.pos += len(chunk)
            now = self.pos / RATE
            audio.append(chunk)
            rms = float(np.sqrt(np.mean((chunk.astype(np.float32) / 32768) ** 2)) + 1e-9)
            db = 20 * np.log10(rms)
            # noise floor: drops fast, rises slowly, so steady background (fan, TV hum) is not speech
            noise = db if noise is None else (db if db < noise else noise + 0.01 * (db - noise))
            if db > max(noise + 12, -50) and now >= echo_until:
                last_loud = now
                last_voice_wall = t if not self.args.file else time.time()
            if vad is not None:
                vp = vad.speech(chunk)
                if vp is not None and vp >= 0.5 and now >= echo_until:
                    vad_last = now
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
                if now >= echo_until:  # a cue misheard as a word is not speech either
                    last_word_change = now
                    if seen:
                        heard_speech = True
            silent_for = now - max(last_loud, last_word_change)
            # strip the wake word itself from what counts as instruction speech
            body = [w for w in seen if w not in ("pushkin", "hey")]
            # The partial text on screen is whisper's, never the small live model's guesses (owner,
            # 05.12: Vosk partials read as garbage). Vosk still hears the wake word, end words and
            # pauses; whisper reruns on the turn so far every `live_step` s of new audio (one run at
            # a time) and on each pause, and the run that saw the last voice is the final text.
            voice_mark = (last_loud, last_word_change)
            if converse and body and (spec is None or spec["done"].is_set()) and \
                    (spec is None or spec["mark"] != voice_mark) and \
                    (spec is None or len(audio) - spec["n"] >= self.args.live_step * RATE / CHUNK
                     or silent_for >= self.args.spec_after):
                spec = {"mark": voice_mark, "n": len(audio), "done": threading.Event(), "at": time.time(),
                        "turn": turn}
                threading.Thread(target=self.speculate, args=(spec, np.concatenate(audio)), daemon=True).start()
            door_turn = converse and DOOR_PREFIX_RE.match(" ".join(body)) is not None
            # A door turn ("tell the door ...") ended on a plain 1.5 s pause before the smart end; now it
            # ends like any turn, so going on after an early end still continues it.
            if converse and (smart or not door_turn):
                # Keys only (owner, 01.12): silence never ends a turn and no spoken word sends or drops
                # it, since any word can turn up in normal speech. Yap's hotkey (or the panel's Send)
                # sends; Escape (or the panel's X) drops. A turn past the cap is dropped, never sent.
                # Whisper runs on each pause in the background, so a Send after a pause usually finds
                # the text ready; any later speech makes that guess stale.
                if self.send_now:
                    end_reason = "key"
                    break
                if self.drop_now:
                    end_reason, drop_by = "dropped", self.drop_by or "host"
                    break
                # One spoken exception (owner, 01.12 23:02): "scratch that" as the last words drops
                # the turn and stops listening. Only this phrase: it is rare in normal speech.
                if body and ends_with_discard_phrase(seen, ["scratch that"]) and silent_for >= 0.6:
                    end_reason, drop_by = "dropped", "scratch that"
                    break
                # And "over" (or "over and out", "roger") as the last words sends it (owner, 01.12 23:20).
                # Smart: only the rare ones; a lone "over" turns up mid-sentence ("hand it over").
                if body and silent_for >= 0.6 and (ends_with_phrase(seen, SMART_END_PHRASES) if smart
                                                   else ends_with_end_phrase(seen)):
                    end_reason = "phrase"
                    break
                if silent_for < 1.0:
                    tail_checked = False  # new speech: check its tail again on the next pause
                # The small live model misses some of them; whisper reads the last seconds once.
                if body and not tail_checked and silent_for >= self.args.tail_check:
                    tail_checked = True
                    why = self.tail_says_end(audio, silent_for, rare_only=smart)
                    if why == "phrase":
                        end_reason = "phrase"
                        break
                    if why == "discard phrase":
                        end_reason, drop_by = "dropped", "scratch that (whisper)"
                        break
                if followup and body and len(body) <= 4 and silent_for >= 0.6:
                    # Only the confirm gate opens a follow-up: its short yes or no ends on a pause.
                    end_reason = "endpoint"
                    break
                if smart and body and heard_speech:
                    # A pause ends the turn when it sounds finished: sure after --turn-fast s, likely after
                    # --turn-slow s, and whisper's text does not hang ("and", "the", a comma). Any pause of
                    # --turn-cap s ends it. Smart Turn reruns every 0.2 s of the pause (~25 ms each).
                    vsil = now - vad_last
                    if vsil >= self.args.turn_fast and now >= st_next:
                        st_next = now + 0.2
                        st_prob = self.turn_models[0].prob(np.concatenate(audio[-int(8 * RATE / CHUNK):]))
                        if st_prob >= self.args.turn_hi or (vsil >= self.args.turn_slow and st_prob >= self.args.turn_lo):
                            if not text_open(self.turn_text(spec, voice_mark)):
                                end_reason = "turn"
                                break
                    if self.args.turn_cap and vsil >= self.args.turn_cap:
                        end_reason = "turn"
                        break
                if not heard_speech and now - wake_pos >= (2.5 if quick_start else 15.0):
                    end_reason = "nothing said"  # a false wake: dropped, never sent
                    break
                if now - wake_pos >= self.args.converse_cap:
                    end_reason = "max length"
                    break
                continue
            if door_turn and len(body) <= 15 and silent_for >= 1.5:
                end_reason = "endpoint"
                break
            if body and ends_with_end_phrase(seen) and now - last_word_change >= 0.6:
                end_reason = "phrase"
                break
            if body and ends_with_discard_phrase(seen) and now - last_word_change >= 0.6:
                end_reason = "discard phrase"
                break
            # A pause is not the end: thinking mid-sentence must not send half a thought.
            # Every `nudge` s of quiet a soft tick says "still recording, say over".
            # The small live model misses some end words ("Olva") and discard phrases. After a
            # short quiet, whisper reads the last few seconds once; its spelling decides.
            if body and not tail_checked and silent_for >= self.args.tail_check:
                tail_checked = True
                why = self.tail_says_end(audio, silent_for)
                if why:
                    end_reason = why
                    break
            if silent_for < 1.0:
                tail_checked = False
                next_tick, warned = self.args.nudge, False
            elif silent_for >= next_tick:
                next_tick += self.args.nudge
                self.cues.play("nudge")
                echo_until = now + 0.8
                emit(event="nudge", after=round(silent_for, 1))
            if self.auto_send:
                if (heard_speech or body) and silent_for >= self.args.silence:
                    end_reason = "silence"
                    break
                if not body and now - wake_pos >= self.args.no_speech:
                    end_reason = "nothing said"
                    break
            else:
                # Only a very long quiet closes it, announced first so it never surprises.
                if not warned and silent_for >= self.args.long_silence - self.args.closing_warn:
                    warned = True
                    self.cues.play("closing")
                    echo_until = now + 1.2
                    emit(event="closing", after=round(silent_for, 1))
                if silent_for >= self.args.long_silence:
                    end_reason = "long silence" if body else "nothing said"
                    break
            if now - wake_pos >= self.args.max_len:
                end_reason = "max length"
                break
        if end_reason is None:
            end_reason = "eof"
        t_end = time.time()
        self.cap_end = end_reason
        self.set_state("transcribing", reason=end_reason)
        if converse and end_reason in ("dropped", "max length"):
            # Nothing is sent, but the words are kept (transcribed in the background, the audio
            # gone after): a turn dropped by a stray Escape was lost for good (owner, 06.12).
            pcm = np.concatenate(audio) if audio and heard_speech else None
            audio.clear()
            if turn:
                self.talker.stream_cancel(turn)
            self.cues.play("discard")
            emit(event="discarded", reason=end_reason, by=drop_by or end_reason, turn=turn)
            if pcm is not None and len(pcm) >= RATE:
                threading.Thread(target=self.keep_dropped, args=(pcm, turn, drop_by or end_reason),
                                 daemon=True).start()
            return
        if end_reason == "nothing said":
            if turn:
                self.talker.stream_cancel(turn)
            if not followup:
                self.cues.play("cancel")
            emit(event="cancelled", reason=end_reason, turn=turn)
            return
        # Drop the trailing quiet (up to 8 s of it now): whisper invents "Thank you." in silence.
        keep = len(audio) - max(0, int((now - max(last_loud, last_word_change) - 0.8) * RATE / CHUNK)) \
            if end_reason in ("silence", "long silence", "endpoint", "key", "turn") else len(audio)
        pcm = np.concatenate(audio[:max(keep, 1)])
        audio.clear()
        if spec:
            spec["stale"] = True  # a run still going shows nothing once the turn has ended
        try:
            if spec and spec["mark"] == (last_loud, last_word_change) and end_reason in ("endpoint", "key", "turn") \
                    and spec["done"].wait(10) and spec.get("text") is not None:
                raw = spec["text"]
                emit(event="speculative", turn=turn, saved_ms=int((t_end - spec["at"]) * 1000))
            else:
                raw = self.whisper.transcribe(pcm)
        except Exception as e:
            self.cues.play("cancel")
            emit(event="error", error=str(e))
            return
        del pcm  # instruction audio is gone from here on
        t_text = time.time()
        if not converse and discard_phrase(raw):
            if turn:
                self.talker.stream_cancel(turn)
            self.cues.play("discard")
            emit(event="discarded", reason=end_reason, raw=raw, turn=turn)
            return
        text = clean_transcript(raw)
        if not text or (CANCEL_RE.match(text) and not converse) or len(re.sub(r"\W", "", text)) < 2:
            if turn:
                self.talker.stream_cancel(turn)
            if not followup:
                self.cues.play("cancel")
            emit(event="cancelled", reason="cancel phrase or empty", raw=raw, turn=turn)
            return
        if converse:
            if floor and not cont and FLOOR_ONLY_RE.fullmatch(_norm(text)):
                # "Wait." over the voice and nothing after it: the voice stopped, nothing to answer.
                self.talker.stream_cancel(turn)
                emit(event="cancelled", reason="floor word only", raw=raw)
                return
            continues = None
            if smart:
                text = clean_transcript(raw, smart=True)
            if cont and cont.get("raw"):
                # Going on after an auto-ended turn: one turn, the host replaces the earlier one. The
                # wake word whisper sometimes "hears" at the start of the rest is not kept.
                rest = WAKE_PREFIX_RE.sub("", re.sub(r"\[[^\]]*\]|\([^)]*\)", "", raw).strip())
                continues, raw = cont["turn"], cont["raw"].rstrip() + " " + rest
                text = clean_transcript(raw, smart=smart)
            # Ended by a pause, it may not be over: speech in the next few seconds continues it.
            self.cont = {"turn": turn, "raw": raw, "until": (last_t or 0) + self.args.continue_window,
                         "made": time.time()} \
                if end_reason == "turn" and self.args.continue_window > 0 else None
            self.fu = None
            self.cap_continued = continues
            # The host routes it: fast path, the agent, or the door ("door <text>" back on stdin).
            self.talker.stream_hint(turn, text)
            emit(event="utterance", turn=turn, text=text, raw=raw, reason=end_reason, followup=followup,
                 continues=continues, floor=floor or None,
                 continue_s=self.args.continue_window if self.cont else None,
                 pause_s=round(now - max(last_loud, last_word_change), 2),  # audio time from the last voice to the end
                 last_voice=round(last_voice_wall, 3), endpoint_at=round(t_end, 3), text_at=round(t_text, 3),
                 endpoint_ms=int((t_end - last_voice_wall) * 1000), whisper_ms=int((t_text - t_end) * 1000),
                 turn_prob=round(st_prob, 3) if st_prob is not None else None)
            return
        if not self.args.dry_run and ledger_has("phone", text):
            self.cues.play("sent")
            emit(event="cancelled", reason="duplicate: the phone already sent it", raw=raw)
            return
        self.set_state("sending")
        err = self.deliver.send(text)
        if not err and not self.args.dry_run:
            ledger_add("mac", text)
        t_sent = time.time()
        if err:
            self.cues.play("cancel")
            emit(event="error", error=f"delivery failed, kept in outbox: {err}", text=text)
            return
        self.cues.play("sent")
        self.confirm_later(text)
        why = None if self.talkback == "off" else talkback.wants_reply(text) or \
            ("all" if self.talkback == "all" else None)
        emit(event="sent", text=text, raw=raw, reason=end_reason, wake_at=round(wake_pos, 2),
             end_at=round(self.pos / RATE, 2), endpoint_to_text=round(t_text - t_end, 2),
             text_to_sent=round(t_sent - t_text, 2), wake_to_sent=round(t_sent - t_wake, 2),
             talkback=why)
        if why and not self.args.dry_run:
            self.talker.await_reply(text, why)


class Talker:
    """Reads replies aloud, one at a time, never over the owner.

    The voice runs in its own process (engine/talkback.py speak), so the model's memory is
    only taken while speaking and stopping is a kill. While it runs the engine holds itself
    ("speech", plus --hold-tail after), so its own voice can never wake it, and listens for
    the owner talking over it (barge-in, below)."""

    def __init__(self, engine):
        self.e = engine
        self.lock = threading.Lock()
        self.queue = []
        self.proc = None
        self.text = ""
        self.waiting = 0  # replies being waited for
        self.worker = None
        self.sproc = None    # this turn's conversation voice (talkback.py serve)
        self.sturn = None
        self.shold = False   # it has started speaking (holds "speech")
        self.reset_listener()

    # ---- feeding ----
    def await_reply(self, text, why):
        emit(event="awaiting", why=why)
        with self.lock:
            self.waiting += 1

        def wait():
            try:
                reply = self.e.deliver.await_reply(text, self.e.args.reply_timeout,
                                                   stop=lambda: not self.e.running)
                if reply is None:
                    emit(event="notice", log="talk-back: no reply to read")
                elif self.e.talkback != "off":
                    self.submit(reply, why)
            finally:
                with self.lock:
                    self.waiting -= 1
        threading.Thread(target=wait, daemon=True).start()

    def submit(self, reply, why, summarize=True):
        say = talkback.spoken_summary(reply) if summarize else reply.strip()
        if not say:
            emit(event="notice", log="talk-back: reply had nothing speakable")
            return
        with self.lock:
            self.queue.append((time.time(), why, say))
            del self.queue[:-3]
            if not (self.worker and self.worker.is_alive()):
                self.worker = threading.Thread(target=self.work, daemon=True)
                self.worker.start()

    def drain(self, timeout):
        end = time.time() + timeout
        while time.time() < end and (self.waiting or self.queue or self.proc or
                                     (self.worker and self.worker.is_alive())):
            time.sleep(0.2)

    # ---- conversation voice: one warm process per turn, text streamed in ----
    def streaming(self):
        return self.sproc is not None

    def stream_open(self, turn):
        """Start this turn's voice at the wake word: Kokoro loads while the owner is talking."""
        if self.e.args.no_voice:
            return
        self.stream_cancel(self.sturn) if self.sturn else None
        cmd = [sys.executable, str(Path(__file__).with_name("talkback.py")), "serve", "--sid", str(self.e.voice)]
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 text=True, start_new_session=True)
        except Exception as ex:
            emit(event="error", error=f"talk-back voice failed: {ex}")
            return
        with self.lock:
            self.sproc, self.sturn, self.shold = p, turn, False
        threading.Thread(target=self._stream_reader, args=(p, turn), daemon=True).start()
        # an abandoned turn never keeps a voice loaded
        guard = threading.Timer(150, lambda: p.poll() is None and self.sproc is p and not self.shold
                                and self.stream_cancel(turn))
        guard.daemon = True
        guard.start()

    def _write(self, p, line):
        try:
            p.stdin.write(line + "\n")
            p.stdin.flush()
        except (OSError, ValueError):
            pass

    def stream_text(self, turn, text):
        p = self.sproc
        if not p or turn != self.sturn or not text.strip():
            return  # late text from a cancelled or replaced turn
        if not self.shold:
            self.reset_listener("")
            self.e.hold("speech")
            self.shold = True
            self.held_by = p  # the process holding "speech": its end releases it, even once replaced
            self.proc = p
            self.t_speak = time.time()
            emit(event="speaking", why="conversation", turn=turn, text=text, voice=self.e.voice)
        self.text += " " + text
        self.spoken_words |= set(re.findall(r"[a-z]+", text.lower()))
        self._write(p, json.dumps({"text": text}))

    def stream_hint(self, turn, words):
        """Words the reply will likely use (the owner's own): learned before any text arrives."""
        if self.sproc and turn == self.sturn and words.strip():
            self._write(self.sproc, json.dumps({"words": words}))

    def stream_end(self, turn):
        if self.sproc and turn == self.sturn:
            self._write(self.sproc, json.dumps({"end": True}))

    def stream_cancel(self, turn):
        p = self.sproc
        if not p or turn != self.sturn:
            return
        if self.shold:
            self.stop("cancelled", cue=False)
        else:
            p.terminate()

    def _stream_reader(self, p, turn):
        first, stats = None, {}
        try:
            for line in p.stdout:
                if not line.startswith("{"):
                    continue
                ev = json.loads(line)
                kind = ev.get("event")
                if kind == "ready":
                    emit(event="voice-ready", turn=turn, took=ev.get("took"))
                elif kind == "rebuild":
                    log(f"voice learned {ev.get('new')} words ({ev.get('why')}) in {ev.get('took')}s")
                elif kind == "sentence":
                    lead = float(ev.get("lead") or 0)
                    self.add_sched(time.time() + lead, ev.get("env"), ev.get("bands"))
                    if first is None:
                        first = time.time() + lead
                        emit(event="first-audio", turn=turn, at=round(first, 3))
                    emit(event="sentence", turn=turn, i=ev["i"], dur=ev.get("dur"))
                elif kind == "spoken":
                    stats = ev
            p.wait()
        except Exception as ex:
            emit(event="error", error=f"talk-back voice failed: {ex}")
        finally:
            with self.lock:
                mine = self.sproc is p
                if mine:
                    self.sproc, self.sturn = None, None
            if self.proc is p:
                self.proc = None
            # A floor take opens the next turn's voice before this one has exited: this one still
            # releases the hold it took and says why it stopped, or wake would stay held.
            spoke = getattr(self, "held_by", None) is p
            if spoke:
                self.held_by = None
                if mine:
                    self.shold = False
                self.e.release("speech")
                took = round(time.time() - getattr(self, "t_speak", time.time()), 1)
                if self.stopped_by:
                    emit(event="speech-stopped", turn=turn, by=self.stopped_by, after=took)
                else:
                    emit(event="spoken", turn=turn, took=took, barge_ins=self.barge_ins,
                         underruns=stats.get("underruns"), max_gap=stats.get("max_gap"))
            if mine:
                emit(event="voice-done", turn=turn)
                if self.e.followup_pending:
                    self.e.open_followup(self.e.followup_pending)

    # ---- speaking ----
    def work(self):
        while True:
            with self.lock:
                if not self.queue:
                    return
                t, why, say = self.queue.pop(0)
            # Wait for a free moment (the owner may be mid-message or dictating), but a reply
            # read out ten minutes late is just noise.
            while not self.e.free() and time.time() - t < 600:
                time.sleep(0.3)
            if time.time() - t >= 600 or self.e.talkback == "off":
                emit(event="notice", log="talk-back: dropped a stale reply")
                continue
            self.speak(say, why)

    def speak(self, say, why):
        e = self.e
        self.reset_listener(say)
        e.hold("speech")
        emit(event="speaking", why=why, text=say, voice=e.voice)
        cmd = [sys.executable, str(Path(__file__).with_name("talkback.py")), "speak", "--control", "--sid", str(e.voice)]
        out_dir = os.environ.get("PUSHKIN_SPEAK_OUT")
        if out_dir:
            cmd += ["--out", out_dir]
        t0 = time.time()
        try:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                         text=True, start_new_session=True)
            self.proc.stdin.write(json.dumps(say) + "\n")
            self.proc.stdin.flush()
            for line in self.proc.stdout:
                if line.startswith("{"):
                    ev = json.loads(line)
                    if ev.get("event") == "sentence":
                        # heard `lead` (the output stream's latency) after this line
                        self.add_sched(time.time() + float(ev.get("lead") or 0), ev.get("env"), ev.get("bands"))
                        emit(event="sentence", i=ev["i"], at=ev.get("at"), dur=ev.get("dur"))
            self.proc.wait()
        except Exception as ex:
            emit(event="error", error=f"talk-back voice failed: {ex}")
        finally:
            self.proc = None
            e.release("speech")
        if self.stopped_by:
            emit(event="speech-stopped", by=self.stopped_by, after=round(time.time() - t0, 1))
        else:
            emit(event="spoken", took=round(time.time() - t0, 1), barge_ins=self.barge_ins)

    def control(self, cmd):
        """pause / resume / stop the voice: its player outputs silence while paused (freezing the
        process instead makes some outputs, BlackHole among them, loop their last buffer)."""
        p = self.proc
        if p:
            try:
                p.stdin.write(cmd + "\n")
                p.stdin.flush()
            except (OSError, ValueError):
                pass

    def stop(self, why, cue=True):
        if not self.proc:
            return
        self.stopped_by = self.stopped_by or why  # the first reason ("... (floor)"), not a later cancel
        p = self.proc
        self.control("stop")  # silence at once
        threading.Timer(0.5, lambda: p.poll() is None and p.terminate()).start()
        with self.lock:
            self.queue.clear()
        if cue:
            self.e.cues.play("cancel")

    # ---- barge-in: the owner talking over the voice ----
    # A recognizer cannot pick "stop" out of the voice's own echo (tried: it either misses it or
    # stops itself). Instead: the voice's loudness is known frame by frame, so mic energy well
    # above what the echo can explain is the owner (or a loud room). Then the voice pauses at
    # once, the audio from just before that moment, now free of the voice, goes to whisper, and
    # a stop word stops it for good; anything else and it carries on where it paused.
    STOP_RE = re.compile(r"\b(?:stop\w*|quiet|sh+|shush|hush|enough|silence|cancel|" + PUSHKIN_WORD[3:-1] +
                         r"|kuskin|pushkin)\b", re.I)
    NEAR_STOP_RE = re.compile(r"st[aou](?:p|ck|lk|k|b|pped)s?|top|talk|shhh*|quite|enuff", re.I)
    # Tuned in tests/talkback_test.py part 4: zero false pauses on the voice's own echo (including
    # speaker EQ coloring and BlackHole/VolKnob latency), "stop" caught when said 6 dB or more
    # over the echo.
    BARGE_CHUNKS = 2      # 200 ms of sustained excess energy (rejects single-syllable echo spikes)
    ECHO_MARGIN = 1.20    # mic this many times louder than the calibrated 90th-pct echo envelope
    BAND_MARGIN = 2.5     # mid/high-band excess (e.g. "Stop"/"Shh" over a low vowel), when m > pred
    GAIN_PCT = 90         # upper-envelope echo gain percentile (same scale as predicted())
    LAG_MAX = 0.80        # max playback + virtual-audio + room latency to search, seconds
    CHECK_MAX = 1.8       # seconds of audio after the pause that whisper reads at most
    CHECK_QUIET = 0.7     # or until this much quiet once the owner stopped talking

    def reset_listener(self, say=""):
        if not hasattr(self, "barge_lock"):
            self.barge_lock = threading.Lock()
        with self.barge_lock:
            self.stopped_by, self.text = None, say
            self.taken = None                 # the owner's audio once they took the floor, until the engine takes it
            self.spoken_words = set(re.findall(r"[a-z]+", say.lower()))
            self.sched = []                   # (wall time playback starts, env, bands_or_None)
            self.ratios = deque(maxlen=80)    # mic / active voice loudness: broadband echo gain
            self.band_ratios = [deque(maxlen=80) for _ in range(len(talkback.BANDS))]
            self.floor = deque(maxlen=80)     # mic loudness while the voice is silent
            self.pre = deque(maxlen=4)
            self.excess = 0
            self.check = None
            self.cooldown = 0.0
            self.barge_ins = 0
            self.now = 0.0
            self.hist = deque(maxlen=60)      # (t, m, mb) for latency + clean gain recompute
            self.frames = 0
            self.lag = getattr(self, "last_lag", 0.15)
            self.lag_locked = False
            self.echo_boost = 1.0

    def add_sched(self, start, env, bands=None):
        arr_env = np.asarray(env or [], dtype=np.float32)
        arr_bands = np.asarray(bands, dtype=np.float32) if bands else None
        with self.barge_lock:
            self.sched.append((start, arr_env, arr_bands))
            self.sched = self.sched[-16:]

    def ref_frame(self, t):
        """The voice's loudness at playback time t (0 between and after sentences)."""
        for item in reversed(self.sched):
            start, env = item[0], item[1]
            i = int((t - start) / 0.1)
            if 0 <= i < len(env):
                return float(env[i])
        return 0.0

    def ref_bands_frame(self, t):
        """3-band voice loudness at playback time t, or None if bands were not sent."""
        for item in reversed(self.sched):
            if len(item) < 3 or item[2] is None:
                continue
            start, bands = item[0], item[2]
            i = int((t - start) / 0.1)
            if 0 <= i < len(bands):
                return bands[i]
        return None

    def predicted(self, t, lag=None):
        """Loudness the echo can have in the chunk captured over [t - 0.1, t]: the voice played
        `lag` earlier, smeared by about 200 ms of room."""
        c = t - 0.05 - (self.lag if lag is None else lag)
        return max(self.ref_frame(c + d) for d in (-0.2, -0.1, 0.0, 0.1))

    def predicted_bands(self, t, lag=None):
        """Per-band max reference loudness over the same smear window, or None if unavailable."""
        c = t - 0.05 - (self.lag if lag is None else lag)
        out = None
        for d in (-0.2, -0.1, 0.0, 0.1):
            b = self.ref_bands_frame(c + d)
            if b is not None:
                out = b.copy() if out is None else np.maximum(out, b)
        return out

    def active_ref(self, t, lag):
        """Tight-window reference loudness for gain calibration (no trailing-silence dilution)."""
        c = t - 0.05 - lag
        return max(self.ref_frame(c), self.ref_frame(c - 0.1))

    def active_bands(self, t, lag):
        c = t - 0.05 - lag
        b0, b1 = self.ref_bands_frame(c), self.ref_bands_frame(c - 0.1)
        if b0 is None and b1 is None:
            return None
        if b0 is None:
            return b1
        if b1 is None:
            return b0
        return np.maximum(b0, b1)

    def _record_echo_sample(self, t, m, mb):
        """Record echo gain ratios only while the voice is actively speaking at `t - lag`,
        normalized against the exact same `predicted()` scale used at detection time."""
        r_act = self.active_ref(t, self.lag)
        if r_act <= 0.04:
            return
        p = self.predicted(t)
        if p > 0.03:
            self.ratios.append(m / p)
        rb_act = self.active_bands(t, self.lag)
        pb = self.predicted_bands(t)
        if rb_act is not None and pb is not None and mb is not None:
            for k in range(len(self.band_ratios)):
                if rb_act[k] > 0.008 and pb[k] > 0.008:
                    self.band_ratios[k].append(mb[k] / float(pb[k]))

    def _recompute_ratios(self):
        """Re-derive echo gain ratios from recent history at the current lag so pre-lag samples
        never poison the gain estimate."""
        self.ratios.clear()
        for br in self.band_ratios:
            br.clear()
        for th, mh, mbh in self.hist:
            self._record_echo_sample(th, mh, mbh)

    def update_lag(self):
        """Playback plus capture latency, from how the mic's loudness follows the voice's."""
        h = list(self.hist)
        lm = np.log(np.array([m for _, m, _ in h]) + 1e-4)
        if lm.std() < 1e-6:
            return
        best, best_c = self.lag, -2.0
        for lag in np.arange(0.0, self.LAG_MAX + 0.01, 0.05):
            r = np.array([self.ref_frame(t - 0.05 - lag) for t, _, _ in h])
            if (r > 0.02).sum() < 7:
                continue
            lr = np.log(r + 1e-4)
            if lr.std() < 1e-6:
                continue
            c = float(np.corrcoef(lm, lr)[0, 1])
            if c > best_c + 0.02:
                best, best_c = float(round(lag, 2)), c
        if best_c > 0.50:
            changed = abs(best - self.lag) >= 0.04 or not self.lag_locked
            self.lag = best
            self.last_lag = best
            self.lag_locked = True
            if changed:
                self._recompute_ratios()

    def _pred_echo(self, t):
        """Calibrated echo RMS bound at time t (combining broadband and 3-band models)."""
        echo = self.predicted(t)
        gain = float(np.percentile(self.ratios, self.GAIN_PCT)) if self.ratios else 0.0
        pred = gain * echo
        pb = self.predicted_bands(t)
        pred_bands = None
        if pb is not None:
            pred_bands = []
            for k, br in enumerate(self.band_ratios):
                gk = float(np.percentile(br, self.GAIN_PCT)) if len(br) >= 3 else gain
                pred_bands.append(gk * float(pb[k]) * self.echo_boost)
            pred_3b = float(np.sqrt(sum(v * v for v in pred_bands)))
            pred = max(pred * self.echo_boost, pred_3b)
        else:
            pred = pred * self.echo_boost
        return echo, pred, pred_bands

    def listen(self, t, chunk):
        x = chunk.astype(np.float32) / 32768
        m = float(np.sqrt(np.mean(x * x))) + 1e-6
        mb = talkback.band_rms(x, RATE)
        pcm_to_check = None
        with self.barge_lock:
            self.now = t
            if self.taken is not None:
                self.taken.append(chunk)  # the owner's turn goes on while the engine picks it up
                return
            if self.check is not None:
                pcm_to_check = self.collect(t, chunk, m)
            else:
                self._listen_locked(t, chunk, m, mb)
        if pcm_to_check is not None:
            self.run_check(pcm_to_check)

    def _listen_locked(self, t, chunk, m, mb):
        self.pre.append(chunk)
        if not self.sched:
            # Playback has not started yet (model rendering or cue tail): only learn room floor.
            self.floor.append(m)
            return
        if t < self.cooldown:
            self.excess = 0
            return
        # Wide-lag check tells whether the voice could possibly be in the room right now.
        any_echo = max(self.ref_frame(t - 0.05 - d) for d in np.arange(0.0, self.LAG_MAX + 0.16, 0.1))
        floor = float(np.median(self.floor)) if self.floor else 0.001
        first_start = self.sched[0][0]
        elapsed = t - first_start
        heard_room = any(mh > 0.008 for _, mh, _ in self.hist)
        # Wait until lag + all echo bands calibrate (up to 1.5 s if speakers are audible in the
        # room, or 0.8 s if the mic hears only noise floor, i.e. headphones).
        min_rat = 10 if heard_room else 6
        warming = (len(self.ratios) < min_rat) or (not self.lag_locked and elapsed < (1.5 if heard_room else 0.8))
        if warming:
            # Echo gain / latency not calibrated yet: only trigger if the voice is silent
            # across every possible lag (headphones or a pause between sentences).
            loud = any_echo < 0.003 and m > 4 * floor and m > 0.02
            pred = 0.0
        else:
            _, pred, pred_bands = self._pred_echo(t)
            loud = m > self.ECHO_MARGIN * pred + 4 * floor and m > 0.012
            if not loud and pred_bands is not None and mb is not None and m > pred and m > 0.012:
                # A spectrally distinct interruption ("Stop" in mid band, "Shh" in high band)
                # stands out cleanly above Pushkin's echo in that band when total level > pred.
                loud = any(len(self.band_ratios[k]) >= 5
                           and mb[k] > self.BAND_MARGIN * pred_bands[k] + 4 * floor and mb[k] > 0.012
                           for k in range(1, len(pred_bands)))
        # Only feed echo-model calibration from non-excess frames so the owner's own first 100 ms
        # frame never inflates `gain` and masks the second frame.
        if not loud and self.excess == 0:
            self.hist.append((t, m, mb))
            self.frames += 1
            if len(self.hist) >= 10 and (not self.lag_locked or self.frames % 5 == 0):
                self.update_lag()
            self._record_echo_sample(t, m, mb)
            if (self.predicted(t) if self.lag_locked else any_echo) < 0.003:
                self.floor.append(m)
        self.excess = self.excess + 1 if loud else 0
        if self.excess >= self.BARGE_CHUNKS:
            self.excess = 0
            self.barge_ins += 1
            self.control("pause")
            trig_ratio = m / max(pred / max(self.echo_boost, 1e-6), 1e-6) if pred > 4 * floor else 0.0
            self.check = {"t": t, "chunks": list(self.pre)[-3:], "quiet": 0, "spoke": True,
                          "quiet_level": max(6 * floor, 0.008),
                          "had_echo": pred > 4 * floor,
                          "trig_ratio": trig_ratio}
            emit(event="barge-in", level=round(m, 4), echo=round(pred, 4), lag=round(self.lag, 2))

    def collect(self, t, chunk, m):
        c = self.check
        if c.get("done"):
            c.setdefault("after", []).append(chunk)  # kept while whisper decides: may be the owner's turn
            return None
        c["chunks"].append(chunk)
        c["quiet"] = c["quiet"] + 1 if m < c["quiet_level"] else 0
        after = t - c["t"]
        if after >= self.CHECK_MAX or (after >= 0.5 and c["quiet"] * CHUNK / RATE >= self.CHECK_QUIET):
            c["done"] = True
            return np.concatenate(c["chunks"])
        return None

    def run_check(self, pcm):
        threading.Thread(target=self.decide, args=(pcm,), daemon=True).start()

    def decide(self, pcm):
        try:
            heard = self.e.whisper.transcribe(pcm, languages=("en",)).replace("\n", " ").strip()
        except Exception as ex:
            heard = ""
            log(f"talk-back: barge-in check failed: {ex}")
        # A stop word the voice itself just said may be its own echo in the clip: not counted.
        hits = [w for w in self.STOP_RE.findall(heard.lower()) if w not in self.spoken_words]
        # A lone word over the echo is often misheard ("Stalk."): close enough counts when short.
        words = re.findall(r"[a-z']+", heard.lower())
        if not hits and 0 < len(words) <= 2 and any(self.NEAR_STOP_RE.fullmatch(w) and w not in self.spoken_words
                                                    for w in words):
            hits = words
        if hits:
            self.stop(f"heard \"{heard}\"")
            with self.barge_lock:
                self.check = None
        elif self.takes_floor(heard):
            # Not a stop word, not "yeah" or "mm-hmm", not its own echo: the owner has something to
            # say. The voice stops (no cue) and what they say, from its first word, is the next turn.
            with self.barge_lock:
                c, self.check = self.check, None
                self.taken = (c["chunks"] + c.get("after", [])) if c else []
            emit(event="barge-in-floor", heard=heard)
            self.stop(f"heard \"{heard}\" (floor)", cue=False)
        else:
            self.resume(heard)

    # Talking over the voice without taking the floor: it carries on.
    BACKCHANNEL_RE = re.compile(
        r"\b(?:yeah|yes|yep|yup|ok|okay|right|m+|mhm|mm-hmm|m-hm|hmm+|uh[- ]?huh|sure|cool|nice|great|good|"
        r"got it|i see|i know|makes sense|of course|fair enough|interesting|alright|all right|thanks|thank you|"
        r"wow|oh|ah|ha+|true|exactly|indeed|perfect|awesome|go on|uh|um|so)\b", re.I)
    FLOOR_RE = re.compile(r"\b" + FLOOR_WORDS + r"\b", re.I)

    def takes_floor(self, heard):
        """Conversation mode with the smart end of turn only (word mode keeps the old pause-and-resume).
        True for a floor word the voice did not just say itself ("wait", "no", "actually"), or two or
        more words that are neither backchannel nor the voice's own."""
        e = self.e
        if getattr(e, "mode", None) != "converse" or not hasattr(e, "turn_end_mode") or e.turn_end_mode() != "smart":
            return False
        t = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", heard.lower().replace("\u2019", "'"))
        if any(w not in self.spoken_words for w in self.FLOOR_RE.findall(t) if " " not in w) or \
                any(w in t and w not in self.text.lower() for w in self.FLOOR_RE.findall(t) if " " in w):
            return True
        rest = self.BACKCHANNEL_RE.sub(" ", t)
        novel = [w for w in re.findall(r"[a-z']+", rest) if w not in self.spoken_words]
        return len(novel) >= 2

    def take_floor(self):
        """The owner's audio since they took the floor (and the voice is stopping), once, else None."""
        if self.taken is None:
            return None
        with self.barge_lock:
            f, self.taken = self.taken, None
        return f

    def resume(self, heard, quick=False):
        with self.barge_lock:
            self._resume_locked(heard, quick=quick)

    def _resume_locked(self, heard, quick=False):
        c = self.check
        if c is None:
            return
        emit(event="barge-in-resumed", heard=heard, quick=quick)
        # If a false barge-in happened on our own speaker echo (quick silence, empty transcript,
        # or words matching what Pushkin was speaking), adapt echo_boost upward so the same reply
        # cannot get stuck pausing over and over.
        heard_words = {w for w in re.findall(r"[a-z]+", heard.lower()) if len(w) >= 3}
        echo_like = quick or not heard_words or bool(heard_words & self.spoken_words) or c.get("trig_ratio", 0.0) < 2.2
        if c.get("had_echo") and echo_like:
            self.echo_boost = min(3.0, max(self.echo_boost * 1.25, c.get("trig_ratio", 1.0) * 1.15))
        # the voice lost the paused time: its loudness schedule moves on by as much
        paused = self.now - c["t"]
        self.sched = [(item[0] + paused,) + item[1:] for item in self.sched]
        self.hist.clear()
        self.cooldown = self.now + 1.2
        self.check = None
        self.control("resume")

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--device", default=os.environ.get("PUSHKIN_DEVICE") or None, help="input device name")
    ap.add_argument("--file", type=Path, help="16 kHz mono WAV to run instead of the mic")
    ap.add_argument("--inbox", type=Path, default=os.environ.get("PUSHKIN_TEST_INBOX") or None,
                    help="test: read WAVs dropped in this folder instead of the mic (silent, no device)")
    ap.add_argument("--tts-sink", type=Path, default=os.environ.get("PUSHKIN_TTS_SINK") or None,
                    help="test: write every reply and cue to files in this folder, never to a speaker")
    ap.add_argument("--realtime", action="store_true", help="feed --file at real speed")
    ap.add_argument("--file-pad", type=float, help="seconds of silence after --file (default: enough for the "
                    "long-silence close)")
    ap.add_argument("--dry-run", help="append deliveries to this JSONL file instead of the door thread")
    ap.add_argument("--no-cues", action="store_true")
    ap.add_argument("--cue-device", default=os.environ.get("PUSHKIN_CUE_DEVICE") or None,
                    help="output device for cues (default: system output, or speakers if that is virtual)")
    ap.add_argument("--wake-on", choices=["partial", "final"], default="partial")
    ap.add_argument("--partial-hits", type=int, default=2)
    ap.add_argument("--conf", type=float, default=0.0, help="min Vosk word confidence on final results")
    ap.add_argument("--preroll", type=float, default=2.5, help="seconds kept before the wake")
    ap.add_argument("--silence", type=float, default=8.0,
                    help="send without the end word after this much silence")
    ap.add_argument("--nudge", type=float, default=5.0, help="soft 'still recording' tick every this much silence")
    ap.add_argument("--auto-send", action=argparse.BooleanOptionalAction,
                    default=os.environ.get("PUSHKIN_AUTO_SEND") == "1",
                    help="end on --silence of quiet (default off: only the end word or --long-silence)")
    ap.add_argument("--tail-check", type=float, default=1.5,
                    help="seconds of quiet before whisper checks the tail for an end word or discard phrase")
    ap.add_argument("--tail-window", type=float, default=5.0, help="seconds of speech the tail check reads")
    ap.add_argument("--long-silence", type=float, default=120.0,
                    help="auto-send off: close after this much quiet")
    ap.add_argument("--closing-warn", type=float, default=10.0,
                    help="auto-send off: 'closing' cue this long before --long-silence")
    ap.add_argument("--no-speech", type=float, default=6.0, help="cancel if nothing said after wake")
    ap.add_argument("--mode", choices=["converse", "door"],
                    default="converse" if os.environ.get("PUSHKIN_MODE") == "converse" else "door",
                    help="converse: short turns go to the host (Yap) to answer; door: every message to the door")
    ap.add_argument("--endpoint", type=float, default=0.7, help="converse: seconds of quiet that end a turn")
    ap.add_argument("--spec-after", type=float, default=0.6,
                    help="conversation: seconds of pause before whisper starts early")
    ap.add_argument("--live-step", type=float, default=0.8,
                    help="conversation: seconds of new audio between live whisper partials")
    ap.add_argument("--converse-cap", type=float, default=180.0,
                    help="conversation: a turn this long is discarded, never sent")
    ap.add_argument("--max-len", type=float, default=600.0, help="hard cap on one message, seconds")
    ap.add_argument("--turn-end", choices=TURN_END_MODES, default=os.environ.get("PUSHKIN_TURN_END") or None,
                    help="conversation: smart (a finished thought plus a pause ends a turn) or word (only 'over' "
                         "or the key, the old way). Default: config.json turn_end, else smart")
    ap.add_argument("--turn-fast", type=float, default=TURN_POLICY["fast"],
                    help="smart: seconds of pause after which a sure Smart Turn (>= --turn-hi) ends the turn")
    ap.add_argument("--turn-hi", type=float, default=TURN_POLICY["hi"])
    ap.add_argument("--turn-slow", type=float, default=TURN_POLICY["slow"],
                    help="smart: seconds of pause after which a likely one (>= --turn-lo) does")
    ap.add_argument("--turn-lo", type=float, default=TURN_POLICY["lo"])
    ap.add_argument("--turn-cap", type=float, default=TURN_POLICY["cap"],
                    help="smart: any pause this long ends the turn (0: never, only the key)")
    ap.add_argument("--continue-window", type=float, default=TURN_POLICY["continue"],
                    help="smart: speech this soon after an auto-ended turn continues it")
    ap.add_argument("--no-voice", action="store_true", help="test: never start the conversation voice")
    ap.add_argument("--vosk-model", type=Path, default=VOSK_MODEL)
    ap.add_argument("--verify-model", type=Path, default=VERIFY_MODEL)
    ap.add_argument("--no-verify", dest="verify", action="store_false")
    ap.add_argument("--verify-conf", type=float, default=0.5)
    ap.add_argument("--mic-stall", type=float, default=3.0,
                    help="reopen the microphone after this long with no audio callbacks at all")
    ap.add_argument("--speech-tail", type=float, default=0.35,
                    help="seconds of input dropped after Pushkin's own voice ends (room echo)")
    ap.add_argument("--hold-tail", type=float, default=float(os.environ.get("PUSHKIN_HOLD_TAIL", "1.0")),
                    help="seconds after a hold ends that audio is still ignored")
    ap.add_argument("--hold", action="append", metavar="START-END",
                    help="file mode: treat file seconds START-END as held (dictation), repeatable")
    ap.add_argument("--talkback", choices=talkback.MODES,
                    default=os.environ.get("PUSHKIN_TALKBACK") if os.environ.get("PUSHKIN_TALKBACK") in talkback.MODES
                    else "questions", help="read replies aloud: off, questions (default; and when asked), all")
    ap.add_argument("--voice", type=int, default=int(os.environ.get("PUSHKIN_VOICE") or talkback.DEFAULT_VOICE),
                    help="Kokoro speaker id (see talkback.VOICES)")
    ap.add_argument("--reply-timeout", type=float, default=1800.0, help="seconds to wait for the door's reply")
    ap.add_argument("--confirm-timeout", type=float, default=900.0,
                    help="seconds to watch the door thread for a sent message before calling it missing")
    ap.add_argument("--t3-bin", help="t3 CLI to use (tests point this at a fake)")
    ap.add_argument("--spool", type=Path, default=SUPPORT / "speak.jsonl",
                    help="bin/pushkin-say writes items to read aloud here")
    args = ap.parse_args()
    if args.tts_sink:
        args.tts_sink.mkdir(parents=True, exist_ok=True)
        os.environ["PUSHKIN_TTS_SINK"] = str(args.tts_sink)  # the voice processes inherit it
    if args.t3_bin:
        global T3_BIN
        T3_BIN = args.t3_bin
    # A server left by a killed engine would hold the port and ~750 MB forever. Never Yap's.
    if not WHISPER_EXTERNAL:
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
