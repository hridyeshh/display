"""
desky widget — Now Playing
240x320 RGB. The panel as a now-playing card: the cover large and centred,
the song and the artist captioned under it.
"""

import os
import io
import math as _math
import time as _time
import threading
import urllib.parse
import requests
from PIL import Image, ImageDraw, ImageFont

from .theme import wrap, ACCENT_WARM

W, H = 240, 320
PAD = 22

BG           = (10, 10, 10)
BG2          = (17, 17, 17)
FG           = (242, 242, 242)
FG_MUTE      = (107, 107, 107)
FG_DIM       = (58, 58, 58)
ACCENT_MUSIC = (252, 60, 68)

FONT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fonts")
BACKEND = "https://web-production-12607.up.railway.app"
POLL_INTERVAL = 5

_cache_lock = threading.Lock()
_cache      = {"data": None}
_art_cache  = {"url": "", "img": None}

# Last.fm serves this hash as its "no album art" placeholder star. Apple Music
# scrobbles almost never carry real art, so treat it as empty and fall back.
_LASTFM_PLACEHOLDER = "2a96cbd8b46e442fc41c2b86b821562f"
_itunes_cache = {"key": "", "url": None}

def _itunes_art(track, artist):
    """Look up real cover art from the iTunes Search API (Apple Music source)."""
    key = f"{track}|{artist}"
    if _itunes_cache["key"] == key:
        return _itunes_cache["url"]
    result = None
    try:
        term = urllib.parse.quote(f"{track} {artist}".strip())
        url = f"https://itunes.apple.com/search?term={term}&entity=song&limit=1"
        res = requests.get(url, timeout=5)
        results = res.json().get("results", [])
        if results:
            art = results[0].get("artworkUrl100", "")
            if art:
                result = art.replace("100x100bb", "300x300bb")
    except Exception:
        result = None
    _itunes_cache["key"] = key
    _itunes_cache["url"] = result
    return result

def _resolve_art(url, track, artist):
    """Prefer a real Last.fm URL; otherwise fall back to iTunes lookup."""
    if url and _LASTFM_PLACEHOLDER not in url:
        return url
    return _itunes_art(track, artist)

def _do_fetch():
    try:
        resp = requests.get(BACKEND + "/widget/spotify", timeout=4)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict):
            with _cache_lock:
                _cache["data"] = data
    except Exception as e: pass

def _poll_loop():
    while True:
        _do_fetch()
        _time.sleep(POLL_INTERVAL)

def _fetch_spotify():
    with _cache_lock: return _cache["data"]

threading.Thread(target=_poll_loop, daemon=True, name="music-poller").start()

def _font(name, size):
    try: return ImageFont.truetype(os.path.join(FONT_DIR, f"{name}.ttf"), size)
    except OSError: return ImageFont.load_default()

def _tw(d, text, font): return d.textlength(text, font=font)

def _truncate(d, text, font, max_w):
    if _tw(d, text, font) <= max_w: return text
    while text and _tw(d, text + "..", font) > max_w: text = text[:-1]
    return text + ".."

# Lines the track title may run to before it starts losing characters, and the
# distance between them. 30 is VT323 34 set nearly solid, which is what the
# design does elsewhere on this panel — the numerals are tall and the gap
# between two title lines wants to read as one block, not two rows.
TITLE_LINES = 2
TITLE_LINE_H = 24

# Artwork first and large, the words a caption under it. The old layout spent
# the top of the panel on a 46px thumbnail in a header row and gave the body to
# three lines of grey text, which is backwards — from a desk away the cover is
# the only part of a now-playing screen that reads at all.
#
# ART is the one number to resize the cover by. It is not larger because the
# caption below has to survive its own worst case: a title that needs both its
# lines, an artist under that, and the progress row under that. Everything from
# CAP_TOP down is measured back from the bottom of the panel.
HEAD_Y   = 24
ART      = 144
# 30px clear of the equaliser, which hangs to y=34. Keep (W - ART) even so
# ART_X centres exactly rather than landing a pixel off.
ART_TOP  = 64
ART_X    = (W - ART) // 2
CAP_TOP  = ART_TOP + ART + 12   # where the title starts
CAP_GAP  = 6                    # title block to artist

def _title_lines(d, text, font, max_w):
    """Wrap the track over up to TITLE_LINES lines, ".." on the last if needed.

    Song titles are not headlines. "Everything In Its Right Place" is about a
    line and a half at 34px, and truncating it to one threw away the half that
    says which song it is. Anything still too long for two lines ends in the
    same ".." it always did — as does a single unbreakable word, which wrap()
    cannot split and hands back overflowing its line.
    """
    lines = wrap(text, font, max_w) or [""]
    if len(lines) > TITLE_LINES:
        # Fold the overflow back onto the last visible line so the ".." lands
        # where the text actually ran out, not at whatever word boundary the
        # wrap happened to pick.
        lines = lines[:TITLE_LINES - 1] + [" ".join(lines[TITLE_LINES - 1:])]
    return [_truncate(d, ln, font, max_w) for ln in lines]

def _pixel_note(d, x, y, color):
    d.rectangle([x + 2,  y + 18, x + 10, y + 24], fill=color)
    d.rectangle([x + 14, y + 14, x + 22, y + 20], fill=color)
    d.rectangle([x + 8,  y + 4,  x + 10, y + 18], fill=color)
    d.rectangle([x + 20, y + 2,  x + 22, y + 14], fill=color)
    d.rectangle([x + 8,  y + 2,  x + 22, y + 6],  fill=color)

def _get_clean_album(url, size=46):
    global _art_cache
    if not url: return None
    if _art_cache["url"] == url and _art_cache["img"] is not None: return _art_cache["img"]

    try:
        res = requests.get(url, timeout=10)
        img_raw = Image.open(io.BytesIO(res.content))
        clean_art = img_raw.convert("RGB").resize((size, size), Image.Resampling.LANCZOS)
        _art_cache["url"] = url
        _art_cache["img"] = clean_art
        return clean_art
    except Exception as e: return None

def _draw_head(d, label, label_color, eq_color):
    """The one-line header: what this screen is, and whether it is live.

    The artwork used to live up here at 46px. It is the body of the panel now,
    so all this row carries is the label and the equaliser — which is the only
    thing on screen saying the song is playing rather than paused on the last
    thing heard.
    """
    f_lbl = _font("PressStart2P-Regular", 8)
    d.text((PAD, HEAD_Y), label, font=f_lbl, fill=label_color, anchor="la")

    lx = W - PAD - 21           # four 3px bars on a 6px pitch
    bar_y = HEAD_Y - 4
    if label_color == ACCENT_MUSIC:
        t = _time.time() * 12
        hgts = [
            int(9 + 5 * _math.sin(t)),
            int(9 + 5 * _math.sin(t + 1.5)),
            int(9 + 5 * _math.sin(t + 3.0)),
            int(9 + 5 * _math.sin(t + 4.5))
        ]
        hgts = [max(3, min(14, h)) for h in hgts]
    else:
        hgts = [4, 4, 4, 4]

    for i, hgt in enumerate(hgts):
        bx = lx + i * 6
        d.rectangle([bx, bar_y + (14 - hgt), bx + 3, bar_y + 14], fill=eq_color)

def _draw_art(img_canvas, d, art_url):
    """The cover, or the empty plate that stands in for it."""
    # -1 on both far edges: rectangle() is inclusive of its corners, so without
    # it the backing plate is ART+1 wide and sits a pixel left of centre while
    # the artwork pasted on top of it does not.
    d.rectangle([ART_X, ART_TOP, ART_X + ART - 1, ART_TOP + ART - 1], fill=BG2)
    art_img = _get_clean_album(art_url, size=ART)
    if art_img:
        img_canvas.paste(art_img, (ART_X, ART_TOP))
    else:
        # The note glyph is drawn at its fixed ~24px and centred in the plate
        # rather than scaled up to fill it: a blown-up placeholder reads as a
        # broken image, a small one in a lot of space reads as empty.
        _pixel_note(d, ART_X + (ART - 24) // 2, ART_TOP + (ART - 26) // 2, FG_DIM)

def _render_placeholder(img, d, headline, note):
    """Not-configured and silent are one panel with different words: an empty
    plate where the cover goes, and the reason underneath it."""
    _draw_head(d, "NOW PLAYING", FG_MUTE, FG_DIM)
    _draw_art(img, d, None)
    f_lbl = _font("PressStart2P-Regular", 8)
    d.text((W // 2, CAP_TOP + 4), headline, font=f_lbl, fill=FG_MUTE, anchor="ma")
    d.text((W // 2, CAP_TOP + 26), note, font=f_lbl, fill=FG_DIM, anchor="ma")
    return img

# album, elapsed and duration are still accepted so callers that pass them keep
# working, but nothing draws them. The cover IS the album, and the progress bar
# and its 1:23/4:04 row came off with it: this panel is a now-playing card, and
# a card says what is playing, not how far through it you are.
def render(track=None, artist=None, album=None, elapsed=None, duration=None):
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    art_url = None

    if track is None and artist is None:
        data = _fetch_spotify()
        if not data:
            data = {"status": "not_configured"}
        status = data.get("status", "not_configured")

        if status == "not_configured":
            return _render_placeholder(img, d, "NOT CONFIGURED", "CHECK API KEYS")
        if status != "playing":
            return _render_placeholder(img, d, "SILENT", "PLAY SOMETHING")

        track    = data.get("track", "")
        artist   = data.get("artist", "")
        art_url  = data.get("image_url", "")

    track = (track or "Midnight City")
    artist = (artist or "M83")

    f_title = _font("VT323-Regular", 26)
    f_sub   = _font("VT323-Regular", 20)

    art_url = _resolve_art(art_url, track, artist)
    _draw_head(d, "NOW PLAYING", ACCENT_MUSIC, ACCENT_MUSIC)
    _draw_art(img, d, art_url)

    inner = W - 2 * PAD

    # Centred under the cover, and the artist follows the title rather than
    # sitting at a fixed y — otherwise a one-line title leaves the two of them
    # a whole line apart and they stop reading as one caption.
    y = CAP_TOP
    for line in _title_lines(d, str(track).upper(), f_title, inner):
        d.text((W // 2, y), line, font=f_title, fill=FG, anchor="ma")
        y += TITLE_LINE_H
    # The clock's date amber, not FG_MUTE. Grey is the right weight for a
    # caption on a bright panel and disappears on this one — the artist sits
    # under a photograph, and #6B6B6B against album art is unreadable from a
    # desk away. This puts a second accent on the screen, which the design
    # system otherwise avoids, but legibility outranks that here.
    d.text((W // 2, y + CAP_GAP), _truncate(d, str(artist).upper(), f_sub, inner),
           font=f_sub, fill=ACCENT_WARM, anchor="ma")
    return img


if __name__ == "__main__":
    # ponytail: offline self-check — the wrap is the only real logic on this
    # panel, and checking it needs no album art, no network and no display.
    _d = ImageDraw.Draw(Image.new("RGB", (W, H)))
    _f = _font("VT323-Regular", 26)
    _inner = W - 2 * PAD
    _lines = lambda t: _title_lines(_d, t.upper(), _f, _inner)

    _long = "A Really Absurdly Long Song Title That Will Not Fit At All"
    assert _lines("Midnight City") == ["MIDNIGHT CITY"], "a short title grew a line"
    assert len(_lines("Everything In Its Right Place")) == 2, "no second line"
    assert len(_lines(_long)) == TITLE_LINES, "ran past the line budget"
    assert _lines(_long)[-1].endswith(".."), "overflow lost its ellipsis"
    # The case wrap() cannot help with: one word wider than the panel.
    assert _lines("Supercalifragilisticexpialidocious")[0].endswith("..")
    for _t in ("Midnight City", "Everything In Its Right Place", _long):
        for _ln in _lines(_t):
            assert _tw(_d, _ln, _f) <= _inner, f"{_ln!r} overflows the panel"
    # A two-line title is the tallest this panel gets, and with the progress
    # row gone the bottom gutter is all that is left to run out of.
    _caption_bottom = CAP_TOP + TITLE_LINES * TITLE_LINE_H + CAP_GAP + 20
    assert _caption_bottom <= H - PAD, \
        f"a two-line title runs off the bottom ({_caption_bottom} vs {H - PAD})"
    assert ART_TOP + ART < CAP_TOP, "the cover overlaps its own caption"
    assert ART_X >= 0 and ART_X + ART <= W, "the cover is wider than the panel"
    assert W - (ART_X + ART) == ART_X, "the cover is off centre — is ART odd?"
    assert ART_TOP - 34 >= 20, "the cover is crowding the header"
    print("music title wrap + layout ok")
