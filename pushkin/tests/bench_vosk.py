#!/usr/bin/env python3
"""Vosk grammar variants on tests/audio: hit = 'pushkin' word with conf >= C."""
import json, sys
from pathlib import Path
import soundfile as sf
from vosk import Model, KaldiRecognizer, SetLogLevel
SetLogLevel(-1)
ROOT = Path(__file__).resolve().parent.parent
clips = sorted((ROOT / "tests/audio").glob("*.wav"))
model = Model(str(ROOT / ".models" / (sys.argv[1] if len(sys.argv) > 1 else "vosk-model-small-en-us-0.15")))
GRAMMARS = {
    "bare": ["pushkin", "[unk]"],
    "distract": ["pushkin", "push", "pushing", "in", "kick", "kin", "cushion", "question", "pocket", "put", "skin",
                 "bush", "putin", "pumpkin", "cousin", "hey", "[unk]"],
}
for gname, g in GRAMMARS.items():
    confs = {}
    for c in clips:
        a, sr = sf.read(c, dtype="int16")
        r = KaldiRecognizer(model, sr, json.dumps(g)); r.SetWords(True)
        words = []
        for i in range(0, len(a), 1600):
            if r.AcceptWaveform(a[i:i + 1600].tobytes()):
                words += json.loads(r.Result()).get("result", [])
        words += json.loads(r.FinalResult()).get("result", [])
        confs[c.name] = max([w["conf"] for w in words if w["word"] == "pushkin"], default=0)
    for C in [0.0, 0.5, 0.7, 0.8, 0.9, 0.95]:
        tp = [k for k, v in confs.items() if k.startswith("pos") and v > C]
        fp = [k for k, v in confs.items() if k.startswith("neg") and v > C]
        print(f"{gname:9s} conf>{C:<4} TP {len(tp)}/20 FP {len(fp)}/20 false {fp}")
    print(gname, {k: round(v, 2) for k, v in confs.items()})
