#!/usr/bin/env python3
"""Live loop test: the engine listens on a loopback input (BlackHole 2ch) in real time while
each corpus clip plays into it with afplay (default output must be that same loopback).

Measures wake hits / false wakes on live audio plus timings, deliveries go to a dry-run file.
  loop_test.py [--device "BlackHole 2ch"] [clip ...]
"""
import argparse, json, subprocess, sys, threading, time, wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ap = argparse.ArgumentParser()
ap.add_argument("--device", default="BlackHole 2ch")
ap.add_argument("clips", nargs="*")
args = ap.parse_args()

current = subprocess.run(["SwitchAudioSource", "-c", "-t", "output"], capture_output=True, text=True).stdout.strip()
if current != args.device:
    sys.exit(f"default output is not {args.device}; refusing to play test clips out loud")

man = {l.split("\t")[0]: l.split("\t") for l in (ROOT / "tests/audio/manifest.tsv").read_text().splitlines()}
clips = args.clips or list(man)
dry = ROOT / "build/loop-dry.jsonl"
dry.unlink(missing_ok=True)
eng = subprocess.Popen([str(ROOT / ".venv/bin/python"), "-u", str(ROOT / "engine/pushkin.py"), "--device", args.device,
                        "--dry-run", str(dry)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
events = []
def reader():
    for line in eng.stdout:
        if line.startswith("{"):
            e = json.loads(line); e["_rx"] = time.time(); events.append(e)
threading.Thread(target=reader, daemon=True).start()
while not any(e.get("state") == "listening" for e in events):
    time.sleep(0.1)
time.sleep(1)

results = []
for name in clips:
    path = ROOT / "tests/audio" / name
    with wave.open(str(path)) as w:
        dur = w.getnframes() / w.getframerate()
    start = len(events); t0 = time.time()
    subprocess.run(["afplay", str(path)])
    # wait for the pipeline to finish: back to listening after waking, or 1.5 s of quiet
    deadline = time.time() + 20
    while time.time() < deadline:
        ev = events[start:]
        woke = any(e.get("state") == "awake" for e in ev)
        if woke and any(e.get("event") in ("sent", "cancelled", "error") for e in ev):
            break
        if not woke and time.time() - t0 > dur + 1.5:
            break
        time.sleep(0.1)
    time.sleep(0.8)
    ev = events[start:]
    awake = next((e for e in ev if e.get("state") == "awake"), None)
    sent = next((e for e in ev if e.get("event") == "sent"), None)
    # speech in each clip starts after 1.5 s of silence; afplay adds ~0.1 s startup
    rec = {"clip": name, "label": man[name][1], "woke": bool(awake),
           "wake_s_after_word_onset": round(awake["_rx"] - t0 - 1.5, 2) if awake else None,
           "sent_s_after_audio_end": round(sent["_rx"] - (t0 + dur - 2.0), 2) if sent else None,
           "reason": sent and sent["reason"], "text": sent and sent["text"],
           "other": next((e.get("event") + ":" + str(e.get("reason") or e.get("error")) for e in ev
                          if e.get("event") in ("cancelled", "error", "rejected")), None)}
    results.append(rec)
    print(json.dumps(rec, ensure_ascii=False), flush=True)
eng.stdin.write("quit\n"); eng.stdin.flush(); eng.wait(timeout=10)
tp = sum(r["woke"] for r in results if r["label"] == "pos"); fp = sum(r["woke"] for r in results if r["label"] == "neg")
npos = sum(r["label"] == "pos" for r in results); nneg = len(results) - npos
w = sorted(r["wake_s_after_word_onset"] for r in results if r["label"] == "pos" and r["woke"])
s = sorted(r["sent_s_after_audio_end"] for r in results if r["sent_s_after_audio_end"] is not None)
print(f"LIVE wake TP {tp}/{npos} FP {fp}/{nneg}; wake after word onset median {w[len(w)//2] if w else None}s; "
      f"sent after speech end median {s[len(s)//2] if s else None}s max {s[-1] if s else None}s")
(ROOT / "build/loop-results.json").write_text(json.dumps(results, indent=1, ensure_ascii=False))
