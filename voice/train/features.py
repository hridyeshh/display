"""Rendered speech -> 3.2 s clips as this desk's mic would hear them -> detector features.

Every positive is laid out so the name ends at NAME_END, which makes the windows
that ought to fire the same ones in every clip. Then everything goes through a
room: echo, the desk's own background noise, a cheap mic's tone curve, any
loudness.
"""
import sys
import zlib
from functools import lru_cache
from multiprocessing import Pool
from pathlib import Path

import numpy as np

from phrases import DATA

OUT = DATA / "feats"
SR = 16000
CLIP = int(3.2 * SR)
NAME_END = 2.04   # seconds, plus 0-80 ms of jitter so the name meets a frame at every alignment
NAME_SEC = 0.42   # roughly how long the name takes, for clips that open with it
WORKERS = 3


def vary(a, rng):
    """Same words at another pace and pitch, from another distance."""
    r = rng.uniform(.88, 1.14)
    n = int(len(a) / r)
    return np.interp(np.arange(n) * r, np.arange(len(a)), a).astype(np.float32) * rng.uniform(.5, 1)


def lay(buf, a, at):
    """Mix a into buf from sample `at`, which may hang off either end."""
    lo, hi = max(at, 0), min(at + len(a), len(buf))
    if hi > lo:
        buf[lo:hi] += a[lo - at:hi - at]


def positive(a, where, others, rng):
    buf = np.zeros(CLIP, np.float32)
    end = int((NAME_END + rng.uniform(0, .08)) * SR)
    other = lambda: vary(others[rng.integers(len(others))], rng)
    gap = lambda lo, hi: int(rng.uniform(lo, hi) * SR)
    if where.startswith("at:"):              # a real clip: the name ends at a known second
        lay(buf, a.astype(np.float32), end - int(float(where[3:]) * SR))
        return buf
    a = vary(a, rng)
    start = end - (int(NAME_SEC * SR) if where == "start" else len(a))
    lay(buf, a, start)
    if where == "end" and rng.random() < .5:  # "Desky" ... "turn on the lights"
        lay(buf, other(), end + gap(.03, .8))
    if start > SR // 4 and rng.random() < .35:
        b = other()
        lay(buf, b, start - len(b) - gap(.1, 1.0))
    return buf


def negative(a, others, rng):
    buf = np.zeros(CLIP, np.float32)
    a = vary(a, rng)
    at = int(rng.uniform(-.2, 2.0) * SR)
    lay(buf, a, at)
    while at > SR // 4:                       # talk leading up to it, back to the start of the clip
        b = vary(others[rng.integers(len(others))], rng)
        at -= len(b) + int(rng.uniform(.05, .7) * SR)
        lay(buf, b, at)
    return buf


def room(x, rng, noise, real=False):
    """One clip through one room and one microphone. Real clips have been through both already."""
    n = 1 << 16
    X = np.fft.rfft(x, n)
    if not real and rng.random() < .65:
        size = int(rng.uniform(.1, .55) * SR)
        h = rng.standard_normal(size) * np.exp(-6.9 * np.arange(size) / size)
        h[:32] = 0
        h *= rng.uniform(.1, 1.0) / (np.sqrt(np.sum(h ** 2)) + 1e-9)
        h[0] = 1
        X *= np.fft.rfft(h, n)
    if not real and rng.random() < .8:
        knots = np.array([0, 150, 400, 1000, 2500, 5000, 8000])
        tone = np.interp(np.fft.rfftfreq(n, 1 / SR), knots, rng.uniform(-8, 8, len(knots)))
        X *= 10 ** (tone / 20)
    y = np.fft.irfft(X, n)[:len(x)]
    loud = np.sort(np.abs(y))[-len(y) // 4:]
    level = np.exp(rng.uniform(np.log(600), np.log(7000)))
    y *= level / max(float(np.sqrt(np.mean(loud ** 2))), 1)

    if rng.random() < .75:
        i = rng.integers(len(noise) - len(y))
        bed = noise[i:i + len(y)].astype(np.float64)
    else:                                     # fans, traffic, hiss: any slope from white to brown
        f = np.maximum(np.fft.rfftfreq(n, 1 / SR), 30)
        bed = np.fft.irfft(np.fft.rfft(rng.standard_normal(n)) * f ** -rng.uniform(0, 1), n)[:len(y)]
    snr = rng.uniform(8, 30) if real else rng.uniform(-2, 28)
    bed *= level / 10 ** (snr / 20) / (np.sqrt(np.mean(bed ** 2)) + 1e-9)
    return np.clip(y + bed, -32768, 32767).astype(np.int16)


class Embed:
    """openWakeWord's embedding network, run over a whole clip at once.

    It pads nothing in time, so one pass over a clip gives what a pass per
    overlapping 76-frame window would, for about a seventh of the work, and the
    GPU takes the rest. `python features.py check` holds it to that.
    """

    def __init__(self):
        import onnx
        import openwakeword
        import torch
        self.torch = torch
        self.dev = "mps" if torch.backends.mps.is_available() else "cpu"
        self.path = str(Path(openwakeword.__file__).parent / "resources/models/embedding_model.onnx")
        g = onnx.load(self.path).graph
        w = {t.name: torch.from_numpy(np.array(onnx.numpy_helper.to_array(t))).to(self.dev) for t in g.initializer}
        self.steps = [(n.op_type, {a.name: onnx.helper.get_attribute_value(a) for a in n.attribute},
                       [w[i] for i in n.input if i in w]) for n in g.node if n.op_type != "Reshape"]

    def __call__(self, mel):                  # (n, frames, 32) -> (n, (frames - 76) // 8 + 1, 96)
        fn = self.torch.nn.functional
        with self.torch.no_grad():
            x = self.torch.from_numpy(np.asarray(mel, np.float32)).to(self.dev)[:, None]
            for op, a, w in self.steps:
                if op == "Conv":
                    pad = a.get("pads", [0, 0, 0, 0])
                    assert pad[0] == pad[2] == 0, "padded in time: one pass would not equal many"
                    x = fn.conv2d(x, w[0], w[1] if len(w) > 1 else None, padding=(0, pad[1]))
                elif op == "LeakyRelu":
                    x = fn.leaky_relu(x, a["alpha"])
                elif op == "Max":
                    x = self.torch.maximum(x, w[0].reshape(()))
                elif op == "MaxPool":
                    x = fn.max_pool2d(x, a["kernel_shape"], a["strides"])
                else:
                    raise ValueError(op)
            return x[..., 0].transpose(1, 2).cpu().numpy()


@lru_cache(maxsize=2)
def unpack(path, limit=None):
    with np.load(path) as z:
        ends = np.cumsum(z["lens"])
        audio, where = z["audio"], z["where"]
        return [(audio[b - n:b], str(w)) for n, b, w in list(zip(z["lens"], ends, where))[:limit]]


def job(args):
    """Lay out and dirty one slice of a clip file; the mel spectrograms go back to be embedded."""
    path, lo, hi, copy = args
    global _af
    if "_af" not in globals():
        from openwakeword.utils import AudioFeatures
        _af = AudioFeatures(ncpu=1)
    source, split, kind = path.name.split("_")[:3]
    rng = np.random.default_rng(zlib.crc32(f"{path.name}-{lo}-{copy}".encode()))
    clips = unpack(path)[lo:hi]
    # Whoever else is heard in the clip has the same accent, or a change of
    # accent would be one more thing that gives the answer away.
    neg = path.with_name(path.name.replace("_pos_", "_neg_"))
    if not neg.exists():                      # learn.py can have calls and nothing else
        neg = neg.with_name(neg.name.rpartition("_")[0] + "_0.npz")
    others = [a for a, _ in unpack(neg, 400)]
    noise = np.load(DATA / f"room_{split}.npy", mmap_mode="r")
    real = source == "real"
    x = []
    for a, where in clips:
        y = positive(a, where, others, rng) if kind == "pos" else negative(a, others, rng)
        x.append(room(y, rng, noise, real))
    return path.stem, _af._get_melspectrogram_batch(np.stack(x), 64).astype(np.float32)


if __name__ == "__main__":
    embed = Embed()
    if sys.argv[1:] == ["check"]:
        import onnxruntime
        x = np.random.default_rng(0).normal(9, 3, (4, 317, 32)).astype(np.float32)
        w = np.stack([x[c, i:i + 76, :, None] for c in range(4) for i in range(0, 317 - 75, 8)])
        s = onnxruntime.InferenceSession(embed.path, providers=["CPUExecutionProvider"])
        want = s.run(None, {s.get_inputs()[0].name: w})[0].reshape(4, 31, 96)
        got = embed(x)
        assert got.shape == want.shape and np.abs(got - want).max() < 1e-2, np.abs(got - want).max()
        sys.exit(print(f"one pass equals many: worst difference {np.abs(got - want).max():.1e}, "
                       f"typical value {np.abs(want).mean():.1f}"))
    OUT.mkdir(exist_ok=True)
    # The Mac and Indian voices carry the accent and the real clips carry the
    # room, and there are few of any, so they go round more often. Fewest of all
    # are the times somebody really called it.
    copies = {"piper": 1, "say": 4, "accent": 2, "real": 6, "real_train_pos": 40}
    jobs, want = [], {}
    for p in sorted((DATA / "clips").glob(f"{sys.argv[1] if len(sys.argv) > 1 else '*'}.npz")):
        if (OUT / f"{p.stem}.npy").exists():
            continue
        with np.load(p) as z:
            n = len(z["lens"])
        for c in range(2 if "_test_" in p.name else copies.get(p.stem.rpartition("_")[0], copies[p.name.split("_")[0]])):
            jobs += [(p, i, i + 128, c) for i in range(0, n, 128)]
            want[p.stem] = want.get(p.stem, 0) + len(range(0, n, 128))
    got = {}
    with Pool(WORKERS) as pool:
        for stem, mel in pool.imap_unordered(job, jobs):
            got.setdefault(stem, []).append(embed(mel).astype(np.float16))
            if len(got[stem]) == want[stem]:
                X = np.concatenate(got.pop(stem))
                np.save(OUT / f"{stem}.npy", X)
                print(stem, X.shape, flush=True)
