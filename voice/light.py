#!/usr/bin/env python3
"""Send a command to the WiZ bulb on the local network.

WiZ bulbs take JSON over UDP on port 38899, addressed to the bulb directly, so
this needs no cloud account and no vendor library — the entire protocol used
here is one setPilot call and the reply it comes back with.

This lives on the Pi because it has to. The backend holds every secret and
drives every other part of the exchange, but Railway is not on this network and
cannot reach the bulb at all. So the server decides *what* should happen and
says so in its /voice/audio reply; this module is the only thing that can
actually do it.

The params in that reply are forwarded to the bulb untouched. That is safe only
because every key in them was written by the backend and none was copied out of
Claude's tool input — ranges, the scene table and the colour-mode exclusivity
are all settled there, on the side of the wire that can still refuse. What this
module checks is shape, not policy: that the envelope is ours and that no value
is of a type the bulb could not possibly mean.

Runnable on its own, which is also how to test the bulb before the voice loop is
anywhere near it:

    DESKY_BULB_IP=192.168.0.5 python3 light.py on
    DESKY_BULB_IP=192.168.0.5 python3 light.py on 40
    DESKY_BULB_IP=192.168.0.5 python3 light.py off
    DESKY_BULB_IP=192.168.0.5 python3 light.py scene 6
    DESKY_BULB_IP=192.168.0.5 python3 light.py rgb 255 0 128
    DESKY_BULB_IP=192.168.0.5 python3 light.py temp 2700
    python3 light.py --selftest

Scenes are numbers here on purpose: the name-to-id table belongs to the backend,
which is what Claude talks to, and a second copy on the Pi would be a second
thing to keep in step. For bench testing "does scene 6 work", the number is what
you wanted anyway.
"""

import json
import os
import socket
import sys

# WiZ's local control port, fixed by the firmware.
WIZ_PORT = 38899

# The bulb's address, reserved in the router's DHCP table so it survives a
# reboot. Out of code for the same reason as DESKY_BACKEND and the ALSA device
# names in wake_word.py: it belongs to this network, not to this program. Set it
# in the systemd unit on the Pi, the way CALENDAR_ICS_URL is.
#
# Only a first guess now. When nothing answers there — DHCP handed the bulb a new
# lease, or this was never set — set_pilot() asks the network where the bulb is
# and uses that instead, so a moved bulb costs one slow command, not an edit to
# /etc/desky.env.
BULB_IP = os.environ.get("DESKY_BULB_IP", "")

# The bulb's MAC, as the WiZ app shows it; colons optional. Only needed when more
# than one WiZ bulb answers discovery — a lone bulb is found without being named.
BULB_MAC = os.environ.get("DESKY_BULB_MAC", "").lower().replace(":", "").replace("-", "")

# How long a discovery broadcast listens. The query goes out three times inside
# it, because the bulb parks its radio between beacons and drops the first
# packet after an idle spell — see REPLY_TIMEOUT_SEC below.
DISCOVERY_SEC = 1.5

# The address the last discovery found, so the broadcast is paid once per move
# rather than once per command. Per process: main.py and wake_word.py each find
# it for themselves the first time they need it.
_found_ip = ""

# How long to wait for the bulb to confirm one attempt.
#
# This timeout is the only reason we know anything at all: UDP sendto() reports
# success once the packet leaves, so a bulb that is unplugged, asleep, on
# another subnet, or simply at a different address than we think all look
# exactly like a bulb that obeyed. The reply is the evidence.
#
# 0.7s per try, not one 2s wait. Measured RTT to the bulb is 120-170 ms — two
# orders off a wired LAN, because a WiZ bulb runs its radio in power save and
# parks between beacons. Waiting longer does not help; asking again does.
REPLY_TIMEOUT_SEC = 0.7

# The bulb drops the first packet after an idle spell while its radio wakes, and
# nothing retransmits it — UDP has no such thing and setPilot is not TCP. That
# made "turn on the light" fail roughly at random and say the bulb was offline
# while it sat there answering pings.
#
# Safe to repeat because setPilot is absolute, not relative: the same params
# arriving twice set the same state. A duplicate is a no-op, a lost packet is a
# lie, so this errs toward the duplicate. Total budget still 2.1s, which keeps
# the spoken confirmation as prompt as the single-shot version was.
SEND_ATTEMPTS = 3

# The setPilot arguments this end will forward, all integers. Anything outside
# this set is refused rather than passed on: the backend builds params from a
# fixed schema, so a key that is not here did not come from the path we think it
# did, and forwarding an unknown argument to a light is not a thing to do on
# faith.
#
# Ranges are deliberately absent. The backend clamps and owns the scene table;
# repeating its bounds here would give two places to disagree about what is
# valid, and the one that is wrong would be this one.
INT_PARAMS = ("dimming", "sceneId", "r", "g", "b", "temp")

# What Desky says when it cannot reach the bulb at all. Distinct from a bulb that
# answered and refused: one is a network or power problem, the other is a bad
# command, and they want different reactions from whoever is listening.
SPOKEN_UNREACHABLE = "I can't reach the light."


def discover(timeout=DISCOVERY_SEC):
    """Find the bulb by broadcasting a read-only getSystemConfig.

    Returns (ip, reason). Only the query goes to the whole subnet: the setPilot
    that follows is sent to the one address this returns, so a second WiZ bulb in
    the house is never switched by accident. For the same reason two or more
    bulbs with no DESKY_BULB_MAC to choose between them is a refusal, not a pick.
    """
    query = json.dumps({"method": "getSystemConfig", "params": {}}).encode()
    found = {}  # mac -> ip
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(timeout / 3)
        for _ in range(3):
            sock.sendto(query, ("255.255.255.255", WIZ_PORT))
            try:
                while True:
                    raw, (addr, _port) = sock.recvfrom(1024)
                    try:
                        found[json.loads(raw)["result"]["mac"].lower()] = addr
                    except (ValueError, KeyError, TypeError, AttributeError):
                        continue  # not a WiZ reply; ignore it
            except socket.timeout:
                pass
    except OSError as e:
        return "", f"discovery broadcast failed: {e}"
    finally:
        sock.close()

    if BULB_MAC:
        if BULB_MAC in found:
            return found[BULB_MAC], ""
        return "", f"no bulb with mac {BULB_MAC} answered discovery (saw {found or 'none'})"
    if len(found) == 1:
        return next(iter(found.values())), ""
    if not found:
        return "", "no WiZ bulb answered discovery — is it powered and on this WiFi?"
    return "", f"{len(found)} bulbs answered {found}; set DESKY_BULB_MAC to pick one"


def set_pilot(params, ip=None, timeout=REPLY_TIMEOUT_SEC):
    """Send one setPilot to the bulb, finding it first if it has moved.

    An explicit ip is used as given. Otherwise the last address found, or
    DESKY_BULB_IP, is tried first; if nothing answers there the network is asked
    where the bulb is now and the command goes there instead.

    Returns (ok, reason, spoken): a log line and a sentence to say out loud, the
    second because only this module knows *which* failure happened. Never
    raises — this runs on the voice loop's worker thread, where an exception
    would take down the thread that also plays the spoken reply, so a light that
    failed to dim would cost you the answer too.
    """
    global _found_ip
    if ip:
        return _send(params, ip, timeout)

    hint, why_hint = _found_ip or BULB_IP, ""
    if hint:
        ok, reason, spoken = _send(params, hint, timeout)
        # A refusal or a garbled reply came from a bulb that is right there;
        # looking for it somewhere else would not change the answer.
        if ok or spoken != SPOKEN_UNREACHABLE:
            return ok, reason, spoken
        why_hint = reason + "; "

    found, why = discover()
    if not found:
        return False, why_hint + why, SPOKEN_UNREACHABLE
    if found == hint:
        return False, why_hint + f"discovery found it at {hint} again", SPOKEN_UNREACHABLE
    _found_ip = found
    return _send(params, found, timeout)


def _send(params, ip, timeout):
    """Send one setPilot to ip and wait for the bulb to confirm it."""
    payload = json.dumps({"method": "setPilot", "params": params}).encode()
    raw = None
    for _ in range(SEND_ATTEMPTS):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(timeout)
        try:
            sock.sendto(payload, (ip, WIZ_PORT))
            raw, _addr = sock.recvfrom(1024)
            break
        except socket.timeout:
            continue
        except OSError as e:
            # Bad address, no route, network down: all arrive here, all worth
            # quoting as themselves because the fix differs for each. None of
            # them clear up in 0.7s, so these do not get a second try — retrying
            # a bad address just makes the failure take three times as long.
            return False, f"udp send to {ip} failed: {e}", SPOKEN_UNREACHABLE
        finally:
            sock.close()
    if raw is None:
        return (False,
                f"no reply from {ip} after {SEND_ATTEMPTS} tries of {timeout:g}s"
                " — bulb offline or wrong IP",
                SPOKEN_UNREACHABLE)

    # The bulb answers {"method":"setPilot","result":{"success":true}}. A reply
    # that parses but does not say success means the bulb rejected the params,
    # which is a different fix from an unreachable bulb and so a different line.
    try:
        reply = json.loads(raw.decode(errors="replace"))
    except ValueError:
        return (False, f"unparseable reply from {ip}: {raw[:80]!r}",
                "The light gave me a strange answer.")
    result = reply.get("result") if isinstance(reply, dict) else None
    if isinstance(result, dict) and result.get("success") is True:
        return True, "", ""
    return (False, f"bulb rejected {params}: {reply}",
            "The light wouldn't take that.")


def shape_error(params):
    """Return why these params cannot be forwarded, or "" if they can.

    Shape only — see INT_PARAMS. This is the last gate before hardware, not a
    second copy of the backend's validation.
    """
    if not isinstance(params, dict) or not params:
        return f"bad params: {params!r}"
    if not isinstance(params.get("state"), bool):
        return f"bad state: {params.get('state')!r}"
    for key, value in params.items():
        if key == "state":
            continue
        if key not in INT_PARAMS:
            return f"unexpected param {key!r}"
        # isinstance(True, int) is True in Python, so bools need excluding by
        # hand or {"dimming": true} sails through as brightness 1. JSON numbers
        # arrive as float when they carry a decimal point, which no setPilot
        # argument does, so int is the whole of what is acceptable.
        if isinstance(value, bool) or not isinstance(value, int):
            return f"bad {key}: {value!r}"
    return ""


def apply_action(action):
    """Carry out an action from the backend's /voice/audio reply.

    Returns (ok, reason, spoken). The envelope is
    {"action":"bulb","method":"setPilot","params":{...}} — self-describing, so it
    reads on its own in a log, and discriminated so a second kind of action can
    be added later without guessing at which one arrived.
    """
    if not isinstance(action, dict) or action.get("action") != "bulb":
        return False, f"unknown action: {action!r}", "I didn't understand that command."
    if action.get("method") != "setPilot":
        # Nothing else is in scope, and the alternative is forwarding an
        # arbitrary method name to a device on the LAN.
        return (False, f"unsupported method: {action.get('method')!r}",
                "I didn't understand that command.")

    params = action.get("params")
    bad = shape_error(params)
    if bad:
        return False, bad, "I didn't understand that command."

    return set_pilot(params)


def _cli_action(args):
    """Build the same envelope the backend sends, so the CLI exercises one path."""
    kind = args[0]
    params = {"state": kind != "off"}
    if kind == "on" and len(args) > 1:
        params["dimming"] = int(args[1])
    elif kind == "scene":
        params["sceneId"] = int(args[1])
    elif kind == "rgb":
        params["r"], params["g"], params["b"] = (int(a) for a in args[1:4])
    elif kind == "temp":
        params["temp"] = int(args[1])
    return {"action": "bulb", "method": "setPilot", "params": params}


def _selftest():
    """Runs with no bulb on the network.

    The branches worth checking are all in the envelope and shape handling, so
    set_pilot is stubbed and the assertions are about which payloads reach it —
    including that a refused one reaches it not at all.
    """
    global set_pilot

    sent = []

    def fake_set_pilot(params, ip=None, timeout=None):
        sent.append(params)
        return True, "", ""

    def envelope(params):
        return {"action": "bulb", "method": "setPilot", "params": params}

    real, set_pilot = set_pilot, fake_set_pilot
    try:
        # Every param the backend can build has to survive the trip untouched.
        for params in (
            {"state": False},
            {"state": True},                                    # bare on
            {"state": True, "dimming": 40},
            {"state": True, "sceneId": 6},
            {"state": True, "sceneId": 32, "dimming": 40},       # composes
            {"state": True, "r": 255, "g": 0, "b": 128},
            {"state": True, "r": 0, "g": 0, "b": 0},             # black is a colour
            {"state": True, "temp": 2700},
            {"state": True, "temp": 6500, "dimming": 100},
        ):
            ok, reason, spoken = apply_action(envelope(params))
            assert ok, f"{params} refused: {reason}"
            assert sent[-1] == params, f"{params} was altered to {sent[-1]}"
            assert not spoken, "a success should not have anything to say"

        before = len(sent)
        for bad in (
            None,
            "bulb",
            {},
            envelope(None),
            envelope({}),                                        # no state
            envelope({"dimming": 40}),                           # still no state
            envelope({"state": "true"}),                         # string, not bool
            envelope({"state": 1}),                              # int, not bool
            envelope({"state": True, "dimming": "40"}),           # string, not int
            envelope({"state": True, "dimming": True}),           # bool is an int here
            envelope({"state": True, "dimming": 40.5}),           # float, not int
            envelope({"state": True, "speed": 50}),               # not a param we forward
            {"action": "timer", "method": "setPilot", "params": {"state": True}},
            {"action": "bulb", "method": "setSystemConfig", "params": {"state": True}},
            {"action": "bulb", "params": {"state": True}},        # no method
        ):
            ok, reason, spoken = apply_action(bad)
            assert not ok, f"accepted {bad!r}"
            assert reason, f"refused {bad!r} without saying why in the log"
            assert spoken, f"refused {bad!r} without anything to say aloud"
        assert len(sent) == before, "a refused action still reached the bulb"
    finally:
        set_pilot = real

    # A bulb that sleeps through the first packet must not read as a bulb that
    # is gone. This is the flake the retry exists for, and without a check it
    # regresses into an intermittent "I can\'t reach the light" that nobody can
    # reproduce on demand.
    def flaky_socket(silent_sends):
        """A socket that times out for the first `silent_sends` sends."""
        class S:
            sends = 0

            def __init__(self, *a):
                pass

            def settimeout(self, t):
                pass

            def close(self):
                pass

            def sendto(self, payload, addr):
                S.sends += 1

            def recvfrom(self, n):
                if S.sends <= silent_sends:
                    raise socket.timeout()
                return (b'{"method":"setPilot","result":{"success":true}}',
                        ("1.2.3.4", WIZ_PORT))
        return S

    real_socket = socket.socket
    try:
        # Asleep for every try but the last: still a success, and it took every
        # attempt to get there.
        socket.socket = late = flaky_socket(SEND_ATTEMPTS - 1)
        ok, reason, spoken = set_pilot({"state": True}, ip="1.2.3.4")
        assert ok, f"gave up on a bulb that answered on try {SEND_ATTEMPTS}: {reason}"
        assert late.sends == SEND_ATTEMPTS, late.sends

        # Genuinely gone: bounded, and still says so out loud.
        socket.socket = never = flaky_socket(SEND_ATTEMPTS + 10)
        ok, reason, spoken = set_pilot({"state": True}, ip="1.2.3.4")
        assert not ok and spoken == SPOKEN_UNREACHABLE, (reason, spoken)
        assert never.sends == SEND_ATTEMPTS, f"retried {never.sends} times, not {SEND_ATTEMPTS}"
    finally:
        socket.socket = real_socket

    # A bulb that moved is found again, and the command lands at the new address
    # — never broadcast. Only discover() and _send() are faked; set_pilot's own
    # routing is what is under test.
    global discover, _send, _found_ip, BULB_IP
    real_discover, real_send, real_ip = discover, _send, BULB_IP
    sends = []

    def send_only_new(params, ip, timeout):
        sends.append(ip)
        if ip == "10.0.0.9":
            return True, "", ""
        return False, f"no reply from {ip}", SPOKEN_UNREACHABLE

    try:
        _send, BULB_IP, _found_ip = send_only_new, "10.0.0.5", ""
        discover = lambda timeout=None: ("10.0.0.9", "")
        ok, reason, _ = set_pilot({"state": True})
        assert ok, reason
        assert sends == ["10.0.0.5", "10.0.0.9"], sends
        # Remembered: the next command goes straight to the new address.
        sends.clear()
        assert set_pilot({"state": True})[0] and sends == ["10.0.0.9"], sends

        # Nothing anywhere: fails out loud, with the reason in the log.
        _found_ip = ""
        discover = lambda timeout=None: ("", "no WiZ bulb answered discovery")
        ok, reason, spoken = set_pilot({"state": True})
        assert not ok and "discovery" in reason and spoken == SPOKEN_UNREACHABLE, reason
    finally:
        discover, _send, BULB_IP, _found_ip = real_discover, real_send, real_ip, ""

    # discover() itself: one bulb is picked; two with no MAC to tell them apart
    # is refused, because guessing would switch a light in another room.
    def replying_socket(replies):
        class S:
            def __init__(self, *a):
                self.queue = []

            def setsockopt(self, *a):
                pass

            def settimeout(self, t):
                pass

            def close(self):
                pass

            def sendto(self, payload, addr):
                assert addr[0] == "255.255.255.255" and b"getSystemConfig" in payload
                self.queue = list(replies)

            def recvfrom(self, n):
                if not self.queue:
                    raise socket.timeout()
                return self.queue.pop(0)
        return S

    def wiz(mac, ip):
        return (json.dumps({"result": {"mac": mac}}).encode(), (ip, WIZ_PORT))

    try:
        socket.socket = replying_socket([wiz("a8bb50000001", "10.0.0.9"), (b"junk", ("10.0.0.3", 1))])
        assert discover() == ("10.0.0.9", ""), discover()
        socket.socket = replying_socket([wiz("a8bb50000001", "10.0.0.9"), wiz("a8bb50000002", "10.0.0.8")])
        ip, why = discover()
        assert ip == "" and "DESKY_BULB_MAC" in why, (ip, why)
    finally:
        socket.socket = real_socket

    # The CLI has to build the same envelope the backend does, or bench-testing a
    # scene proves nothing about the path the voice loop takes.
    assert _cli_action(["off"])["params"] == {"state": False}
    assert _cli_action(["on"])["params"] == {"state": True}
    assert _cli_action(["on", "40"])["params"] == {"state": True, "dimming": 40}
    assert _cli_action(["scene", "6"])["params"] == {"state": True, "sceneId": 6}
    assert _cli_action(["rgb", "255", "0", "128"])["params"] == {
        "state": True, "r": 255, "g": 0, "b": 128}
    assert _cli_action(["temp", "2700"])["params"] == {"state": True, "temp": 2700}
    for args in (["off"], ["on", "40"], ["scene", "6"], ["rgb", "1", "2", "3"], ["temp", "3000"]):
        assert not shape_error(_cli_action(args)["params"]), args


USAGE = ("usage: light.py on [brightness] | off | scene <1-32> | "
         "rgb <r> <g> <b> | temp <kelvin> | --selftest")

if __name__ == "__main__":
    args = sys.argv[1:]
    if args == ["--selftest"]:
        _selftest()
        print("selftest ok")
        sys.exit(0)

    kinds = {"on": (1, 2), "off": (1, 1), "scene": (2, 2), "rgb": (4, 4), "temp": (2, 2)}
    if not args or args[0] not in kinds:
        sys.exit(USAGE)
    low, high = kinds[args[0]]
    if not low <= len(args) <= high:
        sys.exit(USAGE)

    try:
        action = _cli_action(args)
    except ValueError as e:
        sys.exit(f"{e}\n{USAGE}")

    ok, reason, spoken = apply_action(action)
    print("ok" if ok else f"failed: {reason}")
    sys.exit(0 if ok else 1)
