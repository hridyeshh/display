"""This desk's own microphone clips, sorted into the name, not the name, and cannot tell.

Split by day, so nothing it is tested on shares an evening with anything it was
trained on. Copy them down from the Pi first:

    ssh deskdisplay.local tar c display/voice/recordings wakeword-near-misses \
        | tar x -C ~/desky-training/pi-audio
"""
import wave
from datetime import datetime

import numpy as np

from phrases import DATA

TEST_DAY = "20261219"
# Sorted by hand up to here. Everything after it is learn.py's, and must not fall
# through to "room" below just for being unknown.
UNTIL = "20261219_153000"
# Second at which the name ends, read off the energy: "hey-de", the dip of the
# "s", then "ky".
NAME = {"20261216_102634": .60, "20261216_102715": .60, "20261216_102751": 1.04, "20261216_102756": 1.12,
        "20261216_102803": 1.04, "20261216_102808": 1.04, "20261217_170250": .88,
        "20261219_034354": 1.20, "20261219_034602": 1.04, "20261219_034610": 1.04}
# Commands whose recording opens after most of the name, and Desky's own voice
# saying "I'm Desky" through its speaker.
HALF = ["20261216_102828", "20261216_094214", "20261216_094229", "20261219_034312", "20261219_034508",
        "20261219_034527", "20261219_034615", "20261219_151154", "20261219_152142",
        # Reported as real calls that were missed, but they do not look like one.
        "20261219_141406", "20261219_141604", "20261219_141612", "20261219_141927"]


def when(stem):
    return datetime.strptime(stem[:15], "%Y%m%d_%H%M%S").timestamp()


def read(path):
    with wave.open(str(path)) as w:
        return np.frombuffer(w.readframes(w.getnframes()), np.int16)


def clips():
    """(stem, kind, audio, label) for every clip. label: 'name', 'room' or 'unsure'."""
    used = [when(s) for s in list(NAME) + HALF]
    out = []
    for kind, root in (("rec", "display/voice/recordings"), ("near", "wakeword-near-misses")):
        for p in sorted((DATA / "pi-audio" / root).rglob("*.wav")):
            stem = p.stem[:15]
            if stem > UNTIL:
                continue
            if p.stat().st_size < 4000:
                print("skipping, cut short:", p.name, p.stat().st_size, "bytes")
                continue
            if stem in NAME:
                label = "name"
            elif stem in HALF or min(abs(when(stem) - u) for u in used) < 90:
                label = "unsure"       # somebody was at the desk calling it
            else:
                label = "room"
            out.append((p.stem, kind, read(p), label))
    return out


def save(split, kind, rows, part=0):
    if rows:
        np.savez(DATA / f"clips/real_{split}_{kind}_{part}.npz", audio=np.concatenate([a for a, _ in rows]),
                 lens=np.array([len(a) for a, _ in rows]), text=np.array([""] * len(rows)),
                 where=np.array([w for _, w in rows]))


if __name__ == "__main__":
    got = clips()
    for split in ("train", "test"):
        mine = [c for c in got if c[0].startswith(TEST_DAY) == (split == "test")]
        room = [a for _, _, a, lab in mine if lab == "room" and len(a) > 4000]
        quiet = [a for a in room if np.sqrt(np.mean(a.astype(float) ** 2)) < 500]
        np.save(DATA / f"room_{split}.npy", np.concatenate(quiet))
        save(split, "neg", [(a, "") for a in room])
        # The only recordings of the one voice that matters. The first model is
        # trained without any of them, to see whether the recipe holds up.
        save(split, "pos", [(a, f"at:{NAME[stem[:15]]}") for stem, _, a, lab in mine if lab == "name"])
        print(split, {lab: sum(c[3] == lab for c in mine) for lab in ("name", "room", "unsure")},
              f"background {sum(map(len, quiet)) / 16000 / 60:.1f} min")
    print("unsure:", [c[0] for c in got if c[3] == "unsure"])
