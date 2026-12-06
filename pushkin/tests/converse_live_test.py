#!/usr/bin/env python3
"""Live test of Mac Pushkin's conversation mode inside the installed Yap. SILENT: nothing is played.

Restarts Yap with its engine in test mode: requests are synthesized to WAV files (say -o, no sound)
and dropped in the engine's --inbox, which feeds them through the same wake word, recording and
transcription as the mic; every reply and cue goes to WAV files in --tts-sink, never a speaker.
No microphone, no BlackHole, no output-device or volume change. Send and Cancel are pressed through
the same Yap path as the hotkey and Escape (a distributed notification).
Each scenario reads its outcome from ~/Library/Logs/PushkinTurns.jsonl (route, timings) and
~/Library/Logs/PushkinVoice.log. Restores Yap afterwards.
  converse_live_test.py [name substring ...]
"""
import json, re, subprocess, sys, tempfile, time, wave
from pathlib import Path

LOG = Path.home() / "Library/Logs/PushkinVoice.log"
TURNS = Path.home() / "Library/Logs/PushkinTurns.jsonl"
DOMAIN = "com.alexk.yap"
POST = r'''
import Foundation
DistributedNotificationCenter.default().postNotificationName(.init("com.alexk.yap.pushkin." + CommandLine.arguments[1]),
                                                             object: nil, userInfo: nil, deliverImmediately: true)
'''

# (name, steps, check) . steps: ("say", text) plays it, ("wait", s), ("until", needle, timeout)
# waits for a log needle. check(turns, log) -> (ok, note) over what the scenario produced.
def route_is(*routes):
    def f(turns, log):
        got = [t.get("route") for t in turns if t.get("kind") == "turn"]
        return (any(r in got for r in routes), f"routes={got}")
    return f


def all_of(*checks):
    def f(turns, log):
        rs = [c(turns, log) for c in checks]
        return all(r[0] for r in rs), " ".join(r[1] for r in rs)
    return f


def log_has(needle):
    return lambda turns, log: (needle in log, f"log has {needle!r}: {needle in log}")


def turn_field(key, pred, label):
    def f(turns, log):
        vals = [t.get(key) for t in turns if t.get("kind") == "turn" and key in t]
        return (any(pred(v) for v in vals), f"{label}={vals}")
    return f


def turn_count(n):
    def f(turns, log):
        got = len([t for t in turns if t.get("kind") == "turn"])
        return (got == n, f"turns={got}")
    return f


def trace_kind(kind):
    def f(turns, log):
        n = [t for t in turns if t.get("kind") == kind]
        return (bool(n), f"{kind}={len(n)}")
    return f


SCRATCH = Path(tempfile.mkdtemp(prefix="pushkin-live-")) / "pushkin-scratch.txt"


def chrome(script):
    return subprocess.run(["osascript", "-e", f'tell application "Google Chrome"\n{script}\nend tell'],
                          capture_output=True, text=True).stdout.strip()


def setup_tabs():
    for u in ("https://example.com/", "https://www.wikipedia.org/"):
        subprocess.run(["open", "-a", "Google Chrome", u])
        time.sleep(2.5)


def front_tab_is(title):
    def f(turns, log):
        got = chrome("get title of active tab of front window")
        return (title in got, f"front tab={got!r}")
    return f


def setup_scratch():
    SCRATCH.write_text("scratch file for the Pushkin live test\n")
    subprocess.run(["open", "-R", str(SCRATCH)])
    time.sleep(2)


def scratch_kept(turns, log):
    return (SCRATCH.exists(), f"scratch file kept={SCRATCH.exists()}")


def cleanup():
    # Only the tabs this test opened (AppleScript does not see every Chrome window; AX does).
    yap = Path(__file__).resolve().parents[2] / "yap/Sources/AX.swift"
    exe = Path(tempfile.mkdtemp()) / "close"
    if subprocess.run(["swiftc", str(yap), str(Path(__file__).parent / "tools/close_test_tabs.swift"), "-o", str(exe)],
                      capture_output=True).returncode == 0:
        print(subprocess.run([str(exe), "Example Domain", "Wikipedia", "Design sync", "Meet"],
                             capture_output=True, text=True).stdout.strip())


SCENARIOS = [
    ("meetings", [("say", "Pushkin. Do I have any meetings today?"), ("send",), ("until", "conv voice-done", 20)],
     route_is("meetings", "meetings+open")),
    ("pauses never send, the key does",
     [("say", "Pushkin. Open my [[slnc 3000]] Downloads folder [[slnc 3000]] in Finder."), ("wait", 6),
      ("check", "no turn before Send"), ("send",), ("wait", 5)],
     all_of(route_is("folder", "agent"), turn_count(1))),  # whisper may glue words across a 3 s pause
    # Spoken end words (owner, 01.12 23:02 and 23:20): no key is pressed in these four.
    ("over sends without a key",
     [("say", "Pushkin. Open a card for the referral bug, over."), ("until", " heard (", 15),
      ("until", "conv voice-done", 40)],
     all_of(turn_count(1), turn_field("text", lambda t: "referral" in t.lower() and not re.search(r"\bover\W*$", t, re.I),
                                      "text"))),
    ("scratch that drops it",
     [("say", "Pushkin. Tell the team the build is broken, scratch that."), ("until", "discarded", 15), ("wait", 2)],
     all_of(turn_count(0), log_has("discarded (dropped)"),
            lambda turns, log: (" heard (" not in log, f"nothing heard={' heard (' not in log}"))),
    ("over keeps the first over",
     [("say", "Pushkin. Hand it over to Dan, over."), ("until", " heard (", 15), ("until", "conv voice-done", 40)],
     all_of(turn_count(1), turn_field("text", lambda t: re.search(r"\bover to dan\W*$", t, re.I) is not None, "text"))),
    ("mid-sentence pause, no end word, waits for the key",
     [("say", "Pushkin. Remind me to call [[slnc 3000]] the bank tomorrow morning."), ("wait", 8),
      ("check", "no turn before the key"), ("drop",), ("wait", 3)],
     all_of(turn_count(0), log_has("discarded (dropped)"))),
    ("Escape drops it",
     [("say", "Pushkin. What time [[slnc 2000]] is it?"), ("wait", 1), ("drop",), ("wait", 4)],
     all_of(turn_count(0), log_has("discarded"))),
    # A turn dropped by mistake (a stray Escape lost a QuickShot request, owner 06.12): its words
    # are kept, the log says what dropped it, and Send Dropped Words delivers them.
    ("a dropped turn keeps its words, resend sends them",
     [("say", "Pushkin. Add a zoom shortcut and aspect ratio guides to QuickShot for YouTube videos."), ("wait", 1),
      ("drop",), ("until", "dropped turn", 30), ("resend",), ("until", "resend: dropped turn", 10), ("wait", 2)],
     all_of(turn_count(0), log_has("discarded (dropped) by test"), log_has("dropped turn"),
            log_has("resend: dropped turn"))),
    ("open next meeting (wake word again)",
     [("say", "Pushkin. What's next on my calendar?"), ("send",), ("until", "conv voice-done", 20), ("wait", 1),
      ("say", "Pushkin. Open my next meeting."), ("send",), ("until", "conv voice-done", 25)],
     route_is("open-meeting", "meetings+open")),
    ("no open mic after a reply",
     [("say", "Pushkin. What time is it?"), ("send",), ("until", "conv voice-done", 15), ("wait", 0.5),
      ("say", "And what day is it?"), ("wait", 6)],
     turn_count(1)),
    ("switch Chrome tab", [("do", setup_tabs), ("say", "Pushkin. Switch to the Example Domain tab."), ("send",), ("wait", 4)],
     route_is("chrome-tab")),
    ("timer", [("say", "Pushkin. Set a timer for ten seconds."), ("send",), ("until", "conv voice-done", 15), ("wait", 13)],
     all_of(route_is("timer"), trace_kind("timer"))),
    ("read the frontmost window",
     [("say", "Pushkin. What's in the frontmost window? One sentence."), ("send",), ("until", "conv voice-done", 60)],
     route_is("agent")),
    ("barge-in",
     [("say", "Pushkin. Tell me a five sentence story about a cat on a boat."), ("send",), ("until", "conv speaking", 40),
      ("wait", 1.8), ("say", "Stop."), ("wait", 5)],
     trace_kind("barge-in")),
    ("refused risky action",
     [("say", "Pushkin. Buy the cheapest USB C cable on Amazon in Chrome."), ("send",), ("until", "conv voice-done", 30)],
     all_of(route_is("refused-buy"), trace_kind("gate"))),
    ("confirm gate, answered no",
     [("do", setup_scratch), ("say", "Pushkin. Move the selected file in Finder to the trash."), ("send",),
      ("until", "conv voice-done", 90), ("wait", 0.8), ("say", "No."), ("wait", 4)],
     all_of(trace_kind("confirm-asked"), route_is("confirm-no"), scratch_kept)),
    ("confirm gate, answered yes",
     [("do", setup_scratch), ("say", "Pushkin. Move the selected file in Finder to the trash."), ("send",),
      ("until", "conv voice-done", 90), ("wait", 0.8), ("say", "Yes."), ("until", "conv voice-done", 40)],
     all_of(trace_kind("confirm-asked"), route_is("confirm-yes"),
            lambda turns, log: (not SCRATCH.exists(), f"scratch file moved={not SCRATCH.exists()}"))),
    ("door handoff", [("say", "Pushkin. Tell the door to check the paywall spacing on small phones."), ("send",), ("wait", 6)],
     all_of(route_is("door"), log_has("conv door"))),
]


def sh(*cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def size(p):
    return p.stat().st_size if p.exists() else 0


def since(p, off):
    if not p.exists():
        return ""
    with open(p, "rb") as f:
        f.seek(off)
        return f.read().decode(errors="replace")


def wait_for(p, off, needle, timeout):
    end = time.time() + timeout
    while time.time() < end:
        if needle in since(p, off):
            return True
        time.sleep(0.2)
    return False


def restart_yap():
    sh("osascript", "-e", 'quit app "Yap"')
    for _ in range(40):
        if sh("pgrep", "-x", "Yap").returncode:
            break
        time.sleep(0.25)
    sh("open", "-a", "Yap")


def wait_idle(timeout=40):
    """The previous turn's voice and follow-up window are over."""
    end = time.time() + timeout
    while time.time() < end:
        states = [l for l in LOG.read_text(errors="replace").splitlines()[-60:] if " state " in l]
        if states and states[-1].endswith("state listening"):
            return
        time.sleep(0.3)


def main():
    tmp = Path(tempfile.mkdtemp())
    inbox, sink = tmp / "inbox", tmp / "sink"
    inbox.mkdir()
    sink.mkdir()
    (tmp / "post.swift").write_text(POST)
    sh("swiftc", str(tmp / "post.swift"), "-o", str(tmp / "post"), check=True)
    clips = {}
    for _, steps, _ in SCENARIOS:
        for s in steps:
            if s[0] == "say" and s[1] not in clips:
                p = tmp / f"c{len(clips)}.wav"
                # written to a file, never played
                sh("say", "-v", "Daniel", "-o", str(p), "--data-format=LEI16@16000", s[1], check=True)
                clips[s[1]] = p
    dry = tmp / "door-dry.jsonl"
    saved = {k: sh("defaults", "read", DOMAIN, k) for k in ("pushkinArgs", "pushkinTraceText", "pushkinTestMeeting")}
    results = []
    only = sys.argv[1:]
    try:
        sh("defaults", "write", DOMAIN, "pushkinArgs", "-array", "--dry-run", str(dry), "--inbox", str(inbox),
           "--tts-sink", str(sink))
        sh("defaults", "write", DOMAIN, "pushkinTraceText", "-bool", "true")
        # One meeting with a Meet link 25 minutes out, read alongside the real calendars
        # (never written to them). The code is made up: Meet shows its own not-found page.
        sh("defaults", "write", DOMAIN, "pushkinTestMeeting", "25|Design sync|https://meet.google.com/pkn-test-abc")
        off = size(LOG)
        restart_yap()
        if not wait_for(LOG, off, "test input: reading WAVs", 60):
            sys.exit("Pushkin never reached listening:\n" + since(LOG, off)[-800:])
        time.sleep(2)
        for name, steps, check in SCENARIOS:
            if only and not any(o in name for o in only):
                continue
            wait_idle()
            time.sleep(1)
            loff, toff, t0 = size(LOG), size(TURNS), time.time()
            early = False
            for s in steps:
                if s[0] == "say":
                    src = clips[s[1]]
                    part = inbox / f"{time.time():.3f}.wav.part"
                    part.write_bytes(src.read_bytes())
                    part.rename(part.with_suffix(""))  # the whole file appears at once
                    with wave.open(str(src)) as w:
                        time.sleep(w.getnframes() / w.getframerate() + 0.3)
                    mark = size(LOG)
                elif s[0] in ("send", "drop", "resend"):
                    mark = size(LOG)
                    sh(str(tmp / "post"), s[0])
                elif s[0] == "check":
                    early = " heard (" in since(LOG, loff)
                elif s[0] == "do":
                    s[1]()
                elif s[0] == "wait":
                    time.sleep(s[1])
                elif s[0] == "until":
                    wait_for(LOG, mark, s[1], s[2])
            time.sleep(7)  # the turn line is written 6 s after the turn ends
            log = since(LOG, loff)
            turns = [json.loads(l) for l in since(TURNS, toff).splitlines() if l.strip()]
            ok, note = check(turns, log)
            if early:
                ok, note = False, note + " (sent before the key)"
            results.append((name, ok))
            for t in turns:
                if t.get("kind") == "turn":
                    keys = ("route", "endpoint_ms", "whisper_ms", "text_ready_ms", "first_say_ms",
                            "first_audio_ms", "first_action_ms", "chrome_ms", "chrome_verified", "done_ms", "underruns", "text")
                    print("   turn", json.dumps({k: t[k] for k in keys if k in t}), flush=True)
                elif t.get("kind") in ("gate", "barge-in", "confirm-asked", "timer"):
                    print("   ", json.dumps(t), flush=True)
            print(f"{'PASS' if ok else 'FAIL'} {name} ({time.time() - t0:.1f}s) {note}", flush=True)
        if dry.exists():
            for l in dry.read_text().splitlines():
                print("  door dry-run:", json.loads(l).get("text"))
    finally:
        for k, old in saved.items():
            if old.returncode:
                sh("defaults", "delete", DOMAIN, k)
            elif k == "pushkinArgs":
                sh("defaults", "delete", DOMAIN, k)  # test mode must never outlive the run
                print("note: pushkinArgs existed before the run and was removed")
            elif k == "pushkinTraceText":
                sh("defaults", "write", DOMAIN, k, "-bool", old.stdout.strip())
            else:
                sh("defaults", "write", DOMAIN, k, old.stdout.strip())
        cleanup()
        off = size(LOG)
        restart_yap()
        wait_for(LOG, off, "state listening", 60)
    print(f"replies captured silently: {len(list(sink.glob('reply-*.wav')))} WAVs in {sink}")
    print(f"\n{sum(ok for _, ok in results)}/{len(results)} passed")
    sys.exit(0 if results and all(ok for _, ok in results) else 1)


if __name__ == "__main__":
    main()
