#!/usr/bin/env python3
"""Offline wake-word benchmark on tests/audio: sherpa-onnx KWS at several thresholds, Vosk grammar."""
import json, sys, time
from pathlib import Path
import numpy as np, soundfile as sf

ROOT = Path(__file__).resolve().parent.parent
M = ROOT / ".models/sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01"
clips = sorted((ROOT / "tests/audio").glob("*.wav"))


def sherpa(threshold, score, kw=None):
    import sherpa_onnx
    kwfile = ROOT / "build" / "kw.txt"
    kwfile.parent.mkdir(exist_ok=True)
    kwfile.write_text(kw or f"▁P U SH K IN :{score} #{threshold} @PUSHKIN\n")
    spot = sherpa_onnx.KeywordSpotter(tokens=str(M / "tokens.txt"),
        encoder=str(M / "encoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx"),
        decoder=str(M / "decoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx"),
        joiner=str(M / "joiner-epoch-12-avg-2-chunk-16-left-64.int8.onnx"),
        num_threads=1, keywords_file=str(kwfile), keywords_score=score, keywords_threshold=threshold)
    res = {}
    t0 = time.time(); total = 0
    for c in clips:
        a, sr = sf.read(c, dtype="float32"); total += len(a) / sr
        s = spot.create_stream()
        hits = []
        for i in range(0, len(a), 1600):  # 100 ms chunks, like live
            s.accept_waveform(sr, a[i:i + 1600])
            while spot.is_ready(s):
                spot.decode_stream(s)
                r = spot.get_result(s)
                if r:
                    hits.append(round(i / sr, 1)); spot.reset_stream(s)
        res[c.name] = hits
    return res, (time.time() - t0) / total


def vosk_run():
    from vosk import Model, KaldiRecognizer, SetLogLevel
    SetLogLevel(-1)
    m = Model(str(ROOT / ".models/vosk-model-small-en-us-0.15"))
    res = {}
    for c in clips:
        a, sr = sf.read(c, dtype="int16")
        r = KaldiRecognizer(m, sr, json.dumps(["pushkin", "[unk]"]))
        out = []
        for i in range(0, len(a), 1600):
            if r.AcceptWaveform(a[i:i + 1600].tobytes()):
                out.append(json.loads(r.Result())["text"])
        out.append(json.loads(r.FinalResult())["text"])
        res[c.name] = [t for t in out if "pushkin" in t]
    return res


def score(name, res, rtf=None):
    tp = sum(1 for k, v in res.items() if k.startswith("pos") and v)
    fp = sum(1 for k, v in res.items() if k.startswith("neg") and v)
    miss = [k for k, v in res.items() if k.startswith("pos") and not v]
    fa = [k for k, v in res.items() if k.startswith("neg") and v]
    print(f"{name:28s} TP {tp}/20  FP {fp}/20  rtf {rtf or 0:.4f}  miss {miss}  false {fa}")


if __name__ == "__main__":
    for th in [0.05, 0.1, 0.15, 0.2, 0.25, 0.3]:
        for sc in [1.0, 2.0]:
            r, rtf = sherpa(th, sc); score(f"sherpa th={th} score={sc}", r, rtf)
    try:
        score("vosk grammar", vosk_run())
    except Exception as e:
        print("vosk failed", e)
