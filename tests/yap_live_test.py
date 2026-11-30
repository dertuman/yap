#!/usr/bin/env python3
"""Live test of Pushkin hosted inside the installed Yap: real app, real engine, real timing.

Temporarily points Yap's Pushkin at the loopback input (BlackHole 2ch, which must be the default
output so afplay reaches it) with dry-run delivery, restarts Yap, then plays synthesized speech
while pressing Yap's trigger key (right command, posted as real key events) and reads the
outcome from ~/Library/Logs/PushkinVoice.log and the dry-run file. Restores Yap afterwards.

The owner may be typing meanwhile: a real key press cancels Yap's dictation (by design) and a held
modifier stops the trigger from starting one. A held case whose hold did not span the whole clip
(hold before the speech, release only after the key-up) is reported as disturbed and rerun.

Yap really dictates during the held cases: a scratch TextEdit document is brought to the front
first so any paste lands there, and it is closed unsaved at the end.
  yap_live_test.py [name substring ...]
"""
import json, re, subprocess, sys, tempfile, time
from pathlib import Path

LOG = Path.home() / "Library/Logs/PushkinVoice.log"
DOMAIN = "com.alexk.yap"
DEVICE = "BlackHole 2ch"
POSTER = r'''
import CoreGraphics
let down = CommandLine.arguments[1] == "down"
let e = CGEvent(keyboardEventSource: CGEventSource(stateID: .hidSystemState), virtualKey: 54, keyDown: down)!
e.type = .flagsChanged
e.flags = CGEventFlags(rawValue: down ? 0x100000 | 0x10 | 0x100 : 0x100)
e.post(tap: .cghidEventTap)
'''

# (name, [("say", text) | ("down",) | ("up",) | ("wait", s)], expect)
CASES = [
    ("whole Pushkin command said while dictating",
     [("down",), ("wait", 0.4), ("say", "Daniel", "Pushkin. Add oat milk and eggs to the shopping list. Over."),
      ("wait", 0.2), ("up",)], "nothing"),
    ("Pushkin mentioned twice while dictating",
     [("down",), ("wait", 0.4), ("say", "Samantha", "I told Pushkin to check the build, and Pushkin said it passed."),
      ("wait", 0.2), ("up",)], "nothing"),
    ("same command when idle", [("say", "Daniel", "Pushkin. Add oat milk and eggs to the shopping list. Over.")], "sent"),
    ("roger when idle", [("say", "Moira", "Pushkin. Check whether the Ahorita build finished. Roger.")], "sent"),
    ("scratch that when idle", [("say", "Daniel", "Pushkin. Tell the team the build is broken, scratch that.")],
     "discarded"),
    ("never mind when idle", [("say", "Samantha", "Pushkin. Never mind.")], "discarded"),
    ("dictation starts mid-instruction",
     [("say", "Karen", "Pushkin. Tell the team"), ("down",), ("wait", 0.3),
      ("say", "Karen", "this paragraph is for the email."), ("up",)], "cancelled"),
    # Auto-send off (Yap default). The ticks play through the loopback into Pushkin's own input:
    # their "after" values keep growing only if the echo does not count as the owner talking.
    ("22 s pause keeps recording, ticks keep counting, then over",
     [("say", "Daniel", "Pushkin. Remind me about the dentist on Friday."), ("wait", 22), ("say", "Daniel", "Over.")],
     "sent", r"nudge after 5(\.\d)?s", r"nudge after 1[05](\.\d)?s", r"nudge after (19|2\d)(\.\d)?s"),
    ("forgot the end word: closing cue at 110 s, closes at 120 s",
     [("say", "Samantha", "Pushkin. Add eggs to the shopping list.")],
     "sent", r"nudge after (5\d|6\d)(\.\d)?s", r"closing cue after 1(09|10|11)(\.\d)?s"),
]


def sh(*cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def restart_yap():
    sh("osascript", "-e", 'quit app "Yap"')
    for _ in range(40):
        if sh("pgrep", "-x", "Yap").returncode:
            break
        time.sleep(0.25)
    sh("open", "-a", "Yap")


def log_since(off):
    with open(LOG, "rb") as f:
        f.seek(off)
        return f.read().decode(errors="replace")


def wait_for(off, needle, timeout):
    end = time.time() + timeout
    while time.time() < end:
        if needle in log_since(off):
            return True
        time.sleep(0.2)
    return False


def wait_listening(timeout=30):
    """Let a wake from a disturbed attempt finish before the next one starts."""
    end = time.time() + timeout
    while time.time() < end:
        states = [l for l in LOG.read_text(errors="replace").splitlines()[-40:] if " state " in l]
        if states and states[-1].endswith("state listening"):
            return
        time.sleep(0.3)


def main():
    if sh("SwitchAudioSource", "-c", "-t", "output").stdout.strip() != DEVICE:
        sys.exit(f"default output is not {DEVICE}; refusing to play test speech out loud")
    tmp = Path(tempfile.mkdtemp())
    (tmp / "post.swift").write_text(POSTER)
    sh("swiftc", "-O", str(tmp / "post.swift"), "-o", str(tmp / "post"), check=True)
    clips = {}
    for _, steps, *_ in CASES:
        for s in steps:
            if s[0] == "say" and s[2] not in clips:
                p = tmp / f"c{len(clips)}.wav"
                sh("say", "-v", s[1], "-o", str(p), "--data-format=LEI16@22050", s[2], check=True)
                clips[s[2]] = p
    dry = tmp / "live-dry.jsonl"
    old_dev = sh("defaults", "read", DOMAIN, "pushkinDevice")
    old_args = sh("defaults", "read", DOMAIN, "pushkinArgs")
    results = []
    doc = None
    try:
        sh("defaults", "write", DOMAIN, "pushkinDevice", DEVICE)
        sh("defaults", "write", DOMAIN, "pushkinArgs", "-array", "--dry-run", str(dry))
        off = LOG.stat().st_size
        restart_yap()
        if not wait_for(off, "state listening", 60):
            sys.exit("Yap's Pushkin never reached listening:\n" + log_since(off)[-800:])
        time.sleep(1.5)
        doc = sh("osascript", "-e", 'tell application "TextEdit"\nactivate\nset d to make new document\n'
                                    'return name of d\nend tell').stdout.strip()
        time.sleep(1)
        only = sys.argv[1:]  # optional name substrings
        for name, steps, expect, *must in CASES:
            if only and not any(o in name for o in only):
                continue
            for attempt in range(4):
                wait_listening()
                off = LOG.stat().st_size
                sent_before = len(dry.read_text().splitlines()) if dry.exists() else 0
                t0 = time.time()
                up_at = None
                for s in steps:
                    if s[0] in ("down", "up"):
                        if s[0] == "up":
                            up_at = LOG.stat().st_size
                        sh(str(tmp / "post"), s[0])
                    elif s[0] == "wait":
                        time.sleep(s[1])
                    else:
                        sh("afplay", str(clips[s[2]]))
                # outcome: an engine event, or for "nothing" a quiet 4 s past the tail
                needles = {"sent": "sent (", "discarded": "discarded (", "cancelled": "cancelled: dictation started"}
                if expect == "nothing":
                    time.sleep(4)
                else:
                    wait_for(off, needles[expect], 150 if must else 25)
                time.sleep(1)
                out = log_since(off)
                if up_at is not None:
                    before, after = out[:up_at - off], out[up_at - off:]
                    if "hold dictation" not in before or "release dictation" in before or "release dictation" not in after:
                        print(f"  disturbed (owner input during the hold?), rerun: {name}", flush=True)
                        time.sleep(3)
                        continue
                delivered = (len(dry.read_text().splitlines()) if dry.exists() else 0) - sent_before
                woke = "state awake" in out
                if expect == "nothing":
                    ok = not woke and delivered == 0 and "state paused (dictation)" in out and "release dictation" in out
                else:
                    ok = needles[expect] in out and delivered == (1 if expect == "sent" else 0)
                missing = [m for m in must if not re.search(m, out)]
                if missing:
                    ok = False
                    print(f"  missing in log: {missing}", flush=True)
                lines = [l.split(" ", 1)[1] for l in out.splitlines()
                         if any(k in l for k in ("state ", "hold", "release", "sent", "discarded", "cancelled"))]
                results.append(ok)
                print(f"{'PASS' if ok else 'FAIL'} {name}: woke={woke} delivered={delivered} "
                      f"({time.time() - t0:.1f}s) | {' / '.join(lines)}", flush=True)
                time.sleep(1.5)
                break
            else:
                results.append(False)
                print(f"FAIL {name}: disturbed on every attempt", flush=True)
        if dry.exists():
            for l in dry.read_text().splitlines():
                print("  dry-run delivery:", json.loads(l)["text"])
    finally:
        if doc:
            body = sh("osascript", "-e", f'tell application "TextEdit" to get text of document "{doc}"').stdout.strip()
            print(f"  Yap pasted into the scratch document: {body!r}")
            sh("osascript", "-e", f'tell application "TextEdit" to close document "{doc}" saving no')
        for key, old in (("pushkinDevice", old_dev), ("pushkinArgs", old_args)):
            if old.returncode:
                sh("defaults", "delete", DOMAIN, key)
        if not old_dev.returncode:
            sh("defaults", "write", DOMAIN, "pushkinDevice", old_dev.stdout.strip())
        off = LOG.stat().st_size
        restart_yap()
        wait_for(off, "state listening", 60)
        print("Yap restored and listening on the default microphone" if "state listening" in log_since(off)
              else "WARNING: Yap restarted but Pushkin did not report listening yet")
    print(f"\n{sum(results)}/{len(results)} passed")
    sys.exit(0 if results and all(results) else 1)


if __name__ == "__main__":
    main()
