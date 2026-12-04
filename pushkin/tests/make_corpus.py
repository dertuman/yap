#!/usr/bin/env python3
"""Build the wake-word test corpus with macOS `say`: 20 positives, 20 negatives.

Each clip: 1.5 s silence, the utterance, 2 s silence, 16 kHz mono WAV.
Some clips get a quieter 'TV' voice mixed underneath. Writes tests/audio/*.wav
and tests/audio/manifest.tsv (file, label, voice, text).
"""
import subprocess, tempfile
from pathlib import Path

OUT = Path(__file__).parent / "audio"
OUT.mkdir(exist_ok=True)
TV = "In other news tonight, the central bank kept interest rates unchanged, and forecasters expect rain across the north by the weekend."

POS = [
    ("Daniel", "Pushkin. Remind me to call the bank tomorrow morning. Over.", False),
    ("Samantha", "Pushkin. Add oat milk and eggs to the shopping list. Roger.", False),
    ("Karen", "Pushkin. What's on my calendar this afternoon? Over.", False),
    ("Moira", "Pushkin. Check whether the Ahorita build finished. End of instruction.", False),
    ("Rishi", "Pushkin. Draft a reply to the landlord saying Friday works. Over.", False),
    ("Tessa", "Pushkin. Summarise yesterday's revenue. Roger.", True),
    ("Eddy (English (UK))", "Pushkin. Start the nightly tests on staging. Over.", False),
    ("Flo (English (US))", "Pushkin. Book a table for two at eight. Over.", True),
    ("Reed (English (UK))", "Pushkin. Turn the paywall experiment off. End of instruction.", False),
    ("Shelley (English (UK))", "Pushkin. Send Isabel the photos from Sunday. Over.", False),
    ("Sandy (English (US))", "Pushkin. Note that the German lessons need review. Roger.", True),
    ("Rocko (English (US))", "Pushkin. How many new subscribers today? Over.", False),
    ("Fred", "Pushkin. Open a card for the referral bug. Over.", False),
    ("Kathy", "Pushkin. Remind me about the wedding paperwork on the eleventh. Over.", True),
    ("Ralph", "Pushkin. Push the latest build to TestFlight. Roger.", False),
    ("Tara", "Pushkin. What did the Voks call decide? Over.", False),
    ("Grandpa (English (UK))", "Pushkin. Play the Ahorita listening reel. End of instruction.", False),
    ("Eddy (Spanish (Mexico))", "Pushkin. Tell the team the meeting moves to Thursday. Over.", False),
    ("Paulina", "Pushkin. Order more coffee beans. Over.", True),
    ("Daniel", "Hey Pushkin, check the Android crash reports. Over.", False),
]
NEG = [
    ("Daniel", "Push it in a bit further, it will click."),
    ("Samantha", "The cushion is on the sofa next to the window."),
    ("Karen", "We carved a pumpkin last night with the kids."),
    ("Moira", "Putin met with his ministers on Tuesday."),
    ("Rishi", "Keep pushing, you are almost there."),
    ("Tessa", "That bush can grow quite tall in summer."),
    ("Eddy (English (UK))", "Push, kick, and then turn around."),
    ("Flo (English (US))", "Could you pass the ketchup, please?"),
    ("Reed (English (UK))", "Roger that, over and out."),
    ("Shelley (English (UK))", "Is your cousin coming over tonight?"),
    ("Sandy (English (US))", "The prime minister announced new measures this morning."),
    ("Rocko (English (US))", "Don't push in, the king is arriving."),
    ("Fred", "Put some skin cream on before you go outside."),
    ("Kathy", "Pushing in front of the queue is rude."),
    ("Ralph", "Russian literature is wonderful in winter."),
    ("Tara", "Book an appointment with the doctor for Monday."),
    ("Grandpa (English (UK))", "He put his keys in the pocket of his jacket."),
    ("Paulina", "Pásame la sal, por favor, mi amor."),
    ("Eddy (Spanish (Mexico))", "¿Qué quieres comer hoy? Hay pozole y tacos."),
    ("Samantha", TV),
]


def render(voice, text, wav):
    with tempfile.TemporaryDirectory() as tmp:
        aiff = Path(tmp) / "s.aiff"
        subprocess.run(["say", "-v", voice, "-o", str(aiff), text], check=True)
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(aiff), "-ar", "16000", "-ac", "1",
                        "-af", "adelay=1500,apad=pad_dur=2", str(wav)], check=True)


def add_tv(wav):
    with tempfile.TemporaryDirectory() as tmp:
        tv = Path(tmp) / "tv.wav"
        render("Reed (English (US))", TV + " " + TV, tv)
        mixed = Path(tmp) / "m.wav"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(wav), "-i", str(tv), "-filter_complex",
                        "[1]volume=0.3[b];[0][b]amix=inputs=2:duration=first:normalize=0", "-ar", "16000",
                        "-ac", "1", str(mixed)], check=True)
        mixed.replace(wav)


rows = []
for i, (voice, text, tv) in enumerate(POS, 1):
    wav = OUT / f"pos{i:02d}.wav"
    render(voice, text, wav)
    if tv:
        add_tv(wav)
    rows.append((wav.name, "pos", voice, text + (" [+TV]" if tv else "")))
for i, (voice, text) in enumerate(NEG, 1):
    wav = OUT / f"neg{i:02d}.wav"
    render(voice, text, wav)
    rows.append((wav.name, "neg", voice, text))
(OUT / "manifest.tsv").write_text("".join("\t".join(r) + "\n" for r in rows))
print(len(rows), "clips")
