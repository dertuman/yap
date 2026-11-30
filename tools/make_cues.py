#!/usr/bin/env python3
"""Render Pushkin's cues with the Ahorita Sound Suite mallet model (answers.py).

go:     quick rising pair, "I'm listening"
sent:   rising triad, "delivered"
cancel: falling pair, "dropped, nothing sent"
"""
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
}

if __name__ == "__main__":
    out = Path(__file__).resolve().parent.parent / "assets"
    out.mkdir(exist_ok=True)
    for name, settings in CUES.items():
        answers.render(name, *settings, out)
