#!/usr/bin/env python3
"""Conversation end of turn, end to end through the real engine (file mode, dry run, no voice): the old
end word ("over") against the smart end (Silero VAD + Smart Turn + whisper's text, continuation window).

Each case is say segments joined by pauses, rendered clean and in a "room" (reverb, laptop-mic band,
noise). For each it counts what the owner would live with:
  ok       one turn, all of it, ended without the key
  merged   ended early but the owner's next words continued it (one request, a little late)
  cut      ended early and what followed became another turn (half a thought sent)
  missed   never ended: the owner would have had to press the key
  dropped  "scratch that" threw it away (expected for those cases)

  turn_end_test.py [--modes word,smart] [--conds clean,room] [--port 8796] [--only <name part>]
Silent: nothing plays. Local only: whisper.cpp on a test port (never Yap's 8767).
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
from endpoint_test import build  # noqa: E402

# (name, voice, segments (text or pause seconds), expect: "turn" or "dropped", words the final text needs)
CASES = [
    # "over" in the middle of a thought, then a pause
    ("over mid-sentence: hand it over", "Daniel", ["Pushkin. Hand it over", 1.5, "to Dan when he gets back."],
     "turn", ["gets back"]),
    ("over mid-sentence: start it over", "Samantha",
     ["Pushkin. Start it over", 1.2, "but this time with the new logo."], "turn", ["logo"]),
    ("over mid-sentence: look over", "Karen",
     ["Pushkin. Can you look over the pricing page", 1.0, "and tell me what's confusing?"], "turn", ["confusing"]),
    ("over mid-sentence: game over", "Rishi",
     ["Pushkin. When the game is over", 2.0, "show the score screen first."], "turn", ["score"]),
    # long pauses mid-thought
    ("pause after 'and'", "Daniel",
     ["Pushkin. Check the paywall and", 2.5, "the onboarding screens on Android."], "turn", ["onboarding"]),
    ("pause after 'to'", "Moira", ["Pushkin. Send the draft to", 2.0, "Isabel and Carla."], "turn", ["carla"]),
    ("pause after 'the thing is'", "Daniel",
     ["Pushkin. So the thing is", 3.0, "the build keeps failing on the release branch."], "turn", ["release"]),
    ("thinking: 'um'", "Samantha",
     ["Pushkin. Book a table for, um", 2.0, "two people tomorrow at eight."], "turn", ["people"]),
    ("pause 4 s after a comma", "Karen",
     ["Pushkin. I noticed one thing,", 4.0, "the paywall shows up twice on Android."], "turn", ["twice"]),
    ("door: going on after a pause", "Daniel",
     ["Pushkin. Tell the door to check the paywall spacing.", 1.8, "On small phones only."], "turn", ["small phones"]),
    # several sentences, pauses between them
    ("three sentences", "Daniel",
     ["Pushkin. The paywall shows twice.", 1.2, "It only happens on Android.", 1.0, "Can you open a card for it?"],
     "turn", ["paywall", "card"]),
    ("two sentences, 2 s apart", "Moira",
     ["Pushkin. Move my three o'clock to Friday.", 2.0, "And tell Carla."], "turn", ["friday", "carla"]),
    # finished turns: should end, fast
    ("short question", "Daniel", ["Pushkin. What time is it?"], "turn", ["time"]),
    ("short command", "Samantha", ["Pushkin. Open Chrome."], "turn", ["chrome"]),
    ("timer", "Rishi", ["Pushkin. Set a timer for five minutes."], "turn", ["timer"]),
    ("ends on 'over' (finished)", "Karen", ["Pushkin. Move the meeting over."], "turn", ["meeting"]),
    # explicit end words still work
    ("', over.' at the end", "Daniel", ["Pushkin. Tell Carla the build is ready, over."], "turn", ["carla"]),
    ("over and out", "Samantha", ["Pushkin. Check the release status. Over and out."], "turn", ["release"]),
    ("scratch that", "Karen", ["Pushkin. Remind me to call the bank, scratch that."], "dropped", []),
]


def run(wav, mode, port):
    env = dict(os.environ, PUSHKIN_WHISPER_PORT=str(port))
    env.pop("PUSHKIN_WHISPER_EXTERNAL", None)
    with tempfile.TemporaryDirectory() as tmp:
        p = subprocess.run([str(ROOT / ".venv/bin/python"), str(ROOT / "engine/pushkin.py"), "--file", str(wav),
                            "--mode", "converse", "--turn-end", mode, "--no-voice", "--no-cues", "--file-pad", "9",
                            "--dry-run", str(Path(tmp) / "d.jsonl")],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL, env=env, timeout=300)
    return [json.loads(l) for l in p.stdout.splitlines() if l.startswith("{")]


def judge(ev, expect, need):
    utts = [e for e in ev if e.get("event") == "utterance"]
    drops = [e for e in ev if e.get("event") == "discarded"]
    if expect == "dropped":
        return ("dropped" if drops and not utts else "cut"), (drops or utts or [{}])[-1]
    if not utts:
        return "missed", (drops or [{}])[-1]
    last = utts[-1]
    text = (last.get("text") or "").lower()
    whole = all(w in text for w in need)
    if last.get("reason") in ("eof", "max length"):
        return "missed", last
    if len(utts) == 1:
        return ("ok" if whole else "cut"), last
    # more than one: rescued only if each later one continued the one before
    if all(u.get("continues") == prev.get("turn") for prev, u in zip(utts, utts[1:])) and whole:
        return "merged", last
    return "cut", utts[0]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--modes", default="word,smart")
    ap.add_argument("--conds", default="clean,room")
    ap.add_argument("--port", type=int, default=8796)
    ap.add_argument("--only")
    ap.add_argument("--json", help="write every result here")
    args = ap.parse_args()
    cases = [c for c in CASES if not args.only or args.only in c[0]]
    results = []
    with tempfile.TemporaryDirectory() as tmp:
        for cond in args.conds.split(","):
            for name, voice, segs, expect, need in cases:
                wav = Path(tmp) / f"{abs(hash((name, cond)))}.wav"
                build(segs, voice, cond, wav)
                for mode in args.modes.split(","):
                    ev = run(wav, mode, args.port)
                    got, e = judge(ev, expect, need)
                    ms = int(e["pause_s"] * 1000) if e.get("pause_s") is not None else None
                    results.append({"case": name, "cond": cond, "mode": mode, "got": got, "reason": e.get("reason"),
                                    "endpoint_ms": ms, "prob": e.get("turn_prob"), "text": e.get("text") or e.get("raw")})
                    good = got == ("dropped" if expect == "dropped" else "ok") or got == "merged"
                    print(f"{'PASS' if good else 'FAIL'} [{mode:5} {cond:5}] {name}: {got} ({e.get('reason')}, "
                          f"endpoint {ms} ms, p={e.get('turn_prob')}) | {e.get('text') or e.get('raw') or ''}",
                          flush=True)
    print()
    for mode in args.modes.split(","):
        r = [x for x in results if x["mode"] == mode]
        count = {k: sum(x["got"] == k for x in r) for k in ("ok", "merged", "cut", "missed", "dropped")}
        lat = sorted(x["endpoint_ms"] for x in r if x["got"] == "ok" and x["endpoint_ms"] is not None)
        med = lat[len(lat) // 2] if lat else None
        print(f"{mode:6} {len(r)} runs: " + ", ".join(f"{k} {v}" for k, v in count.items())
              + f", median end {med} ms")
    if args.json:
        Path(args.json).write_text(json.dumps(results, indent=1))


if __name__ == "__main__":
    main()
