"""Make training speech: Desky's name, and everything that sounds like it.

    python render.py piper [scale]    synthetic readers, 900 American and 30 South Asian
    python render.py say [scale]      the Mac's own voices; macOS only

Needs `pip install piper-tts numpy scipy`. Every job writes one clips/*.npz:
16 kHz int16 clips end to end in `audio`, their `lens`, the `text`, which end of
the clip the name sits at (`where`) and who said it (`voice`). Held-out voices
only ever go into the test files, so a score on those is a score on strangers.
"""
import random
import subprocess
import sys
import tempfile
import wave
from concurrent.futures import ThreadPoolExecutor
from multiprocessing import Pool
from pathlib import Path

import numpy as np
from scipy.signal import resample_poly

import phrases
from phrases import DATA

OUT = DATA / "clips"
WORKERS = 5

# voice: (set, language, training speakers, held-out speakers, clips of each kind)
#
# LibriTTS is all American readers and the person this listens to is not one, so
# the rest carry the accent. There are few of them and each is heard far more.
PIPER = {
    "en_US-libritts_r-medium": ("piper", "en", range(804), range(804, 904), 12000),
    "en_US-l2arctic-medium": ("accent", "en", [9, 10, 19], [2], 900),     # TNI ASI RRBI | SVBI, Hindi first
    "en_US-arctic-medium": ("accent", "en", [3, 13, 15, 17], [12], 900),   # ksp aup axb gka | slp
    "en_GB-vctk-medium": ("accent", "en", [87, 92], [26], 500),            # p248 p251 | p376
    "hi_IN-pratham-medium": ("accent", "hi", [None], [], 450),
    "hi_IN-priyamvada-medium": ("accent", "hi", [None], [], 450),
    "hi_IN-rohan-medium": ("accent", "hi", [], [None], 0),
    "ne_NP-google-medium": ("accent", "hi", range(15), range(15, 18), 900),
}
TEST_CLIPS = {"piper": 1000, "accent": 120}

# The Eloquence voices (Eddy, Flo, Reed...) are left out: they sound like a 1990s
# modem reading aloud, and their plug-in crashes about once in a hundred clips.
SAY_TRAIN = ["Rishi", "Tara", "Lekha"] * 3 + ["Samantha", "Moira", "Tessa"]
SAY_TEST = ["Aman", "Aman", "Daniel", "Karen"]
SAY_BATCH = 25   # phrases per launch; starting the synthesiser costs more than using it


def line(lang, kind, rng):
    """(text, where the name is)"""
    if kind == "pos":
        return (phrases.positive_hi if lang == "hi" else phrases.positive)(rng)
    return (phrases.negative_hi if lang == "hi" else phrases.negative)(rng), ""


def trim(a, floor=.02):
    """Cut leading and trailing silence, so 'ends on the name' means it."""
    k = 160
    n = len(a) // k
    if n < 2:
        return a
    env = np.abs(a[:n * k].astype(np.float32)).reshape(n, k).max(1)
    live = np.flatnonzero(env > floor * max(env.max(), 1))
    return a if not len(live) else a[live[0] * k:(live[-1] + 1) * k]


def save(group, split, kind, tag, rows):
    lens = np.array([len(r[0]) for r in rows])
    np.savez(OUT / f"{group}_{split}_{kind}_{tag}.npz", audio=np.concatenate([r[0] for r in rows]), lens=lens,
             text=np.array([r[1] for r in rows]), where=np.array([r[2] for r in rows]), voice=np.array([r[3] for r in rows]))
    return f"{group}/{split}/{kind}/{tag}: {len(rows)} clips, {lens.sum() / 16000 / 60:.0f} min of audio"


def piper(job):
    name, split, kind, part, n = job
    import onnxruntime
    from piper_tts import PiperVoice, SynthesisConfig

    # piper takes no thread count and onnxruntime defaults to every core, so six
    # workers become sixty runnable threads and a load average to match.
    real = onnxruntime.SessionOptions

    def one_thread():
        o = real()
        o.intra_op_num_threads = o.inter_op_num_threads = 1
        return o
    onnxruntime.SessionOptions = one_thread

    voice = PiperVoice.load(str(DATA / f"dl/{name}.onnx"))
    group, lang, train, held, _ = PIPER[name]
    rng = random.Random(f"{name}-{split}-{kind}-{part}")
    rows = []
    while len(rows) < n:
        text, where = line(lang, kind, rng)
        spk = rng.choice(train if split == "train" else held)
        cfg = SynthesisConfig(speaker_id=spk, length_scale=rng.uniform(.75, 1.35),
                              noise_scale=rng.uniform(.4, .95), noise_w_scale=rng.uniform(.5, 1.0))
        parts = [c.audio_int16_array for c in voice.synthesize(text, syn_config=cfg)]
        if not parts:
            continue
        a = trim(resample_poly(np.concatenate(parts).astype(np.float32), 16000, voice.config.sample_rate))
        if len(a) >= 16000 * .2:
            rows.append((a[:16000 * 6].clip(-32768, 32767).astype(np.int16), text, where, f"{name}:{spk}"))
    return save(group, split, kind, f"{name}-{part}", rows)


def split_at_pauses(a, gap=.7):
    """The pieces of speech with at least `gap` seconds of silence between them."""
    k = 160
    env = np.abs(a[:len(a) // k * k].astype(np.int32)).reshape(-1, k).max(1)
    live = np.flatnonzero(env > .02 * max(env.max(), 1))
    if not len(live):
        return []
    cuts = np.flatnonzero(np.diff(live) > gap * 100)
    return [a[s * k:(e + 1) * k] for s, e in zip(live[np.r_[0, cuts + 1]], live[np.r_[cuts, len(live) - 1]])]


def say(job):
    split, kind, i, tmp = job
    rng = random.Random(f"say-{split}-{kind}-{i}")
    voice = rng.choice(SAY_TEST if split == "test" else SAY_TRAIN)
    lang = "hi" if voice == "Lekha" and rng.random() < .6 else "en"
    said = [line(lang, kind, rng) for _ in range(SAY_BATCH)]
    f = Path(tmp) / f"{i}.wav"
    subprocess.run(["say", "-v", voice, "-r", str(rng.randint(140, 235)), "-o", str(f), "--data-format=LEI16@16000",
                    " [[slnc 1000]] ".join(t for t, _ in said)], check=True, timeout=180)
    with wave.open(str(f)) as w:
        a = np.frombuffer(w.readframes(w.getnframes()), np.int16)
    f.unlink()
    pieces = split_at_pauses(a)
    if len(pieces) != len(said):     # no telling which is which any more
        return []
    return [(trim(p)[:16000 * 6], t, where, voice) for p, (t, where) in zip(pieces, said) if len(p) > 3200]


if __name__ == "__main__":
    what = sys.argv[1] if len(sys.argv) > 1 else ""
    scale = float(sys.argv[2]) if len(sys.argv) > 2 else 1.0
    OUT.mkdir(parents=True, exist_ok=True)
    if what == "piper":
        from piper_tts.download_voices import download_voice
        (DATA / "dl").mkdir(exist_ok=True)
        jobs = []
        for name, (group, _, train, held, n) in PIPER.items():
            download_voice(name, DATA / "dl")
            for split, speakers, total in (("test", held, TEST_CLIPS[group]), ("train", train, n)):
                total = int(total * scale) if len(speakers) else 0
                for part, at in enumerate(range(0, total, 1500)):
                    jobs += [(name, split, kind, part, min(1500, total - at)) for kind in ("pos", "neg")]
        with Pool(WORKERS) as p:
            for done in p.imap_unordered(piper, jobs):
                print(done, flush=True)
    elif what == "say":
        for split, total in (("test", 300), ("train", 1600)):
            for kind in ("pos", "neg"):
                batches = max(1, int(total * scale) // SAY_BATCH)
                with tempfile.TemporaryDirectory() as tmp, ThreadPoolExecutor(3) as ex:
                    got = list(ex.map(say, [(split, kind, i, tmp) for i in range(batches)]))
                print(save("say", split, kind, "0", [r for g in got for r in g]),
                      f"({sum(not g for g in got)}/{batches} batches lost)", flush=True)
    else:
        sys.exit(__doc__)
