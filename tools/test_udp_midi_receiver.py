#!/usr/bin/env python3
"""The receiver's port handling, with a stand-in for winmm. Runs anywhere: python3 tools/test_udp_midi_receiver.py"""

import json
import os
import tempfile
import unittest

import udp_midi_receiver as r


class FakeMM:
    """ports by name; a handle is ('out'|'in', n). `dead` handles answer a send with code 6, as on 2026-12-13."""

    def __init__(self, outs=("Synth", "Pico In", "Pico Out"), ins=("Pico In", "Pico Out")):
        self.outs, self.ins = list(outs), list(ins)
        self.n = 0
        self.dead = set()
        self.wire = []             # (handle, word) of every message that went out
        self.open_in = {}          # handle -> on_message
        self.closed = []
        self.open_code = 0

    def outputs(self):
        return list(enumerate(self.outs))

    def inputs(self):
        return list(enumerate(self.ins))

    def out_open(self, port_id):
        if self.open_code:
            return self.open_code, None
        self.n += 1
        return 0, ("out", self.n)

    def out_send(self, handle, word):
        if handle in self.dead:
            return 6
        self.wire.append((handle, word))
        return 0

    def out_close(self, handle):
        self.closed.append(handle)
        return 0

    def in_open(self, port_id, on_message):
        self.n += 1
        token = ("in", self.n)
        self.open_in[token] = on_message
        return 0, token

    def in_close(self, token):
        self.closed.append(token)
        self.open_in.pop(token, None)
        return 0


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


NOTE_ON, NOTE_OFF = bytes((0x90, 60, 100)), bytes((0x80, 60, 0))


def read(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def make(mm=None, sink=True, state_file=None):
    mm = mm or FakeMM()
    clock, lines = Clock(), []
    out = r.MidiOut("Pico In", mm, log=lines.append, clock=clock)
    snk = r.MidiInSink("Pico Out", mm, log=lines.append, clock=clock) if sink else None
    rec = r.Receiver(out, snk, mm, state_file=state_file, log=lines.append, clock=clock)
    return mm, clock, lines, out, snk, rec


class ReceiverTest(unittest.TestCase):
    def test_a_message_goes_out_on_the_port_found_by_name(self):
        mm, clock, lines, out, snk, rec = make()
        rec.housekeeping()
        self.assertTrue(out.is_open and snk.is_open)
        self.assertEqual(out.name, "Pico In")
        self.assertTrue(rec.handle(NOTE_ON))
        self.assertEqual(mm.wire, [(out.token, r.midi_word(NOTE_ON))])
        self.assertEqual((out.sent, out.dropped, rec.packets), (1, 0, 1))

    def test_a_dead_handle_is_opened_again_and_the_message_still_arrives(self):
        # 2026-12-13: the port was there, the week-old handle answered code 6, and every message was lost
        mm, clock, lines, out, snk, rec = make()
        rec.housekeeping()
        first_out, first_in = out.token, snk.token
        mm.dead.add(first_out)
        self.assertTrue(rec.handle(NOTE_ON))
        self.assertNotEqual(out.token, first_out)
        self.assertEqual(mm.wire, [(out.token, r.midi_word(NOTE_ON))])        # delivered on the new handle, once
        self.assertEqual((out.sent, out.dropped, out.lost, out.opens), (1, 0, 1, 2))
        self.assertEqual(out.last_error["code"], 6)
        self.assertIn(first_out, mm.closed)
        self.assertNotEqual(snk.token, first_in)                              # the silent input was renewed too
        self.assertEqual(sum("lost (midiOutShortMsg code 6)" in l for l in lines), 1)

    def test_a_port_that_is_not_there_is_waited_for_and_said_once(self):
        mm = FakeMM(outs=("Synth",), ins=())
        mm2, clock, lines, out, snk, rec = make(mm, sink=False)
        for _ in range(5):
            self.assertFalse(rec.handle(NOTE_ON))
        self.assertEqual(out.dropped, 5)
        self.assertEqual(sum("waiting for MIDI output" in l for l in lines), 1)
        mm.outs.append("Pico In")
        self.assertFalse(rec.handle(NOTE_OFF))                                # still inside the retry second
        clock.t += r.RETRY_SECONDS
        self.assertTrue(rec.handle(NOTE_ON))
        self.assertTrue(out.is_open)
        # the gap may have swallowed a note-off: all notes off on the 16 channels, then the message itself
        words = [w for _h, w in mm.wire]
        self.assertEqual(words[:16], [r.midi_word((0xB0 | c, 123, 0)) for c in range(16)])
        self.assertEqual(words[16], r.midi_word(NOTE_ON))
        self.assertEqual(out.dropped, 6)

    def test_a_port_that_will_not_open_is_tried_again_no_faster_than_the_retry(self):
        mm = FakeMM()
        mm.open_code = 4
        mm2, clock, lines, out, snk, rec = make(mm, sink=False)
        for _ in range(10):
            rec.handle(NOTE_ON)
        self.assertEqual(out.opens, 0)
        self.assertEqual(sum("would not open (code 4)" in l for l in lines), 1)
        mm.open_code = 0
        clock.t += r.RETRY_SECONDS
        self.assertTrue(rec.handle(NOTE_ON))

    def test_a_change_in_the_port_list_renews_the_input(self):
        mm, clock, lines, out, snk, rec = make()
        rec.housekeeping()
        first_in, first_out = snk.token, out.token
        clock.t += r.WATCH_SECONDS
        rec.housekeeping()
        self.assertEqual(snk.token, first_in)                                 # nothing changed: nothing reopened
        mm.outs.append("New Controller")
        clock.t += r.WATCH_SECONDS
        rec.housekeeping()
        self.assertNotEqual(snk.token, first_in)
        self.assertEqual(out.token, first_out)                                # the output has its own signal: a send

    def test_the_input_reaches_the_forward_and_is_counted(self):
        mm, clock, lines, out, snk, rec = make()
        rec.housekeeping()
        mm.open_in[snk.token](0xB0, 20, 3)
        self.assertEqual(snk.received, 1)
        self.assertIsNotNone(snk.last_received)

    def test_the_state_file_says_what_the_receiver_sees(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "receiver-state.json")
            mm, clock, lines, out, snk, rec = make(state_file=path)
            rec.housekeeping()
            rec.handle(NOTE_ON)
            clock.t += r.STATE_SECONDS
            rec.housekeeping()
            s = read(path)
            self.assertEqual(s["udp"]["packets"], 1)
            self.assertEqual((s["out"]["open"], s["out"]["name"], s["out"]["sent"], s["out"]["dropped"]), (True, "Pico In", 1, 0))
            self.assertEqual((s["sink"]["open"], s["sink"]["name"]), (True, "Pico Out"))
            # the same, in the shape a dashboard reads: one flow per direction
            to_daw, to_pico = s["flows"]
            self.assertEqual((to_daw["ok"], to_daw["count"], to_daw["dropped"], to_daw["note"]), (True, 1, 0, None))
            self.assertIsNotNone(to_daw["last"])
            self.assertEqual((to_pico["ok"], to_pico["count"], to_pico["last"]), (True, 0, None))
            # unchanged: not written again before the heartbeat, written again at it
            first = os.stat(path).st_mtime_ns
            written = s["now"]
            clock.t += r.STATE_SECONDS
            rec.housekeeping()
            self.assertEqual(read(path)["now"], written)
            clock.t += r.STATE_HEARTBEAT
            rec.housekeeping()
            self.assertGreaterEqual(read(path)["now"], written)
            self.assertGreaterEqual(os.stat(path).st_mtime_ns, first)

    def test_a_flow_whose_port_is_gone_says_so(self):
        mm, clock, lines, out, snk, rec = make()
        rec.housekeeping()
        mm.dead.add(out.token)                  # the handle dies and the port leaves the list
        mm.outs.remove("Pico In")
        rec.handle(NOTE_ON)
        to_daw, to_pico = rec.flows()
        self.assertIs(to_daw["ok"], False)
        self.assertIn("'Pico In'", to_daw["note"])
        self.assertEqual(to_daw["dropped"], 1)
        self.assertIs(to_pico["ok"], True)

    def test_a_packet_that_is_not_three_bytes_is_ignored(self):
        mm, clock, lines, out, snk, rec = make()
        self.assertFalse(rec.handle(b"\x90\x3c"))
        self.assertEqual((rec.packets, mm.wire), (0, []))


if __name__ == "__main__":
    unittest.main()
