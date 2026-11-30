#!/usr/bin/env python3
"""Auto-send mode (Yap toggle on): discard phrase and pause handling, end to end through the real engine (file mode, dry run).

Each case is say segments joined by given pauses, rendered clean and in a "room" (reverb,
laptop-mic band, pink noise, -10 dB). Exit 1 on any failure.
  endpoint_test.py [--conds clean,room]
"""
import argparse, json, os, subprocess, sys, tempfile, wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
from abort_phrases import render  # noqa: E402

# (name, voice, [text, pause_s, text, ...], expect, must_contain)
CASES = [
    ("discard at end", "Daniel", ["Pushkin. Remind me to call the bank tomorrow, scratch that."], "discarded", None),
    ("discard with name", "Samantha", ["Pushkin. Tell the team the build is broken. Never mind, Pushkin."],
     "discarded", None),
    ("discard then over", "Karen", ["Pushkin. Open a card for the referral bug. Scratch that, over."], "discarded", None),
    ("discard after a pause", "Moira", ["Pushkin. Tell the team the build is broken", 3.0, "Scratch that."],
     "discarded", None),
    ("only never mind", "Fred", ["Pushkin. Never mind."], "discarded", None),
    ("scratch that mid-sentence", "Daniel",
     ["Pushkin. Scratch that line from the draft and send it to Isabel. Over."], "sent", "scratch that"),
    ("never mind mid-sentence", "Samantha",
     ["Pushkin. Never mind the old card, open a new one for the paywall. Over."], "sent", "new one"),
    ("cancel is just a word", "Karen", ["Pushkin. Cancel the test subscription on my phone. Over."], "sent", "cancel"),
    ("pause 4.5 s mid-thought", "Daniel",
     ["Pushkin. I noticed one thing that", 4.5, "the paywall shows up twice on Android. Over."], "sent", "twice"),
    ("pause 6.5 s mid-thought (nudge)", "Rishi",
     ["Pushkin. I noticed one thing that", 6.5, "the paywall shows up twice on Android. Over."], "sent", "twice"),
    ("forgot the end word", "Daniel", ["Pushkin. Check whether the release finished."], "sent", "release"),
]


def build(segments, voice, cond, out):
    parts = []
    with tempfile.TemporaryDirectory() as tmp:
        for i, seg in enumerate(segments):
            if isinstance(seg, (int, float)):
                parts.append(np.zeros(int(seg * 16000), dtype=np.int16))
                continue
            wav = Path(tmp) / "s.wav"
            render(voice, seg, wav, cond)
            with wave.open(str(wav)) as w:
                a = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
            # render() pads 1.5 s before and 2 s after: keep them only at the ends, so a
            # pause in CASES is the real gap between the words
            lead = 0 if i == 0 else int(1.45 * 16000)
            tail = len(a) if i == len(segments) - 1 else len(a) - int(1.9 * 16000)
            parts.append(a[lead:tail])
    if cond == "room":  # keep the noise floor through the pauses
        rng = np.random.default_rng(1)
        a = np.concatenate(parts).astype(np.float32)
        a += rng.normal(0, 60, len(a))
        parts = [np.clip(a, -32768, 32767).astype(np.int16)]
    with wave.open(str(out), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
        w.writeframes(np.concatenate(parts).tobytes())


def run(wav, dry):
    env = dict(os.environ, PUSHKIN_WHISPER_PORT="8793")
    p = subprocess.run([str(ROOT / ".venv/bin/python"), str(ROOT / "engine/pushkin.py"), "--file", str(wav),
                        "--dry-run", str(dry), "--no-cues", "--auto-send"], capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, env=env)
    return [json.loads(l) for l in p.stdout.splitlines() if l.startswith("{")]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--conds", default="clean,room")
    args = ap.parse_args()
    fails = 0
    total = 0
    with tempfile.TemporaryDirectory() as tmp:
        for cond in args.conds.split(","):
            for name, voice, segs, expect, contains in CASES:
                wav, dry = Path(tmp) / "c.wav", Path(tmp) / "d.jsonl"
                build(segs, voice, cond, wav)
                ev = run(wav, dry)
                outs = [e for e in ev if e.get("event") in ("sent", "discarded", "cancelled", "error")]
                nudges = sum(e.get("event") == "nudge" for e in ev)
                got = outs[0]["event"] if outs else "nothing"
                text = (outs[0].get("text") or outs[0].get("raw") or "") if outs else ""
                ok = len(outs) == 1 and got == expect and (not contains or contains in text.lower())
                total += 1
                fails += not ok
                reason = outs[0].get("reason") if outs else None
                print(f"{'PASS' if ok else 'FAIL'} [{cond}] {name}: {got} ({reason}, nudges {nudges}, "
                      f"messages {len(outs)}) | {text}", flush=True)
    print(f"\n{total - fails}/{total} passed")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
