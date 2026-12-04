#!/usr/bin/env python3
"""Which discard phrase does the pipeline hear reliably at the end of an instruction?

For every candidate phrase, voice and condition, renders
  "Pushkin. <instruction>, <phrase>."
with `say`, then checks
  whisper: does the real transcript + engine.discard_phrase() see the discard?
  vosk:    does the small model's live text end on it (ends recording at once, no wait)?
Conditions: clean, room (reverb + laptop-mic band + pink noise at ~15 dB SNR, -10 dB level),
fast (say rate 230). Local only, no paid models.
  abort_phrases.py [--voices N] [--phrases "scratch that,never mind"]
"""
import argparse, json, os, subprocess, sys, tempfile, wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "engine"))
os.environ.setdefault("PUSHKIN_WHISPER_PORT", "8792")  # never the installed app's server
import pushkin  # noqa: E402

CANDIDATES = ["scratch that", "Pushkin, scratch that", "scratch that, Pushkin", "never mind",
              "never mind, Pushkin", "strike that", "delete that", "discard", "forget it", "abort",
              "don't send"]
VOICES = ["Daniel", "Samantha", "Karen", "Moira", "Rishi", "Fred", "Kathy", "Ralph",
          "Eddy (English (UK))", "Flo (English (US))", "Reed (English (US))", "Shelley (English (UK))",
          "Sandy (English (US))", "Rocko (English (US))", "Grandpa (English (UK))", "Tara (English (India))"]
INSTRUCTIONS = ["Remind me to call the bank tomorrow", "Tell the team the build is broken",
                "Open a card for the referral bug", "Check whether the release finished"]


def render(voice, text, wav, cond):
    with tempfile.TemporaryDirectory() as tmp:
        aiff = Path(tmp) / "s.aiff"
        cmd = ["say", "-v", voice, "-o", str(aiff)] + (["-r", "230"] if cond == "fast" else []) + [text]
        subprocess.run(cmd, check=True)
        af = "adelay=1500,apad=pad_dur=2"
        if cond == "room":
            af = ("aecho=0.8:0.7:40|70:0.35|0.2,highpass=f=180,lowpass=f=5500,volume=-10dB," + af)
            subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(aiff), "-f", "lavfi", "-i",
                            "anoisesrc=color=pink:amplitude=0.012:r=16000", "-filter_complex",
                            f"[0]{af}[a];[a][1]amix=inputs=2:duration=first:normalize=0", "-ar", "16000",
                            "-ac", "1", str(wav)], check=True)
            return
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(aiff), "-ar", "16000", "-ac", "1",
                        "-af", af, str(wav)], check=True)


def read(wav):
    with wave.open(str(wav)) as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)


def vosk_tail(model, pcm):
    from vosk import KaldiRecognizer
    rec = KaldiRecognizer(model, 16000)
    words = []
    for i in range(0, len(pcm), 1600):
        if rec.AcceptWaveform(pcm[i:i + 1600].tobytes()):
            words += json.loads(rec.Result()).get("text", "").split()
    words += json.loads(rec.FinalResult()).get("text", "").split()
    return words


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--voices", type=int, default=len(VOICES))
    ap.add_argument("--phrases")
    ap.add_argument("--conds", default="clean,room,fast")
    args = ap.parse_args()
    phrases = args.phrases.split(",") if args.phrases else CANDIDATES
    from vosk import Model, SetLogLevel
    SetLogLevel(-1)
    model = Model(str(pushkin.VOSK_MODEL))
    wh = pushkin.Whisper()
    results = {}
    misses = []
    try:
        with tempfile.TemporaryDirectory() as tmp:
            for phrase in phrases:
                for cond in args.conds.split(","):
                    for i, voice in enumerate(VOICES[:args.voices]):
                        text = f"Pushkin. {INSTRUCTIONS[i % len(INSTRUCTIONS)]}, {phrase}."
                        wav = Path(tmp) / "c.wav"
                        render(voice, text, wav, cond)
                        pcm = read(wav)
                        raw = wh.transcribe(pcm)
                        base = [phrase.replace("Pushkin", "").strip(", ")]
                        w_ok = pushkin.discard_phrase(raw, base)
                        v_ok = pushkin.ends_with_discard_phrase(vosk_tail(model, pcm), base)
                        r = results.setdefault(phrase, {}).setdefault(cond, [0, 0, 0])
                        r[0] += w_ok
                        r[1] += v_ok
                        r[2] += 1
                        if not w_ok:
                            misses.append((phrase, cond, voice, raw))
    finally:
        wh.stop()
    print(f"{'phrase':26s} " + " ".join(f"{c:>15s}" for c in args.conds.split(",")) + "   whisper total")
    for phrase, by in results.items():
        cells = [f"w{v[0]:2d}/{v[2]} v{v[1]:2d}/{v[2]}" for v in by.values()]
        tw = sum(v[0] for v in by.values()); n = sum(v[2] for v in by.values())
        print(f"{phrase:26s} " + " ".join(f"{c:>15s}" for c in cells) + f"   {tw}/{n} ({100 * tw / n:.0f}%)")
    print("\nwhisper misses:")
    for m in misses:
        print("  ", m)


if __name__ == "__main__":
    main()
