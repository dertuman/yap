#!/usr/bin/env python3
"""Talk-back, end to end. Exit 1 on any failure.

1. wants_reply: which voice messages get a spoken answer.
2. spoken_summary: what is read (short, no links, paths, ids, markdown).
3. Engine (file mode, real Vosk + whisper on Yap's 8767) against a fake t3 that answers like the
   door thread (queued turn, run in progress, reply plus a Stop-hook memory note): the voice is
   rendered to WAVs and whisper must hear the answer in them. Modes off / questions / all.
4. Barge-in, simulated player (pausing silences the echo) and real whisper: the voice's own
   echo (loopback rig at full level, room speakers) never stops it, even when the reply says
   "stop"; "stop", "quiet", "shh", "enough" said 6 dB or more over the echo do, within 2.5 s of
   the word ending; other talk pauses it briefly and it carries on. Said only as loud as the
   speakers (0 dB) is reported, not counted: loudness alone cannot tell it from the echo.
  talkback_test.py [--only 1,2,3,4]
"""
import argparse, json, os, subprocess, sys, tempfile, wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "engine"))
sys.path.insert(0, str(ROOT / "tests"))
os.environ.setdefault("PUSHKIN_WHISPER_PORT", "8767")
os.environ.setdefault("PUSHKIN_WHISPER_EXTERNAL", "1")
import talkback  # noqa: E402
from endpoint_test import build  # noqa: E402

WANTS = [
    ("Did the Ahorita build pass?", "question"),
    ("What's the MRR this week", "question"),
    ("How many people opened the paywall yesterday.", "question"),
    ("Is the release out yet", "question"),
    ("Are there any cards waiting for me", "question"),
    ("Can you check whether the TestFlight build finished", "question"),
    ("Do you know if Isabel replied", "question"),
    ("Tell me what the workers did today.", "asked"),
    ("Read it back to me.", "asked"),
    ("Pushkin, say it out loud.", "asked"),
    ("Add oat milk and eggs to the shopping list.", None),
    ("Remind me to call the bank tomorrow.", None),
    ("Could you make the paywall button blue?", None),
    ("Can you fix the Android checkout bug", None),
    ("Ship the new onboarding to TestFlight.", None),
    ("I noticed the paywall shows up twice on Android.", None),
    ("Make a card for the Yap settings page. What it should do is let me pick the model.", "question"),
]

SUMMARY = [
    ("The build passed. Ahorita 3.5.3 is on TestFlight (commit `8b452df3`), see "
     "[the run](https://github.com/x/y/actions/runs/1). Logs are in ~/Library/Logs/PushkinVoice.log:12. "
     "I also re-ran the Android job.",
     ["The build passed.", "TestFlight"], ["8b452df3", "http", "github.com", "Library", ".log", "`", "[", "(commit"]),
    ("**TLDR:** two cards need you.\n\n- ahorita-paywall: approve the price test\n- voks: the domain renews Friday\n\n"
     "## Details\nLong text here.",
     ["two cards need you."], ["**", "##", "- ", "Long text"]),
    ("Revenue is $1,240 MRR, up 4% since Nov 27. Card [paywall-reach](t3-thread://v2/abc/def) is waiting for "
     "your Approve. Thread 6ab64d4f-71f6-4911-a442-c2fc3598140f has the rest.",
     ["$1,240 MRR", "paywall-reach is waiting"], ["t3-thread", "6ab64d4f"]),
    ("```bash\nscripts/mem add x\n```\nDone, recorded under home/yap-pushkin.", ["Done"], ["scripts/mem", "```", "home/yap"]),
]

FAKE_T3 = r'''#!/usr/bin/env python3
import json, os, sys, time
st = os.environ["FAKE_T3_STATE"]
state = json.load(open(st)) if os.path.exists(st) else {"sent": [], "shows": 0}
a = sys.argv[1:]
if a[:2] == ["thread", "send"]:
    state["sent"].append(sys.stdin.read())
    print("sent")
elif a[:2] == ["thread", "show"]:
    state["shows"] += 1
    msgs, thread = [{"role": "assistant", "runId": "run:9", "text": "Earlier reply, not this one."}], {"activeRunId": "run:9"}
    if state["sent"]:
        n = state["shows"]
        run = "run:10" if n > 1 else None  # first look: still queued behind run 9
        msgs.append({"role": "user", "runId": run, "text": state["sent"][-1]})
        if n > 1:
            thread["activeRunId"] = run if n < 4 else None
            msgs.append({"role": "assistant", "runId": run, "text": "Checking the build now."})
        if n >= 4:
            msgs.append({"role": "assistant", "runId": run, "text": open(os.environ["FAKE_REPLY"]).read()})
            msgs.append({"role": "assistant", "runId": run, "text": "Nothing to record: routine check."})
    print(json.dumps({"thread": thread, "messages": msgs}))
json.dump(state, open(st, "w"))
'''

REPLY = ("Yes, the Ahorita build passed twenty minutes ago and it is on TestFlight now. Commit `8b452df3` is in "
         "[the run](https://github.com/x/y/actions/runs/1). Two cards still need your approval. "
         "The fourth sentence should never be read.")
# (name, clip, mode, expect_speech, must_hear)
ENGINE = [
    ("question, default mode: reply read", "Pushkin. Did the Ahorita build pass? Over.", "questions", True,
     ["build passed", "flight"]),
    ("asked to be told", "Pushkin. Tell me how the Ahorita build went. Over.", "questions", True, ["build passed"]),
    ("instruction, default mode: silent", "Pushkin. Add oat milk and eggs to the shopping list. Over.", "questions",
     False, None),
    ("question, talk-back off: silent", "Pushkin. Did the Ahorita build pass? Over.", "off", False, None),
    ("instruction, everything mode: read", "Pushkin. Ship the onboarding to TestFlight. Over.", "all", True,
     ["build passed"]),
]


def check(ok, label, detail="", info=False):
    """info: reported, not counted (a known limit, see the docstring)."""
    print(f"{('ok  ' if ok else 'miss') + ' INFO' if info else 'PASS' if ok else 'FAIL'} {label}"
          f"{' | ' + detail if detail else ''}", flush=True)
    return None if info else ok


def part1():
    return [check(talkback.wants_reply(t) == want, f"wants {t!r}", f"got {talkback.wants_reply(t)}")
            for t, want in WANTS]


def part2():
    res = []
    for reply, must, never in SUMMARY:
        s = talkback.spoken_summary(reply)
        n = len(talkback.sentences_of(s))
        ok = all(m in s for m in must) and not any(x in s for x in never) and n <= 3 and len(s) <= 330
        res.append(check(ok, f"summary {reply[:40]!r}", s))
    return res


def whisper_wavs(d):
    import pushkin
    w = pushkin.Whisper()
    out = []
    for f in sorted(Path(d).glob("s*.wav")):
        with wave.open(str(f)) as r:
            a = np.frombuffer(r.readframes(r.getnframes()), dtype=np.int16).astype(np.float32)
            rate = r.getframerate()
        x = np.interp(np.arange(0, len(a), rate / 16000), np.arange(len(a)), a).astype(np.int16)
        out.append(w.transcribe(x, languages=("en",)).replace("\n", " "))
    w.stop()  # its server would outlive the test
    return " ".join(out)


def part3():
    res = []
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        fake = tmp / "t3"
        fake.write_text(FAKE_T3)
        fake.chmod(0o755)
        (tmp / "reply.txt").write_text(REPLY)
        for name, clip, mode, expect_speech, must in ENGINE:
            state, out = tmp / "state.json", tmp / "say"
            state.unlink(missing_ok=True)
            out.mkdir(exist_ok=True)
            for f in out.iterdir():
                f.unlink()
            wav = tmp / "c.wav"
            build([clip], "Daniel", "clean", wav)
            env = dict(os.environ, FAKE_T3_STATE=str(state), FAKE_REPLY=str(tmp / "reply.txt"),
                       PUSHKIN_THREAD="test-thread", PUSHKIN_SPEAK_OUT=str(out))
            p = subprocess.run([str(ROOT / ".venv/bin/python"), str(ROOT / "engine/pushkin.py"), "--file", str(wav),
                                "--no-cues", "--t3-bin", str(fake), "--talkback", mode, "--auto-send",
                                "--reply-timeout", "60"], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                               env=env, timeout=300)
            ev = [json.loads(l) for l in p.stdout.splitlines() if l.startswith("{")]
            sent = [e for e in ev if e.get("event") == "sent"]
            speaking = [e for e in ev if e.get("event") == "speaking"]
            spoken = [e for e in ev if e.get("event") == "spoken"]
            holds = [e.get("who") for e in ev if e.get("event") in ("hold", "release")]
            if not expect_speech:
                ok = len(sent) == 1 and not speaking and not list(out.iterdir())
                res.append(check(ok, f"engine {name}", f"sent {len(sent)}, talkback {sent[0].get('talkback') if sent else '-'}"))
                continue
            said = speaking[0]["text"] if speaking else ""
            heard = whisper_wavs(out).lower()
            ok = (len(sent) == 1 and len(speaking) == 1 and len(spoken) == 1 and holds == ["speech", "speech"]
                  and "fourth sentence" not in said and "8b452df3" not in said and "Nothing to record" not in said
                  and "Checking the build" not in said and all(m in heard for m in must))
            res.append(check(ok, f"engine {name}", f"read {said!r} | whisper heard {heard!r} | holds {holds}"
                             + ("" if ok else f" | stderr {p.stderr[-300:]}")))
    return res


def tts_16k(text, sid, tmp):
    """The voice's sentences at 16 kHz, as int16-scale floats."""
    d = tmp / f"tts{sid}"
    d.mkdir(exist_ok=True)
    for f in d.iterdir():
        f.unlink()
    subprocess.run([str(ROOT / ".venv/bin/python"), str(ROOT / "engine/talkback.py"), "speak", "--sid", str(sid),
                    "--out", str(d)], input=text, capture_output=True, text=True, check=True)
    parts = []
    for f in sorted(d.glob("s*.wav")):
        with wave.open(str(f)) as r:
            a = np.frombuffer(r.readframes(r.getnframes()), dtype=np.int16).astype(np.float32)
            rate = r.getframerate()
        parts.append(np.interp(np.arange(0, len(a), rate / 16000), np.arange(len(a)), a))
    return parts


def say_16k(voice, text, tmp):
    p = tmp / "say.wav"
    subprocess.run(["say", "-v", voice, "-o", str(p), "--data-format=LEI16@16000", text], check=True)
    with wave.open(str(p)) as r:
        return np.frombuffer(r.readframes(r.getnframes()), dtype=np.int16).astype(np.float32)


def active_rms(x):
    """Loudness of the speech parts only (frames within 20 dB of the loudest)."""
    f = np.sqrt(np.mean(x[:len(x) // 1600 * 1600].reshape(-1, 1600) ** 2, axis=1))
    return float(np.sqrt(np.mean(f[f > f.max() / 10] ** 2)))


def echo_path(x, path):
    """What the mic hears of the voice. loopback: the BlackHole test rig (exact, full level);
    room: laptop speakers into the laptop mic (quieter, 60 ms late, smeared by the room);
    volknob: MacBook speakers behind BlackHole + VolKnob EQ (250 ms late, steep speaker EQ);
    near_mic: loud MacBook speakers right by the mic (150 ms late, EQ, ~0.12 RMS);
    headphones: nothing."""
    if path == "loopback":
        return x
    if path == "headphones":
        return np.zeros_like(x)
    if path in ("volknob", "near_mic"):
        f = np.fft.rfftfreq(len(x), 1 / 16000)
        H = np.ones_like(f)
        H[f < 400] *= 0.08
        H[(f >= 400) & (f < 1200)] *= 0.4
        H[(f >= 1200) & (f < 4000)] *= 2.5
        H[f >= 4000] *= 0.5
        y = np.fft.irfft(np.fft.rfft(x) * H, n=len(x))
        rng = np.random.default_rng(11)
        ir = rng.normal(0, 1, 2400) * np.exp(-np.arange(2400) / 550)
        ir[0] += 3.0
        y = np.convolve(y, ir / np.sqrt(np.sum(ir ** 2)))[:len(x)]
        target = 0.12 if path == "near_mic" else 0.024
        y = y * (target / max(active_rms(y) / 32768.0, 1e-6))
        d = int((150 if path == "near_mic" else 250) * 16)
        return np.concatenate([np.zeros(d), y])[:len(x)]
    rng = np.random.default_rng(7)
    ir = rng.normal(0, 1, 2400) * np.exp(-np.arange(2400) / 500)
    ir[0] += 6
    y = np.convolve(x, ir / np.abs(ir).sum() * 2.0)[:len(x)]
    return np.concatenate([np.zeros(960), y])[:len(x)] * 0.5


class SimTalker:
    """The engine's Talker.listen/decide against a simulated player: pausing really silences
    the echo, resuming carries on where it paused, whisper is the real one."""

    def __init__(self, whisper):
        import pushkin
        self.P = pushkin
        self.whisper = whisper

    def run(self, sentences, text, path, owner=None, owner_at=2.0, end="smart"):
        """end: the engine's end of turn in conversation mode. smart: talking over the voice with
        something to say takes the floor; word: the old pause, whisper, stop or resume."""
        P = self.P
        t = P.Talker.__new__(P.Talker)
        t.e = type("E", (), {"whisper": self.whisper, "args": type("A", (), {"file": False})(),
                             "cues": type("C", (), {"play": lambda *_: None})(),
                             "mode": "converse", "turn_end_mode": lambda self: end})()
        t.lock = __import__("threading").Lock()
        t.queue = []
        t.reset_listener(talkback.normalize(text))
        state = {"paused": False, "killed": False, "resumed": []}
        t.proc = type("Proc", (), {"poll": lambda self: 0, "terminate": lambda self: None})()

        def ctl(c):
            if c == "pause":
                state["paused"] = True
            elif c == "resume":
                state["paused"] = False
            elif c == "stop":
                state["killed"] = True
        t.control = ctl
        t.run_check = t.decide  # synchronous: the simulated clock waits for whisper
        gap = np.zeros(4800)
        ref = np.concatenate([np.concatenate([s, gap]) for s in sentences])
        starts = np.cumsum([0] + [len(s) + len(gap) for s in sentences])[:-1]
        envs = [talkback.envelope(s / 32768 * 1.0, 16000) for s in sentences]
        bands = [talkback.band_envelope(s / 32768 * 1.0, 16000) for s in sentences]
        echo = echo_path(ref, path)
        rng = np.random.default_rng(3)
        pos, k, i = 0, 0, 0
        stop_at = None
        def going():
            if state["killed"]:  # took the floor: the owner's words go on being collected for a while
                return t.taken is not None and len(t.taken) < 30
            return pos < len(ref)
        while going() and i < 2000:
            now = (i + 1) * 0.1
            if state["paused"] or state["killed"]:
                e = np.zeros(1600)
            else:
                while k < len(starts) and pos >= starts[k]:
                    t.add_sched(now - 0.1 - (pos - starts[k]) / 16000, envs[k], bands[k])
                    k += 1
                e = echo[pos:pos + 1600]
                e = np.pad(e, (0, 1600 - len(e)))
                pos += 1600
            mic = e + rng.normal(0, 25, 1600)
            if owner is not None:
                o0 = int(owner_at * 16000)
                seg = owner[max(0, i * 1600 - o0):max(0, (i + 1) * 1600 - o0)]
                if i * 1600 + 1600 > o0 and len(seg):
                    start = max(0, o0 - i * 1600)
                    mic[start:start + len(seg)] += seg[:1600 - start]
            t.listen(now, np.clip(mic, -32768, 32767).astype(np.int16))
            if state["killed"] and stop_at is None:
                stop_at = now
            i += 1
        floor = t.take_floor()
        heard = None
        if floor:
            heard = self.whisper.transcribe(np.concatenate(floor), languages=("en",))
        return {"stopped": state["killed"], "at": stop_at, "by": t.stopped_by, "barge_ins": t.barge_ins,
                "floor": heard}


def part4():
    import pushkin
    res = []
    whisper = pushkin.Whisper()
    sim = SimTalker(whisper)
    replies = [
        "Yes, the Ahorita build passed twenty minutes ago and it is on TestFlight now. Two cards still need your approval.",
        "The paywall test should stop on Friday, so keep quiet about the price until then. That is enough data.",
        "Pushkin heard you. The release is out, and the Android build is still running. I will tell you when it stops.",
        "Revenue is about fifty dollars a month. The bottleneck is paywall reach, only twenty three percent of new users see it.",
        "Okay, done. The shop page loads in two seconds now. I pushed the fix and checked it on your phone.",
    ]
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        voices = {(sid, r): tts_16k(r, sid, tmp) for sid in (3, 26) for r in replies}
        for path in ("loopback", "room", "volknob", "near_mic", "headphones"):
            for (sid, r), sents in voices.items():
                out = sim.run(sents, r, path)
                ok = not out["stopped"] and out["barge_ins"] == 0
                res.append(check(ok, f"[{path}] voice {sid} never cuts itself off: {r[:44]!r}",
                                 f"barge-ins {out['barge_ins']}" + (f", stopped by {out['by']}" if out["stopped"] else "")))
        sents = voices[(3, replies[0])]
        for path in ("loopback", "room", "headphones"):
            for voice, word in [("Daniel", "Stop."), ("Samantha", "Stop."), ("Moira", "Quiet."), ("Karen", "Shh."),
                                ("Daniel", "Okay, stop."), ("Samantha", "Enough."), ("Daniel", "Pushkin, stop.")]:
                # Level: the owner's speech loudness over the echo's (6 and 10 dB, a person at the
                # laptop over its speakers at a normal volume; 0 dB, speakers turned up). With
                # headphones there is no echo, so it is relative to the voice itself.
                for level in {"loopback": (3.0, 2.0, 1.0), "room": (3.0, 2.0, 1.0), "headphones": (0.5,)}[path]:
                    w = say_16k(voice, word, tmp)
                    w = w / active_rms(w) * active_rms(echo_path(np.concatenate(sents), path)
                                                       if path != "headphones" else np.concatenate(sents)) * level
                    out = sim.run(sents, replies[0], path, owner=w, owner_at=2.0)
                    end = 2.0 + len(w) / 16000
                    ok = out["stopped"] and out["at"] is not None and out["at"] <= end + 2.5
                    db = 20 * np.log10(level)
                    # Known limits: as loud as the speakers is beyond telling apart by loudness;
                    # `say`'s "Shh" is a faint hiss next to a real one.
                    info = (path != "headphones" and level <= 1.0) or (word == "Shh." and path == "room")
                    res.append(check(ok, f"[{path}] {voice} says {word!r} {db:+.0f} dB over the "
                                         f"{'voice' if path == 'headphones' else 'echo'}",
                                     f"stopped {round(out['at'] - end, 1) if out['at'] else '-'}s after the word, by "
                                     f"{out['by']}, barge-ins {out['barge_ins']}", info=info))
            for voice, words in [("Daniel", "Yes, I know."), ("Samantha", "Hmm, okay, interesting."),
                                 ("Karen", "Right, right."), ("Moira", "Mm-hmm, sure.")]:
                w = say_16k(voice, words, tmp)
                w = w / active_rms(w) * active_rms(np.concatenate(sents)) * 0.5
                out = sim.run(sents, replies[0], path, owner=w, owner_at=2.0)
                res.append(check(not out["stopped"], f"[{path}] {voice} says {words!r}: carries on",
                                 f"barge-ins {out['barge_ins']}" + (f", stopped by {out['by']}" if out["stopped"] else "")))
            # Talking over it with something to say: the voice stops (no stop word needed) and the
            # owner's words, from the first one, are the next turn.
            for voice, words, key in [("Daniel", "Wait, what about the iOS build?", "ios"),
                                      ("Samantha", "Actually, make it Thursday instead.", "thursday"),
                                      ("Karen", "No, I meant the other paywall test.", "meant"),
                                      ("Rishi", "Can you check the Android logs first?", "logs")]:
                w = say_16k(voice, words, tmp)
                w = w / active_rms(w) * active_rms(echo_path(np.concatenate(sents), path)
                                                   if path != "headphones" else np.concatenate(sents)) * \
                    (0.5 if path == "headphones" else 2.0)
                out = sim.run(sents, replies[0], path, owner=w, owner_at=2.0)
                got = (out["floor"] or "").lower()
                ok = out["stopped"] and "(floor)" in (out["by"] or "") and key in got
                res.append(check(ok, f"[{path}] {voice} says {words!r}: takes the floor",
                                 f"stopped by {out['by']}, next turn heard {out['floor']!r}"))
                old = sim.run(sents, replies[0], path, owner=w, owner_at=2.0, end="word")
                res.append(check(not old["stopped"], f"[{path}] {voice} says {words!r}, word mode: carries on "
                                 "(the old behaviour)", f"stopped by {old['by']}", info=True))
    whisper.stop()
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="1,2,3,4")
    args = ap.parse_args()
    parts = {"1": part1, "2": part2, "3": part3, "4": part4}
    res = []
    for k in args.only.split(","):
        print(f"--- part {k}", flush=True)
        res += parts[k]()
    counted = [r for r in res if r is not None]
    print(f"\n{sum(counted)}/{len(counted)} passed ({len(res) - len(counted)} informational)")
    sys.exit(0 if all(counted) else 1)


if __name__ == "__main__":
    main()
