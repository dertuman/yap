#!/usr/bin/env python3
"""Yap interlock, end to end through the real engine (file mode, dry run, real Vosk + verifier +
whisper). Spans marked held play the part of a Yap dictation: the engine gets them as --hold,
exactly what Yap's `hold dictation` / `release dictation` produce live.

Checks: "Pushkin" said while dictating never wakes; wake, end words and discard phrases still
work right after a dictation; dictation started mid-instruction drops the instruction.
Exit 1 on any failure.
  hold_test.py [--conds clean,room] [--own-whisper] [--control]

--control drops every hold: the dictation cases must then wake (proves the clips are wake-worthy).
"""
import argparse, json, os, subprocess, sys, tempfile, wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
from abort_phrases import render  # noqa: E402

H, F = True, False  # held (dictating) / free
# (name, voice, [(text, held) | pause_s, ...], expect, must_contain, extra_hold)
# extra_hold: seconds the key goes down before the speech and comes up after it (negative:
# released while the last word is still being said).
CASES = [
    ("dictation mentions Pushkin twice", "Daniel",
     [("I told Pushkin to check the build, and Pushkin said it passed.", H)], "nothing", None, 0.3),
    ("dictation is a whole Pushkin command", "Samantha",
     [("Pushkin. Add oat milk and eggs to the shopping list. Over.", H)], "nothing", None, 0.3),
    ("Pushkin as the word the key comes up on", "Karen",
     [("Then send the summary to Pushkin", H)], "nothing", None, -0.35),
    ("same command when idle wakes", "Samantha",
     [("Pushkin. Add oat milk and eggs to the shopping list. Over.", F)], "sent", "milk", 0.3),
    ("wake 2 s after a dictation", "Daniel",
     [("I told Pushkin the build passed.", H), 2.0, ("Pushkin. Remind me to call the bank tomorrow. Over.", F)],
     "sent", "bank", 0.3),
    ("roger after a dictation", "Moira",
     [("Pushkin has the notes.", H), 2.0, ("Pushkin. Check whether the Ahorita build finished. Roger.", F)],
     "sent", "build", 0.3),
    ("scratch that after a dictation", "Daniel",
     [("Ask Pushkin later.", H), 2.0, ("Pushkin. Tell the team the build is broken, scratch that.", F)],
     "discarded", None, 0.3),
    ("never mind after a dictation", "Samantha",
     [("Pushkin is fine.", H), 2.0, ("Pushkin. Never mind.", F)], "discarded", None, 0.3),
    ("dictation starts mid-instruction", "Karen",
     [("Pushkin. Tell the team", F), 0.6, ("this paragraph is for the email to Isabel about Pushkin.", H)],
     "cancelled", "dictation", 0.3),
]


def build(segments, voice, cond, out, extra):
    parts, holds, pos = [], [], 0
    with tempfile.TemporaryDirectory() as tmp:
        for i, seg in enumerate(segments):
            if isinstance(seg, (int, float)):
                parts.append(np.zeros(int(seg * 16000), dtype=np.int16))
                pos += len(parts[-1])
                continue
            text, held = seg
            wav = Path(tmp) / "s.wav"
            render(voice, text, wav, cond)
            with wave.open(str(wav)) as w:
                a = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
            lead = 0 if i == 0 else int(1.45 * 16000)
            tail = len(a) if i == len(segments) - 1 else len(a) - int(1.9 * 16000)
            a = a[lead:tail]
            if held:
                loud = np.flatnonzero(np.abs(a) > 600)
                s, e = (loud[0], loud[-1]) if len(loud) else (0, len(a))
                holds.append(f"{(pos + s) / 16000 - 0.3:.2f}-{(pos + e) / 16000 + extra:.2f}")
            parts.append(a)
            pos += len(a)
    if cond == "room":
        rng = np.random.default_rng(1)
        a = np.concatenate(parts).astype(np.float32)
        a += rng.normal(0, 60, len(a))
        parts = [np.clip(a, -32768, 32767).astype(np.int16)]
    with wave.open(str(out), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
        w.writeframes(np.concatenate(parts).tobytes())
    return holds


def run(wav, dry, holds, own_whisper):
    env = dict(os.environ)
    if own_whisper:
        env.update(PUSHKIN_WHISPER_PORT="8793")
    else:  # the server Yap keeps loaded, the way the engine runs inside Yap
        env.update(PUSHKIN_WHISPER_PORT="8767", PUSHKIN_WHISPER_EXTERNAL="1")
    cmd = [str(ROOT / ".venv/bin/python"), str(ROOT / "engine/pushkin.py"), "--file", str(wav),
           "--dry-run", str(dry), "--no-cues"]
    for h in holds:
        cmd += ["--hold", h]
    p = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, env=env)
    return [json.loads(l) for l in p.stdout.splitlines() if l.startswith("{")]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--conds", default="clean,room")
    ap.add_argument("--own-whisper", action="store_true")
    ap.add_argument("--control", action="store_true")
    args = ap.parse_args()
    fails = total = 0
    with tempfile.TemporaryDirectory() as tmp:
        for cond in args.conds.split(","):
            for name, voice, segs, expect, contains, extra in CASES:
                if args.control and expect != "nothing":
                    continue
                wav, dry = Path(tmp) / "c.wav", Path(tmp) / "d.jsonl"
                dry.unlink(missing_ok=True)
                holds = build(segs, voice, cond, wav, extra)
                ev = run(wav, dry, [] if args.control else holds, args.own_whisper)
                wakes = [e for e in ev if e.get("state") == "awake"]
                outs = [e for e in ev if e.get("event") in ("sent", "discarded", "cancelled", "error")]
                delivered = dry.read_text().splitlines() if dry.exists() else []
                got = outs[0]["event"] if outs else "nothing"
                text = (outs[0].get("text") or outs[0].get("raw") or outs[0].get("reason") or "") if outs else ""
                if args.control:
                    ok = bool(wakes)
                elif expect == "nothing":
                    ok = not wakes and not outs and not delivered
                else:
                    ok = len(outs) == 1 and got == expect and (not contains or contains in text.lower()) \
                        and len(delivered) == (1 if expect == "sent" else 0)
                total += 1
                fails += not ok
                print(f"{'PASS' if ok else 'FAIL'} [{cond}] {name}: {got} (wakes {len(wakes)}, delivered "
                      f"{len(delivered)}, holds {holds}) | {text}", flush=True)
    print(f"\n{total - fails}/{total} passed")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
