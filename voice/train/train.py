"""Train the detector for Desky's name.

    python render.py piper && python render.py say && python real.py && python features.py
    python train.py [steps]

openWakeWord's embedding network does the hearing. This only has to recognise one
word in what that hears, sixteen embeddings at a time and 80 ms apart, so it is
small. Every voice and every hour of audio it is measured on is one it was not
trained on.

Needs `pip install torch onnx openwakeword`, and from
huggingface.co/datasets/davidscripka/openwakeword_features, into dl/:
validation_set_features.npy whole, and as much as there is room for of
openwakeword_features_ACAV100M_2000_hrs_16bit.npy, saved as acav_part.npy. Four
gigabytes of it (`curl -r 0-4071997567`) is 471 hours. One gigabyte also works,
at a few more misses for the same number of false wakes.

Half an hour on an M4. On a laptop, `caffeinate -i python train.py`: asleep, it
keeps running just enough to overheat.
"""
import copy
import sys
import time

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as fn

from phrases import DATA

F = DATA / "feats"
DEV = "mps" if torch.backends.mps.is_available() else "cpu"
# features.py puts the end of the name at 2.04-2.12 s, and window j ends at
# 1.975 + .08j. So these end between the last sound of the name and half a second
# after it, and one of them has to fire. Which one is the network's business: a
# model that needs to hear the "is" in "desk is" to be sure can wait for it.
FIRE = list(range(2, 10))
FRAME_HOURS = .08 / 3600
WEIGHT = {"piper": .35, "accent": .35, "say": .20, "real": .10}
ALL = slice(None)


class Member(nn.Module):
    """A small network over the last few embeddings."""

    def __init__(self, mean, std, keep, h=128, drop=.5):
        super().__init__()
        self.keep = keep
        self.register_buffer("mean", mean)
        self.register_buffer("std", std)
        self.net = nn.Sequential(
            nn.Flatten(), nn.Linear(96 * keep, h), nn.LayerNorm(h), nn.ReLU(), nn.Dropout(drop),
            nn.Linear(h, h), nn.LayerNorm(h), nn.ReLU(), nn.Dropout(drop), nn.Linear(h, 1))

    def forward(self, x):
        if self.training:
            # A fifth of how much the embeddings themselves vary. Without it and
            # the heavy dropout, the background gets learned by heart.
            x = x + torch.randn_like(x) * 3
        return self.net((x[:, -self.keep:] - self.mean) / self.std)


class Net(nn.Module):
    """Several of them, voting.

    One alone has a handful of sounds it is certain about and wrong. They do not
    share them, so the average of six hears about ten more names in a hundred at
    the same number of false wakes. Half see only the last twelve embeddings,
    which is the name and little else; half see what came before it too.
    """

    def __init__(self, mean, std, keeps=(12, 12, 12, 16, 16, 16)):
        super().__init__()
        self.members = nn.ModuleList(Member(mean, std, k) for k in keeps)

    def votes(self, x):                         # (n, 16, 96) -> (n, members) logits
        return torch.cat([m(x) for m in self.members], 1)

    def forward(self, x):
        return self.votes(x).mean(1, keepdim=True)


def windows(x, which=ALL):
    """(n, 31, 96) clips -> (n * len(which), 16, 96)"""
    return x.unfold(1, 16, 1)[:, which].transpose(-1, -2).flatten(0, 1)


def load(split, kind):
    """{source: clips}, everything features.py made for one side of the split."""
    out = {}
    for p in sorted(F.glob(f"*_{split}_{kind}_*.npy")):
        out.setdefault(p.name.split("_")[0], []).append(np.load(p))
    return {k: np.concatenate(v) for k, v in out.items()}


def to_gpu(x, step=20000):
    return torch.cat([torch.from_numpy(np.array(x[i:i + step])).to(DEV) for i in range(0, len(x), step)])


def draw(pools, n):
    w = np.array([WEIGHT[k] for k in pools])
    share = np.random.multinomial(n, w / w.sum())
    return torch.cat([x[torch.randint(len(x), (int(m),), device=DEV)] for x, m in zip(pools.values(), share)]).float()


def some_of(background, n=200_000, block=2000):
    """A random slice of the background, as much as is worth keeping on the GPU."""
    n = min(n, len(background) // block * block)
    return torch.cat([torch.from_numpy(np.array(background[i:i + block])) for i in
                      np.random.randint(len(background) - block + 1, size=n // block)]).to(DEV)


@torch.no_grad()
def score(net, x, batch=32768):
    """Logits for (n, 16, 96) windows, or (n, 16) of them for (n, 31, 96) clips."""
    net.eval()
    if x.shape[1] == 31:
        return np.concatenate([net(windows(torch.from_numpy(x[i:i + 1024]).to(DEV).float())).view(-1, 16).cpu().numpy()
                               for i in range(0, len(x), 1024)])
    return np.concatenate([net(torch.from_numpy(np.array(x[i:i + batch])).to(DEV).float()).cpu().numpy()[:, 0]
                           for i in range(0, len(x), batch)])


@torch.no_grad()
def stream_scores(net, feats, batch=16384):
    """Logits as the Pi would see them: one window per 80 ms of continuous audio."""
    net.eval()
    return np.concatenate([
        net(torch.from_numpy(np.array(feats[i:i + batch + 15])).to(DEV).float().unfold(0, 16, 1).transpose(-1, -2)).cpu().numpy()[:, 0]
        for i in range(0, len(feats) - 15, batch)])


def events(s, thr, gap=25):
    """Separate times it would have fired: hits within two seconds are one."""
    hit = np.flatnonzero(s >= thr)
    return 0 if not len(hit) else int(1 + (np.diff(hit) > gap).sum())


def fit(pos, neg, background, steps, seed=0, false_alarm=100., rounds=20, rest=lambda: None):
    """Wrong about the background costs up to false_alarm times wrong about a name.

    That is the trade a wake word lives on: there are a million moments a day to
    be wrong in and a few dozen names to hear.
    """
    torch.manual_seed(seed)
    np.random.seed(seed)
    some = some_of(background)
    pos, neg = ({k: to_gpu(x) for k, x in d.items()} for d in (pos, neg))
    sample = torch.cat([x[:n].reshape(-1, 96).float() for x, n in [(some, 20000)] + [(x, 1000) for x in pos.values()]])
    net = Net(sample.mean(0), sample.std(0) + 1e-3).to(DEV)
    ema = copy.deepcopy(net).requires_grad_(False)
    opt = torch.optim.AdamW(net.parameters(), 2e-3, weight_decay=.02)
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, 2e-3, total_steps=steps, pct_start=.1)
    bce, hard = fn.binary_cross_entropy_with_logits, some[:4096]
    for step in range(steps):
        if step % 25 == 0:
            rest()
        if step >= steps // 10 and step % (steps // rounds) == 0:
            # Most of the world is nothing like the name and has nothing left to
            # teach. Go back over all of it for the parts that still fool the vote.
            worst = np.argpartition(score(ema, background), -20_000)[-20_000:]
            hard = torch.from_numpy(np.array(background[np.sort(worst)])).to(DEV)
            some = some_of(background)
        net.train()
        p, n = windows(draw(pos, 512), FIRE), windows(draw(neg, 256))
        b = [x[torch.randint(len(x), (3072,), device=DEV)].float() for x in (some, hard)]
        y = net.votes(torch.cat([p, n, *b]))
        # One of the moments after the name has to fire, not all of them; asking
        # for two keeps it from hanging everything on a single frame.
        yes = y[:len(p)].view(-1, len(FIRE), y.shape[1]).topk(2, 1).values.mean(1)
        no = y[len(p):]
        cost = 1 + (false_alarm - 1) * min(1, step / (steps * .7))
        loss = bce(yes, torch.ones_like(yes)) + cost * bce(no, torch.zeros_like(no))
        opt.zero_grad()
        loss.backward()
        nn.utils.clip_grad_norm_(net.parameters(), 1.0)
        opt.step()
        sched.step()
        with torch.no_grad():
            d = min(.999, (step + 1) / (step + 10))
            for q, r in zip(ema.parameters(), net.parameters()):
                q.lerp_(r, 1 - d)
        if step % (steps // 10) == 0:
            print(f"  step {step:5d} loss {loss.item():.3f}", flush=True)
    return ema.eval()


def bar(s, per_hour=1.5):
    """The lowest logit that fires at most this often on audio where nobody called it."""
    return next(t for t in np.arange(-5, 20, .05) if events(s, t) <= per_hour * len(s) * FRAME_HOURS)


def report(net, s, zero):
    """How often it fires when it should not, against how often it does when it should."""
    hours = len(s) * FRAME_HOURS
    pos, neg = load("test", "pos"), load("test", "neg")
    heard = {k: score(net, x)[:, 1:].max(1) for k, x in pos.items()}
    fooled = {k: score(net, x).max(1) for k, x in neg.items()}
    print(f"\nshare of held-out clips that fire, and false wakes per hour on {hours:.1f} h of other people's audio")
    print("score  wakes/h | hears the name in " + " ".join(f"{k:>6}" for k in pos) + " | fooled by " + " ".join(f"{k:>6}" for k in neg))
    for p in (.1, .2, .3, .4, .5, .6, .7, .8, .9, .95, .98, .99):
        t = np.log(p / (1 - p)) + zero
        print(f"{p:5.2f} {events(s, t) / hours:8.2f} |                   " + " ".join(f"{(v >= t).mean():6.1%}" for v in heard.values())
              + " |           " + " ".join(f"{(v >= t).mean():6.1%}" for v in fooled.values()), flush=True)


def export(net, path, zero):
    """One file openWakeWord can load: sixteen embeddings in, a score from 0 to 1 out.

    Centred on the bar, so 0.5 means the same thing whichever training run it
    came from and DESKY_WAKE_THRESHOLD outlives the model it was tuned on.
    """
    class Out(nn.Module):
        def __init__(self):
            super().__init__()
            self.net = copy.deepcopy(net).cpu()

        def forward(self, x):
            return torch.sigmoid(self.net(x) - zero)

    x = torch.randn(1, 16, 96)
    m = Out().eval()   # the exporter puts the mode back when it is done, dropout and all
    torch.onnx.export(m, x, str(path), input_names=["embeddings"], output_names=["desky"], dynamo=False)
    import onnxruntime
    got = onnxruntime.InferenceSession(str(path)).run(None, {"embeddings": x.numpy()})[0]
    assert got.shape == (1, 1) and abs(got - m(x).detach().numpy()).max() < 1e-4, got
    print(f"\nexported {path} ({path.stat().st_size / 1e6:.1f} MB)")


def make(steps=6000, rest=lambda: None, seed=0):
    """Train on everything in feats/ and write a model. Returns its path."""
    acav = DATA / "dl/acav_part.npy"
    background = np.memmap(acav, np.float16, "r", offset=128, shape=((acav.stat().st_size - 128) // (16 * 96 * 2), 16, 96))
    pos, neg = load("train", "pos"), load("train", "neg")
    print(f"{len(background) * 16 * FRAME_HOURS:.0f} h of background, names", {k: len(v) for k, v in pos.items()},
          "other speech", {k: len(v) for k, v in neg.items()}, DEV, flush=True)
    net = fit(pos, neg, background, steps, seed, rest=rest)
    s = stream_scores(net, np.load(DATA / "dl/validation_set_features.npy", mmap_mode="r"))
    zero = float(bar(s))
    report(net, s, zero)
    path = DATA / f"desky_{time.strftime('%Y%m%d_%H%M%S')}.onnx"
    export(net, path, zero)
    return path


if __name__ == "__main__":
    make(int(sys.argv[1]) if len(sys.argv) > 1 else 6000)
