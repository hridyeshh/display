#!/usr/bin/env python3
"""Name the song playing in the room, the way Shazam does, for nothing.

shazamio boils twelve seconds of microphone down to a fingerprint here on the Pi
and asks Shazam's own server whose it is. There is no key and no account, so
there is nothing that could send a bill, and the sound itself never leaves the
desk. What it costs instead is certainty: this is nobody's official API, it turns
away more than three or four questions a minute, and the day it stops answering
altogether `pip install -U shazamio` is the first thing to try.

It hears the room, so music in headphones does not exist as far as it knows.

wake_word.py owns the microphone and offers what it hears to hear(). Runnable on
its own too, to ask about a recording:

    python song.py clip.wav
    python song.py --selftest
"""

import asyncio
import io
import json
import os
import sys
import threading
import time
import wave
from pathlib import Path

import numpy as np
from aiohttp_retry import ExponentialRetry
from shazamio import Shazam
from shazamio.client import HTTPClient

SAMPLE_RATE = 16000  # what wake_word.py records at

# The last song named, for widgets/music.py. Its age is what says the song is
# still playing: every match rewrites it, so a network that drops or a service
# that dies clears the screen just as music stopping does.
SONG_FILE = "/dev/shm/desky_song"

# Touched by widgets/music.py for as long as a screen is showing it. With nobody
# looking — another widget, screens off — nothing is asked.
WANTED_FILE = "/dev/shm/desky_song_wanted"
WANTED_SEC = 10

# Between questions. Every 10 s was too often: Shazam refused (HTTP 429) two or
# three in a row after every three or four it answered. At 30 s it refused none
# of twelve.
EVERY_SEC = 30

# Below this the room is not playing anything: the median 80 ms frame, in the same
# units as SILENCE_RMS in wake_word.py. The median because music fills every
# moment where a door or a keyboard fills a few. This room's own floor sits at
# 200-300. Set DESKY_SONG_RMS in /etc/desky.env if quiet music goes unnoticed.
QUIET_RMS = float(os.environ.get("DESKY_SONG_RMS", "400"))

# How far a match may be sped up, slowed or shifted from the original, as a
# fraction. Shazam would rather bend some other record to fit than say it does
# not know, and this is where that shows. Through a simulated room, 17 of 18 right
# answers were within 0.0016, and the wrong ones — a karaoke cover, a remix, the
# song before — started at 0.0059. What still gets past is a record that samples
# the real one, and that only lasts until the next question.
MAX_SKEW = 0.003

_next_ask = 0.0
_last = None


async def _ask(audio):
    # One attempt. The library's own client meets a refusal with twenty retries
    # over several minutes, and by then the answer is about a different song.
    async with HTTPClient(ExponentialRetry(attempts=1)) as http:
        return await Shazam(http_client=http).recognize(audio, max_skew=MAX_SKEW)


def identify(audio):
    """The song in a WAV's bytes as {"track", "artist", "image_url"}, or None."""
    track = asyncio.run(asyncio.wait_for(_ask(audio), 20)).get("track")
    if not track:
        return None
    return {"track": track.get("title", ""),
            "artist": track.get("subtitle", ""),
            "image_url": (track.get("images") or {}).get("coverart", "")}


def to_wav(samples):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(samples.tobytes())
    return buf.getvalue()


def _look(samples, log):
    global _last
    try:
        song = identify(to_wav(samples))
        if song is None:
            return
        # Replaced whole, never written in place: the display reads this once a
        # second from another process.
        with open(SONG_FILE + ".tmp", "w") as f:
            json.dump(song, f)
        os.replace(SONG_FILE + ".tmp", SONG_FILE)
        if song != _last:
            _last = song
            log(f"song: {song['track']} by {song['artist']}")
    except Exception as e:
        log(f"song lookup failed: {repr(e)[:160]}")


def hear(frames, log):
    """Take the last few seconds of the room, and ask about them if it is time.

    Called from the wake-word loop, so the asking happens on a thread.
    """
    global _next_ask
    try:
        if time.time() - os.path.getmtime(WANTED_FILE) > WANTED_SEC:
            return
    except OSError:
        return

    heard = np.stack(list(frames))
    if np.median(np.sqrt(np.mean(heard.astype(np.float32) ** 2, axis=1))) < QUIET_RMS:
        # Paused. Take it off the screen now rather than when it goes stale.
        Path(SONG_FILE).unlink(missing_ok=True)
        return
    if time.monotonic() < _next_ask:
        return
    _next_ask = time.monotonic() + EVERY_SEC
    threading.Thread(target=_look, args=(heard.ravel(), log), daemon=True).start()


def selftest():
    """When it asks, when it does not, and what ends up on the screen. Offline."""
    import tempfile
    folder = Path(tempfile.mkdtemp())
    asked, logged = [], []
    answer = {"track": "Kesariya", "artist": "Pritam", "image_url": ""}
    replies = [answer]
    globals().update(SONG_FILE=str(folder / "song"), WANTED_FILE=str(folder / "wanted"),
                     identify=lambda audio: asked.append(audio) or replies[0])
    music = [np.full(1280, 3000, np.int16)] * 150
    # A quiet room with somebody typing in it: loud, but only now and then.
    typing = ([np.full(1280, 200, np.int16)] * 4 + [np.full(1280, 9000, np.int16)]) * 30

    def offer(frames, wait_over=True):
        if wait_over:
            globals()["_next_ask"] = 0.0
        hear(frames, logged.append)
        for t in threading.enumerate():
            if t.daemon:
                t.join(5)
        return len(asked)

    song, wanted = Path(SONG_FILE), Path(WANTED_FILE)
    assert offer(music) == 0, "asked with no screen showing it"
    wanted.touch()
    assert offer(typing) == 0, "asked about a keyboard"
    assert offer(music) == 1 and json.loads(song.read_text()) == answer
    with wave.open(io.BytesIO(asked[0])) as w:
        assert (w.getframerate(), w.getnchannels(), w.getnframes()) == (SAMPLE_RATE, 1, 150 * 1280)
    assert offer(music, wait_over=False) == 1, "asked again too soon"
    assert offer(music) == 2 and len(logged) == 1, f"the same song logged twice: {logged}"

    replies[0] = None
    assert offer(music) == 3 and song.exists(), "one miss cleared a song that is still playing"
    offer(typing)
    assert not song.exists(), "music stopped and the song stayed up"

    def refuse(audio):
        raise RuntimeError("429")
    globals()["identify"] = refuse
    offer(music)
    assert "429" in logged[-1] and not song.exists(), logged

    globals()["identify"] = asked.append
    os.utime(wanted, (0, 0))
    assert offer(music) == 3, "still asking after the screen moved on"
    print("song selftest ok")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: song.py clip.wav | --selftest")
    if sys.argv[1] == "--selftest":
        selftest()
    else:
        print(identify(Path(sys.argv[1]).read_bytes()) or "no match")
