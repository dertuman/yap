#!/usr/bin/env python3
"""Wake rate vs background TV loudness: the 10 clean-voice positives re-mixed with a TV news
voice at several gains, run through the engine in file mode (wake only counted)."""
import json, subprocess, sys, tempfile
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
TV = "In other news tonight, the central bank kept interest rates unchanged, and forecasters expect rain across the north by the weekend. "
tmp = Path(tempfile.mkdtemp())
subprocess.run(["say", "-v", "Reed (English (US))", "-o", str(tmp / "tv.aiff"), TV * 3], check=True)
subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(tmp / "tv.aiff"), "-ar", "16000", "-ac", "1", str(tmp / "tv.wav")], check=True)
clean = ["pos01", "pos02", "pos03", "pos04", "pos05", "pos07", "pos09", "pos10", "pos12", "pos16"]
for gain in [0.0, 0.05, 0.1, 0.2, 0.3]:
    hits = 0
    for c in clean:
        out = tmp / f"{c}-{gain}.wav"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(ROOT / "tests/audio" / f"{c}.wav"), "-i", str(tmp / "tv.wav"),
                        "-filter_complex", f"[1]volume={gain}[b];[0][b]amix=inputs=2:duration=first:normalize=0", str(out)], check=True)
        p = subprocess.run([str(ROOT / ".venv/bin/python"), str(ROOT / "engine/pushkin.py"), "--file", str(out), "--dry-run", "/dev/null",
                            "--no-cues"], capture_output=True, text=True, stdin=subprocess.DEVNULL)
        hits += any('"awake"' in l for l in p.stdout.splitlines())
    print(f"TV gain {gain:<4} ({'none' if gain == 0 else f'{20*__import__('math').log10(gain):.0f} dB'}): wake {hits}/{len(clean)}", flush=True)
