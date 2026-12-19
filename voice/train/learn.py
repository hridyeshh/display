"""Keep learning from use: find the calls Desky missed, retrain, swap in what is better.

    python learn.py              one round now, if there is enough new to learn from
    python learn.py schedule     a round a day on this Mac, when it is plugged in and idle
    python learn.py unschedule
    python learn.py undo         go back to the model before the last one
    python learn.py selftest

Nobody labels anything. What people do next says it: somebody Desky did not hear
says it again or taps the phone, so a name in the seconds before a good wake is a
call it missed. A wake the server found nothing in is a false one. Anything in
between is left out, because one wrong label costs more than ten missing ones.

Whisper runs on this Mac and the sound stays in this house. Models go straight to
the Pi and never through git: the repo is public, and they are made of voices.
"""
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from difflib import SequenceMatcher
from pathlib import Path

import numpy as np

import real
from phrases import DATA

PI = os.environ.get("DESKY_PI", "hridyesh@deskdisplay.local")
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", PI]
HERE = Path(__file__).resolve().parent
AUDIO = DATA / "pi-audio"
USED = AUDIO / "wakeword-learning"       # what wake_word.py keeps in ~/wakeword-learning
ROWS, STATE = DATA / "learned.jsonl", DATA / "learn-state.json"
ENOUGH = 10                              # new mistakes worth half an hour of a laptop
RETRY_SEC = 30                           # said again within this counts as "said again"
SR = 16000

# "Desky" as Whisper spells it: dusky, this key, that's key, desk key, डिस्की. Not
# "देश की", which is as likely to be somebody talking about the country.
NAME = re.compile(r"(?:d|th?)[aeiouy]+(?:t?h?'?s+|th)h?[kcgp]+h?(?:y|i|ee?|ey|ie|ay)|presskey|(?:hey|hi|ok|okay)dusty|ड[ेैि]?स्?की")


def names(words):
    """When each thing that could be the name ends, from (word, start, end)s."""
    out = []
    for i in range(len(words)):
        for j in (i, i + 1):             # "this key" is two words
            said = re.sub(r"[\s.,!?;:\"।…-]", "", "".join(w[0] for w in words[i:j + 1])).lower()
            if j < len(words) and NAME.fullmatch(said):
                out.append(words[j][2])
                break
    return out


def line(words):
    return " ".join(w[0].strip() for w in words).strip()


def alike(a, b):
    """The same request twice, give or take how Whisper felt about the name."""
    a, b = (re.sub(r"[^\w\s]", "", line(w)).lower() for w in (a, b))
    return len(a) > 5 and SequenceMatcher(None, a, b).ratio() >= .6


def sort_out(events, hear, fires):
    """Exchanges -> (rows to learn from, lines that were wrongly ignored).

    hear(folder, clip) gives a clip's words, fires(clip, second) whether the model
    in use hears a name ending there. Both are passed in so this can be tested
    without a microphone, a model or a Whisper.
    """
    rows, ignored = [], []
    for e, after in zip(events, events[1:] + [None]):
        soon = after is not None and real.when(after["clip"]) - real.when(e["clip"]) < RETRY_SEC
        good = e.get("outcome") in ("answered", "listen")
        if e["how"] == "name":
            words, fire = hear("rec", e["clip"]), e["lead"]
            at = [t for t in names(words) if fire - 1.2 <= t <= fire + .1]
            if good and at:
                rows.append(dict(clip=e["clip"], folder="rec", label="name", at=at[-1], why="heard"))
            elif e.get("outcome") == "silent":
                if soon and after.get("outcome") == "answered":
                    if alike(words, hear("rec", after["clip"])):
                        ignored.append(line(words))
                elif not any(fire - 2 <= t <= fire + .5 for t in names(words)):
                    rows.append(dict(clip=e["clip"], folder="rec", label="room", at=fire, why="false wake"))
        if good and e["how"] in ("name", "tap") and e.get("before"):
            for t in names(hear("before", e["clip"])):
                # The end of a wake's own run-up is the call that worked.
                if (e["how"] == "tap" or t < e["before"] - 1.5) and not fires(e["clip"], t):
                    rows.append(dict(clip=e["clip"], folder="before", label="name", at=t, why="missed"))
    return rows, ignored


def verdict(calls, room, voices):
    """(install it?, why). Each is clips by (model in use, new one), True where it fires."""
    calls, room, voices = (np.asarray(x, bool).reshape(-1, 2) for x in (calls, room, voices))
    lost = int((calls[:, 0] & ~calls[:, 1]).sum())
    (c0, c1), (r0, r1), (v0, v1) = (x.sum(0).tolist() for x in (calls, room, voices))
    told = (f"real calls heard {c0} -> {c1} of {len(calls)}, false wakes {r0} -> {r1} of {len(room)}, "
            f"computer voices {v0} -> {v1} of {len(voices)}")
    if lost:
        return False, f"{told}: deaf to {lost} it used to hear"
    if r1 > r0:
        return False, f"{told}: wakes at more that is not a call"
    if v1 < v0 - .03 * len(voices):
        return False, f"{told}: forgetting voices it knew"
    if c1 == c0 and r1 == r0:
        return False, f"{told}: no better"
    return True, told


# --- sound ------------------------------------------------------------------
def path_of(folder, clip):
    return {"rec": AUDIO / "display/voice/recordings", "before": USED / "before",
            "near": AUDIO / "wakeword-near-misses"}[folder] / f"{clip}.wav"


def hear(folder, clip):
    import mlx_whisper
    p = path_of(folder, clip)
    if not p.exists() or p.stat().st_size < 4000:
        return []
    r = mlx_whisper.transcribe(real.read(p).astype(np.float32) / 32768, path_or_hf_repo="mlx-community/whisper-large-v3-turbo",
                               temperature=0.0, condition_on_previous_text=False, word_timestamps=True, verbose=None)
    return [(w["word"], float(w["start"]), float(w["end"])) for s in r["segments"] for w in s.get("words", [])]


def in_use():
    """The model the Pi is running: the newest of what ships and what was learned."""
    return max([*HERE.parent.glob("desky_*.onnx"), *(USED / "models").glob("desky_*.onnx")], key=lambda p: p.name)


def listener(model):
    from openwakeword.model import Model
    m = Model(wakeword_model_paths=[str(model)], vad_threshold=.5)

    def fires(clip, t):
        a = real.read(path_of("before", clip))
        a = np.concatenate([np.random.default_rng(0).normal(0, 30, 2 * SR).astype(np.int16), a, np.zeros(SR, np.int16)])
        m.reset()
        s = np.array([m.predict(a[i:i + 1280])[Path(model).stem] for i in range(0, len(a) - 1279, 1280)])
        end = int((t + 2) / .08)
        return bool(s[max(end - 4, 0):end + 14].max(initial=0) >= .5)
    return fires


def cut(row):
    """(audio, second the name ends) around what a row is about."""
    a = real.read(path_of(row["folder"], row["clip"]))
    if row["folder"] == "near":
        return a, 0
    back, on = (2.2, 1.0) if row["label"] == "name" else (1.8, .3)
    start = max(row["at"] - back, 0)
    return a[int(start * SR):int((row["at"] + on) * SR)], row["at"] - start


# --- one round --------------------------------------------------------------
def pull():
    subprocess.run([*SSH, "mkdir -p wakeword-learning"], check=True)      # nobody may have called it yet
    for src, dst in (("display/voice/recordings/", AUDIO / "display/voice/recordings"),
                     ("wakeword-near-misses/", AUDIO / "wakeword-near-misses"), ("wakeword-learning/", USED)):
        dst.mkdir(parents=True, exist_ok=True)
        # models/ is mirrored, so that undo on the Pi is undo here as well.
        subprocess.run(["rsync", "-a", "-e", " ".join(SSH[:-1]), f"{PI}:{src}", f"{dst}/"], check=True, timeout=600)
    there = subprocess.run([*SSH, "ls wakeword-learning/models 2>/dev/null; true"], capture_output=True, text=True, check=True).stdout.split()
    for p in (USED / "models").glob("*.onnx"):
        if p.name not in there:
            p.unlink()


def load(p, default):
    return json.loads(p.read_text()) if p.exists() else default


def rows_so_far():
    return [json.loads(x) for x in ROWS.read_text().splitlines()] if ROWS.exists() else []


def study():
    """Label whatever is new. Returns every row there has ever been."""
    state, rows = load(STATE, {}), rows_so_far()
    events = {}
    if (USED / "log.jsonl").exists():
        for x in (USED / "log.jsonl").read_text().splitlines():
            e = json.loads(x)
            events.setdefault(e["clip"], {}).update(e)
    events = [e for _, e in sorted(events.items()) if "how" in e]
    for e in events:
        p = path_of("before", e["clip"])
        e["before"] = len(real.read(p)) / SR if p.exists() and p.stat().st_size > 4000 else 0
    # The last one waits for the next round: what comes after it is half the evidence.
    fresh = [e for e in events if e["clip"] > state.get("upto", "")]
    if len(fresh) > 1:
        new, ignored = sort_out(fresh, hear, listener(in_use()))
        new = [r for r in new if r["clip"] != fresh[-1]["clip"]]
        calls = [real.when(e["clip"]) for e in events]
        near = [p.stem for p in (AUDIO / "wakeword-near-misses").glob("*.wav") if fresh[0]["clip"] < p.stem[:15] < fresh[-1]["clip"]]
        for n in sorted(near)[-200:]:
            if min(abs(real.when(n) - c) for c in calls) > 90 and not names(hear("near", n)):
                new.append(dict(clip=n, folder="near", label="room", at=0, why="near miss"))
        count = {}
        for r in rows + new:         # every third of each kind is kept back for the exam
            k = count[r["why"]] = count.get(r["why"], 0) + 1
            r["split"] = "test" if k % 3 == 0 else "train"
        with ROWS.open("a") as f:
            f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in new)
        rows += new
        state["upto"] = fresh[-2]["clip"]
        state["ignored"] = (state.get("ignored", []) + [x[:120] for x in ignored])[-8:]
        STATE.write_text(json.dumps(state, ensure_ascii=False))
        print(f"{len(fresh) - 1} exchanges:", {w: sum(r["why"] == w for r in new) for w in ("heard", "missed", "false wake", "near miss")},
              f"wrongly ignored: {len(ignored)}", flush=True)
        if ignored:
            subprocess.run([*SSH, "cat > wakeword-learning/ignored.txt"], input="\n".join(state["ignored"]), text=True, check=True)
    return rows


def retrain(rows, rest):
    """Everything the first model learned from, plus what has been learned since."""
    import train
    for p in (DATA / "feats").glob("real_*_1.npy"):
        p.unlink()
    for split in ("train", "test"):
        for kind, label in (("pos", "name"), ("neg", "room")):
            got = [cut(r) for r in rows if r["split"] == split and r["label"] == label]
            (DATA / f"clips/real_{split}_{kind}_1.npz").unlink(missing_ok=True)
            real.save(split, kind, [(a, f"at:{t:.2f}" if label == "name" else "") for a, t in got if len(a) > SR // 2], part=1)
    subprocess.run([sys.executable, "-W", "ignore", str(HERE / "features.py"), "real_*_1"], check=True)
    return train.make(int(os.environ.get("DESKY_TRAIN_STEPS", 6000)), rest=rest, seed=int(time.time()) % 10000)


def exam(old, new, rows):
    """Both models over the same sound, through the code the Pi runs. None of it was trained on."""
    from multiprocessing import Pool

    import evaluate
    flat = []                        # (group, clip, audio, shift)
    for stem, _, a, label in real.clips():
        if label == "name":          # the earliest calls were trained on; losing one is still losing one
            flat += [("calls", stem, a, s) for s in (0, 320, 640, 960)]
        elif label == "room" and stem.startswith(real.TEST_DAY):
            flat.append(("room", stem, a, 0))
    for i, r in enumerate(rows):
        if r["split"] == "test":
            name = r["label"] == "name"
            flat += [("calls" if name else "room", f"{i}", cut(r)[0], s) for s in ((0, 320, 640, 960) if name else (0,))]
    flat += [("voices", f"{v} {t}", evaluate.say((v, t)), 0) for v in evaluate.UNSEEN + evaluate.KNOWN for t in evaluate.PHRASES]
    with Pool(4) as p:
        got = np.array(p.map(evaluate.peaks, [(a, s, [str(old), str(new)]) for _, _, a, s in flat], chunksize=8))[:, 2:] >= .5
    by = {}
    for (group, clip, _, _), hit in zip(flat, got):
        by.setdefault(group, {}).setdefault(clip, []).append(hit)
    # A call counts as heard if it is at three of the four places it can fall on the frame grid.
    return verdict(*([np.mean(h, 0) >= .75 for h in by.get(g, {}).values()] for g in ("calls", "room", "voices")))


def install(model):
    """Onto the Pi, where it has to pass the script's own self-test before it counts."""
    subprocess.run([*SSH, f"mkdir -p wakeword-learning/models && cat > wakeword-learning/{model.name}"], input=model.read_bytes(), check=True)
    subprocess.run([*SSH, f"cd wakeword-learning && DESKY_WAKE_MODEL=$PWD/{model.name} ~/display/.venv/bin/python -W ignore "
                          f"~/display/voice/wake_word.py --selftest && mv {model.name} models/"], check=True, timeout=180)
    print(f"installed {model.name}; the Pi picks it up within a minute or two", flush=True)


def undo():
    r = subprocess.run([*SSH, "cd wakeword-learning && mkdir -p retired && f=$(ls models/desky_*.onnx | sort | tail -1) && mv $f retired/ && echo took away $f"],
                       capture_output=True, text=True)
    print(r.stdout.strip() or "nothing learned to take away: the Pi is on the model that ships")


def once(rest=lambda: None):
    held = open(DATA / "learn.lock", "w")
    try:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return print("another round is already running")
    pull()
    rows, state = study(), load(STATE, {})
    mistakes = sum(r["why"] in ("missed", "false wake") for r in rows)
    new = mistakes - state.get("used", 0)
    if new < ENOUGH:
        return print(f"{new} new mistakes to learn from, waiting for {ENOUGH}")
    old = in_use()
    model = retrain(rows, rest)
    good, why = exam(old, model, rows)
    state["used"] = mistakes
    STATE.write_text(json.dumps(state, ensure_ascii=False))
    print(f"{'better' if good else 'not installed'}: {old.stem} -> {model.stem}: {why}", flush=True)
    if good:
        install(model)


# --- every day ----------------------------------------------------------------
PLIST = Path.home() / "Library/LaunchAgents/com.desky.learn.plist"


def out(*cmd):
    return subprocess.run(cmd, capture_output=True, text=True).stdout


def away():
    """Seconds since anybody touched this Mac."""
    ns = re.search(r'"HIDIdleTime" = (\d+)', out("ioreg", "-r", "-d", "1", "-c", "IOHIDSystem"))
    return int(ns[1]) / 1e9 if ns else 0


def rest():
    """Give the Mac back to whoever returns to it, and let it cool: it has no fan."""
    while away() < 60 or "AC Power" not in out("pmset", "-g", "batt"):
        time.sleep(30)
    while int(out("osascript", "-l", "JavaScript", "-e", 'ObjC.import("Foundation"); $.NSProcessInfo.processInfo.thermalState') or 0) >= 2:
        time.sleep(15)


def daily():
    """Called every five minutes. An hour of the night would do nicely, but a Mac asleep keeps no appointments."""
    stamp = DATA / "learn-last"
    if (stamp.exists() and time.time() - stamp.stat().st_mtime < 20 * 3600) or away() < 300 or "AC Power" not in out("pmset", "-g", "batt"):
        return
    subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
    print(time.strftime("\n%Y-%m-%d %H:%M"), flush=True)
    try:
        once(rest)
    except subprocess.CalledProcessError as e:
        # No stamp, so a Pi that was switched off gets another try. "No route to
        # host" with the Pi up is macOS: System Settings, Privacy & Security,
        # Local Network, and allow Python.
        return print("stopped:", e, flush=True)
    stamp.touch()


def schedule():
    import plistlib
    import shutil
    # A copy, because macOS does not let background jobs read the Desktop. Run this
    # again after changing anything in voice/.
    code = DATA / "code/voice"
    shutil.copytree(HERE.parent, code, dirs_exist_ok=True, ignore=shutil.ignore_patterns("recordings", "__pycache__", "hey_desky*"))
    log = str(DATA / "learn.log")
    PLIST.write_bytes(plistlib.dumps({
        "Label": "com.desky.learn", "ProgramArguments": [sys.executable, "-W", "ignore", str(code / "train/learn.py"), "daily"],
        "EnvironmentVariables": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "DESKY_TRAIN_DATA": str(DATA), "PYTHONDONTWRITEBYTECODE": "1"},
        "StartInterval": 300, "Nice": 10, "StandardOutPath": log, "StandardErrorPath": log}))
    unschedule(quiet=True)
    subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(PLIST)], check=True)
    print(f"on. What it does goes to {log}")


def unschedule(quiet=False):
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/com.desky.learn"], capture_output=True)
    if not quiet:
        PLIST.unlink(missing_ok=True)
        print("off")


def selftest():
    w = lambda text, end=1.0: [(x, end - .2, end) for x in text.split()]
    for yes in ("Desky,", "dusky", "This key", "That's key,", "Desk key.", "Tesky", "Death key", "Deskhe", "डेस्की", "डिस्की।", "Press key,", "Hey Dusty"):
        assert names(w(yes)), yes
    for no in ("the desk", "Becky", "risky", "disk is", "देश की", "this is", "takes a", "whiskey", "dusty"):
        assert not names(w(no)), no

    clip = lambda s: f"20270101_1200{s:02d}"
    said = {("before", clip(10)): [("Desky", 2.0, 2.4), ("lights", 2.5, 2.9), ("off", 3.0, 3.2), ("Desky", 10.9, 11.6)],
            ("rec", clip(10)): [("Desky", 3.2, 3.7), ("lights", 3.8, 4.1), ("off", 4.2, 4.4)],
            ("rec", clip(50)): w("so anyway I told them", 4.0)}
    heard = lambda folder, c: said.get((folder, c), [])
    ev = lambda s, how, outcome, before=0: dict(clip=clip(s), how=how, outcome=outcome, lead=4.0, before=before)
    rows, ignored = sort_out([ev(10, "name", "answered", 12.0), ev(50, "name", "silent")], heard, lambda c, t: False)
    assert [(r["why"], r["at"]) for r in rows] == [("heard", 3.7), ("missed", 2.4), ("false wake", 4.0)], rows
    # It did hear that one, so nothing was missed. And only a tap can make the last word of a run-up a miss.
    assert [r["why"] for r in sort_out([ev(10, "name", "answered", 12.0)], heard, lambda c, t: True)[0]] == ["heard"]
    assert [r["at"] for r in sort_out([ev(10, "tap", "answered", 12.0)], heard, lambda c, t: False)[0]] == [2.4, 11.6]
    # Ignored, then said again and answered: the ears were right and the server was wrong.
    said["rec", clip(20)] = w("This key, dim it a little", 3.8)
    said["rec", clip(30)] = w("Desky, dim it a little", 3.8)
    rows, ignored = sort_out([ev(20, "name", "silent"), ev(30, "name", "answered")], heard, lambda c, t: True)
    assert ignored == ["This key, dim it a little"] and [r["why"] for r in rows] == ["heard"], (rows, ignored)
    # Ignored, then answered about something else: no telling, so nothing is learned.
    said["rec", clip(30)] = w("Desky, what is the capital of Peru", 3.8)
    said["rec", clip(20)] = w("pass me the salt", 4.0)
    rows, ignored = sort_out([ev(20, "name", "silent"), ev(30, "name", "answered")], heard, lambda c, t: True)
    assert not ignored and [r["why"] for r in rows] == ["heard"], (rows, ignored)

    T, F = True, False
    same = [(T, T)] * 40
    assert verdict([(T, T), (F, T)], [(F, F)], same)[0]
    assert verdict([(T, T)], [(T, F)], same)[0]
    assert not verdict([(T, F), (F, T), (F, T)], [(F, F)], same)[0], "lost a call it had"
    assert not verdict([(T, T), (F, T)], [(F, T)], same)[0], "more false wakes"
    assert not verdict([(T, T), (F, T)], [(F, F)], [(T, F)] * 5 + same)[0], "forgot voices"
    assert not verdict([(T, T)], [(F, F)], same)[0], "no better is not better"
    print("learn selftest ok")


if __name__ == "__main__":
    what = sys.argv[1] if len(sys.argv) > 1 else "once"
    todo = {"once": once, "daily": daily, "schedule": schedule, "unschedule": unschedule, "undo": undo, "selftest": selftest}
    todo[what]() if what in todo else sys.exit(__doc__)
