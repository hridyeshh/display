"""
desky — Raspberry Pi display driver (3x ILI9341 240x320 over SPI)
"""

import os
import time
import math
import json
import threading
import socket
import random
import numpy as np
import spidev
import lgpio
import requests
from PIL import Image, ImageDraw, ImageFont

W, H = 240, 320
BACKEND = "https://web-production-12607.up.railway.app"
POLL_SEC = 5
HEARTBEAT_SEC = 5

BACKLIGHT_PIN = None
# GPIO12, not 17. Nothing on this build's panels is wired to either — the PWM
# below drives the pad correctly and reaches no LED — but 17 is what encoder.py
# reads as its A channel, and an output claim there stops the knob dead. 12 is
# free, and unlike 17 it is a hardware PWM channel, so it is also the right pin
# to land a backlight MOSFET on if one is ever fitted.
BRIGHTNESS_PIN = 12

# Night mode channel gains, roughly iOS night shift at a medium setting. Red is
# untouched at 1.0 and so has no constant.
NIGHT_G = 0.88
NIGHT_B = 0.65

# Bumped whenever something that changes how the current frame LOOKS arrives —
# brightness or night mode — as opposed to what it shows. A screen holding a
# frame watches this and repaints from the image it already has, instead of
# waiting out the hold and then re-rendering the widget. That render is 640ms
# for weather and a Spotify round-trip for music, which is why a night mode
# toggle used to take seconds to appear.
VISUAL_EPOCH = 0
_current_brightness = 100
SPI_LOCK = threading.Lock()

import widgets.clock as widget_clock
import widgets.weather as widget_weather
import widgets.music as widget_music
import widgets.tasks as widget_tasks
import widgets.gif as widget_gif
import widgets.timer as widget_timer
import widgets.calendar as widget_calendar
import widgets.quote as widget_quote
import widgets.pet as widget_pet
import widgets.byte as widget_byte
# The bulb executor, shared with the voice loop. Only this end can reach the
# lamp — it takes UDP on this LAN, and the backend is not on it.
from voice.light import apply_action as bulb_apply_action

WIDGETS = {
    "clock":   widget_clock.render,
    "weather": widget_weather.render,
    "music":   widget_music.render,
    "tasks":   widget_tasks.render,
    "gif":     widget_gif.render,
    "quote":   widget_quote.render,
    "pet":     widget_pet.render,
}

_KEY_NUM = {"screen1": 1, "screen2": 2, "screen3": 3}

CAL_SCREEN = "screen1"
# Which physical screen "Byte" takes over during a voice interaction. Byte has
# no CONFIG slot: this screen keeps rendering its configured widget and Byte
# only borrows it while voice_state is anything other than 'idle'.
VOICE_SCREEN = "screen2"
CAL_MILESTONES = (30, 15)
BANNER_SEC = 10
MUSIC_IDLE_FALLBACK_SECONDS = 30  # 30 seconds of silence before fallback triggers

UPCOMING_EVENTS = []
_FIRED = set()

# --- alarms and reminders --------------------------------------------------
# The Pi fires these itself, from its own clock, against the list the backend
# pushes over the same SSE stream as everything else. Nothing asks the server at
# 07:00 — which is the point: a dead network, or a Railway container restarting
# at the moment an alarm is due, costs nothing, because the schedule is already
# here. The backend still owns the bookkeeping; this end reports that it fired
# and the server decides what that means for a repeating alarm.
#
# Both kinds arrive in one list and are told apart by `kind`. They differ only in
# what happens at the moment they go off: an alarm raises a flag and rings until
# somebody stops it, a reminder says its piece once and clears itself. That
# difference is the few lines in _alarm_tick, not a second mechanism.
ALARM_FILE = "/dev/shm/desky_alarm"          # exists == ringing; wake_word.py rings on it
ALARM_CMD_FILE = "/dev/shm/desky_alarm_cmd"  # "dismiss" | "snooze", from encoder.py or wake_word.py
REMINDER_FILE = "/dev/shm/desky_reminder"    # holds the text; wake_word.py speaks it twice
ANNOUNCE_FILE = "/dev/shm/desky_announce"    # "offline" | "online"; wake_word.py speaks it

# Must match alarmRingCap in the backend's internal/handlers/scheduled.go. Two
# copies, because neither side can ask the other at the moment it matters.
ALARM_RING_CAP = 600

# How long a reminder stays on screen. Matches voiceIdleAfter on the backend, so
# a reminder lingers exactly as long as a spoken answer does — long enough to
# read once the audio has finished.
REMINDER_SHOW_SEC = 25

# How late an alarm may still fire. A Pi that boots at 07:02 should still wake
# you; one that boots at 11:00 should not — an alarm hours late is noise, and
# noise you have to get up and stop.
ALARM_GRACE = 300

# Below this year the system clock has not been set yet. Without the guard a Pi
# that boots before NTP syncs reads 1970, finds every alarm overdue, and fires
# the lot at once.
ALARM_MIN_YEAR = 2025

# The ringing alarm, or id None. Written by alarm_loop, read by every screen.
ALARM = {"id": None, "time": "", "label": "", "since": 0.0}

# The reminder currently showing, or id None. Unlike ALARM this needs no dismiss
# and holds no flag anyone waits on — it exists only so the screen knows what to
# draw until REMINDER_SHOW_SEC is up.
REMINDER = {"id": None, "text": "", "since": 0.0}

# Alarms already rung, keyed by (id, next_at) rather than id alone: the server
# advances a repeating alarm to a new next_at when it fires, and that new instant
# is a genuinely different ring which this set must not suppress.
_ALARM_FIRED = set()

CONFIG = {"screen1": "clock", "screen2": "music", "screen3": "weather"}

GPIO: int = None  # type: ignore
_CLAIMED = set()

def _claim_output(pin, level):
    if pin is None: return
    assert GPIO is not None, "GPIO handle must be initialized"
    try:
        if pin not in _CLAIMED:
            lgpio.gpio_claim_output(GPIO, pin, level)
            _CLAIMED.add(pin)
        else:
            lgpio.gpio_write(GPIO, pin, level)
    except Exception as e:
        print(f"[warning] Pin {pin} busy or bypassed: {e}")

def render_placeholder(name):
    img = Image.new("RGB", (W, H), (10, 10, 10))
    d = ImageDraw.Draw(img)
    try:
        f_lbl = ImageFont.truetype("/home/hridyesh/display/fonts/PressStart2P-Regular.ttf", 10)
        f_sub = ImageFont.truetype("/home/hridyesh/display/fonts/PressStart2P-Regular.ttf", 8)
    except OSError:
        f_lbl = f_sub = ImageFont.load_default()
        
    d.rectangle([14, 14, W - 14, H - 14], outline=(34, 34, 34), width=2)
    
    t = time.time() * 4
    pulse = int(140 + 115 * math.sin(t))
    pulse = max(40, min(255, pulse))
    
    d.text((W // 2, H // 2 - 15), "INITIALIZING...", font=f_lbl, fill=(pulse, pulse, pulse), anchor="mm")
    d.text((W // 2, H // 2 + 15), f"WIDGET: {str(name).upper()}", font=f_sub, fill=(252, 60, 68), anchor="mm")
    return img

class DisplayPanel:
    def __init__(self, port, device, dc, rst, speed, flip_180=False):
        self.dc = dc
        self.rst = rst
        self.flip_180 = flip_180
        self.spi = spidev.SpiDev()
        self.spi.open(port, device)
        self.spi.max_speed_hz = speed
        self.spi.mode = 0
        _claim_output(dc, 0)
        if self.rst is not None:
            _claim_output(rst, 1)
        self._init()
        self.clear()

    def cmd(self, c):
        lgpio.gpio_write(GPIO, self.dc, 0)
        self.spi.writebytes([c])

    def dat(self, data):
        lgpio.gpio_write(GPIO, self.dc, 1)
        if isinstance(data, int): data = [data]
        self.spi.writebytes2(data)

    def _reset(self):
        if self.rst is None: return
        lgpio.gpio_write(GPIO, self.rst, 1)
        time.sleep(0.05)
        lgpio.gpio_write(GPIO, self.rst, 0)
        time.sleep(0.05)
        lgpio.gpio_write(GPIO, self.rst, 1)
        time.sleep(0.15)

    def clear(self):
        black = Image.new("RGB", (W, H), (0, 0, 0))
        self.show(black)

    def sleep(self):
        self.clear()
        with SPI_LOCK:
            self.cmd(0x28)
            self.cmd(0x10)
        time.sleep(0.12)

    def wake(self):
        with SPI_LOCK:
            self.cmd(0x11)
            time.sleep(0.12)
            self.cmd(0x29)
        time.sleep(0.02)

    def _init(self):
        self._reset()
        self.cmd(0x01); time.sleep(0.15)
        self.cmd(0x28)
        self.cmd(0xCF); self.dat([0x00, 0xC1, 0x30])
        self.cmd(0xED); self.dat([0x64, 0x03, 0x12, 0x81])
        self.cmd(0xE8); self.dat([0x85, 0x00, 0x78])
        self.cmd(0xCB); self.dat([0x39, 0x2C, 0x00, 0x34, 0x02])
        self.cmd(0xF7); self.dat([0x20])
        self.cmd(0xEA); self.dat([0x00, 0x00])
        self.cmd(0xC0); self.dat([0x23])
        self.cmd(0xC1); self.dat([0x10])
        self.cmd(0xC5); self.dat([0x3E, 0x28])
        self.cmd(0xC7); self.dat([0x86])
        
        if self.flip_180:
            self.cmd(0x36); self.dat([0xE0])  
        else:
            self.cmd(0x36); self.dat([0x20])  
        
        self.cmd(0x3A); self.dat([0x55])
        self.cmd(0xB1); self.dat([0x00, 0x18])
        self.cmd(0xB6); self.dat([0x08, 0x82, 0x27])
        self.cmd(0xF2); self.dat([0x00])
        self.cmd(0x26); self.dat([0x01])
        self.cmd(0xE0); self.dat([0x0F, 0x31, 0x2B, 0x0C, 0x0E, 0x08, 0x4E, 0xF1, 0x37, 0x07, 0x10, 0x03, 0x0E, 0x09, 0x00])
        self.cmd(0xE1); self.dat([0x00, 0x0E, 0x14, 0x03, 0x11, 0x07, 0x31, 0xC1, 0x48, 0x08, 0x0F, 0x0C, 0x31, 0x36, 0x0F])
        self.cmd(0x11); time.sleep(0.12)
        self.cmd(0x29); time.sleep(0.02)

    def _set_window(self, x0, y0, x1, y1):
        self.cmd(0x2A); self.dat([x0 >> 8, x0 & 0xFF, x1 >> 8, x1 & 0xFF])
        self.cmd(0x2B); self.dat([y0 >> 8, y0 & 0xFF, y1 >> 8, y1 & 0xFF])
        self.cmd(0x2C)

    def show(self, img):
        if img.size != (W, H): img = img.resize((W, H), Image.Resampling.NEAREST)
        if img.mode != "RGB": img = img.convert("RGB")
        arr = np.asarray(img, dtype=np.uint16)
        r = (arr[:, :, 0] & 0xF8) << 8
        g = (arr[:, :, 1] & 0xFC) << 3
        b = (arr[:, :, 2]) >> 3
        rgb565 = (r | g | b).astype(">u2")
        with SPI_LOCK:
            self._set_window(0, 0, W - 1, H - 1)
            self.dat(rgb565.tobytes())

_GIF_KEY = {"screen1": "gif_url_1", "screen2": "gif_url_2", "screen3": "gif_url_3"}

def _run_bulb_action(action):
    """Carry out a bulb command the backend sent over SSE.

    This end is the only one that can: the bulb takes UDP on this LAN and
    Railway is not on it. Off-thread because a bulb that has been unplugged
    costs light.py its full 2s reply timeout, and the SSE reader must not sit
    that out — the next config event would land two seconds late.
    """
    try:
        ok, reason, _ = bulb_apply_action(action)
        if not ok:
            print(f"[bulb] {reason}")
    except Exception as e:
        print(f"[bulb] error: {e}")

_night_active = False

def _note_night(data):
    """Log night mode transitions, so a late warm cast can be told apart from a
    late frame: this timestamps when the Pi *learned*, while the screen shows
    when it *redrew*."""
    global _night_active, VISUAL_EPOCH
    if "night_active" not in data: return
    v = bool(data["night_active"])
    if v != _night_active:
        _night_active = v
        VISUAL_EPOCH += 1
        print(f"[night] {'ON' if v else 'OFF'}")

def _apply_event_data(payload):
    payload = payload.strip()
    if not payload: return
    try:
        data = json.loads(payload)
        # Pulled out before the merge: it is a command, not state, and leaving
        # it in CONFIG would strand a stale one there to be re-read forever.
        action = data.pop("bulb_action", None)
        CONFIG.update(data)
        if "brightness" in data: set_brightness(data["brightness"])
        _note_night(data)
        if action is not None:
            threading.Thread(target=_run_bulb_action, args=(action,), daemon=True).start()
    except Exception as e:
        print(f"[sse] error applying event: {e}")

def _poll_config_once():
    try:
        r = requests.get(BACKEND.rstrip("/") + "/config", timeout=4)
        if r.status_code == 200:
            data = r.json()
            CONFIG.update(data)
            if "brightness" in data: set_brightness(data["brightness"])
            _note_night(data)
    except Exception: pass

def fetch_config_loop():
    events_url = BACKEND.rstrip("/") + "/events"
    fails = 0
    while True:
        try:
            with requests.get(events_url, stream=True, timeout=(5, 60)) as resp:
                if resp.status_code != 200: raise RuntimeError(f"status {resp.status_code}")
                fails = 0
                # chunk_size=1 is what makes this stream live. The default 512
                # makes iter_lines read the socket in 512-byte blocks, so a
                # small event is held until enough later bytes arrive to fill
                # the buffer — a ~80 byte voice_state event could sit there for
                # seconds waiting on the 30s keepalive ping, then land batched
                # with the idle that follows it. Config payloads are ~250 bytes
                # and nearly fill the buffer on their own, which is why screen
                # switches felt instant while voice did not.
                for raw in resp.iter_lines(chunk_size=1, decode_unicode=True):
                    if not raw: continue          
                    if raw.startswith(":"): continue          
                    if raw.startswith("data:"): _apply_event_data(raw[len("data:"):])
        except Exception as e:
            fails += 1
        if fails >= 3:
            for _ in range(3):
                _poll_config_once()
                time.sleep(10)
            fails = 0
        else: time.sleep(3)

# How many failed probes in a row before Desky calls it an outage. A Zero 2W on
# wifi drops one regularly, and one dropped probe announcing an outage — then
# announcing the recovery ten seconds later — is worse than saying nothing.
NET_FAIL_STREAK = 2


def _announce(key):
    """Hand one spoken line to the voice service, over the /dev/shm flag file
    the alarms and reminders already use. One writer, one speaker.

    A key, not a sentence: the line about losing the internet has to be spoken
    at the moment the TTS endpoint is the thing that cannot be reached, so what
    plays is a WAV recorded ahead of time. See ANNOUNCE_WAVS in wake_word.py.
    """
    try:
        with open(ANNOUNCE_FILE, "w") as f: f.write(key)
        print(f"[net] {key}")
    except OSError as e:
        print(f"[net] could not announce {key}: {e}")


def _net_verdict(probe_ok, was_online, fails):
    """Fold one probe result into (is_online, fails, announcement or None).

    Split out from the socket so the debounce can be checked without a network
    — see test_connectivity.py.

    Going offline takes NET_FAIL_STREAK failures; coming back takes one. The
    asymmetry is deliberate: a failed probe is weak evidence of an outage, but
    a successful one is proof the internet is there, and making somebody wait
    another ten seconds to hear so is only slower.
    """
    if probe_ok:
        return True, 0, (None if was_online else "online")
    fails += 1
    if was_online and fails >= NET_FAIL_STREAK:
        return False, fails, "offline"
    return was_online, fails, None


def connectivity_loop():
    """Say when the internet goes and when it comes back. Nothing on screen
    depends on this any more.

    The screens used to be replaced wholesale by a NO INTERNET card. They are
    not: every widget already falls back to its own last-known data, so a dead
    wifi leaves the clock ticking, the pet on its last state and the quote on
    the last one fetched — all of which are more use than a red card saying
    what the frozen weather already implies. Being told once, out loud, is the
    part a glance at the desk cannot give you, and that is all this does now.
    """
    online = True
    fails = 0
    while True:
        try:
            socket.setdefaulttimeout(3)
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.connect(("8.8.8.8", 53))
            s.close()
            probe_ok = True
        except Exception:
            probe_ok = False
        online, fails, say = _net_verdict(probe_ok, online, fails)
        if say: _announce(say)
        time.sleep(10)

def heartbeat_loop():
    url = BACKEND.rstrip("/") + "/api/heartbeat"
    while True:
        try: requests.post(url, timeout=3)
        except: pass
        time.sleep(HEARTBEAT_SEC)

def set_backlight(on):
    if BACKLIGHT_PIN is None: return
    try: _claim_output(BACKLIGHT_PIN, 1 if on else 0)
    except Exception as e: pass

def set_brightness(pct):
    global _current_brightness
    pct = max(10, min(100, int(pct)))
    if pct == _current_brightness: return
    print(f"[brightness] {_current_brightness} -> {pct}")
    _current_brightness = pct
    # The phone reasserting itself over the knob. Per-screen files outrank the
    # global value in apply_encoder_modifications, so without this the first
    # detent turned on a screen would make the slider permanently dead to it.
    # Only reached when the value actually changed — the 5s poll re-sends the
    # same number constantly and must not keep wiping the knob's work.
    for _s in (1, 2, 3):
        try: os.remove(f"/dev/shm/desky_bright_s{_s}")
        except OSError: pass
    # Published for encoder.py, which has no backend of its own and would
    # otherwise start its first detent from a hardcoded 100 and jump the screen
    # to full before dimming it.
    try:
        with open("/dev/shm/desky_bright_global", "w") as _f: _f.write(str(pct))
    except OSError: pass
    global VISUAL_EPOCH
    VISUAL_EPOCH += 1
    try:
        lgpio.tx_pwm(GPIO, BRIGHTNESS_PIN, 1000, pct)
        print(f"[brightness] PWM set OK: pin={BRIGHTNESS_PIN} freq=1000 duty={pct}")
    except Exception as e:
        print(f"[brightness] PWM error: {e}")

def render_named(name, key):
    if name == "gif":
        gif_url = CONFIG.get(_GIF_KEY.get(key, ""), "")
        return widget_gif.render_url(gif_url) if gif_url else widget_gif.render()
    render_func = WIDGETS.get(name)
    return render_func() if render_func else render_placeholder(name)

def _calendar_trigger(now):
    for ev in list(UPCOMING_EVENTS):
        uid = ev.get("uid")
        start = ev.get("start", 0)
        for m in CAL_MILESTONES:
            trigger = start - m * 60
            if trigger <= now < trigger + BANNER_SEC and (uid, m) not in _FIRED:
                _FIRED.add((uid, m))
                return (ev.get("title", "Event"), ev.get("when", ""), m)
    return None

def calendar_loop():
    global UPCOMING_EVENTS
    url = os.environ.get("CALENDAR_ICS_URL", "").strip()
    if not url: return
    try:
        import icalendar
        import recurring_ical_events
    except Exception as e: return
    from datetime import datetime, timedelta, timezone

    while True:
        try:
            raw = requests.get(url, timeout=8).content
            cal = icalendar.Calendar.from_ical(raw)
            now_dt = datetime.now(timezone.utc)
            occurrences = recurring_ical_events.of(cal).between(
                now_dt - timedelta(minutes=1), now_dt + timedelta(hours=2)
            )
            parsed = []
            for e in occurrences:
                dt = e.get("DTSTART")
                if dt is None: continue
                start = dt.dt
                if not isinstance(start, datetime): continue
                if start.tzinfo is None: start = start.replace(tzinfo=timezone.utc)
                start_ts = start.timestamp()
                title = str(e.get("SUMMARY", "Event"))
                uid = f"{e.get('UID', '')}-{int(start_ts)}"
                try: when = start.astimezone().strftime("%-I:%M %p")
                except Exception: when = ""
                parsed.append({"uid": uid, "title": title, "start": start_ts, "when": when})
            UPCOMING_EVENTS = parsed
            if len(_FIRED) > 200: _FIRED.clear()
        except Exception as ex: pass
        time.sleep(60)

def _alarm_post(path):
    """Tell the backend what happened to an alarm. Never fatal.

    A failure here costs bookkeeping, not the alarm: the ring is already
    happening or already over by the time this is called, and the cap ends it
    either way.
    """
    try:
        requests.post(BACKEND.rstrip("/") + path, timeout=4)
    except Exception as e:
        print(f"[alarm] POST {path} failed: {e}")


def _alarm_write_flag(alarm_id, label):
    """Raise the flag wake_word.py rings on. Its absence is what stops it."""
    try:
        with open(ALARM_FILE, "w") as f:
            f.write(f"{alarm_id} {label}")
        # A dismiss left over from the last alarm would silence this one.
        if os.path.exists(ALARM_CMD_FILE):
            os.remove(ALARM_CMD_FILE)
    except Exception as e:
        # The screen still flashes; only the sound is lost. Worth a line, not a
        # crash.
        print(f"[alarm] could not write {ALARM_FILE}: {e}")


def _alarm_clear(reason, post_path=None):
    """Stop the ring: drop the flag, forget the alarm, tell the server."""
    print(f"[alarm] {ALARM['id']} stopped ({reason})")
    for path in (ALARM_FILE, ALARM_CMD_FILE):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except Exception as e:
            print(f"[alarm] could not remove {path}: {e}")
    if post_path:
        threading.Thread(target=_alarm_post, args=(post_path,), daemon=True).start()
    ALARM.update({"id": None, "time": "", "label": "", "since": 0.0})


def _alarm_command():
    """Read and consume a dismiss/snooze written by the encoder, or None."""
    try:
        with open(ALARM_CMD_FILE) as f:
            cmd = f.read().strip().lower()
    except FileNotFoundError:
        return None
    except Exception:
        return None
    return cmd if cmd in ("dismiss", "snooze") else None


def _reminder_clear():
    """Take the reminder off the screen and drop its flag.

    wake_word.py usually removes the flag first, once it has finished speaking.
    Removing it again is harmless and covers the case where that process is not
    running at all — the reminder still shows, silently, rather than sticking.
    """
    REMINDER.update({"id": None, "text": "", "since": 0.0})
    try:
        os.remove(REMINDER_FILE)
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"[reminder] could not remove {REMINDER_FILE}: {e}")


def _fire_reminder(item, now):
    """Say it once and show it. Nothing to dismiss, nothing to wait for."""
    text = str(item.get("label") or "")
    REMINDER.update({"id": item.get("id"), "text": text, "since": now})
    try:
        with open(REMINDER_FILE, "w") as f:
            f.write(text)
    except Exception as e:
        # The screen still shows it; only the speech is lost. A reminder you can
        # read is most of a reminder.
        print(f"[reminder] could not write {REMINDER_FILE}: {e}")
    print(f"[reminder] {REMINDER['id']} — {text}")
    threading.Thread(target=_alarm_post,
                     args=(f"/scheduled/{REMINDER['id']}/fired",), daemon=True).start()


def _alarm_still_ringing(alarm_id):
    """Whether the server still considers this alarm to be ringing.

    This is how a dismiss from the phone reaches the Pi: the server clears the
    row and broadcasts the list, and the alarm that used to say ringing:true
    stops saying it. An alarm that has vanished from the list entirely — deleted
    mid-ring — reads the same way.
    """
    for a in CONFIG.get("scheduled") or []:
        if a.get("id") == alarm_id:
            return bool(a.get("ringing"))
    return False


def _alarm_due(now):
    """The first alarm that should be ringing right now, or None."""
    for a in CONFIG.get("scheduled") or []:
        try:
            if not a.get("enabled"):
                continue
            due = float(a.get("next_at") or 0)
            if due <= 0:
                continue
            late = now - due
            # Not yet, or so long ago that ringing would do more harm than good.
            if late < 0 or late > ALARM_GRACE:
                continue
            if (a.get("id"), int(due)) in _ALARM_FIRED:
                continue
            return a
        except (TypeError, ValueError):
            continue
    return None


def _alarm_tick():
    """One pass of the alarm state machine: ring, or decide to stop ringing."""
    now = time.time()
    # An unsynced clock is not a clock. Every comparison below is against wall
    # time, so none of them mean anything until this holds.
    if time.localtime(now).tm_year < ALARM_MIN_YEAR:
        return

    # A reminder clears on its own clock. It holds nothing anyone is waiting on,
    # so this is the whole of its lifecycle after it has been spoken.
    if REMINDER["id"] is not None and now - REMINDER["since"] > REMINDER_SHOW_SEC:
        _reminder_clear()

    if ALARM["id"] is not None:
        cmd = _alarm_command()
        if cmd == "dismiss":
            _alarm_clear("dismissed at the desk", f"/scheduled/{ALARM['id']}/dismiss")
        elif cmd == "snooze":
            _alarm_clear("snoozed at the desk", f"/scheduled/{ALARM['id']}/snooze")
        elif now - ALARM["since"] > ALARM_RING_CAP:
            # Nobody came. Stop rather than ring at an empty room forever, and
            # tell the server so the row does not sit in a state it has left.
            _alarm_clear("ring cap reached", f"/scheduled/{ALARM['id']}/dismiss")
        elif not _alarm_still_ringing(ALARM["id"]):
            # Dismissed or snoozed from the phone. The server has already
            # recorded it, so there is nothing to post back.
            _alarm_clear("stopped from the app")
        # A ringing alarm holds the floor: nothing else fires underneath it.
        return

    due = _alarm_due(now)
    if due is None:
        return

    # Mark it fired before acting on it. Both branches below can fail — a full
    # /dev/shm, a dead network — and a failure that left this unset would fire
    # the same item again on the very next tick, once a second, forever.
    _ALARM_FIRED.add((due.get("id"), int(float(due.get("next_at")))))
    if len(_ALARM_FIRED) > 200:
        _ALARM_FIRED.clear()

    if str(due.get("kind") or "alarm") == "reminder":
        _fire_reminder(due, now)
        return

    label = str(due.get("label") or "")
    ALARM.update({
        "id": due.get("id"),
        "time": f"{int(due.get('hour', 0)):02d}:{int(due.get('minute', 0)):02d}",
        "label": label,
        "since": now,
    })
    _alarm_write_flag(ALARM["id"], label)
    print(f"[alarm] {ALARM['id']} ringing — {ALARM['time']} {label}")
    threading.Thread(target=_alarm_post,
                     args=(f"/scheduled/{ALARM['id']}/fired",), daemon=True).start()


def alarm_loop():
    while True:
        try:
            _alarm_tick()
        except Exception as e:
            print(f"[alarm] tick failed: {e}")
        # A second is close enough for an alarm and cheap enough to leave running
        # forever on a Zero 2W.
        time.sleep(1.0)


def _wait(seconds, is_voice_screen, on_visual_change=None):
    """Sleep between frames, but wake early when Byte needs the screen.

    On the voice screen this tail sleep is the last thing standing between the
    SSE event and Byte appearing — sleeping through a whole second of it is why
    the listening face showed up seconds after the wake word. Everywhere else
    it is a plain sleep.

    on_visual_change is called in place of returning when brightness or night
    mode changes. The frame on the panel is still the right frame — only its
    tint is stale — so the caller repaints what it already rendered and keeps
    waiting, rather than dropping out and paying for a fresh widget render.
    """
    seen = VISUAL_EPOCH
    deadline = time.time() + seconds
    while time.time() < deadline:
        if on_visual_change is not None and VISUAL_EPOCH != seen:
            seen = VISUAL_EPOCH
            on_visual_change()
        # An alarm lands on every screen, so unlike the voice state below this
        # is not gated on being the voice screen. Sleeping through a second of
        # it would stagger the flash across the three panels.
        if ALARM["id"] is not None:
            return
        if is_voice_screen and (REMINDER["id"] is not None or
                                str(CONFIG.get("voice_state", "idle") or "idle").lower() != "idle"):
            return
        time.sleep(0.05)

def screen_loop(panel, key):
    sleeping = False
    is_cal_screen = (key == CAL_SCREEN)
    is_voice_screen = (key == VOICE_SCREEN)
    voice_prev = "idle"
    voice_since = 0.0
    banner_until = 0.0
    banner_payload = None
    _last_end = 0.0      
    _timer_start = 0.0
    screen_num = _KEY_NUM.get(key, 1)

    while True:
        power = str(CONFIG.get("power_state", "ON")).upper()
        if power == "OFF":
            if not sleeping:
                try:
                    panel.sleep()
                    set_backlight(False)
                except Exception: pass
                sleeping = True
            time.sleep(0.5)
            continue

        if sleeping:
            try:
                panel.wake()
                set_backlight(True)
            except Exception: pass
            sleeping = False

        now = time.time()
        
        # --- CALENDAR BANNER LOGIC ---
        if is_cal_screen:
            trig = _calendar_trigger(now)
            if trig:
                banner_payload = trig
                banner_until = now + BANNER_SEC
            if banner_payload and now < banner_until:
                try: panel.show(widget_calendar.render_banner(*banner_payload))
                except Exception: pass
                time.sleep(0.3)
                continue

        # --- ALARM OVERRIDE: outranks everything, on every screen ---
        # Ahead of the voice block deliberately: if an alarm goes off while Byte
        # is mid-answer, the alarm is the thing that matters. Not limited to
        # VOICE_SCREEN either — one small panel flashing is easy to sleep
        # through, which is the entire failure mode of an alarm.
        if ALARM["id"] is not None:
            try:
                img = widget_byte.render(
                    "alarm",
                    since=ALARM["since"],
                    alarm_time=ALARM["time"],
                    alarm_label=ALARM["label"],
                    alarm_cap=ALARM_RING_CAP,
                )
                if img is not None:
                    panel.show(img)
                    time.sleep(0.3)          # flash cadence
                    continue
            except Exception as e:
                print(f"[alarm] render failed: {e}")

        # --- REMINDER: Byte says one thing, on the voice screen only ---
        # Below the alarm and above the voice state. Reuses the 'speaking'
        # renderer rather than adding a state, because a reminder is exactly what
        # that renderer already draws: a short line of text, given the screen,
        # for as long as it takes to read. And unlike an alarm it borrows one
        # panel — it is worth noticing, not worth waking up for.
        if is_voice_screen and REMINDER["id"] is not None:
            try:
                img = widget_byte.render("speaking", answer=REMINDER["text"],
                                         since=REMINDER["since"])
                if img is not None:
                    panel.show(img)
                    time.sleep(0.3)
                    continue
            except Exception as e:
                print(f"[reminder] render failed: {e}")

        # --- VOICE OVERRIDE: Byte borrows this screen mid-interaction ---
        # voice_state arrives over the same SSE stream as the rest of CONFIG,
        # so there is nothing extra to poll. 'idle' falls through untouched and
        # the screen renders its configured widget exactly as before.
        if is_voice_screen:
            vstate = str(CONFIG.get("voice_state", "idle") or "idle").lower()
            if vstate != voice_prev:
                voice_prev = vstate
                voice_since = now
            if vstate != "idle":
                try:
                    img = widget_byte.render(
                        vstate,
                        question=CONFIG.get("voice_question", "") or "",
                        answer=CONFIG.get("voice_answer", "") or "",
                        since=voice_since or now,
                    )
                    if img is not None:
                        panel.show(img)
                        time.sleep(0.3)          # animation cadence
                        continue
                except Exception as e:
                    print(f"[voice] render failed: {e}")

        name = CONFIG.get(key, "")

        # --- NEW: STATE CHANGE DETECTOR ---
        # If the backend changed the widget (e.g. Timer -> Music), wipe the fallback variables clean
        if not hasattr(panel, "current_config"):
            panel.current_config = name
            panel.last_playing = now
            panel.in_fallback = False
            panel.fallback_widget = "quote"
            
        if panel.current_config != name:
            panel.current_config = name
            panel.last_playing = now
            panel.in_fallback = False
        
        # --- TIMER LOGIC ---
        if name == "timer":
            n = screen_num
            try: end = float(CONFIG.get(f"timer_end_{n}", 0) or 0)
            except (TypeError, ValueError): end = 0.0
            if end != _last_end:
                _timer_start = now
                _last_end = end
            total_sec = max(1, end - _timer_start) if end > 0 else None
            try:
                if end <= 0: img = widget_timer.render(0, None)
                elif now < end: img = widget_timer.render(int(round(end - now)), total_sec)
                elif now < end + BANNER_SEC: img = widget_timer.render_done(int(now * 2) % 2 == 0)
                else:
                    prev = str(CONFIG.get(f"prev_{n}", "clock") or "clock")
                    if prev == "timer": prev = "clock"
                    img = render_named(prev, key)
                img = apply_encoder_modifications(img, screen_num)
                panel.show(img)
            except Exception: pass
            time.sleep(0.25)
            continue

        # --- MUSIC AUTO-FALLBACK LOGIC ---
        if name == "music":
            music_data = widget_music._fetch_spotify() or {}
            status = music_data.get("status", "not_configured")

            if status == "playing":
                panel.last_playing = now
                panel.in_fallback = False
            elif (now - panel.last_playing) > MUSIC_IDLE_FALLBACK_SECONDS:
                if not panel.in_fallback:
                    panel.fallback_widget = random.choice(["quote", "pet"])
                    panel.in_fallback = True
                name = panel.fallback_widget
            else:
                panel.in_fallback = False

        base = None
        try:
            base = render_named(name, key)
            panel.show(apply_encoder_modifications(base, screen_num))
        except Exception:
            base = None
            _wait(1.0, is_voice_screen)

        def _repaint(_b=base):
            # Default-argument bind, not a closure over `base`: this runs during
            # the wait below, and the name is rebound on the next iteration.
            if _b is None: return
            try: panel.show(apply_encoder_modifications(_b, screen_num))
            except Exception: pass

        _wait(0.05 if name == "gif" else 1.0, is_voice_screen, _repaint)

def apply_encoder_modifications(img, screen_num):
    img = img.copy()
    if img.mode != "RGB": img = img.convert("RGB")
    focused_target = 0
    try:
        focus_file = "/dev/shm/desky_focus"
        with open(focus_file, "r") as f: focused_target = int(f.read().strip())
        if time.time() - os.path.getmtime(focus_file) > 2.5: focused_target = 0
    except Exception: pass
    
    # The phone's brightness is the floor for every screen. It lives here, in
    # the pixels, because the panel LED pins on this build are not wired to
    # BRIGHTNESS_PIN — set_brightness() drives that pad correctly and it reaches
    # nothing, so PWM alone leaves the slider inert. Dimming the image is the one
    # path that works with the hardware as it actually is.
    #
    # A per-screen file from the encoder still wins where one exists: that knob
    # is meant to dim one screen against the others, which a global value cannot
    # express.
    try: brightness_val = max(10, min(100, int(CONFIG.get("brightness", 100))))
    except (TypeError, ValueError): brightness_val = 100
    try:
        with open(f"/dev/shm/desky_bright_s{screen_num}", "r") as f: brightness_val = int(f.read().strip())
    except Exception: pass
    
    # Night mode: the same warm cast iOS and Android call night shift, held from
    # 22:00 to 07:00. The backend owns the schedule and sends the verdict, so the
    # window is not evaluated twice in two languages that could disagree. An
    # absent key reads as day, which is what an older backend should look like.
    night = bool(CONFIG.get("night_active", False))

    factor = max(0.1, brightness_val / 100.0) if brightness_val < 100 else 1.0
    if factor != 1.0 or night:
        # Dim and warmth in one lookup table rather than two passes over the
        # pixels: point() takes 256 entries per band for an RGB image, so the
        # per-channel night gains and the flat dim factor multiply into the same
        # table. Red is left alone — taking blue down and green a little is what
        # reads as warm rather than as a red filter.
        gains = (factor, factor * NIGHT_G, factor * NIGHT_B) if night else (factor,) * 3
        img = img.point([min(255, int(i * g)) for g in gains for i in range(256)])
        
    if focused_target == screen_num:
        d = ImageDraw.Draw(img)
        d.rectangle([0, 0, W - 1, H - 1], outline=(252, 60, 68), width=3)
    return img
    
def main():
    global GPIO
    GPIO = lgpio.gpiochip_open(0)
    try:
        for pin in (25, 23):
            lgpio.gpio_claim_output(GPIO, pin, 1)
            lgpio.gpio_write(GPIO, pin, 0)
        time.sleep(0.1)
        for pin in (25, 23): lgpio.gpio_write(GPIO, pin, 1)
        time.sleep(0.1)
    except: pass

    # Start backlight PWM at full brightness.
    #
    # The claim is not optional. lgpio will accept tx_pwm on a pin it has not
    # been given as an output and report success, but the pad is never driven —
    # GPIO17 sat at input/low through every duty cycle, so the phone's
    # brightness slider moved a number in Postgres and nothing else. Claiming it
    # first is what makes duty actually reach the panel backlight.
    try:
        lgpio.gpio_claim_output(GPIO, BRIGHTNESS_PIN, 1)
        lgpio.tx_pwm(GPIO, BRIGHTNESS_PIN, 1000, 100)
    except Exception as e: print(f"[brightness] init error: {e}")

    panels = [
        ("screen1", DisplayPanel(port=0, device=0, dc=24, rst=25, speed=16000000, flip_180=True)),
        ("screen2", DisplayPanel(port=0, device=1, dc=24, rst=None, speed=16000000, flip_180=True)),
        ("screen3", DisplayPanel(port=1, device=0, dc=22, rst=23, speed=8000000, flip_180=True)),
    ]
    
    set_backlight(True)
    threads = [
        threading.Thread(target=fetch_config_loop, daemon=True),
        threading.Thread(target=heartbeat_loop, daemon=True),
        threading.Thread(target=connectivity_loop, daemon=True),
        threading.Thread(target=calendar_loop, daemon=True),
        threading.Thread(target=alarm_loop, daemon=True),
    ]
    for key, panel in panels: threads.append(threading.Thread(target=screen_loop, args=(panel, key), daemon=True))
    for t in threads: t.start()
    
    try:
        while True: time.sleep(1)
    except KeyboardInterrupt: pass
    finally:
        for _, panel in panels:
            try: panel.spi.close()
            except: pass
        if GPIO is not None: lgpio.gpiochip_close(GPIO)

if __name__ == "__main__": main()