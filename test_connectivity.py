#!/usr/bin/env python3
"""Self-check for main.py's connectivity debounce. Runs anywhere:

    python3 test_connectivity.py

Same hardware stubbing as test_scheduled.py, and for the same reason: main.py
imports spidev and lgpio at module scope and neither exists off the Pi.

What is worth checking is when Desky opens its mouth. The probe itself is a
socket connect and needs no test; the fold around it decides whether one
dropped packet on the wifi makes the desk announce an outage it never had.
"""

import sys
import types
from pathlib import Path

for name in ("spidev", "lgpio"):
    if name not in sys.modules:
        sys.modules[name] = types.ModuleType(name)
sys.modules["spidev"].SpiDev = object
sys.path.insert(0, str(Path(__file__).resolve().parent))

import main  # noqa: E402


def run(probes, online=True):
    """Feed a run of probe results in; return (online, everything announced)."""
    said, fails = [], 0
    for ok in probes:
        online, fails, say = main._net_verdict(ok, online, fails)
        if say:
            said.append(say)
    return online, said


def test_a_healthy_network_says_nothing():
    online, said = run([True] * 5)
    assert online and said == [], said


def test_one_dropped_probe_is_not_an_outage():
    online, said = run([True, False, True, True])
    assert online, "a single failure took the desk offline"
    assert said == [], said


def test_a_real_outage_is_announced_once():
    online, said = run([True] + [False] * 6)
    assert not online
    assert said == ["offline"], said


def test_recovery_is_announced_on_the_first_good_probe():
    online, said = run([False, False, False, True])
    assert online
    assert said == ["offline", "online"], said


def test_a_flapping_link_does_not_chatter():
    # Down, up, down again: two outages and one recovery, not six of each.
    _, said = run([False, False, False, True, False, False, False])
    assert said == ["offline", "online", "offline"], said


def test_booting_with_no_internet_still_says_so():
    # The loop starts from an assumed True, so an outage that predates boot has
    # to surface — a Pi that came up on a dead router should say why.
    online, said = run([False] * main.NET_FAIL_STREAK)
    assert not online
    assert said == ["offline"], said


def test_failures_below_the_streak_reset_on_success():
    # NET_FAIL_STREAK is consecutive, not cumulative: scattered failures over an
    # afternoon must never add up to an announced outage.
    online, said = run([False, True] * 10)
    assert online and said == [], said


if __name__ == "__main__":
    test_a_healthy_network_says_nothing()
    test_one_dropped_probe_is_not_an_outage()
    test_a_real_outage_is_announced_once()
    test_recovery_is_announced_on_the_first_good_probe()
    test_a_flapping_link_does_not_chatter()
    test_booting_with_no_internet_still_says_so()
    test_failures_below_the_streak_reset_on_success()
    print("connectivity selftest ok")
