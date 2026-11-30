#!/usr/bin/env python3
"""Render Pushkin's cues with the Ahorita Sound Suite mallet model (answers.py).

go:     quick rising pair, "I'm listening"
sent:   rising triad, "delivered"
cancel: falling pair, "dropped, nothing sent"
discard: quick falling three-note run, lower and longer than cancel, "thrown away as you asked"
nudge:  one soft note, "still recording, end with over"
closing: two slow low knocks, "long quiet, closing in 10 s unless you speak"

  make_cues.py [name ...]   render only these (existing files stay byte-identical)
"""
import sys
import importlib.util
from pathlib import Path

SUITE = Path.home() / "Music/Ahorita Sound Suite/Sources/answers.py"
spec = importlib.util.spec_from_file_location("answers", SUITE)
answers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(answers)

CUES = {
    "go": (0.36, -8.0, [(0.000, 74, 0.70, 0.035, 0.8), (0.070, 81, 1.00, 0.070, 1.0)]),
    "sent": (0.52, -10.0, [(0.000, 69, 0.60, 0.035, 0.7), (0.075, 73, 0.75, 0.040, 0.8),
                           (0.150, 76, 1.00, 0.090, 1.0)]),
    "cancel": (0.30, -13.0, [(0.000, 64, 0.85, 0.040, 0.27), (0.093, 60, 0.69, 0.050, 0.22)]),
    "discard": (0.42, -12.0, [(0.000, 67, 0.80, 0.030, 0.6), (0.060, 62, 0.70, 0.035, 0.5),
                              (0.120, 55, 0.90, 0.060, 0.45)]),
    "nudge": (0.22, -18.0, [(0.000, 76, 0.60, 0.030, 0.5)]),
    "closing": (0.75, -12.0, [(0.000, 57, 0.85, 0.040, 0.45), (0.300, 57, 0.85, 0.040, 0.45)]),
}

if __name__ == "__main__":
    out = Path(__file__).resolve().parent.parent / "assets"
    out.mkdir(exist_ok=True)
    for name, settings in CUES.items():
        if len(sys.argv) == 1 or name in sys.argv[1:]:
            answers.render(name, *settings, out)
