#!/usr/bin/env python3
"""Receive UDP MIDI, forward it to a Windows MIDI output, and optionally sink a MIDI input port.

Both ports are held by name, never only by handle. Windows can drop an open handle while the port itself stays
(2026-12-13: a week-old handle to loopMIDI "Pico In" answered every midiOutShortMsg with code 6, and the Pico was
silent until someone noticed the warning scrolling). So:

  - a failed send closes the output, opens it again by name and sends the same message again;
  - a port that is not there (loopMIDI not started yet, a port removed) is waited for, once a second;
  - the input sink (Bitwig -> Pico LEDs) is opened again whenever the output had to be, and whenever the list of
    MIDI ports changes: a dead input handle is silent, it has no failing call to notice it by;
  - a state file beside this script (receiver-state.json) says what the receiver sees: packets in from the bridge,
    messages out, what was dropped, whether each port is open. It is written again at least every 5 seconds, so a
    stale file means the receiver is gone.
"""

import argparse
import ctypes
from ctypes import wintypes
import json
import os
import socket
import sys
import time

if hasattr(wintypes, "ULONG_PTR"):
    UINT_PTR = wintypes.ULONG_PTR
    DWORD_PTR = wintypes.ULONG_PTR
else:
    UINT_PTR = ctypes.c_size_t
    DWORD_PTR = ctypes.c_size_t


MAXPNAMELEN = 32
CALLBACK_FUNCTION = 0x00030000
MIM_DATA = 0x3C3

RETRY_SECONDS = 1.0        # between tries to open a port that is not there or would not open
WATCH_SECONDS = 2.0        # between looks at the list of MIDI ports
STATE_SECONDS = 1.0        # the state file is written at most this often...
STATE_HEARTBEAT = 5.0      # ...and at least this often, changed or not
MUTE_SECONDS = 15.0         # a mute lasts so long unless it is said again
ALL_NOTES_OFF = 123


class MIDIOUTCAPSW(ctypes.Structure):
    _fields_ = [
        ("wMid", wintypes.WORD),
        ("wPid", wintypes.WORD),
        ("vDriverVersion", wintypes.UINT),
        ("szPname", wintypes.WCHAR * MAXPNAMELEN),
        ("wTechnology", wintypes.WORD),
        ("wVoices", wintypes.WORD),
        ("wNotes", wintypes.WORD),
        ("wChannelMask", wintypes.WORD),
        ("dwSupport", wintypes.DWORD),
    ]


class MIDIINCAPSW(ctypes.Structure):
    _fields_ = [
        ("wMid", wintypes.WORD),
        ("wPid", wintypes.WORD),
        ("vDriverVersion", wintypes.UINT),
        ("szPname", wintypes.WCHAR * MAXPNAMELEN),
        ("dwSupport", wintypes.DWORD),
    ]


# winmm exists on Windows only; elsewhere the module still imports, so its logic can be tested with a stand-in
winmm = ctypes.WinDLL("winmm") if sys.platform == "win32" else None

if winmm is not None:
    winmm.midiOutGetNumDevs.restype = wintypes.UINT
    winmm.midiOutGetDevCapsW.argtypes = [UINT_PTR, ctypes.POINTER(MIDIOUTCAPSW), wintypes.UINT]
    winmm.midiOutGetDevCapsW.restype = wintypes.UINT
    winmm.midiOutOpen.argtypes = [ctypes.POINTER(wintypes.HANDLE), wintypes.UINT, DWORD_PTR, DWORD_PTR, wintypes.DWORD]
    winmm.midiOutOpen.restype = wintypes.UINT
    winmm.midiOutShortMsg.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    winmm.midiOutShortMsg.restype = wintypes.UINT
    winmm.midiOutClose.argtypes = [wintypes.HANDLE]
    winmm.midiOutClose.restype = wintypes.UINT

    winmm.midiInGetNumDevs.restype = wintypes.UINT
    winmm.midiInGetDevCapsW.argtypes = [UINT_PTR, ctypes.POINTER(MIDIINCAPSW), wintypes.UINT]
    winmm.midiInGetDevCapsW.restype = wintypes.UINT
    winmm.midiInOpen.argtypes = [ctypes.POINTER(wintypes.HANDLE), wintypes.UINT, DWORD_PTR, DWORD_PTR, wintypes.DWORD]
    winmm.midiInOpen.restype = wintypes.UINT
    winmm.midiInStart.argtypes = [wintypes.HANDLE]
    winmm.midiInStart.restype = wintypes.UINT
    winmm.midiInStop.argtypes = [wintypes.HANDLE]
    winmm.midiInStop.restype = wintypes.UINT
    winmm.midiInReset.argtypes = [wintypes.HANDLE]
    winmm.midiInReset.restype = wintypes.UINT
    winmm.midiInClose.argtypes = [wintypes.HANDLE]
    winmm.midiInClose.restype = wintypes.UINT


def list_output_ports():
    ports = []
    count = winmm.midiOutGetNumDevs()
    for idx in range(count):
        caps = MIDIOUTCAPSW()
        rc = winmm.midiOutGetDevCapsW(idx, ctypes.byref(caps), ctypes.sizeof(caps))
        if rc == 0:
            ports.append((idx, caps.szPname))
    return ports


def list_input_ports():
    ports = []
    count = winmm.midiInGetNumDevs()
    for idx in range(count):
        caps = MIDIINCAPSW()
        rc = winmm.midiInGetDevCapsW(idx, ctypes.byref(caps), ctypes.sizeof(caps))
        if rc == 0:
            ports.append((idx, caps.szPname))
    return ports


def find_port(name_substring, ports):
    needle = name_substring.lower()
    for idx, name in ports:
        if needle in name.lower():
            return idx, name
    return None, None


def midi_word(data):
    return data[0] | (data[1] << 8) | (data[2] << 16)


def decode_midi(word):
    return word & 0xFF, (word >> 8) & 0xFF, (word >> 16) & 0xFF


def parse_debug_filter(raw):
    if not raw:
        return None
    raw_filters = {part.strip().lower() for part in raw.split(",") if part.strip()}
    expanded = set()
    for item in raw_filters:
        if item == "keys":
            expanded.update({"notes", "pressure"})
        else:
            expanded.add(item)
    return expanded


def classify_midi(status, data1, _data2):
    msg = status & 0xF0
    if msg == 0x80:
        return {"notes", "off"}
    if msg == 0x90:
        return {"notes", "on"} if _data2 != 0 else {"notes", "off"}
    if msg == 0xA0:
        return {"pressure", "poly-pressure"}
    if msg == 0xB0:
        tags = {"cc"}
        if data1 == 2:
            tags.add("breath")
        if data1 == 21:
            tags.add("ribbon")
        return tags
    return {"other"}


def should_print_midi(debug_filter, status, data1, data2):
    if debug_filter is None:
        return True
    return not classify_midi(status, data1, data2).isdisjoint(debug_filter)


def say(text):
    print(f"[{time.strftime('%H:%M:%S')}] {text}", flush=True)


class WinMM:
    """The few winmm calls the receiver makes. Tests pass a stand-in with the same methods."""

    def outputs(self):
        return list_output_ports()

    def inputs(self):
        return list_input_ports()

    def out_open(self, port_id):
        handle = wintypes.HANDLE()
        rc = winmm.midiOutOpen(ctypes.byref(handle), port_id, 0, 0, 0)
        return rc, handle

    def out_send(self, handle, word):
        return winmm.midiOutShortMsg(handle, word)

    def out_close(self, handle):
        return winmm.midiOutClose(handle)

    def in_open(self, port_id, on_message):
        """on_message(status, data1, data2) is called on a Windows thread. The token returned keeps the callback
        alive for as long as the port is open."""
        handle = wintypes.HANDLE()

        @ctypes.WINFUNCTYPE(None, wintypes.HANDLE, wintypes.UINT, DWORD_PTR, DWORD_PTR, DWORD_PTR)
        def midi_in_proc(_handle, msg, _instance, param1, _param2):
            if msg == MIM_DATA:
                on_message(*decode_midi(param1))

        rc = winmm.midiInOpen(
            ctypes.byref(handle),
            port_id,
            ctypes.cast(midi_in_proc, ctypes.c_void_p).value,
            0,
            CALLBACK_FUNCTION,
        )
        if rc != 0:
            return rc, None
        rc = winmm.midiInStart(handle)
        if rc != 0:
            winmm.midiInClose(handle)
            return rc, None
        return 0, (handle, midi_in_proc)

    def in_close(self, token):
        handle = token[0]
        winmm.midiInStop(handle)
        winmm.midiInReset(handle)
        return winmm.midiInClose(handle)


class Port:
    """What the output and the input share: a port wanted by name, opened when it is there, and said once per
    change of state (never once per message)."""

    kind = "port"

    def __init__(self, want, mm, log=say, clock=time.monotonic):
        self.want = want
        self.mm = mm
        self.log = log
        self.clock = clock
        self.token = None          # what the open port is held by; None while it is not open
        self.name = None
        self.port_id = None
        self.opens = 0
        self.last_error = None     # {"what", "code", "at"}
        self.why_closed = "not opened yet"     # one short reason while the port is not open
        self._next_try = 0.0
        self._said = None

    @property
    def is_open(self):
        return self.token is not None

    def _say_once(self, text):
        if text != self._said:
            self._said = text
            self.log(text)

    def _list(self):
        raise NotImplementedError

    def _open_port(self, port_id):
        raise NotImplementedError

    def _close_port(self, token):
        raise NotImplementedError

    def open_now(self):
        """one try, whatever the time; True when the port is open afterwards"""
        ports = self._list()
        port_id, name = find_port(self.want, ports)
        if port_id is None:
            listed = ", ".join(n for _i, n in ports) or "none"
            self._say_once(f"waiting for MIDI {self.kind} {self.want!r}: not in the port list ({listed})")
            self.why_closed = "not in the list of MIDI ports (is loopMIDI running?)"
            return False
        rc, token = self._open_port(port_id)
        if rc != 0 or token is None:
            self.last_error = {"what": "open", "code": rc, "at": time.time()}
            self._say_once(f"MIDI {self.kind} {name!r} would not open (code {rc}); trying again every {RETRY_SECONDS:g}s")
            self.why_closed = f"would not open (Windows code {rc})"
            return False
        self.token, self.name, self.port_id = token, name, port_id
        self.opens += 1
        self._said = None
        self.log(f"MIDI {self.kind} open: [{port_id}] {name}" + ("" if self.opens == 1 else f" (opened {self.opens} times)"))
        return True

    def ensure(self):
        """open the port if it is not, at most one try per RETRY_SECONDS"""
        if self.token is not None:
            return True
        now = self.clock()
        if now < self._next_try:
            return False
        self._next_try = now + RETRY_SECONDS
        return self.open_now()

    def close(self):
        token, self.token = self.token, None
        if token is not None:
            try:
                self._close_port(token)
            except Exception:
                pass                # a handle Windows already dropped may refuse to close; it is gone either way

    def reopen(self, why):
        self.log(f"MIDI {self.kind} {self.name or self.want!r}: opening again ({why})")
        self.close()
        self._next_try = 0.0
        return self.ensure()


class MidiOut(Port):
    """The output port (loopMIDI "Pico In"). A send that fails opens the port again and sends the message again."""

    kind = "output"

    def __init__(self, want, mm, log=say, clock=time.monotonic):
        super().__init__(want, mm, log, clock)
        self.sent = 0
        self.dropped = 0           # messages that could not be delivered
        self.lost = 0              # times an open port stopped taking messages
        self.last_sent = None
        self.on_recover = None     # called after the port was lost and is open again
        self._dropped_run = 0      # dropped since the port was last good

    def _list(self):
        return self.mm.outputs()

    def _open_port(self, port_id):
        return self.mm.out_open(port_id)

    def _close_port(self, token):
        return self.mm.out_close(token)

    def _raw(self, data):
        rc = self.mm.out_send(self.token, midi_word(data))
        if rc == 0:
            self.sent += 1
            self.last_sent = time.time()
        return rc

    def _drop(self):
        self.dropped += 1
        self._dropped_run += 1

    def _recovered(self):
        """after a gap in which messages were dropped a note-off may be among them: silence every channel, so
        nothing hangs downstream"""
        if self._dropped_run:
            self.log(f"MIDI output back after {self._dropped_run} dropped message(s): all notes off on every channel")
            for channel in range(16):
                self._raw((0xB0 | channel, ALL_NOTES_OFF, 0))
            self._dropped_run = 0
        if self.on_recover is not None:
            self.on_recover()

    def send(self, data):
        if self.token is None:
            if not self.ensure():
                self._drop()
                return False
            self._recovered()
        rc = self._raw(data)
        if rc == 0:
            return True
        # the port was open and stopped taking messages: open it again at once and send this message again
        self.lost += 1
        self.last_error = {"what": "send", "code": rc, "at": time.time()}
        self.log(f"MIDI output {self.name!r} lost (midiOutShortMsg code {rc}); opening it again")
        self.close()
        if self.open_now():
            rc = self._raw(data)
            if rc == 0:
                self._recovered()
                return True
            self.last_error = {"what": "send", "code": rc, "at": time.time()}
            self.close()
        self._next_try = self.clock() + RETRY_SECONDS
        self._drop()
        return False

    def state(self):
        return {"want": self.want, "open": self.is_open, "name": self.name, "sent": self.sent, "dropped": self.dropped,
                "lost": self.lost, "opens": self.opens, "last_sent": self.last_sent, "last_error": self.last_error}


class MidiInSink(Port):
    """Opens a Windows MIDI input port (Bitwig's outbound/controller port).

    If forward_host is given, incoming messages are relayed via UDP to the bridge's LED control listener instead
    of being discarded -- this is the Bitwig -> Pico LED feedback path. Without forward_host, messages are just
    discarded (original behaviour), optionally printed with debug=True.
    """

    kind = "input"

    def __init__(self, want, mm=None, debug=False, forward_host=None, forward_port=5006, log=say, clock=time.monotonic):
        super().__init__(want, mm if mm is not None else WinMM(), log, clock)
        self._debug = debug
        self.received = 0
        self.last_received = None
        self._forward_sock = None
        self._forward_addr = None
        if forward_host:
            self._forward_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._forward_addr = (forward_host, forward_port)

    def _list(self):
        return self.mm.inputs()

    def _open_port(self, port_id):
        return self.mm.in_open(port_id, self._on_message)

    def _close_port(self, token):
        return self.mm.in_close(token)

    def _on_message(self, status, data1, data2):
        self.received += 1
        self.last_received = time.time()
        if self._debug:
            print(f"sink midi {status:02X} {data1:02X} {data2:02X}")
        sock = self._forward_sock
        if sock is not None:
            try:
                sock.sendto(bytes((status, data1, data2)), self._forward_addr)
            except OSError:
                pass

    def shutdown(self):
        self.close()
        if self._forward_sock is not None:
            self._forward_sock.close()
            self._forward_sock = None

    @property
    def resolved_name(self):
        return self.name

    def state(self):
        forward = f"{self._forward_addr[0]}:{self._forward_addr[1]}" if self._forward_addr else None
        return {"want": self.want, "open": self.is_open, "name": self.name, "received": self.received,
                "opens": self.opens, "last_received": self.last_received, "forward": forward,
                "last_error": self.last_error}


class Mute:
    """The Pico stays connected and is not heard (JC, 2026-12-23: "a way to keep the pico ... ready to respond but not listening
    when I specifically don't want it to be"). The MIDI port stays open, so Bitwig never loses the instrument. What it holds ends
    first: held notes are released, their pressure and the breath go to 0, the ribbon and the tilt to their middle. What it plays
    then is dropped. A mute is said again and again by who wants it (the Resonator host's page) and lapses when nobody
    does: a program that has died cannot leave the instrument silent."""
    RESTS = {2: 0, 21: 0, 22: 64, 74: 64}      # breath, ribbon, ribbon from where it was touched, tilt

    def __init__(self, send, log=say, clock=time.monotonic):
        self.send, self.log, self.clock = send, log, clock
        self.until = None          # muted until then, or None
        self.held = set()          # (channel, note) that began and have not ended
        self.stands = {}           # (channel, controller) -> its last value that went out
        self.unheard = set()       # (channel, note) that began while muted: their pressure is nobody's afterwards
        self.dropped = 0           # messages kept back since the start

    @property
    def on(self):
        return self.until is not None

    def set(self, on, seconds=0.0):
        if on:
            if not self.on:
                self.log("muted: the port stays open, nothing goes out")
                self._let_go()
            self.until = self.clock() + seconds
        elif self.on:
            self.until = None
            self.log("no longer muted")

    def lapse(self):
        if self.on and self.clock() >= self.until:
            self.until = None
            self.log("no longer muted: nobody has said it again")

    def _let_go(self):
        for channel, note in sorted(self.held):
            self.send(bytes((0x80 | channel, note, 0)))
        self.unheard |= self.held              # a finger that stays on its key goes on pressing: that belongs to no note now
        self.held.clear()
        for (channel, number), value in sorted(self.stands.items()):
            rest = self.RESTS.get(number, value)
            if value != rest:
                self.send(bytes((0xB0 | channel, number, rest)))
                self.stands[channel, number] = rest

    def passes(self, data):
        """does this message go out? Keeps account of what is held either way"""
        kind, channel, a, b = data[0] & 0xF0, data[0] & 0x0F, data[1], data[2]
        begins, ends = kind == 0x90 and b > 0, kind == 0x80 or (kind == 0x90 and b == 0)
        if self.on:
            if begins:
                self.unheard.add((channel, a))
            elif ends:
                self.unheard.discard((channel, a))
            self.dropped += 1
            return False
        if begins:
            self.held.add((channel, a))
            self.unheard.discard((channel, a))
        elif ends:
            self.held.discard((channel, a))
            self.unheard.discard((channel, a))
        elif kind == 0xA0 and (channel, a) in self.unheard:
            self.dropped += 1
            return False
        elif kind == 0xB0:
            self.stands[channel, a] = b
        return True


class Receiver:
    """UDP in, MIDI out, the optional sink, the watch on the port list and the state file. One step() per UDP
    packet or timeout; nothing in it blocks."""

    def __init__(self, out, sink=None, mm=None, state_file=None, listen=("0.0.0.0", 5005), log=say, clock=time.monotonic):
        self.out = out
        self.mute = Mute(out.send, log, clock)
        self.sink = sink
        self.mm = mm if mm is not None else out.mm
        self.state_file = state_file
        self.listen = listen
        self.log = log
        self.clock = clock
        self.packets = 0
        self.last_packet = None
        self.started = time.time()
        self._ports = None
        self._next_watch = 0.0
        self._next_state = 0.0
        self._state_due = 0.0
        self._written = None
        if sink is not None:
            out.on_recover = lambda: sink.reopen("the output was lost, so this handle may be dead too")

    def handle(self, data):
        """one UDP packet from the bridge"""
        if len(data) != 3:
            return False
        self.packets += 1
        self.last_packet = time.time()
        return self.mute.passes(data) and self.out.send(data)

    def told(self, data, host):
        """A program on this machine says {"mute": true, "for": 15} or {"mute": false}, on the port where the Pico's messages come
        in (those are three bytes, this is JSON). Returns the answer, or None when it is not for us"""
        if not data.startswith(b"{") or not host.startswith("127."):
            return None
        try:
            said = json.loads(data.decode("utf-8"))
        except ValueError:                     # also a broken text
            return None
        mute, seconds = said.get("mute"), said.get("for", MUTE_SECONDS)
        if not isinstance(mute, bool) or type(seconds) not in (int, float) or not 0 < seconds <= 3600:
            return None
        self.mute.set(mute, seconds)
        return json.dumps({"what": "pico udp-midi receiver", "muted": self.mute.on, "out": self.out.name}).encode("utf-8")

    def housekeeping(self):
        self.mute.lapse()
        now = self.clock()
        if now >= self._next_watch:
            self._next_watch = now + WATCH_SECONDS
            self.out.ensure()
            ports = (tuple(self.mm.outputs()), tuple(self.mm.inputs()))
            changed = self._ports is not None and ports != self._ports
            self._ports = ports
            if self.sink is not None:
                if changed and self.sink.is_open:
                    self.sink.reopen("the list of MIDI ports changed")
                else:
                    self.sink.ensure()
        if self.state_file and now >= self._next_state:
            self._next_state = now + STATE_SECONDS
            state = self.state()
            body = {k: v for k, v in state.items() if k != "now"}
            if body != self._written or now >= self._state_due:
                if self._write(state):
                    self._written = body
                    self._state_due = now + STATE_HEARTBEAT

    def state(self):
        return {"what": "pico udp-midi receiver", "state_version": 1, "pid": os.getpid(), "started": self.started,
                "now": time.time(), "heartbeat_seconds": STATE_HEARTBEAT,
                "udp": {"host": self.listen[0], "port": self.listen[1], "packets": self.packets, "last_packet": self.last_packet},
                "muted": self.mute.on, "kept_back": self.mute.dropped,
                "out": self.out.state(), "sink": self.sink.state() if self.sink is not None else None,
                "flows": self.flows()}

    def flows(self):
        """The same facts in the shape any dashboard can read without knowing this program (the patchbay's
        convention, switchboard docs/patchbay.md): one entry per direction, `ok` = the port is open, `last` = when
        the last message went through (this box's clock), `dropped` = messages that did not."""
        out = self.out
        flows = [{"name": f"Pico to '{out.want}' (notes, breath, keys)", "ok": out.is_open, "count": out.sent,
                  "last": out.last_sent, "dropped": out.dropped,
                  "note": (("muted: nothing goes out until it is switched on again" if self.mute.on else None)
                           if out.is_open else f"MIDI port {out.want!r} {out.why_closed}")}]
        sink = self.sink
        if sink is not None:
            flows.append({"name": f"'{sink.want}' to the Pico (lights)", "ok": sink.is_open, "count": sink.received,
                          "last": sink.last_received, "dropped": 0,
                          "note": None if sink.is_open else f"MIDI port {sink.want!r} {sink.why_closed}"})
        return flows

    def _write(self, state):
        tmp = self.state_file + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(state, f, indent=1)
            os.replace(tmp, self.state_file)
            return True
        except OSError:
            return False            # a reader may hold the file for a moment; the next second writes it again


def main():
    parser = argparse.ArgumentParser(description="Receive UDP MIDI and forward to a Windows MIDI output port.")
    parser.add_argument("--listen-host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=5005)
    parser.add_argument("--out", required=True, help="substring of the MIDI output port name")
    parser.add_argument("--sink-in", default=None, help="optional substring of the MIDI input port name to open and discard")
    parser.add_argument(
        "--forward-host",
        default=None,
        help="WSL IP to forward sink-in MIDI to (Bitwig -> Pico LED control channel). Omit to discard as before.",
    )
    parser.add_argument("--forward-port", type=int, default=5006, help="UDP port the WSL bridge's LED listener is bound to")
    parser.add_argument("--debug", action="store_true", help="print incoming UDP MIDI packets")
    parser.add_argument(
        "--debug-filter",
        default="",
        help="optional comma-separated packet filter: notes,on,off,pressure,cc,breath,ribbon,other",
    )
    parser.add_argument("--sink-debug", action="store_true", help="print MIDI packets arriving on the sink input port")
    parser.add_argument(
        "--state-file",
        default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "receiver-state.json"),
        help="where the receiver writes what it sees (default: receiver-state.json beside this script; '' for none)",
    )
    args = parser.parse_args()
    if args.debug_filter:
        args.debug = True
    debug_filter = parse_debug_filter(args.debug_filter)

    mm = WinMM()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((args.listen_host, args.port))
    sock.settimeout(0.5)
    answers = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)      # its own socket: an answer that finds nobody must not disturb the Pico's

    out = MidiOut(args.out, mm)
    sink = None
    if args.sink_in:
        sink = MidiInSink(args.sink_in, mm, debug=args.sink_debug, forward_host=args.forward_host, forward_port=args.forward_port)
    receiver = Receiver(out, sink, mm, state_file=args.state_file or None, listen=(args.listen_host, args.port))

    say(f"Forwarding UDP MIDI on {args.listen_host}:{args.port} to MIDI output {args.out!r}")
    if sink is not None:
        if args.forward_host:
            say(f"Forwarding MIDI input {args.sink_in!r} to {args.forward_host}:{args.forward_port}")
        else:
            say(f"Discarding MIDI input {args.sink_in!r} (no --forward-host given)")
    if args.state_file:
        say(f"State: {args.state_file}")
    if args.debug:
        print("Debug filter: all" if debug_filter is None else f"Debug filter: {','.join(sorted(debug_filter))}")

    try:
        while True:
            receiver.housekeeping()
            try:
                data, addr = sock.recvfrom(1024)
            except socket.timeout:
                continue
            except ConnectionResetError:       # Windows says so when an earlier answer found nobody
                continue
            if len(data) != 3:
                answer = receiver.told(data, addr[0])
                if answer:
                    try:
                        answers.sendto(answer, addr)
                    except OSError:
                        pass                   # who asked is gone
                continue
            if args.debug and should_print_midi(debug_filter, data[0], data[1], data[2]):
                print(f"midi {data[0]:02X} {data[1]:02X} {data[2]:02X}")
            receiver.handle(data)
    except KeyboardInterrupt:
        return 0
    finally:
        if sink is not None:
            sink.shutdown()
        sock.close()
        answers.close()
        out.close()


if __name__ == "__main__":
    raise SystemExit(main())
