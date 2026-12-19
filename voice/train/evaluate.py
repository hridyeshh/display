"""Detectors compared on the same sound, through the code the Pi runs.

    python evaluate.py old.onnx:0.3 new.onnx:0.5

The number after the colon is the score that counts as hearing the name. Needs
macOS for the spoken phrases.
"""
import hashlib
import subprocess
import sys
import wave
from concurrent.futures import ThreadPoolExecutor
from multiprocessing import Pool
from pathlib import Path

import numpy as np

import real
from phrases import DATA

VAD = .5                              # DESKY_WAKE_VAD on the Pi
# Voices no detector has been trained on, then the ones render.py uses.
UNSEEN = ["Aman", "Daniel", "Karen", "Fred", "Kathy", "Ralph", "Junior"]
KNOWN = ["Rishi", "Tara", "Samantha", "Moira", "Tessa"]
PHRASES = ["Hey Desky", "Desky", "Desky listen", "Desky, do this", "Desky, turn on the lights",
           "Desky, set a timer for ten minutes", "Turn off the lights, Desky", "What time is it, Desky?"]
TRAPS = ["The desk is messy", "Put it on the desk in the corner", "Dusty, come here", "Hey Becky", "Hey Jesse, listen",
         "It's risky", "Pour me some whiskey", "Hey Siri, turn on the lights", "Iski kya zaroorat hai", "Desh ki baat hai",
         "The disk is full", "Ask me later", "Turn off the lights", "What time is it?"]


def say(job):
    voice, text = job
    (DATA / "said").mkdir(exist_ok=True)
    f = DATA / "said" / (hashlib.md5(f"{voice}|{text}".encode()).hexdigest()[:12] + ".wav")
    if not f.exists():
        subprocess.run(["say", "-v", voice, "-o", str(f), "--data-format=LEI16@16000", text], check=True)
    with wave.open(str(f)) as w:
        return np.frombuffer(w.readframes(w.getnframes()), np.int16)


def in_its_own_room(a, shift, lead=3.0, tail=.8):
    """The clip with its own quietest quarter second looped before and after it.

    What comes before the name is part of what a detector hears, so a clip
    dropped into digital silence is a room that does not exist. shift moves the
    clip against the 80 ms frame grid, which on the Pi falls anywhere.
    """
    a, k = a.astype(np.float32), 4000
    at = min(range(0, max(len(a) - k, 1), 800), key=lambda i: float(np.mean(a[i:i + k] ** 2)))
    q = a[at:at + k]
    if np.mean(q ** 2) < 400:         # rendered speech has no room at all, so lend it a quiet one
        q = np.random.default_rng(len(a)).normal(0, 60, k).astype(np.float32)
        a = a + np.resize(q, len(a))
    loop = np.concatenate([q, q[::-1]])
    x = np.concatenate([np.resize(loop, int(lead * 16000) + shift), a, np.resize(loop, int(tail * 16000))])
    return x.clip(-32768, 32767).astype(np.int16)


def peaks(args):
    """Each detector's highest score, without the speech gate and then with it."""
    a, shift, paths = args
    global _m
    if "_m" not in globals():
        from openwakeword.model import Model
        _m = [Model(wakeword_model_paths=paths, vad_threshold=v) for v in (0, VAD)]
    x, out = in_its_own_room(a, shift), []
    for m in _m:
        m.reset()
        if m.vad_threshold:
            m.vad.reset_states()
            m.vad.prediction_buffer.clear()
        s = [m.predict(x[i:i + 1280]) for i in range(0, len(x) - 1279, 1280)][12:]
        out += [max(p[Path(q).stem] for p in s) for q in paths]
    return out


if __name__ == "__main__":
    models = [a.rpartition(":")[::2] for a in sys.argv[1:]] or sys.exit(__doc__)
    paths, cut = [p for p, _ in models], np.array([float(t) for _, t in models] * 2)
    groups = {}
    for stem, _, a, label in real.clips():
        day = "held-out day" if stem.startswith(real.TEST_DAY) else "training days"
        title = {"name": f"1 real, calling it ({day})", "room": f"4 real, not calling it ({day})",
                 "unsure": "5 real, could not tell"}[label]
        for shift in (0, 320, 640, 960) if label == "name" else (0,):
            groups.setdefault(title, []).append((f"{stem}+{shift}", a, shift))
    with ThreadPoolExecutor(3) as ex:
        for title, voices, texts in (("2 the name, unseen voice", UNSEEN, PHRASES), ("2 the name, known voice", KNOWN, PHRASES),
                                     ("3 sounds like it, unseen voice", UNSEEN, TRAPS), ("3 sounds like it, known voice", KNOWN, TRAPS)):
            jobs = [(v, t) for t in texts for v in voices]
            groups[title] = [(f"{t} [{v}]", a, 0) for (v, t), a in zip(jobs, ex.map(say, jobs))]
    flat = [(g, n, a, shift) for g in sorted(groups) for n, a, shift in groups[g]]
    with Pool(4) as p:
        got = np.array(p.map(peaks, [(a, shift, paths) for _, _, a, shift in flat], chunksize=8))
    np.savez(DATA / "eval.npz", scores=got, group=np.array([f[0] for f in flat]), name=np.array([f[1] for f in flat]), models=np.array(paths))

    def row(title, pick):
        s = got[pick]
        hits = [f"{int(h):4d} {h / len(s):4.0%}" for h in (s >= cut).sum(0)]
        n = len(paths)
        print(f"{title:42s} {len(s):4d}  " + "  ".join(hits[:n]) + "   |" + "  ".join(hits[n:]))

    print(" " * 42 + " clips  " + "  ".join(f"{Path(p).stem[:9]:>9}" for p in paths) + "   | same, behind the speech gate")
    for g in sorted(groups):
        row(g, [i for i, f in enumerate(flat) if f[0] == g])
    for g, texts in (("2 the name, unseen voice", PHRASES), ("3 sounds like it, unseen voice", TRAPS)):
        print("\n" + g)
        for t in texts:
            row("  " + t, [i for i, f in enumerate(flat) if f[0] == g and f[1].startswith(t + " [")])
