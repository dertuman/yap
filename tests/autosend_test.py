#!/usr/bin/env python3
"""Auto-send off (the default) vs on, end to end through the real engine (file mode, dry run).

Off: pauses never end a message, the tick repeats every 5 s of quiet, only the end word, a discard
phrase or the long silence (announced by the closing cue) ends it. On: 8 s of quiet sends.
Exit 1 on any failure.
  autosend_test.py [--conds clean,room]
"""
import argparse, json, os, subprocess, sys, tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
from endpoint_test import build  # noqa: E402

SHORT = ["--long-silence", "30", "--closing-warn", "10"]
# (name, voice, segments, engine args, expect, reason, must_contain, min_ticks, closing)
CASES = [
    ("off: 12 s pause mid-thought, then over", "Daniel",
     ["Pushkin. I noticed one thing that", 12.0, "the paywall shows up twice on Android. Over."],
     [], "sent", "phrase", "twice", 2, False),
    ("off: 25 s pause (closing cue at 20 s, speaking keeps it open), then roger", "Moira",
     ["Pushkin. Remind me about", 25.0, "the dentist on Friday. Roger."], SHORT, "sent", "phrase", "dentist", 4, True),
    ("off: forgot the end word, long silence (30 s test value)", "Daniel",
     ["Pushkin. Check whether the release finished."], SHORT, "sent", "long silence", "release", 5, True),
    ("off: forgot the end word, default 120 s", "Samantha",
     ["Pushkin. Add oat milk and eggs to the shopping list."], [], "sent", "long silence", "shopping list", 20, True),
    ("off: woke, said nothing (30 s test value)", "Karen",
     ["Pushkin."], SHORT, "cancelled", "nothing said", None, 5, True),
    ("off: scratch that after a pause", "Daniel",
     ["Pushkin. Tell the team the build is broken", 9.0, "Scratch that."], [], "discarded", None, None, 1, False),
    ("off: whisper-only end word 'Olva'", "Daniel",
     ["Pushkin. Book a table for two on Saturday. Olva."], [], "sent", "phrase", "table", 0, False),
    ("on: forgot the end word sends after 8 s", "Daniel",
     ["Pushkin. Check whether the release finished."], ["--auto-send"], "sent", "silence", "release", 1, False),
]


def run(wav, dry, extra):
    env = dict(os.environ, PUSHKIN_WHISPER_PORT="8767", PUSHKIN_WHISPER_EXTERNAL="1")
    p = subprocess.run([str(ROOT / ".venv/bin/python"), str(ROOT / "engine/pushkin.py"), "--file", str(wav),
                        "--dry-run", str(dry), "--no-cues", *extra], capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, env=env)
    return [json.loads(l) for l in p.stdout.splitlines() if l.startswith("{")]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--conds", default="clean,room")
    args = ap.parse_args()
    fails = total = 0
    with tempfile.TemporaryDirectory() as tmp:
        for cond in args.conds.split(","):
            for name, voice, segs, extra, expect, reason, contains, min_ticks, closing in CASES:
                wav, dry = Path(tmp) / "c.wav", Path(tmp) / "d.jsonl"
                dry.unlink(missing_ok=True)
                build(segs, voice, cond, wav)
                ev = run(wav, dry, extra)
                outs = [e for e in ev if e.get("event") in ("sent", "discarded", "cancelled", "error")]
                ticks = [e["after"] for e in ev if e.get("event") == "nudge"]
                closes = [e for e in ev if e.get("event") == "closing"]
                ended = next((e for e in ev if e.get("state") == "transcribing"), {})
                got = outs[0]["event"] if outs else "nothing"
                text = (outs[0].get("text") or outs[0].get("raw") or "") if outs else ""
                ok = (len(outs) == 1 and got == expect and (not reason or ended.get("reason") == reason)
                      and (not contains or contains in text.lower()) and len(ticks) >= min_ticks
                      and bool(closes) == closing)
                total += 1
                fails += not ok
                print(f"{'PASS' if ok else 'FAIL'} [{cond}] {name}: {got} ({ended.get('reason')}, ticks at "
                      f"{ticks[:6]}{'...' if len(ticks) > 6 else ''} n={len(ticks)}, closing "
                      f"{[c['after'] for c in closes]}) | {text}", flush=True)
    print(f"\n{total - fails}/{total} passed")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
