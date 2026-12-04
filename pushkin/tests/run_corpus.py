#!/usr/bin/env python3
"""Run every corpus clip through the real engine (file mode, dry-run delivery).

Prints per clip: woke?, wake position, end reason, delivered text; then totals and timings.
  run_corpus.py [--wake-on partial|final] [--partial-hits N] [--realtime]
"""
import json, subprocess, sys, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = ROOT / ".venv/bin/python"
man = [l.split("\t") for l in (ROOT / "tests/audio/manifest.tsv").read_text().splitlines()]
extra = sys.argv[1:]
rows, lat = [], []
out = ROOT / "build/corpus-dry.jsonl"
out.parent.mkdir(exist_ok=True)
for name, label, voice, text in man:
    t0 = time.time()
    p = subprocess.run([str(PY), str(ROOT / "engine/pushkin.py"), "--file", str(ROOT / "tests/audio" / name),
                        "--dry-run", str(out), "--no-cues", *extra], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    ev = [json.loads(l) for l in p.stdout.splitlines() if l.startswith("{")]
    awake = next((e for e in ev if e.get("state") == "awake"), None)
    sent = next((e for e in ev if e.get("event") == "sent"), None)
    other = next((e for e in ev if e.get("event") in ("cancelled", "error")), None)
    rows.append((name, label, bool(awake), awake and awake.get("at"), sent and sent.get("reason"),
                 sent["text"] if sent else (other and json.dumps(other)[:120]), text))
    if sent:
        lat.append(sent)
    if p.returncode:
        print(name, "EXIT", p.returncode, p.stderr[-400:])
for r in rows:
    print(f"{r[0]} {r[1]} woke={str(r[2]):5s} at={r[3]} end={r[4]} | {r[5]}\n      said: {r[6]}")
tp = sum(1 for r in rows if r[1] == "pos" and r[2]); fp = sum(1 for r in rows if r[1] == "neg" and r[2])
print(f"\nTOTAL wake TP {tp}/20  FP {fp}/20")
if lat:
    for k in ("endpoint_to_text", "text_to_sent", "wake_to_sent"):
        v = sorted(x[k] for x in lat); print(k, "median", v[len(v) // 2], "max", v[-1])
