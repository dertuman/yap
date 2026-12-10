"""End of turn, on device: Silero VAD says when the owner stops making speech sounds, Smart Turn v3
(pipecat-ai, BSD-2, 8 MB int8 ONNX, Whisper-tiny encoder) says from the sound of the last 8 s whether
that pause ends the thought or is a breath in the middle of one.

Both are optional: no onnxruntime or no model files and `load()` returns None, so the engine keeps
its old end word and key behaviour. Features are computed here in numpy (Whisper's log-mel, as the
model was trained), so importing this costs no transformers start-up.

  python turn.py clip.wav [more.wav ...]   print the Smart Turn probability at the end of each clip
  python turn.py mode [smart|word]          show or set how conversation turns end (runtime config.json
                                            "turn_end"; Yap's Pushkin > Send After a Pause sets it per Mac)
    smart  a pause that sounds finished ends the turn (default)
    word   the old way: only "over", "roger", "over and out" or the send key ends it
"""
import json
import sys
import threading
from pathlib import Path

import numpy as np

RATE = 16000
MODEL_DIR = Path(__file__).resolve().parent.parent / ".models" / "smart-turn-v3"
SMART_TURN = "smart-turn-v3.2-cpu.onnx"
SILERO = "silero_vad.onnx"


def _session(path):
    import onnxruntime as ort
    so = ort.SessionOptions()
    so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    so.inter_op_num_threads = 1
    so.intra_op_num_threads = 2
    so.log_severity_level = 3
    so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    return ort.InferenceSession(str(path), sess_options=so, providers=["CPUExecutionProvider"])


def _hz_to_mel(f):
    # Slaney scale, as librosa and transformers' Whisper feature extractor use
    f = np.asarray(f, dtype=np.float64)
    mel = 3.0 * f / 200.0
    log_region = f >= 1000.0
    mel = np.where(log_region, 15.0 + np.log(np.maximum(f, 1e-10) / 1000.0) / (np.log(6.4) / 27.0), mel)
    return mel


def _mel_to_hz(m):
    m = np.asarray(m, dtype=np.float64)
    f = 200.0 * m / 3.0
    return np.where(m >= 15.0, 1000.0 * np.exp((np.log(6.4) / 27.0) * (m - 15.0)), f)


def _mel_filters(n_fft=400, n_mels=80, sr=RATE):
    fft_freqs = np.linspace(0, sr / 2, n_fft // 2 + 1)
    mel_pts = _mel_to_hz(np.linspace(_hz_to_mel(0.0), _hz_to_mel(sr / 2), n_mels + 2))
    fdiff = np.diff(mel_pts)
    slopes = mel_pts[:, None] - fft_freqs[None, :]
    down = -slopes[:-2] / fdiff[:-1, None]
    up = slopes[2:] / fdiff[1:, None]
    fb = np.maximum(0, np.minimum(down, up))
    fb *= (2.0 / (mel_pts[2:n_mels + 2] - mel_pts[:n_mels]))[:, None]  # slaney norm
    return fb.astype(np.float32)  # (n_mels, n_fft//2+1)


_FB = _mel_filters()
_WIN = (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(400) / 400)).astype(np.float32)  # periodic hann


def whisper_features(audio, seconds=8):
    """Whisper log-mel (80 x 100*seconds) of the last `seconds` of float audio, zeros padded in front,
    the waveform normalized to zero mean and unit variance first (do_normalize=True)."""
    n = seconds * RATE
    a = np.asarray(audio, dtype=np.float32)[-n:]
    if len(a) < n:
        a = np.concatenate([np.zeros(n - len(a), np.float32), a])
    a = (a - a.mean()) / np.sqrt(a.var() + 1e-7)
    p = np.pad(a, (200, 200), mode="reflect")
    frames = np.lib.stride_tricks.sliding_window_view(p, 400)[::160]  # n/160 + 1 frames
    spec = np.abs(np.fft.rfft(frames * _WIN, axis=1)) ** 2
    spec = spec[:-1]  # Whisper drops the last frame
    mel = _FB @ spec.T.astype(np.float32)
    logm = np.log10(np.maximum(mel, 1e-10))
    logm = np.maximum(logm, logm.max() - 8.0)
    return ((logm + 4.0) / 4.0).astype(np.float32)


class SmartTurn:
    def __init__(self, path):
        self.s = _session(path)
        self.lock = threading.Lock()

    def prob(self, audio):
        """P(the turn is complete) for 16 kHz audio (int16 or float), the turn so far ending now."""
        a = np.asarray(audio)
        if a.dtype == np.int16:
            a = a.astype(np.float32) / 32768
        feats = whisper_features(a)[None]
        with self.lock:
            out = self.s.run(None, {"input_features": feats})
        return float(np.asarray(out[0]).reshape(-1)[0])


class Vad:
    """Silero VAD (v5/v6 ONNX), fed any chunk size; `speech(chunk)` returns the max speech probability
    over the 32 ms frames completed by this chunk (None if none completed)."""
    FRAME = 512
    CTX = 64

    def __init__(self, path):
        self.s = _session(path)
        self.sr = np.array(RATE, dtype=np.int64)
        self.reset()

    def reset(self):
        self.state = np.zeros((2, 1, 128), dtype=np.float32)
        self.ctx = np.zeros(self.CTX, dtype=np.float32)
        self.buf = np.zeros(0, dtype=np.float32)

    def speech(self, chunk):
        a = np.asarray(chunk)
        if a.dtype == np.int16:
            a = a.astype(np.float32) / 32768
        self.buf = np.concatenate([self.buf, a.astype(np.float32)])
        best = None
        while len(self.buf) >= self.FRAME:
            f, self.buf = self.buf[:self.FRAME], self.buf[self.FRAME:]
            x = np.concatenate([self.ctx, f])[None]
            out, self.state = self.s.run(None, {"input": x, "state": self.state, "sr": self.sr})
            self.ctx = f[-self.CTX:]
            p = float(np.asarray(out).reshape(-1)[0])
            best = p if best is None else max(best, p)
        return best


def load(model_dir=MODEL_DIR):
    """(SmartTurn, Vad factory) or None when onnxruntime or the models are missing."""
    try:
        import onnxruntime  # noqa: F401
    except Exception:
        return None
    st, vad = Path(model_dir) / SMART_TURN, Path(model_dir) / SILERO
    if not (st.exists() and vad.exists()):
        return None
    try:
        return SmartTurn(st), (lambda: Vad(vad))
    except Exception:
        return None


def set_mode(mode=None):
    p = Path(__file__).resolve().parent.parent / "config.json"
    try:
        c = json.loads(p.read_text())
    except (OSError, ValueError):
        c = {}
    if mode:
        c["turn_end"] = mode
        p.write_text(json.dumps(c) + "\n")
    print(f"end of turn: {c.get('turn_end', 'smart')} ({p})")


if __name__ == "__main__":
    import wave
    if sys.argv[1:2] == ["mode"]:
        if sys.argv[2:] and sys.argv[2] not in ("smart", "word"):
            sys.exit("mode: smart or word")
        set_mode(sys.argv[2] if sys.argv[2:] else None)
        sys.exit(0)
    m = load()
    if not m:
        sys.exit("no onnxruntime or no models in " + str(MODEL_DIR))
    for f in sys.argv[1:]:
        with wave.open(f) as w:
            a = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
        print(f"{m[0].prob(a):.3f}  {f}")
