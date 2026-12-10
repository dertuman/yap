#!/usr/bin/env python3
"""Talk-back: which replies Pushkin reads aloud, the short version it reads, and the voice.

Pushkin speaks only when the owner's voice message was a question or asked for it ("tell me",
"read it", "say it"), or for an urgent item put in the spool by `bin/pushkin-say --urgent`. Never
for routine acks or worker results. Modes: off, questions (default), all.

The spoken version is the first 1 to 3 sentences of the reply, with markdown, code, links, paths,
ids and hashes taken out. The voice is Kokoro (82M, on device), played on the default output so the
system volume, mute and the owner's routing apply as to any sound. Two engines run it:
  kokoro-mlx   (default) full-precision Kokoro on the Apple GPU through mlx-audio, misaki G2P, the
               names in names.py inline and lexicon-pushkin.sqlite for words misaki lacks. A whole
               sentence renders in 0.15 to 0.3 s, so replies are read in whole sentences.
  kokoro-int8  the earlier voice: int8 Kokoro on the CPU through sherpa-onnx, about half real time,
               so replies are cut at commas to start fast (int8 is what made it sound slurred).
The engine comes from PUSHKIN_TTS, else "tts" in the runtime's config.json, else kokoro-mlx; if
kokoro-mlx cannot load, the voice falls back to kokoro-int8 by itself.

  talkback.py speak [--sid 3] [--speed 1.0] [--out DIR] < text     speak (or write WAVs to DIR)
  talkback.py speak --control                                      as the engine runs it (see read_control)
  talkback.py serve [--sid 3]                                      conversation: warm, text streamed in (see serve)
  talkback.py summary < reply                                      print the spoken version
  talkback.py wants "<message>"                                    question / asked / -
  talkback.py engine [kokoro-mlx|kokoro-int8]                      show or set the voice engine
Speak prints JSON lines: {"event": "sentence", "i": n, "text": ...} then {"event": "spoken"}.
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KOKORO = ROOT / ".models/kokoro-int8-multi-lang-v1_0"
KOKORO_MLX = ROOT / ".models/kokoro-82m-mlx-bf16"
LEXICON_DB = KOKORO / "lexicon-pushkin.sqlite"
CONFIG = ROOT / "config.json"
ENGINES = ("kokoro-mlx", "kokoro-int8")
DEFAULT_ENGINE = "kokoro-mlx"
MODES = ("off", "questions", "all")
# Kokoro v1.0 speakers offered in Yap's menu (sid, name). Heart is the model's best-rated voice.
VOICES = [(3, "Heart"), (2, "Bella"), (16, "Michael"), (14, "Fenrir"), (21, "Emma (British)"), (26, "George (British)")]
DEFAULT_VOICE = 3
# Kokoro v1.0's English voices in speaker-id order (the sid both engines and Yap's menu use).
VOICE_NAMES = ("af_alloy af_aoede af_bella af_heart af_jessica af_kore af_nicole af_nova af_river af_sarah af_sky "
               "am_adam am_echo am_eric am_fenrir am_liam am_michael am_onyx am_puck am_santa bf_alice bf_emma "
               "bf_isabella bf_lily bm_daniel bm_fable bm_george bm_lewis").split()


def engine_name():
    name = os.environ.get("PUSHKIN_TTS")
    if not name:
        try:
            name = json.loads(CONFIG.read_text()).get("tts")
        except (OSError, ValueError):
            name = None
    return name if name in ENGINES else DEFAULT_ENGINE


def set_engine(name):
    try:
        cfg = json.loads(CONFIG.read_text())
    except (OSError, ValueError):
        cfg = {}
    cfg["tts"] = name
    CONFIG.write_text(json.dumps(cfg) + "\n")

# ---------------------------------------------------------------- when to speak
ASKED_RE = re.compile(
    r"\b(?:tell me|let me know|read (?:it|that|this|them|me|out|back)|say (?:it|that)|"
    r"(?:say|answer|reply|read)(?: it| that)? (?:out loud|aloud)|talk back|speak (?:it|up)|"
    r"(?:can|could|would) you (?:tell|read|say)|what do you think)\b", re.I)
WH = r"(?:what|what's|whats|why|how|how's|when|where|where's|who|who's|which|whose|whom)"
AUX = r"(?:is|are|was|were|do|does|did|have|has|had|can|could|will|would|should|shall|may|might|am|isn't|aren't|" \
      r"didn't|doesn't|don't|wasn't|haven't|hasn't|won't|wouldn't|shouldn't|can't|couldn't)"
LEAD_RE = re.compile(r"^(?:(?:pushkin|hey|ok|okay|so|and|also|oh|right|quick question|one question)[,.!]?\s+)+", re.I)
WH_START_RE = re.compile(rf"^{WH}\b", re.I)
AUX_START_RE = re.compile(rf"^{AUX}\s+(?:it|there|the|this|that|these|those|we|they|he|she|i|my|our|any|anything|"
                          rf"everything|anyone|someone|something|all|you)\b", re.I)
# "Could you make the button blue" is a request, not a question, unless it asks to find something out.
REQUEST_RE = re.compile(r"^(?:can|could|would|will) you (?:please )?(\w+)", re.I)
FIND_OUT = {"check", "see", "find", "look", "tell", "confirm", "verify", "explain", "remind", "say", "read",
            "summarise", "summarize", "recap", "think", "know", "remember", "guess"}
EMBEDDED_RE = re.compile(rf"\b(?:i wonder|i'm wondering|do you know|any idea|wondering) (?:if|whether|{WH})\b", re.I)



class FileSink:
    """Stands in for sd.OutputStream when PUSHKIN_TTS_SINK is set: pulls the same callback at real
    speed (so timing and barge-in behave as live) and writes the reply to a WAV, never a speaker."""
    latency = 0.02

    def __init__(self, rate, callback, folder):
        import threading
        self.rate, self.callback, self.frames, self.run = rate, callback, [], True
        self.path = Path(folder) / f"reply-{time.time():.3f}.wav"
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def start(self):
        self.thread.start()

    def _loop(self):
        import numpy as np
        n, step, nxt = 480, 480 / self.rate, time.time()
        while self.run:
            out = np.zeros((n, 1), dtype=np.float32)
            self.callback(out, n, None, None)
            self.frames.append(out[:, 0].copy())
            nxt += step
            time.sleep(max(0.0, nxt - time.time()))

    def close(self):
        import numpy as np, wave
        self.run = False
        self.thread.join(1)
        a = np.concatenate(self.frames) if self.frames else np.zeros(1, dtype=np.float32)
        nz = np.flatnonzero(np.abs(a) > 1e-4)
        a = a[: nz[-1] + 1] if len(nz) else a[:1]
        with wave.open(str(self.path), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(self.rate)
            w.writeframes((np.clip(a, -1, 1) * 32767).astype(np.int16).tobytes())


def output_stream(rate, callback):
    sink = os.environ.get("PUSHKIN_TTS_SINK")
    if sink:
        return FileSink(rate, callback, sink)
    import sounddevice as sd
    return sd.OutputStream(samplerate=rate, channels=1, dtype="float32", callback=callback)

def wants_reply(text):
    """'asked', 'question' or None for the owner's (cleaned) voice message."""
    t = text.strip()
    if ASKED_RE.search(t):
        return "asked"
    sentences = [LEAD_RE.sub("", s.strip()) for s in re.split(r"(?<=[.!?])\s+", t) if s.strip()]
    for s in sentences:
        m = REQUEST_RE.match(s)
        if m:
            if m.group(1).lower() in FIND_OUT:
                return "question"
            continue  # a polite request, whatever its punctuation
        if s.endswith("?") or WH_START_RE.match(s) or AUX_START_RE.match(s) or EMBEDDED_RE.search(s):
            return "question"
    return None


# ---------------------------------------------------------------- what to say
CODE_BLOCK_RE = re.compile(r"```.*?(?:```|$)", re.S)
LINK_RE = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
URL_RE = re.compile(r"(?:https?|t3-thread|file|ftp)://\S+|\bwww\.\S+|\blocalhost:\d+\S*", re.I)
PATH_RE = re.compile(r"(?:~|\.{1,2})?/[\w.@%+-]+(?:/[\w.@%+-]*)+/?(?::\d+)?|\b[\w.-]+/[\w./-]+|\b[\w-]+\.(?:py|ts|tsx|js|jsx|"
                     r"swift|md|json|sh|txt|wav|png|plist|yml|yaml|toml|sql|html|css|log|jsonl)\b(?::\d+)?", re.I)
UUID_RE = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.I)
HASH_RE = re.compile(r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b", re.I)
ID_RE = re.compile(r"\b[\w-]+(?::[\w%-]+){2,}\b|\b[a-z]+(?:_[a-z0-9]+)+\b|\b[a-z]+[A-Z]\w*\(\)")
INLINE_CODE_RE = re.compile(r"`([^`]*)`")
SPOKEN_CHARS = 320
SCRAP_LABELS = {"commit", "run", "id", "pr", "see", "thread", "card", "file", "at", "in", "hash", "sha", "branch",
                "link", "here", "log", "logs", "path"}


def _inline(m):
    s = m.group(1).strip()
    # Keep a short plain word or two (a button name), drop anything that looks like code.
    return s if re.fullmatch(r"[A-Za-z][A-Za-z' ]{0,30}", s) else ""


def strip_markup(reply):
    t = CODE_BLOCK_RE.sub(" ", reply)
    t = LINK_RE.sub(lambda m: m.group(1).removeprefix("card: "), t)
    t = INLINE_CODE_RE.sub(_inline, t)
    t = URL_RE.sub("", t)
    t = UUID_RE.sub("", t)
    t = PATH_RE.sub("", t)
    t = ID_RE.sub("", t)
    t = HASH_RE.sub("", t)
    lines = []
    for line in t.splitlines():
        line = line.strip()
        if not line or set(line) <= set("|-: ") or line.startswith(("|", "#")) or \
                re.fullmatch(r"\*\*[^*]+\*\*:?|__[^_]+__:?", line):
            continue  # tables, headings and bold-only labels are layout, not something to say
        line = re.sub(r"^(?:>\s*|[-*+]\s+|\d+[.)]\s+)", "", line)
        line = re.sub(r"^\**TL;?DR:?\**:?\s*", "", line, flags=re.I)
        line = re.sub(r"\*\*|__|(?<!\w)[*_](?=\S)|(?<=\S)[*_](?!\w)", "", line)
        if line and line[-1] not in ".!?:":
            line += "."
        lines.append(line)
    t = "\n".join(lines)
    # parentheses left holding only scraps ("(commit, )", "(run )") go entirely
    t = re.sub(r"\(([^()]*)\)", lambda m: "" if len(re.findall(r"[A-Za-z]{2,}", m.group(1))) <= 1 and (
        not m.group(1).strip() or re.search(r"[,;:]", m.group(1)) or
        m.group(1).strip().lower() in SCRAP_LABELS) else m.group(0), t)
    t = re.sub(r"\[\s*\]", "", t)
    t = re.sub(r"\s+([,.;:!?])", r"\1", t)
    t = re.sub(r"([,;:])(?:\s*[,;:])+", r"\1", t)
    # "ready to preview at and ..." after a link went: drop the dangling preposition too
    t = re.sub(r"\b(?:at|in|see|from|to|on|under|into)\s+(?=(?:and|but|so)\b|[.,;:])", "", t)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\s+([,.;:!?])", r"\1", t)
    return t.strip()


def sentences_of(text):
    text = re.sub(r"\b(e\.g|i\.e|etc|vs|approx)\.", lambda m: m.group(1).replace(".", ""), text, flags=re.I)
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"“(])|\n", text) if re.search(r"\w", s)]


def spoken_summary(reply, max_sentences=3, max_chars=SPOKEN_CHARS):
    out = []
    for s in sentences_of(strip_markup(reply)):
        s = re.sub(r"\s*\b(?:and|or|but|with|at|in|see|to)\s*([.!?:]?)$", r"\1", s)  # cut off by a removed path
        s = s.rstrip(":") + ("" if s[-1:] in ".!?" else ".")
        if len(re.findall(r"[A-Za-z]{2,}", s)) < 3 and not re.match(r"(?i)(yes|no|done|ok|okay|nope|yep|sure)\b", s):
            continue  # a scrap left after the paths and ids went
        if out and (len(out) >= max_sentences or len(" ".join(out)) + len(s) > max_chars):
            break
        if not out and len(s) > max_chars:  # one long sentence: cut at a clause boundary
            cut = max(s.rfind(", ", 0, max_chars), s.rfind("; ", 0, max_chars), s.rfind(" and ", 0, max_chars))
            s = (s[:cut] if cut > 80 else s[:max_chars].rsplit(" ", 1)[0]) + "."
        out.append(s)
    return " ".join(out)


# ---------------------------------------------------------------- how to say it
ONES = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen " \
       "seventeen eighteen nineteen".split()
TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()
MONTHS = {"jan": "January", "feb": "February", "mar": "March", "apr": "April", "jun": "June", "jul": "July",
          "aug": "August", "sep": "September", "sept": "September", "oct": "October", "nov": "November",
          "dec": "December"}
ORD = {"one": "first", "two": "second", "three": "third", "five": "fifth", "eight": "eighth", "nine": "ninth",
       "twelve": "twelfth"}


def num_words(n):
    if n < 20:
        return ONES[n]
    if n < 100:
        return TENS[n // 10] + ("" if n % 10 == 0 else " " + ONES[n % 10])
    for size, name in ((10 ** 9, "billion"), (10 ** 6, "million"), (1000, "thousand"), (100, "hundred")):
        if n >= size:
            rest = n % size
            return num_words(n // size) + " " + name + ("" if not rest else (" and " if rest < 100 and
                                                                               size == 100 else " ") + num_words(rest))
    return str(n)


def ordinal(n):
    w = num_words(n).split()
    last = w[-1]
    w[-1] = ORD.get(last) or (last[:-1] + "ieth" if last.endswith("y") else last + "th")
    return " ".join(w)


def say_number(s):
    s = s.replace(",", "")
    if "." in s:
        whole, frac = s.split(".", 1)
        return (num_words(int(whole)) if whole else "zero") + " point " + " ".join(ONES[int(d)] for d in frac)
    n = int(s)
    if len(s) == 4 and 1100 <= n <= 2099 and n % 100:  # a year
        return num_words(n // 100) + (" oh " if n % 100 < 10 else " ") + num_words(n % 100)
    return num_words(n) if n < 10 ** 12 else " ".join(ONES[int(d)] for d in s)


def normalize(text):
    t = text.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    t = re.sub(r"\b(\d+)\.(\d+)\.(\d+)\b", lambda m: " point ".join(say_number(x) for x in m.groups()), t)
    t = re.sub(r"\$(\d+(?:,\d{3})*(?:\.\d+)?)(?:\s*([kKmM])\b)?",
               lambda m: say_number(m.group(1)) + {"k": " thousand", "m": " million"}.get((m.group(2) or "").lower(), "")
               + " dollars", t)
    t = re.sub(r"(\d+(?:,\d{3})*(?:\.\d+)?)\s*%", lambda m: say_number(m.group(1)) + " percent", t)
    t = re.sub(r"\b(\d{1,2}):(\d{2})\b", lambda m: num_words(int(m.group(1))) + " " +
               ("o'clock" if m.group(2) == "00" else ("oh " if m.group(2)[0] == "0" else "") + num_words(int(m.group(2)))), t)
    t = re.sub(r"\b(\d+)(?:st|nd|rd|th)\b", lambda m: ordinal(int(m.group(1))), t)
    t = re.sub(r"\b(\d+)\s*(?:x|×)\b", lambda m: say_number(m.group(1)) + " times", t)
    t = re.sub(r"\b(\d+(?:,\d{3})*(?:\.\d+)?)([kK])\b", lambda m: say_number(m.group(1)) + " thousand", t)
    t = re.sub(r"\d+(?:,\d{3})*(?:\.\d+)?", lambda m: " " + say_number(m.group(0)) + " ", t)
    t = re.sub(r"\b(" + "|".join(MONTHS) + r")\b\.?", lambda m: MONTHS[m.group(1).lower()], t, flags=re.I)
    t = t.replace("&", " and ").replace("+", " plus ").replace("=", " equals ").replace("@", " at ")
    t = re.sub(r"\s*[—–·•]\s*|\s+-\s+", ", ", t)
    t = re.sub(r"(?<=\w)[-/](?=\w)", " ", t)
    t = re.sub(r"\s*\(([^()]*)\)\s*", r", \1, ", t)  # an aside is a pause either side
    t = re.sub(r"[\"()\[\]{}<>#*_`~|\\^]", " ", t)
    t = re.sub(r"\s+([,.;:!?])", r"\1", t)
    t = re.sub(r",\s*(?=[,.;:!?])", "", t)
    return re.sub(r"\s+", " ", t).strip()


LETTERS = {"a": "ˈ A", "b": "b ˈ i", "c": "s ˈ i", "d": "d ˈ i", "e": "ˈ i", "f": "ˈ ɛ f", "g": "ʤ ˈ i",
           "h": "ˈ A ʧ", "i": "ˈ I", "j": "ʤ ˈ A", "k": "k ˈ A", "l": "ˈ ɛ l", "m": "ˈ ɛ m", "n": "ˈ ɛ n",
           "o": "ˈ O", "p": "p ˈ i", "q": "k j ˈ u", "r": "ˈ ɑ ɹ", "s": "ˈ ɛ s", "t": "t ˈ i", "u": "j ˈ u",
           "v": "v ˈ i", "w": "d ˈ ʌ b ᵊ l j u", "x": "ˈ ɛ k s", "y": "w ˈ I", "z": "z ˈ i"}
FUNCTION_WORDS = {"a": "ə", "the": "ð ə", "to": "t ə", "of": "ə v", "an": "ə n"}


class Lexicon:
    """Word -> Kokoro phones from the prebuilt SQLite lexicon, with fallbacks for unknown words."""

    def __init__(self, db=LEXICON_DB):
        self.db = sqlite3.connect(f"file:{db}?mode=ro", uri=True)

    def get(self, w):
        row = self.db.execute("SELECT p FROM lex WHERE w = ?", (w,)).fetchone()
        return row[0] if row else None

    def phones(self, word):
        w = word.lower().strip("'")
        if not w:
            return None
        if w in FUNCTION_WORDS:
            return FUNCTION_WORDS[w]
        p = self.get(w)
        if p:
            return p
        m = re.fullmatch(r"(.+?)('s|s'|'ll|'re|'ve|'d|n't|'m)", w)
        if m:
            base = self.phones(m.group(1))
            if base:
                last = base.split()[-1]
                tail = {"'ll": "l", "'re": "ɹ", "'ve": "v", "'d": "d", "n't": "ᵊ n t", "'m": "m"}.get(m.group(2))
                if tail is None:  # 's: same sound as a plural
                    tail = "ɪ z" if last in ("s", "z", "ʃ", "ʒ", "ʧ", "ʤ") else "s" if last in "ptkfθ" else "z"
                return base + " " + tail
        if re.fullmatch(r"[A-Z]{2,5}s?", word):  # acronym: spell it (APK, GPT, PRs)
            return " ".join(LETTERS[c] for c in w.rstrip("s") if c in LETTERS) + (" z" if word.endswith("s") else "")
        parts = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])", word)  # camelCase / iPhone / macOS
        if len(parts) > 1:
            ps = [self.phones(x) for x in parts]
            if all(ps):
                return " ".join(ps)
        return self.split(w) or " ".join(LETTERS[c] for c in w if c in LETTERS)

    def split(self, w, depth=0):
        """Unknown word as known pieces, longest first (Envisat -> en visat ...). None if it can't."""
        if depth > 4 or len(w) < 2:
            return None
        for i in range(len(w), 1, -1):
            head = self.get(w[:i])
            if head and (i == len(w) or len(w) - i >= 2):
                if i == len(w):
                    return head
                rest = self.split(w[i:], depth + 1)
                if rest:
                    return head + " " + rest
        return None


class Voice:
    """kokoro-int8: Kokoro through sherpa-onnx. Loads per utterance with a lexicon of just its words: the full
    one costs 1 GB resident, this costs about 550 MB for the few seconds of speaking, then nothing."""

    engine = "kokoro-int8"
    learns = True  # builds a lexicon of the words it will say (see serve)

    def __init__(self, sid=DEFAULT_VOICE, speed=1.0):
        self.sid, self.speed = sid, speed
        self.lex = Lexicon()

    def build(self, text):
        import sherpa_onnx
        words = set(re.findall(r"[A-Za-z][A-Za-z']*", text))
        entries = {}
        for w in words:
            p = self.lex.phones(w)
            if p:
                entries[w.lower()] = p
        fd, path = tempfile.mkstemp(prefix="pushkin-lex-", suffix=".txt")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("".join(f"{w} {p}\n" for w, p in entries.items()))
        d = KOKORO
        cfg = sherpa_onnx.OfflineTtsConfig(model=sherpa_onnx.OfflineTtsModelConfig(
            kokoro=sherpa_onnx.OfflineTtsKokoroModelConfig(
                model=str(d / "model.int8.onnx"), voices=str(d / "voices.bin"), tokens=str(d / "tokens.txt"),
                data_dir=str(d / "espeak-ng-data"), dict_dir=str(d / "dict"), lexicon=path, lang="en-us"),
            num_threads=4))
        try:
            return sherpa_onnx.OfflineTts(cfg)
        finally:
            os.unlink(path)

    def render(self, tts, sentence):
        import numpy as np
        a = tts.generate(sentence, sid=self.sid, speed=self.speed)
        x = np.asarray(a.samples, dtype=np.float32)
        if len(x):
            x *= 0.7 / max(1e-4, float(np.abs(x).max()))  # peak -3 dBFS, like any normal sound
        return x, a.sample_rate


class MlxVoice:
    """kokoro-mlx: full-precision Kokoro on the Apple GPU (mlx-audio), text to phones by misaki.
    Same face as Voice: build() is free (misaki needs no word list), render() a whole sentence."""
    engine = "kokoro-mlx"
    learns = False

    def __init__(self, sid=DEFAULT_VOICE, speed=1.0):
        os.environ.setdefault("HF_HUB_OFFLINE", "1")  # never reach the network from the voice
        import contextlib
        import logging
        import mlx_audio.tts.models.kokoro.pipeline as kp
        from mlx_audio.tts.utils import load
        from misaki import en
        from names import NAMES

        class NoEspeak:  # misaki's espeak fallback is replaced by Pushkin's lexicon (below)
            class EspeakFallback:
                def __init__(self, *a, **k):
                    raise RuntimeError("not used")
        kp._get_misaki_espeak = lambda: NoEspeak
        if not (KOKORO_MLX / "config.json").exists():
            raise FileNotFoundError(KOKORO_MLX)
        self.speed = speed
        self.name = VOICE_NAMES[sid] if 0 <= sid < len(VOICE_NAMES) else VOICE_NAMES[DEFAULT_VOICE]
        self.lang = "b" if self.name[0] == "b" else "a"
        self.names = {w: p.replace(" ", "") for w, p in NAMES.items()}
        lex = Lexicon() if LEXICON_DB.exists() else None

        def fallback(tok):  # a word misaki does not know: Pushkin's lexicon, its splits, then letters
            p = lex.phones(tok.text) if lex else None
            return (p.replace(" ", ""), 1) if p else (None, None)
        logging.getLogger().setLevel(logging.ERROR)
        with contextlib.redirect_stdout(sys.stderr):  # stdout carries only the JSON events
            self.pipe = load(str(KOKORO_MLX))._get_pipeline(self.lang)
        self.pipe.g2p = en.G2P(trf=False, british=self.lang == "b", fallback=fallback, unk="")
        self.render(self, "Okay.")  # compile the GPU kernels before the first real sentence

    def build(self, text):
        return self

    def inline(self, text):
        """Owner names as misaki inline phones, [Izzy](/ˈɪzi/), so they win over its own guesses."""
        def one(m):
            p = self.names.get(m.group(0).lower())
            return f"[{m.group(0)}](/{p}/)" if p else m.group(0)
        return re.sub(r"[A-Za-z][A-Za-z']*", one, text)

    def render(self, tts, sentence):
        import numpy as np
        parts = [np.asarray(r.audio, dtype=np.float32).reshape(-1)
                 for r in self.pipe(self.inline(sentence), voice=self.name, speed=self.speed, split_pattern=None)
                 if r.audio is not None]
        x = np.concatenate(parts) if parts else np.zeros(0, dtype=np.float32)
        if len(x):
            x = loudness_match(x)
            # Kokoro pads each sentence with ~0.3 s of silence before and ~0.5 s after: keep 40 ms
            # and 200 ms, so the first word starts at once and sentences follow at a natural pace.
            loud = np.flatnonzero(np.abs(x) > 0.01)
            if len(loud):
                x = x[max(0, loud[0] - 960):loud[-1] + 4800]
        return x, 24000


ACTIVE_RMS = 0.14  # kokoro-int8's speech loudness at its -3 dBFS peak: the level the owner's volume is set for


def loudness_match(x, rate=24000, knee=0.7):
    """Full-precision Kokoro has more dynamics than int8: normalised to the same peak it plays
    about 4 dB quieter. Bring its speech (100 ms frames within 20 dB of the loudest) to int8's
    loudness, and round the few peaks above the knee off softly so nothing clips."""
    import numpy as np
    n = len(x) // (rate // 10) * (rate // 10)
    if n == 0:
        return x * (0.7 / max(1e-4, float(np.abs(x).max())))
    f = np.sqrt(np.mean(x[:n].reshape(-1, rate // 10) ** 2, axis=1))
    act = float(np.sqrt(np.mean(f[f > f.max() / 10] ** 2)))
    y = x * (ACTIVE_RMS / max(act, 1e-5))
    over = np.abs(y) > knee
    y[over] = np.sign(y[over]) * (knee + (1 - knee) * np.tanh((np.abs(y[over]) - knee) / (1 - knee)))
    return y.astype(np.float32)


def make_voice(sid=DEFAULT_VOICE, speed=1.0, engine=None):
    """The configured engine's voice; kokoro-mlx falls back to kokoro-int8 if it cannot load."""
    engine = engine or engine_name()
    if engine == "kokoro-mlx":
        try:
            return MlxVoice(sid, speed)
        except Exception as ex:  # no mlx-audio / misaki / model, or not Apple Silicon
            sys.stderr.write(f"talkback: kokoro-mlx unavailable ({ex!r}), using kokoro-int8\n")
    return Voice(sid, speed)


def write_wav(path, x, rate):
    import wave
    import numpy as np
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes())


BANDS = ((80, 600), (600, 2000), (2000, 7500))


def band_rms(seg, rate):
    """RMS loudness in low / mid / high speech bands so speaker-to-mic EQ coloring does not look
    like a second speaker talking over Pushkin."""
    import numpy as np
    n = len(seg)
    if n < 8:
        return [0.0, 0.0, 0.0]
    spec = np.abs(np.fft.rfft(seg)) ** 2
    # Parseval: sum(|X[k]|^2 * w[k]) / n^2 == mean(x^2)
    w = np.full(len(spec), 2.0, dtype=np.float64)
    w[0] = 1.0
    if n % 2 == 0:
        w[-1] = 1.0
    p = (spec * w) / (n * n)
    freqs = np.fft.rfftfreq(n, 1.0 / rate)
    return [round(float(np.sqrt(np.sum(p[(freqs >= lo) & (freqs < hi)]))), 4) for lo, hi in BANDS]


def envelope(x, rate, step=0.1):
    """RMS loudness per 100 ms: the engine compares the mic against it to tell its own voice
    coming back from the speakers apart from the owner talking over it."""
    import numpy as np
    n = int(rate * step)
    frames = len(x) // n + (1 if len(x) % n else 0)
    return [round(float(np.sqrt(np.mean(np.square(x[i * n:(i + 1) * n])))), 4) for i in range(frames)]


def band_envelope(x, rate, step=0.1):
    """3-band RMS loudness per 100 ms, aligned with envelope()."""
    n = int(rate * step)
    frames = len(x) // n + (1 if len(x) % n else 0)
    return [band_rms(x[i * n:(i + 1) * n], rate) for i in range(frames)]


def emit(**obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


# Set by the engine over stdin (`pause`, `resume`, `stop` lines after the text) while speaking.
control = {"paused": False, "stopped": False, "last": False}


def read_control():
    for line in sys.stdin:
        cmd = line.strip()
        if cmd == "pause":
            control["paused"] = True
        elif cmd == "resume":
            control["paused"] = False
        elif cmd == "stop":
            control["stopped"] = True
    control["stopped"] = True  # the engine went away


def speak(text, sid, speed, out_dir=None):
    """Render sentence by sentence, playing each while the next renders."""
    voice = make_voice(sid, speed)
    parts = [normalize(s) for s in sentences_of(text)] or [normalize(text)]
    parts = [p for p in parts if re.search(r"[A-Za-z]", p)]
    t0 = time.time()
    tts = voice.build(" ".join(parts))
    if out_dir:
        for i, s in enumerate(parts):
            x, rate = voice.render(tts, s)
            write_wav(Path(out_dir) / f"s{i}.wav", x, rate)
            emit(event="sentence", i=i, text=s, at=round(time.time() - t0, 2), dur=round(len(x) / rate, 2),
                 env=envelope(x, rate), bands=band_envelope(x, rate), lead=0.0)
        emit(event="spoken", sentences=len(parts), took=round(time.time() - t0, 2))
        return
    # Played in-process through one callback stream: each sentence's start time is known to within
    # the stream latency (afplay's start-up delay varied by up to a second, which threw off the
    # engine's echo model), and a pause outputs real silence (a frozen player makes some devices,
    # BlackHole among them, loop their last buffer).
    import queue
    import threading
    from collections import deque
    import numpy as np
    import sounddevice as sd
    pending, events, finished = deque(), queue.Queue(), threading.Event()
    cur = {"x": None, "pos": 0}

    def callback(out, frames, time_info, status):
        out.fill(0)
        if control["paused"] or control["stopped"]:
            return
        n = 0
        while n < frames:
            if cur["x"] is None:
                if not pending:
                    if control["last"]:
                        finished.set()
                    return
                cur["x"], cur["pos"] = pending.popleft(), 0
                events.put((cur["x"][1], time.time() + float(stream.latency) + n / rate))
            x = cur["x"][0]
            take = min(frames - n, len(x) - cur["pos"])
            out[n:n + take, 0] = x[cur["pos"]:cur["pos"] + take]
            n += take
            cur["pos"] += take
            if cur["pos"] >= len(x):
                cur["x"] = None

    def emitter():
        while (item := events.get()) is not None:
            (i, s, dur, env, bands), heard_at = item
            emit(event="sentence", i=i, text=s, at=round(time.time() - t0, 2), dur=dur, env=env, bands=bands,
                 lead=round(max(0.0, heard_at - time.time()), 3))

    stream, rate = None, 24000
    threading.Thread(target=emitter, daemon=True).start()
    try:
        for i, s in enumerate(parts):
            if control["stopped"]:
                break
            x, rate = voice.render(tts, s)
            if stream is None:
                stream = output_stream(rate, callback)
                stream.start()
            pending.append(((np.asarray(x, dtype=np.float32)),
                            (i, s, round(len(x) / rate, 2), envelope(x, rate), band_envelope(x, rate))))
        control["last"] = True
        while stream is not None and not finished.wait(0.05) and not control["stopped"]:
            pass
        if stream is not None and not control["stopped"]:
            time.sleep(float(stream.latency) + 0.05)
    finally:
        if stream is not None:
            stream.close()
        events.put(None)
    emit(event="spoken", sentences=len(parts), took=round(time.time() - t0, 2))

# Words the voice has said before, so a warm conversation voice already knows most of what it
# will be asked to say (an unknown word costs a lexicon rebuild, about 0.4 s, off the playback path).
WORDS_FILE = Path.home() / "Library/Application Support/PushkinVoice/spoken-words.txt"
SEED_WORDS = """a about after again all already am an and any anything are as at back be been before but by
call can cancel cannot could day did do does doing done door down draft each eight eleven empty event events
every file files finder first five folder for found four free from go going got had has have here hour hours
how i i'm if in into is it it's its just last later let link look me meeting meetings minute minutes more
morning my need next nine no not nothing now of off ok okay on one only open opened opening or other out
over please pushkin quick read ready right said say says second seconds send sent set seven should six so
some sorry start started still stop sure tab tabs tell ten than that that's the their them then there they
this those three through time timer to today tomorrow too twelve twenty two up us want was we what when where
which while who will window with won't would yes you you're your zero monday tuesday wednesday thursday friday
saturday sunday january february march april may june july august september october november december
afternoon evening tonight noon midnight o'clock half quarter past am pm chrome mail calendar zoom meet teams
couldn't didn't doesn't don't isn't can't there's here's what's i'll i've you'll we'll delete trash buy post
confirm yes yeah nope done doing working stuck sorry thanks thirty forty fifty sixty hundred thousand""".split()


def clauses_of(text):
    """Sentences, with a long one cut at its commas so the first piece renders fast (Kokoro runs at
    about half real time here: a 3 s sentence takes 1.5 s, longer than a short first one plays)."""
    out = []
    for s in sentences_of(text):
        parts = re.split(r"(?<=[,;:])\s+", s)
        if len(s.split()) < 9 or len(parts) < 2:
            out.append(s)
            continue
        buf = ""
        for part in parts:
            buf = f"{buf} {part}".strip()
            if len(buf.split()) >= 3:
                out.append(buf)
                buf = ""
        if buf:
            if out:
                out[-1] += " " + buf
            else:
                out.append(buf)
    return out


BREAK_BEFORE = set("and but or with in on at for to from of that which mostly about because so then while "
                   "after before until when where if is are was were has have holds".split())


def first_piece(clause):
    """The opening words of a reply, cut short so the first audio renders in a fraction of a
    second: a break before a joining word after the 2nd to 6th word, or nothing to cut."""
    words = clause.split()
    if len(words) < 6:
        return [clause]
    for k in range(2, min(7, len(words) - 2)):
        if words[k].lower().strip(",.;:") in BREAK_BEFORE:
            return [" ".join(words[:k]), " ".join(words[k:])]
    return [clause]


def serve(sid, speed):
    """One conversation turn's voice, started at the wake word so the model is loaded and warm
    by the time there is something to say. stdin: JSON lines {"text": "..."} (each one or more
    whole sentences, as the agent produces them) and {"end": true}, plus plain pause / resume /
    stop lines. One continuous output stream plays sentence after sentence while the next one
    renders, so a reply that arrives in pieces still plays without gaps. Underruns (the stream
    ran dry mid-reply) are counted and reported with the longest unintended silence."""
    import queue
    import threading
    from collections import deque
    import numpy as np
    import sounddevice as sd
    t0 = time.time()
    voice = make_voice(sid, speed)
    try:
        cached = WORDS_FILE.read_text().split()
    except OSError:
        cached = []
    known = set(SEED_WORDS) | set(cached[-4000:])
    tts = voice.build(" ".join(sorted(known)))
    emit(event="ready", took=round(time.time() - t0, 2), words=len(known), engine=voice.engine)
    inbox = queue.Queue()

    def reader():
        for line in sys.stdin:
            line = line.strip()
            if line.startswith("{"):
                try:
                    inbox.put(json.loads(line))
                except ValueError:
                    pass
            elif line == "pause":
                control["paused"] = True
            elif line == "resume":
                control["paused"] = False
            elif line == "stop":
                control["stopped"] = True
                inbox.put({"end": True})
        inbox.put({"end": True})  # input closed: finish what is queued

    threading.Thread(target=reader, daemon=True).start()
    pending, events, finished = deque(), queue.Queue(), threading.Event()
    cur = {"x": None, "pos": 0, "started": False, "gap": 0, "max_gap": 0, "underruns": 0}
    stream, rate = None, 24000

    def callback(out, frames, time_info, status):
        out.fill(0)
        if control["paused"] or control["stopped"]:
            return
        n = 0
        while n < frames:
            if cur["x"] is None:
                if not pending:
                    if control["last"]:
                        finished.set()
                    elif cur["started"]:  # mid-reply and nothing rendered yet: an underrun
                        if cur["gap"] == 0:
                            cur["underruns"] += 1
                        cur["gap"] += frames - n
                        cur["max_gap"] = max(cur["max_gap"], cur["gap"])
                    return
                cur["x"], cur["pos"], cur["gap"], cur["started"] = pending.popleft(), 0, 0, True
                events.put((cur["x"][1], time.time() + float(stream.latency) + n / rate))
            x = cur["x"][0]
            take = min(frames - n, len(x) - cur["pos"])
            out[n:n + take, 0] = x[cur["pos"]:cur["pos"] + take]
            n += take
            cur["pos"] += take
            if cur["pos"] >= len(x):
                cur["x"] = None

    def emitter():
        while (item := events.get()) is not None:
            (i, s, dur, env, bands), heard_at = item
            emit(event="sentence", i=i, text=s, at=round(time.time() - t0, 2), dur=dur, env=env, bands=bands,
                 lead=round(max(0.0, heard_at - time.time()), 3))

    threading.Thread(target=emitter, daemon=True).start()
    said, i = [], 0
    queued = {"audio": 0.0}  # seconds rendered before playback starts

    def start_stream():
        nonlocal stream
        if stream is None:
            stream = output_stream(rate, callback)
            stream.start()

    try:
        while not control["stopped"]:
            try:
                # Before playback starts, a short first clause waits up to 0.25 s for more text,
                # so the stream starts with enough audio queued to cover the next render.
                item = inbox.get(timeout=0.25 if stream is None and pending else None)
            except queue.Empty:
                start_stream()
                continue
            if item.get("end"):
                break
            if "words" in item and not voice.learns:
                continue
            if "words" in item:
                # A hint (the owner's own words, names on screen): learn them while the answer is
                # still being worked out, so its text renders without a rebuild.
                new = {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z']*", normalize(item["words"]))} - known
                if new:
                    t1 = time.time()
                    known |= new
                    tts = voice.build(" ".join(sorted(known)))
                    emit(event="rebuild", why="hint", new=len(new), took=round(time.time() - t1, 2))
                continue
            if voice.learns:
                clauses = [normalize(c) for c in clauses_of(item.get("text", ""))]
                if i == 0 and clauses:
                    clauses = first_piece(clauses[0]) + clauses[1:]
            else:  # fast enough to read whole sentences, which keeps their intonation
                clauses = [normalize(c) for c in sentences_of(item.get("text", ""))]
            def wordset(cs):
                return {w.lower() for c in cs for w in re.findall(r"[A-Za-z][A-Za-z']*", c)}

            for n, s in enumerate(clauses):
                if control["stopped"] or not re.search(r"[A-Za-z]", s):
                    continue
                words = wordset([s])
                # One rebuild for every new word left in this text, done as late as possible: a
                # first piece made of known words plays while the voice learns the rest.
                if voice.learns and words - known:
                    new = wordset(clauses[n:]) - known
                    t1 = time.time()
                    known |= new
                    if len(known) > 6000:
                        known = set(SEED_WORDS) | new
                    tts = voice.build(" ".join(sorted(known)))
                    emit(event="rebuild", why="text", new=len(new), took=round(time.time() - t1, 2))
                x, rate = voice.render(tts, s)
                said += sorted(words)
                pending.append((np.asarray(x, dtype=np.float32),
                                (i, s, round(len(x) / rate, 2), envelope(x, rate), band_envelope(x, rate))))
                queued["audio"] += len(x) / rate
                i += 1
                # The opening piece plays at once (it ends at a phrase break, so a short wait for
                # the next one sounds like a pause); after that, 1.6 s queued covers a render.
                if stream is None and (queued["audio"] >= 1.6 or i == 1):
                    start_stream()
        if pending:
            start_stream()
        control["last"] = True
        while stream is not None and not finished.wait(0.05) and not control["stopped"]:
            pass
        if stream is not None and not control["stopped"]:
            time.sleep(float(stream.latency) + 0.05)
    finally:
        if stream is not None:
            stream.close()
        events.put(None)
    emit(event="spoken", sentences=i, took=round(time.time() - t0, 2), underruns=cur["underruns"],
         max_gap=round(cur["max_gap"] / rate, 3))
    try:
        new = [w for w in dict.fromkeys(said) if w not in set(cached)]
        if new:
            WORDS_FILE.parent.mkdir(parents=True, exist_ok=True)
            WORDS_FILE.write_text(" ".join((cached + new)[-8000:]))
    except OSError:
        pass


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("speak")
    sp.add_argument("--sid", type=int, default=DEFAULT_VOICE)
    sp.add_argument("--speed", type=float, default=1.0)
    sp.add_argument("--out", help="write s0.wav, s1.wav ... here instead of playing")
    sp.add_argument("--control", action="store_true",
                    help="stdin: the text as one JSON string line, then pause / resume / stop lines")
    vp = sub.add_parser("serve")
    vp.add_argument("--sid", type=int, default=DEFAULT_VOICE)
    vp.add_argument("--speed", type=float, default=1.0)
    sub.add_parser("summary")
    ep = sub.add_parser("engine")
    ep.add_argument("name", nargs="?", choices=ENGINES)
    wp = sub.add_parser("wants")
    wp.add_argument("text")
    args = ap.parse_args()
    if args.cmd == "speak":
        if args.control:
            text = json.loads(sys.stdin.readline())
            import threading
            threading.Thread(target=read_control, daemon=True).start()
        else:
            text = sys.stdin.read().strip()
        speak(text, args.sid, args.speed, args.out)
    elif args.cmd == "serve":
        serve(args.sid, args.speed)
    elif args.cmd == "summary":
        print(spoken_summary(sys.stdin.read()))
    elif args.cmd == "engine":
        if args.name:
            set_engine(args.name)
        print(engine_name())
    else:
        print(wants_reply(args.text) or "-")


if __name__ == "__main__":
    main()
