#!/usr/bin/env python3
"""Build the talk-back lexicon for Kokoro: the stock US lexicon has gaps that sherpa-onnx skips in
silence ("minutes" is missing, only "minute" is there). This adds every regular inflection of the
words it does know (-s, -es, -ed, -ing, -er, -ers, -ly), the British list's words still missing, and the names the owner says every day. Anything still unknown is handled at speak time
(engine/talkback.py splits it into known pieces).
  build_lexicon.py [model_dir]     writes <model_dir>/lexicon-pushkin.sqlite (table lex: w, p)
"""
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIR = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / ".models/kokoro-int8-multi-lang-v1_0"

# Misaki phones: A=eI, I=aI, O=oU, W=aU, Y=oI. Stress marks are separate tokens.
NAMES = {
    "pushkin": "p ˈ ʊ ʃ k ɪ n",
    "ahorita": "ˌ ɑ h O ɹ ˈ i t ə",
    "voks": "v ˈ ɑ k s",
    "yap": "j ˈ æ p",
    "anubix": "ə n ˈ u b ɪ k s",
    "vintora": "v ɪ n t ˈ ɔ ɹ ə",
    "talkartech": "t ˈ ɔ k ɑ ɹ t ˌ ɛ k",
    "orbitcraft": "ˈ ɔ ɹ b ɪ t k ɹ ˌ æ f t",
    "recado": "ɹ ə k ˈ ɑ d O",
    "gyumolcs": "ʤ ˈ u m O l ʧ",
    "learnmexicanslang": "l ˈ ɜ ɹ n m ˈ ɛ k s ɪ k ə n s l ˌ æ ŋ",
    "testflight": "t ˈ ɛ s t f l ˌ I t",
    "github": "ɡ ˈ ɪ t h ˌ ʌ b",
    "vercel": "v ˈ ɜ ɹ s ə l",
    "expo": "ˈ ɛ k s p O",
    "supabase": "s ˈ u p ə b ˌ A s",
    "amplitude": "ˈ æ m p l ɪ t ˌ u d",
    "revenuecat": "ɹ ˈ ɛ v ə n ˌ u k ˌ æ t",
    "mrr": "ˌ ɛ m ˌ ɑ ɹ ˈ ɑ ɹ",
    "ios": "ˈ I ˌ O ˌ ɛ s",
    "api": "ˌ A p ˌ i ˈ I",
    "ui": "ˌ j u ˈ I",
    "ota": "ˌ O t ˌ i ˈ A",
    "eas": "ˌ i ˌ A ˈ ɛ s",
    "ai": "ˌ A ˈ I",
    "url": "ˌ j u ˌ ɑ ɹ ˈ ɛ l",
    "pr": "ˌ p i ˈ ɑ ɹ",
    "prs": "ˌ p i ˈ ɑ ɹ z",
    "codex": "k ˈ O d ɛ k s",
    "claude": "k l ˈ ɔ d",
    "opus": "ˈ O p ə s",
    "sonnet": "s ˈ ɑ n ɪ t",
    "okay": "ˌ O k ˈ A",
    "ok": "ˌ O k ˈ A",
    "t3": "t ˈ i θ ɹ ˈ i",
    "izzy": "ˈ ɪ z i",
    "izzy's": "ˈ ɪ z i z",
    "isabel": "ˈ ɪ z ə b ˌ ɛ l",
}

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
