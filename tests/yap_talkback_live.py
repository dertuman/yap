#!/usr/bin/env python3
"""Live test of talk-back in the installed Yap: real app, real engine, real voice and timing.

Points Yap's Pushkin at the loopback input (BlackHole 2ch, which must be the default output, so
the reply voice plays straight back into Pushkin's own microphone: the worst echo case) and at a
fake `t3` that records what is sent and answers with a canned reply, so the door thread is never
touched. Then speaks voice messages into the loopback and reads the outcome from the log.

  question            reply read aloud, never wakes on its own voice, never stops itself
  instruction         sent, nothing read (Questions Only)
  "stop" over it      said 8 dB over the voice: stopped with the cancel cue (`say`'s "Shh" is a
                      faint hiss whisper reads as nothing, so "quiet" stands in for it)
  dictation over it   Yap's trigger key during the reply: stopped
A scratch TextEdit document is in front for the dictation case; it is closed unsaved. Yap's
settings are restored afterwards.
  yap_talkback_live.py [name substring ...]
"""
import re, subprocess, sys, tempfile, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from yap_live_test import DEVICE, DOMAIN, LOG, POSTER, log_since, restart_yap, sh, wait_for, wait_listening  # noqa: E402

FAKE = r'''#!/usr/bin/env python3
import json, os, sys
st = "@STATE@"
state = json.load(open(st)) if os.path.exists(st) else {"sent": [], "shows": 0}
a = sys.argv[1:]
if a[:2] == ["thread", "send"]:
    state["sent"].append(sys.stdin.read())
    state["shows"] = 0
    print("sent")
elif a[:2] == ["thread", "show"]:
    state["shows"] += 1
    msgs, thread = [], {"activeRunId": None}
    if state["sent"]:
        run = f"run:{len(state['sent'])}"
        msgs.append({"role": "user", "runId": run, "text": state["sent"][-1]})
        thread["activeRunId"] = run if state["shows"] < 3 else None
        if state["shows"] >= 3:
            msgs.append({"role": "assistant", "runId": run, "text": open("@REPLY@").read()})
            msgs.append({"role": "assistant", "runId": run, "text": "Nothing to record: routine check."})
    print(json.dumps({"thread": thread, "messages": msgs}))
json.dump(state, open(st, "w"))
'''

REPLY = ("Yes, the Ahorita build passed twenty minutes ago and it is on TestFlight now. The onboarding "
         "changes are in it, along with the new paywall copy and the fixed streak counter. Two cards "
         "still need your approval before tomorrow's release, both small. This sentence is never read.")

# (name, clip, after "speaking": None | ("stop", text) | ("key",), expect)
CASES = [
    ("question is read aloud", "Pushkin. Did the Ahorita build pass? Over.", None, "spoken"),
    ("instruction stays silent", "Pushkin. Add oat milk and eggs to the shopping list. Over.", None, "silent"),
    ("saying stop cuts it off", "Pushkin. Did the Ahorita build pass? Over.", ("stop", "Stop."), "stopped"),
    ("saying quiet cuts it off", "Pushkin. How did the Ahorita build go? Over.", ("stop", "Quiet."), "stopped"),
    ("dictation cuts it off", "Pushkin. Did the Ahorita build pass? Over.", ("key",), "stopped"),
]


def main():
    if sh("SwitchAudioSource", "-c", "-t", "output").stdout.strip() != DEVICE:
        sys.exit(f"default output is not {DEVICE}; refusing to play test speech out loud")
    tmp = Path(tempfile.mkdtemp())
    (tmp / "post.swift").write_text(POSTER)
    sh("swiftc", "-O", str(tmp / "post.swift"), "-o", str(tmp / "post"), check=True)
    (tmp / "reply.txt").write_text(REPLY)
    fake = tmp / "t3"
    fake.write_text(FAKE.replace("@STATE@", str(tmp / "state.json")).replace("@REPLY@", str(tmp / "reply.txt")))
    fake.chmod(0o755)
    clips = {}
    for _, clip, after, _ in CASES:
        for voice, text in (("Daniel", clip),) + ((("Daniel", after[1]),) if after and after[0] == "stop" else ()):
            if text not in clips:
                p = tmp / f"c{len(clips)}.wav"
                sh("say", "-v", voice, "-o", str(p), "--data-format=LEI16@22050", text, check=True)
                clips[text] = p
    old = {k: sh("defaults", "read", DOMAIN, k) for k in ("pushkinDevice", "pushkinArgs", "pushkinTalkback")}
    results, doc = [], None
    try:
        sh("defaults", "write", DOMAIN, "pushkinDevice", DEVICE)
        sh("defaults", "write", DOMAIN, "pushkinArgs", "-array", "--t3-bin", str(fake), "--auto-send")
        sh("defaults", "write", DOMAIN, "pushkinTalkback", "questions")
        off = LOG.stat().st_size
        restart_yap()
        if not wait_for(off, "state listening", 60):
            sys.exit("Yap's Pushkin never reached listening:\n" + log_since(off)[-800:])
        time.sleep(1.5)
        doc = sh("osascript", "-e", 'tell application "TextEdit"\nactivate\nset d to make new document\n'
                                    'return name of d\nend tell').stdout.strip()
        time.sleep(1)
        only = sys.argv[1:]
        for name, clip, after, expect in CASES:
            if only and not any(o in name for o in only):
                continue
            wait_listening()
            time.sleep(1)
            off = LOG.stat().st_size
            t0 = time.time()
            sh("afplay", str(clips[clip]))
            ok = wait_for(off, "sent (", 40)
            if ok and expect == "silent":
                time.sleep(12)  # the fake replies within ~3 s; nothing may be read
            elif ok:
                ok = wait_for(off, "speaking (", 60)
                if ok and after:
                    time.sleep(6)  # into the first sentence (it starts 3 to 4.5 s after "speaking")
                    if after[0] == "stop":
                        sh("afplay", "-v", "2.5", str(clips[after[1]]))
                    else:
                        sh(str(tmp / "post"), "down")
                        time.sleep(1.2)
                        sh(str(tmp / "post"), "up")
                end = "spoken (" if expect == "spoken" else "speech stopped by"
                ok = ok and wait_for(off, end, 60)
            time.sleep(1.5)
            out = log_since(off)
            speak_part = out[out.find("speaking ("):] if "speaking (" in out else ""
            woke_on_voice = "state awake" in speak_part
            if expect == "spoken":
                ok = ok and "speech stopped" not in out and not woke_on_voice and "never read" not in out
            elif expect == "silent":
                ok = ok and "speaking (" not in out
            else:
                ok = ok and not woke_on_voice and "speech stopped by" in out
            lines = [l.split(" ", 1)[1] for l in out.splitlines()
                     if re.search(r"sent \(|speaking|spoken|speech stopped|barge-in|resumed|state awake|hold|release", l)]
            results.append(ok)
            print(f"{'PASS' if ok else 'FAIL'} {name} ({time.time() - t0:.1f}s) | {' / '.join(lines)}", flush=True)
            time.sleep(2)
    finally:
        if doc:
            sh("osascript", "-e", f'tell application "TextEdit" to close document "{doc}" saving no')
        for key, r in old.items():
            sh("defaults", "delete", DOMAIN, key)
            if not r.returncode and key != "pushkinArgs":
                sh("defaults", "write", DOMAIN, key, r.stdout.strip())
        off = LOG.stat().st_size
        restart_yap()
        wait_for(off, "state listening", 60)
        print("Yap restored and listening" if "state listening" in log_since(off) else "WARNING: Yap not listening yet")
    print(f"\n{sum(results)}/{len(results)} passed")
    sys.exit(0 if results and all(results) else 1)


if __name__ == "__main__":
    main()
