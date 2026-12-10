#!/usr/bin/env python3
"""End of turn on real speech: how often does each method cut the owner off mid-thought, and how fast
does it end a finished turn?

Every recording is one finished turn (Yap dictations: the owner pressed the key when done). Silero VAD
finds its pauses; each pause the owner spoke after is a place a method must NOT end the turn, the end
of the last word is where it should. The recording is followed by 8 s of its own room tone.

  turn_eval.py prepare <dir-of-wavs> <cache.jsonl>   VAD, Smart Turn and whisper at every pause (slow, once)
  turn_eval.py score <cache.jsonl>                    every method on the cache, tuned on odd clips,
                                                      reported on even ones (and all)

Methods:
  old       the end word ("over", "roger", ...) heard by Vosk at a 0.6 s pause or whisper's tail
            check at 1.5 s; otherwise only the key ends a turn
  silence-N plain VAD silence of N seconds
  smart     Smart Turn v3 probability at the pause (+ whisper's text not ending on "and", "the", a
            comma, ...), with a longer backstop when it is unsure; the engine's default
Local only: whisper.cpp server on a test port, ONNX models from .models/smart-turn-v3.
"""
import argparse
import json
import os
import re
import sys
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "engine"))
os.environ.setdefault("PUSHKIN_WHISPER_PORT", "8792")  # never the installed app's server
import turn  # noqa: E402

RATE = 16000
OFFSETS = [0.2, 0.3, 0.4, 0.5, 0.6, 0.8, 1.0, 1.2, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0]
PAD = 8.0


def read(wav):
    with wave.open(str(wav)) as w:
        a = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
        if w.getframerate() != RATE or w.getnchannels() != 1:
            return None
    return a


def room_tone(a, seconds, seed=0):
    """Tile the quietest 0.3 s of the clip (random offsets, crossfaded) for `seconds`."""
    w = int(0.3 * RATE)
    if len(a) < 2 * w:
        return np.zeros(int(seconds * RATE), np.int16)
    x = a.astype(np.float32)
    e = np.convolve(x * x, np.ones(1600) / 1600, mode="valid")[::160]
    i = int(np.argmin(e[: max(1, (len(x) - w) // 160)])) * 160
    seg = x[i:i + w]
    rng = np.random.default_rng(seed)
    out = []
    n = int(seconds * RATE)
    while sum(len(s) for s in out) < n:
        out.append(np.roll(seg, rng.integers(0, w)) * rng.uniform(0.9, 1.1))
    return np.clip(np.concatenate(out)[:n], -32768, 32767).astype(np.int16)


def vad_runs(a, vad):
    """Speech runs [(start_s, end_s)] from Silero frame probabilities, with hysteresis 0.5/0.35."""
    v = vad()
    probs = []
    for i in range(0, len(a) - 511, 512):
        probs.append(v.speech(a[i:i + 512]))
    runs, on, start, below = [], False, 0, 0
    for k, p in enumerate(probs):
        t = k * 512 / RATE
        if not on and p >= 0.5:
            on, start, below = True, t, 0
        elif on:
            below = below + 1 if p < 0.35 else 0
            if below * 512 / RATE >= 0.096:  # 3 frames under: a pause starts at the first of them
                runs.append((start, t - 2 * 512 / RATE))
                on = False
    if on:
        runs.append((start, len(probs) * 512 / RATE))
    # under 0.15 s is a click (the key that ended the dictation, the desk), not a word
    return [r for r in runs if r[1] - r[0] >= 0.15]


def prepare(args):
    import pushkin
    from vosk import Model, KaldiRecognizer
    st, vad = turn.load()
    whisper = pushkin.Whisper()
    vosk = Model(str(pushkin.VOSK_MODEL))
    done = set()
    for c in Path(args.cache).parent.glob(Path(args.cache).name.split(".")[0] + "*.jsonl"):
        done |= {json.loads(l)["clip"] for l in open(c)}
    wavs = sorted(Path(args.dir).glob("*.wav"))
    i, n_shards = map(int, args.shard.split("/"))
    wavs = wavs[i::n_shards]
    out = open(args.cache, "a")
    for n, f in enumerate(wavs):
        if f.name in done:
            continue
        a = read(f)
        if a is None or not (args.min_len <= len(a) / RATE <= args.max_len):
            continue
        full = np.concatenate([a, room_tone(a, PAD, seed=n)])
        runs = vad_runs(full, vad)
        runs = [r for r in runs if r[0] < len(a) / RATE]
        if not runs:
            continue
        # Vosk words as they stand at each pause start (the old method's live check)
        rec = KaldiRecognizer(vosk, RATE)
        words, k, vosk_at = [], 0, {}
        starts = [r[1] for r in runs]
        for i in range(0, len(full), 1600):
            if rec.AcceptWaveform(full[i:i + 1600].tobytes()):
                words += json.loads(rec.Result()).get("text", "").split()
                partial = []
            else:
                partial = json.loads(rec.PartialResult()).get("partial", "").split()
            t = (i + 1600) / RATE
            while k < len(starts) and t >= starts[k] + 0.6:
                vosk_at[k] = " ".join((words + partial)[-6:])
                k += 1
        pauses = []
        for j, (s, e) in enumerate(runs):
            nxt = runs[j + 1][0] if j + 1 < len(runs) else len(full) / RATE
            length = nxt - e
            last = j == len(runs) - 1
            if length < 0.2:
                continue
            probs = {}
            for o in OFFSETS:
                if o > length:
                    break
                probs[str(o)] = round(st.prob(full[: int((e + o) * RATE)]), 4)
            p = {"at": round(e, 2), "len": round(length, 2), "last": last, "probs": probs,
                 "vosk": vosk_at.get(j, "")}
            if length >= 0.5:
                seg = full[max(0, int((e - 12) * RATE)): int((e + 0.3) * RATE)]
                p["text"] = whisper.transcribe(seg, languages=("en",))
            if length >= 1.5:
                seg = full[max(0, int((e - 5) * RATE)): int((e + 0.7) * RATE)]
                p["tail"] = whisper.transcribe(seg, languages=("en",))
            pauses.append(p)
        out.write(json.dumps({"clip": f.name, "dur": round(len(a) / RATE, 2), "end": round(runs[-1][1], 2),
                              "pauses": pauses}) + "\n")
        out.flush()
        print(f"{n + 1}/{len(wavs)} {f.name} {len(pauses)} pauses", flush=True)
    whisper.stop()


# ---- methods: each returns (offset into the pause at which it ends the turn) or None ----
def text_open(text):
    import pushkin
    return pushkin.text_open(text)


def m_old(p):
    import pushkin
    if p["len"] >= 0.6 and pushkin.ends_with_end_phrase(p["vosk"].split()):
        return 0.6
    if p["len"] >= 1.5 and p.get("tail") and pushkin.END_SUFFIX_RE.search(
            re.sub(r"\[[^\]]*\]|\([^)]*\)", "", p["tail"]).strip()):
        return 1.5
    return None


def m_silence(n):
    return lambda p: n if p["len"] >= n else None


def m_smart(fast=0.5, hi=0.85, slow=1.5, lo=0.5, cap=None, use_text=True):
    """Ends at the first offset o with: o >= fast and P >= hi, or o >= slow and P >= lo, and whisper's
    text (read at the pause) does not dangle. `cap`: any pause this long ends the turn."""
    def f(p):
        dangling = use_text and text_open(p.get("text"))
        for k, prob in p["probs"].items():
            o = float(k)
            if cap is not None and o > cap:
                break
            if not dangling and ((o >= fast and prob >= hi) or (o >= slow and prob >= lo)):
                return o
        if cap is not None and p["len"] >= cap:
            return cap
        return None
    return f


def score(clips, method, window=0.0):
    """window: the engine's continuation window. A turn ended at a pause the owner spoke again within
    `window` s of is merged back (counted in `merged`, not a cut) and the method goes on."""
    cut = missed = merged = 0
    lat = []
    for c in clips:
        ended, rescued = None, False
        for p in c["pauses"]:
            o = method(p)
            if o is None:
                continue
            if not p["last"] and p["len"] - o <= window:
                rescued = True
                continue
            ended = (p, o)
            break
        merged += rescued and ended is not None and ended[0]["last"]
        if ended is None:
            missed += 1
        elif not ended[0]["last"]:
            cut += 1
        else:
            lat.append(ended[1])
    n = len(clips)
    return {"n": n, "cut": cut, "cut%": round(100 * cut / n, 1), "missed": missed,
            "missed%": round(100 * missed / n, 1), "merged": merged, "merged%": round(100 * merged / n, 1),
            "lat_med": round(float(np.median(lat)), 2) if lat else None,
            "lat_p90": round(float(np.percentile(lat, 90)), 2) if lat else None}


def score_cmd(args):
    clips = [json.loads(l) for c in sorted(Path(args.cache).parent.glob(Path(args.cache).name.split(".")[0] + "*.jsonl"))
             for l in open(c)]
    clips = [c for c in clips if c["pauses"] and c["pauses"][-1]["last"]]
    tune, test = clips[1::2], clips[0::2]
    methods = {"old (end word)": m_old}
    for n in (0.7, 1.0, 1.5, 2.0, 3.0):
        methods[f"silence {n}s"] = m_silence(n)
    grid = {}
    for fast in (0.3, 0.5, 0.8, 1.0):
        for hi in (0.7, 0.8, 0.9, 0.95):
            for slow in (1.5, 2.0, 2.5, 3.0):
                for lo in (0.3, 0.5, 0.7):
                    for cap in (None, 5.0, 8.0):
                        for ut in (True, False):
                            grid[(fast, hi, slow, lo, cap, ut)] = m_smart(fast, hi, slow, lo, cap, ut)
    # tune: fewest cut-offs + misses with a latency penalty, on the odd clips only
    def cost(r):
        return r["cut"] * 3 + r["missed"] + (r["lat_med"] or 9) * 2

    ranked = sorted(grid.items(), key=lambda kv: cost(score(tune, kv[1])))
    for k, f in ranked[:args.top]:
        methods["smart fast=%s hi=%s slow=%s lo=%s cap=%s text=%s" % k] = f
    for pol in args.policy or []:
        k = tuple(None if x == "None" else (x == "True" if x in ("True", "False") else float(x))
                  for x in pol.split(","))
        methods["smart %s" % (k,)] = m_smart(*k)
    print(f"clips: {len(clips)} (tune {len(tune)}, test {len(test)}), pauses that must not end the turn: "
          f"{sum(1 for c in clips for p in c['pauses'] if not p['last'] and p['len'] >= 0.5)}")
    print(f"{'method':62} {'test: cut  missed lat_med p90':32} {'all: cut  missed lat_med p90':31}"
          f" with a {args.window:g} s continue window: cut merged")
    for name, f in methods.items():
        a, b, w = score(test, f), score(clips, f), score(clips, f, args.window)
        print(f"{name:62} {a['cut%']:5}% {a['missed%']:6}% {str(a['lat_med']):>6} {str(a['lat_p90']):>5}    "
              f"{b['cut%']:5}% {b['missed%']:6}% {str(b['lat_med']):>6} {str(b['lat_p90']):>5}    "
              f"{w['cut%']:5}% {w['merged%']:5}%")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("dir")
    p.add_argument("cache")
    p.add_argument("--min-len", type=float, default=1.5)
    p.add_argument("--max-len", type=float, default=120.0)
    p.add_argument("--shard", default="0/1", help="i/n: only every n-th clip from i (run shards in parallel, "
                   "each with its own PUSHKIN_WHISPER_PORT and cache file <name>.<i>.jsonl)")
    s = sub.add_parser("score")
    s.add_argument("cache")
    s.add_argument("--top", type=int, default=5)
    s.add_argument("--policy", action="append", help="fast,hi,slow,lo,cap,use_text: also score this one")
    s.add_argument("--window", type=float, default=3.0, help="continue window for the last columns")
    args = ap.parse_args()
    prepare(args) if args.cmd == "prepare" else score_cmd(args)


if __name__ == "__main__":
    main()
