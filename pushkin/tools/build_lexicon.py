#!/usr/bin/env python3
"""Build the talk-back lexicon for Kokoro: the stock US lexicon has gaps that sherpa-onnx skips in
silence ("minutes" is missing, only "minute" is there). This adds every regular inflection of the
words it does know (-s, -es, -ed, -ing, -er, -ers, -ly), the British list's words still missing, and the names the owner says every day
(engine/names.py, which kokoro-mlx reads too). Anything still unknown is handled at speak time
(engine/talkback.py splits it into known pieces).
  build_lexicon.py [model_dir]     writes <model_dir>/lexicon-pushkin.sqlite (table lex: w, p)
"""
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIR = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / ".models/kokoro-int8-multi-lang-v1_0"

sys.path.insert(0, str(ROOT / "engine"))
from names import NAMES  # noqa: E402  the names the owner says every day, shared with talkback

VOICELESS = {"p", "t", "k", "f", "θ"}
SIBILANT = {"s", "z", "ʃ", "ʒ", "ʧ", "ʤ"}
VOWELS = set("aeiouy")


def phones_of(path):
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        w, _, p = line.partition(" ")
        if w and p and w not in out:
            out[w] = p.strip()
    return out


def plural(ph):
    last = ph.split()[-1]
    return ph + (" ɪ z" if last in SIBILANT else " s" if last in VOICELESS else " z")


def past(ph):
    last = ph.split()[-1]
    return ph + (" ɪ d" if last in ("t", "d") else " t" if last in VOICELESS | {"s", "ʃ", "ʧ"} else " d")


def inflections(word, ph):
    """(spelling, phones) for the regular forms of a base word."""
    if not word.isalpha() or len(word) < 2:
        return
    last = ph.split()[-1]
    # -s / -es
    if word.endswith(("s", "x", "z", "ch", "sh")):
        yield word + "es", ph + " ɪ z"
    elif word.endswith("y") and word[-2] not in VOWELS:
        yield word[:-1] + "ies", ph + " z"
    else:
        yield word + "s", plural(ph)
    # -ed / -ing / -er
    if word.endswith("e"):
        stem = word[:-1]
        yield word + "d", past(ph)
        if not word.endswith(("ee", "ye", "oe")):
            yield stem + "ing", ph + " ɪ ŋ"
            yield stem + "er", ph + " ɚ"
            yield stem + "ers", ph + " ɚ z"
    elif word.endswith("y") and word[-2] not in VOWELS:
        yield word[:-1] + "ied", ph + " d"
        yield word + "ing", ph + " ɪ ŋ"
        yield word[:-1] + "ier", ph + " ɚ"
    else:
        yield word + "ed", past(ph)
        yield word + "ing", ph + " ɪ ŋ"
        yield word + "er", ph + " ɚ"
        yield word + "ers", ph + " ɚ z"
        # consonant doubling (run -> running, stop -> stopped) for short CVC words
        if len(word) <= 5 and word[-1] not in VOWELS | {"w", "x", "y"} and word[-2] in VOWELS \
                and (len(word) < 3 or word[-3] not in VOWELS):
            d = word + word[-1]
            yield d + "ed", past(ph)
            yield d + "ing", ph + " ɪ ŋ"
            yield d + "er", ph + " ɚ"
    if word.endswith("le"):
        yield word[:-1] + "y", ph + " i"
    elif not word.endswith("y"):
        yield word + "ly", ph + (" i" if last == "l" else " l i")


def main():
    us = phones_of(DIR / "lexicon-us-en.txt")
    gb = phones_of(DIR / "lexicon-gb-en.txt")
    merged = dict(us)
    for w, p in NAMES.items():
        merged[w] = p
    added = 0
    for w, p in us.items():
        for form, fp in inflections(w, p):
            if form not in merged:
                merged[form] = fp
                added += 1
    from_gb = 0
    for w, p in gb.items():
        if w not in merged:
            merged[w] = p
            from_gb += 1
    out = DIR / "lexicon-pushkin.sqlite"
    tmp = out.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    db = sqlite3.connect(tmp)
    db.execute("CREATE TABLE lex (w TEXT PRIMARY KEY, p TEXT NOT NULL) WITHOUT ROWID")
    db.executemany("INSERT INTO lex VALUES (?, ?)", merged.items())
    db.commit()
    db.close()
    tmp.replace(out)
    print(f"{out}: {len(merged)} words ({len(us)} US, {added} inflections, {from_gb} British, {len(NAMES)} names)")


if __name__ == "__main__":
    main()
