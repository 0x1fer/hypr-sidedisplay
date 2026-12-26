"""The hypr-sidedisplay extension: capability bits, pen tilt, eraser and buttons, and audio on
the display connection. Viewers that announce nothing are served as before."""

import socket
import struct
import threading
import time
import unittest
from unittest import mock

from helpers import (KEY_A, KEY_B, LINUX_A, LINUX_B, Case, FakeTransport, FakeUInput,
                     identification, key, message, sd, stream_state, wait_until)
from test_audio import GUID, SPEAKERS, AudioMixin, chunk
from test_pen import (AT_X, DOWN, HOVER, LIFT, OUT_OF_RANGE, PRESSURE, REAL_UINPUT, TIP, TOOL,
                      PenCase, pen_packet, split, state)
from test_tailscale import NODE, TailscaleCase

RUBBER = (sd.EV_KEY, sd.BTN_TOOL_RUBBER)
FIRST = (sd.EV_KEY, sd.BTN_STYLUS)
SECOND = (sd.EV_KEY, sd.BTN_STYLUS2)
TILT_X, TILT_Y = (sd.EV_ABS, sd.ABS_TILT_X), (sd.EV_ABS, sd.ABS_TILT_Y)
RUBBER_OUT = [(sd.EV_KEY, sd.BTN_TOOL_RUBBER, 0)]
BOTH = sd.CAP_PEN | sd.CAP_AUDIO


def extended(bits=BOTH, magic=b"HSD1", **fields):
    """An identification that announces the extension."""
    data = bytearray(identification(**fields))
    struct.pack_into("<4sI", data, 120, magic, bits)
    return bytes(data)


def pen_message(flags=0, tilt=(0.0, 0.0), **fields):
    data = bytearray(pen_packet(**fields))
    struct.pack_into("<ffI", data, 40, *tilt, flags)
    return bytes(data)


def audio_request(value, payload=b""):
    return message(sd.T_AUDIO, payload, [(8, "<i", value)])


START, STOP = audio_request(1), audio_request(0)
REFUSED = (sd.AUDIO_REFUSED, b"")


class Capabilities(Case):
    def identified(self, data, **args):
        session = self.session(FakeTransport(trusted=True), **args)
        session.on_identification(*split(data))
        return session

    def test_read_from_the_header(self):
        for bits, magic, expected in ((0, b"HSD1", 0), (1, b"HSD1", 1), (2, b"HSD1", 2),
                                      (3, b"HSD1", 3), (0xFFFFFFFF, b"HSD1", 3),
                                      (0xFFFFFFFC, b"HSD1", 0), (3, b"HSD2", 0),
                                      (3, b"hsd1", 0), (3, bytes(4), 0)):
            with self.subTest(bits=bits, magic=magic):
                self.assertEqual(sd.capabilities(extended(bits, magic)), expected)

    def test_kept_by_the_session(self):
        self.assertEqual(self.identified(extended()).caps, BOTH)
        self.assertEqual(self.identified(identification()).caps, 0)

    def test_header_without_payload_does_not_count(self):
        session = self.session(FakeTransport(trusted=True))
        session.on_identification(*split(extended(payload=b"")))
        session.on_identification(*split(identification()))
        self.assertEqual(session.caps, 0)

    def test_the_first_identification_holds(self):
        session = self.identified(extended())
        session.on_identification(*split(identification(width=1024, height=768)))
        self.assertEqual(session.caps, BOTH)
        other = self.identified(identification())
        other.on_identification(*split(extended()))
        self.assertEqual(other.caps, 0)


class Device(PenCase):
    def ioctls(self, **args):
        self.patch("UInputDevice", REAL_UINPUT)
        with mock.patch.object(sd.os, "open", return_value=99), \
                mock.patch.object(sd.os, "close"), \
                mock.patch.object(sd.fcntl, "ioctl") as ioctl:
            sd.Pen("sidedisplay-pen-1", 800, 600, **args).close()
        return [c.args[1:] for c in ioctl.call_args_list]

    def setup_of(self, calls):
        keys = {c[1] for c in calls if c[0] == sd.UI_SET_KEYBIT}
        axes = {a[0]: a[1:] for a in (struct.unpack("<H2x6i", c[1]) for c in calls
                                      if c[0] == sd.UI_ABS_SETUP)}
        return keys, axes

    def test_extended(self):
        keys, axes = self.setup_of(self.ioctls(extended=True))
        self.assertEqual(keys, {sd.BTN_TOOL_PEN, sd.BTN_TOOL_RUBBER, sd.BTN_TOUCH,
                                sd.BTN_STYLUS, sd.BTN_STYLUS2})
        for axis in (sd.ABS_TILT_X, sd.ABS_TILT_Y):  # value, min, max, fuzz, flat, per radian
            self.assertEqual(axes[axis], (0, -90, 90, 0, 0, 57))
        self.assertEqual(axes[sd.ABS_PRESSURE], (0, 0, sd.PRESSURE_MAX, 0, 0, 0))

    def test_plain(self):
        keys, axes = self.setup_of(self.ioctls())
        self.assertEqual(keys, {sd.BTN_TOOL_PEN, sd.BTN_TOUCH})
        self.assertEqual(set(axes), {sd.ABS_X, sd.ABS_Y, sd.ABS_PRESSURE})

    def test_made_for_the_announced_bits(self):
        for data, expected in ((identification(), False), (extended(sd.CAP_AUDIO), False),
                               (extended(sd.CAP_PEN), True)):
            with self.subTest(expected=expected):
                session = self.session(FakeTransport(trusted=True))
                session.on_identification(*split(data))
                self.assertEqual(session.pen.extended, expected)


class ExtendedPen(PenCase):
    def started(self, bits=sd.CAP_PEN, **args):
        session = self.session(FakeTransport(trusted=True), **args)
        session.on_identification(*split(extended(bits)))
        return session

    def send(self, session, **fields):
        session.handle(sd.T_INPUT_PEN, *split(pen_message(**fields)))

    def frames(self):
        return self.device("pen").frames

    def now(self):
        return state(*self.frames())

    def assert_nothing_held(self):
        now = self.now()
        for name in (TOOL, RUBBER, TIP, FIRST, SECOND):
            self.assertEqual(now.get(name, 0), 0, name)

    def test_tilt(self):
        session = self.started()
        nan, inf = float("nan"), float("inf")
        for given, expected in (((10.4, -20.6), (10, -21)), ((90.0, -90.0), (90, -90)),
                                ((91.0, -1e38), (90, -90)), ((nan, inf), (0, 0)),
                                ((-inf, 5.0), (0, 5))):
            with self.subTest(given=given):
                self.send(session, tilt=given, **DOWN)
                last = state(self.frames()[-1])
                self.assertEqual((last[TILT_X], last[TILT_Y]), expected)
        self.assertFalse(session.stop.is_set())

    def test_tilt_comes_with_the_tool(self):
        session = self.started()
        self.send(session, tilt=(30.0, 40.0), **HOVER)
        enter = state(self.frames()[0])
        self.assertEqual((enter[TOOL], enter[TILT_X], enter[TILT_Y]), (1, 30, 40))
        self.assertNotIn(FIRST, enter)

    def test_buttons(self):
        session = self.started()
        for flags, expected in ((sd.PEN_BUTTON, (1, 0)), (sd.PEN_BUTTON2, (0, 1)),
                                (sd.PEN_BUTTON | sd.PEN_BUTTON2, (1, 1)), (0, (0, 0))):
            for fields in (HOVER, DOWN):
                with self.subTest(flags=flags, **fields):
                    self.send(session, flags=flags, **fields)
                    now = self.now()
                    self.assertEqual((now[FIRST], now[SECOND]), expected)
        self.assertEqual(sum(TOOL in state(f) for f in self.frames()), 1)

    def test_unknown_flags_are_ignored(self):
        session = self.started()
        self.send(session, flags=0xFFFFFFF0, **DOWN)
        now = self.now()
        self.assertEqual((now[TOOL], now[FIRST], now[SECOND], now[TIP]), (1, 0, 0, 1))
        self.assertNotIn(RUBBER, now)

    def test_eraser_is_another_tool(self):
        session = self.started()
        self.send(session, flags=sd.PEN_BUTTON, **DOWN)
        before = len(self.frames())
        self.send(session, flags=sd.PEN_ERASER, **DOWN)
        lift, out, enter, contact = self.frames()[before:]
        self.assertEqual(lift, [*LIFT, (*FIRST, 0)])
        self.assertEqual(out, OUT_OF_RANGE)
        self.assertEqual((state(enter)[RUBBER], state(enter)[PRESSURE]), (1, 0))
        self.assertNotIn(TOOL, state(enter))
        self.assertEqual(state(contact)[TIP], 1)
        before = len(self.frames())
        self.send(session, **HOVER)  # and back
        lift, out, enter, hover = self.frames()[before:]
        self.assertEqual((lift, out, state(enter)[TOOL]), (LIFT, RUBBER_OUT, 1))
        self.assertEqual(state(hover)[TIP], 0)

    def test_never_two_tools(self):
        session = self.started()
        self.send(session, **HOVER)
        pen = self.device("pen")
        with mock.patch.object(pen, "emit", side_effect=OSError("write failed")), \
                self.assertLogs(sd.log, "WARNING"):
            self.send(session, flags=sd.PEN_ERASER, **HOVER)
        self.assertNotIn(RUBBER, self.now())
        self.send(session, flags=sd.PEN_ERASER, **HOVER)
        now = self.now()
        self.assertEqual((now[TOOL], now[RUBBER]), (0, 1))

    def test_left_the_range(self):
        session = self.started()
        for eraser, out in ((0, OUT_OF_RANGE), (sd.PEN_ERASER, RUBBER_OUT)):
            with self.subTest(eraser=eraser):
                self.send(session, flags=eraser | sd.PEN_BUTTON2, **DOWN)
                self.send(session, flags=sd.PEN_LEFT)
                self.assertEqual(self.frames()[-2:], [[*LIFT, (*SECOND, 0)], out])
                self.assert_nothing_held()
        count = len(self.frames())
        self.send(session, flags=sd.PEN_LEFT)  # out already
        self.assertEqual(len(self.frames()), count)

    def test_left_the_range_whatever_else_the_message_says(self):
        session = self.started()
        for fields in (dict(x=float("nan")), dict(width=0), dict(height=-5), DOWN,
                       dict(flags=sd.PEN_LEFT | sd.PEN_ERASER | sd.PEN_BUTTON)):
            with self.subTest(**fields):
                self.send(session, **DOWN)
                self.send(session, **{"flags": sd.PEN_LEFT, **fields})
                self.assert_nothing_held()

    def test_timeout_releases_buttons_and_eraser(self):
        self.patch("PEN_PROXIMITY_TIMEOUT", 0.02)
        session = self.started()
        self.send(session, flags=sd.PEN_ERASER | sd.PEN_BUTTON | sd.PEN_BUTTON2, **HOVER)
        wait_until(lambda: self.frames()[-1] == RUBBER_OUT, what="leaving")
        self.assertEqual(self.frames()[-2], [(*FIRST, 0), (*SECOND, 0)])
        self.assert_nothing_held()

    def test_pause_releases_everything(self):
        session = self.started()
        self.send(session, flags=sd.PEN_ERASER | sd.PEN_BUTTON, **DOWN)
        session.handle(sd.T_EVT_DISPLAY_SETTINGS, *split(stream_state(sd.STREAM_PAUSE)))
        self.assert_nothing_held()
        count = len(self.frames())
        self.send(session, flags=sd.PEN_BUTTON, **DOWN)  # sent before the pause
        self.send(session, flags=sd.PEN_LEFT)
        self.assertEqual(len(self.frames()), count)

    def test_session_end_releases_everything(self):
        for how in ("close", "disconnect"):
            with self.subTest(how):
                FakeUInput.instances = []
                session = self.started()
                self.send(session, flags=sd.PEN_ERASER | sd.PEN_BUTTON2, **DOWN)
                pen = self.device("pen")
                getattr(session, how)()
                wait_until(session.done.is_set, what="the session to end")
                self.assertEqual(pen.frames[-2:], [[*LIFT, (*SECOND, 0)], RUBBER_OUT])
                self.assertEqual((pen.closed, pen.late), (True, False))

    def test_not_announced(self):
        for bits in (0, sd.CAP_AUDIO):
            with self.subTest(bits=bits):
                FakeUInput.instances = []
                session = self.started(bits)
                self.send(session, flags=sd.PEN_ERASER | sd.PEN_BUTTON | sd.PEN_LEFT,
                          tilt=(45.0, 45.0), **DOWN)
                enter, contact = self.frames()
                self.assertEqual(set(state(enter)), {TOOL, AT_X, (sd.EV_ABS, sd.ABS_Y),
                                                     PRESSURE})
                self.assertEqual(set(state(contact)), {AT_X, (sd.EV_ABS, sd.ABS_Y), PRESSURE,
                                                       TIP})
                self.assertEqual(state(contact)[TIP], 1)

    def test_pen_as_touch(self):
        session = self.started(pen="touch")
        finger = self.device("touch")
        self.send(session, flags=sd.PEN_ERASER | sd.PEN_BUTTON, tilt=(10.0, 10.0), **DOWN)
        self.assertEqual(state(finger.events)[TIP], 1)
        self.send(session, flags=sd.PEN_LEFT, **DOWN)
        self.assertEqual(state(finger.events)[TIP], 0)
        codes = {code for etype, code, _ in finger.events if etype == sd.EV_KEY}
        self.assertEqual(codes, {sd.BTN_TOUCH})

    def test_view_only(self):
        session = self.started(view_only=True)
        for flags in (0, sd.PEN_ERASER, sd.PEN_LEFT):
            self.send(session, flags=flags, **DOWN)
        self.assertEqual(FakeUInput.instances, [])


class Collector(FakeTransport):
    """Keeps whole messages."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.messages = []

    def send(self, header, payload=b""):
        super().send(header, payload)
        self.messages.append((bytes(header), payload))

    def audio(self):
        """(offset 8, payload) of every AUDIO message."""
        return [(struct.unpack_from("<i", h, 8)[0], payload) for h, payload in self.messages
                if struct.unpack_from("<i", h)[0] == sd.T_AUDIO]


class Usb(Collector):
    """Like the accessory transport: trusted, without an address."""

    def __init__(self):
        super().__init__(trusted=True)
        del self.ip
        self.peer = "USB test"


class DisplayAudioCase(AudioMixin, Case):
    def setUp(self):
        super().setUp()
        self.fake_sound()
        self.patch("AUDIO_MAX_AGE", 60.0)  # only the tests of it let packets grow old

    def display(self, transport=None, bits=BOTH, **args):
        """A session that is not running its receive loop, with its transport."""
        transport = transport or Collector(trusted=True)
        session = self.session(transport, **args)
        session.handle(sd.T_IDENTIFICATION, *split(extended(bits)))
        return session, transport

    def listener(self, bits=BOTH, ip="192.0.2.1", guid=GUID, **args):
        """A running display connection over TCP."""
        args.setdefault("approval", "off")
        v = self.viewer(ip=ip, **args)
        v.send(extended(bits, instance=guid))
        wait_until(lambda: v.session in self.gate.screens, what="screen session")
        return v

    def ask(self, session, data=START):
        session.handle(sd.T_AUDIO, *split(data))

    def record(self, session):
        """The pw-record process of the sound on the display connection, ready to be fed."""
        def ready():
            stream = session.display_audio.stream
            if not stream or not stream.proc or stream.closing:
                return False
            return stream.mode != "sink" or self.sound.default == stream.name

        wait_until(ready, what="audio")
        return session.display_audio.stream.proc

    def stopped(self, session, record):
        wait_until(lambda: session.display_audio.stream is None, what="audio to stop")
        self.assertTrue(record.reaped)
        self.assertEqual(self.sound.default, SPEAKERS)
        self.assertFalse(session.audio_on_display)

    def next_audio(self, viewer):
        while True:
            header, payload = viewer.read_message()
            if struct.unpack_from("<i", header)[0] == sd.T_AUDIO:
                self.assertEqual(struct.unpack_from("<I", header, 4)[0], len(payload))
                self.assertEqual(header[12:], bytes(116))
                return struct.unpack_from("<i", header, 8)[0], payload

    def running(self):
        return [r for r in self.sound.records if r.returncode is None]


class Start(DisplayAudioCase):
    def test_over_tcp(self):
        v = self.listener()
        v.send(START)
        record = self.record(v.session)
        record.feed(chunk(1) + chunk(2))
        self.assertEqual([self.next_audio(v), self.next_audio(v)], [(0, chunk(1)), (0, chunk(2))])
        self.assertEqual(self.sound.default, record.name)
        self.assertEqual(v.session.status()["audio"], "sink")
        v.send(STOP)
        self.stopped(v.session, record)
        self.assertEqual(v.session.status()["audio"], "off")
        self.assertFalse(v.session.stop.is_set())

    def test_over_usb(self):
        session, usb = self.display(Usb())
        self.ask(session)
        record = self.record(session)
        record.feed(chunk(1))
        wait_until(lambda: usb.audio() == [(0, chunk(1))], what="a packet")
        self.assertEqual(session.status()["audio"], "sink")
        session.close()
        self.assertTrue(record.reaped)
        self.assertEqual(self.sound.default, SPEAKERS)

    def test_mirror(self):
        session, _ = self.display(audio="mirror")
        self.ask(session)
        record = self.record(session)
        self.assertEqual(session.status()["audio"], "mirror")
        self.ask(session, STOP)
        wait_until(lambda: record.reaped, what="audio to stop")
        self.assertEqual(self.sound.calls, [])

    def test_view_only_may_listen(self):
        session, _ = self.display(view_only=True)
        self.ask(session)
        self.record(session)

    def test_repeated_requests(self):
        session, usb = self.display()
        self.ask(session, STOP)  # nothing runs: no thread, no answer
        self.assertIsNone(session.display_audio.thread)
        self.ask(session)
        first = self.record(session)
        self.ask(session)
        self.ask(session, STOP)
        self.stopped(session, first)
        self.ask(session, STOP)
        self.ask(session)
        second = self.record(session)
        self.assertIsNot(first, second)
        self.assertEqual(self.running(), [second])
        self.assertEqual(usb.audio(), [])

    def test_many_quick_requests(self):
        session, _ = self.display()
        for _ in range(100):
            self.ask(session)
            self.ask(session, STOP)
        wait_until(lambda: not self.running() and session.display_audio.stream is None,
                   what="audio to stop")
        self.assertEqual(self.sound.default, SPEAKERS)

    def test_invalid_requests(self):
        session, usb = self.display()
        for data in (audio_request(2), audio_request(-1), audio_request(1, b"x")):
            self.ask(session, data)
        self.assertIsNone(session.display_audio.thread)
        self.assertEqual((usb.audio(), self.sound.records), ([], []))

    def test_not_announced(self):
        for bits in (0, sd.CAP_PEN):
            with self.subTest(bits=bits):
                session, usb = self.display(bits=bits)
                self.ask(session)
                self.ask(session, STOP)
                self.assertIsNone(session.display_audio.thread)
                self.assertEqual((usb.audio(), self.sound.records), ([], []))

    def test_before_the_identification(self):
        session = self.session(Collector(trusted=True))
        self.ask(session)
        self.assertIsNone(session.display_audio.thread)

    def test_tcp_limit_only_while_it_plays(self):
        v = self.listener()

        def lowat():
            return v.transport.sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NOTSENT_LOWAT)

        before = lowat()
        v.send(START)
        record = self.record(v.session)
        self.assertEqual(lowat(), sd.DISPLAY_NOTSENT)
        v.send(STOP)
        self.stopped(v.session, record)
        self.assertEqual(lowat(), before)
        v.transport.limit_unsent(sd.DISPLAY_NOTSENT)
        v.transport.send_last(sd.header(sd.T_DISCONNECT))  # a farewell is not held back
        self.assertEqual(lowat(), before)


class Refusal(DisplayAudioCase):
    def refused(self, session, transport):
        wait_until(lambda: transport.audio() == [REFUSED], what="the refusal")
        self.assertEqual(self.sound.default, SPEAKERS)
        self.assertEqual(self.running(), [])
        self.assertFalse(session.stop.is_set())

    def test_switched_off(self):
        session, usb = self.display(Usb(), audio="off")
        self.ask(session)
        self.refused(session, usb)
        self.assertEqual((self.sound.records, self.sound.calls), ([], []))
        self.assertEqual(session.status()["audio"], "off")
        self.ask(session)  # every start is answered
        wait_until(lambda: usb.audio() == [REFUSED, REFUSED], what="the second refusal")

    def test_message_format(self):
        session, usb = self.display(audio="off")
        self.ask(session)
        self.refused(session, usb)
        header = next(h for h, _ in usb.messages if struct.unpack_from("<i", h)[0] == sd.T_AUDIO)
        self.assertEqual(header, struct.pack("<iIi", 14, 0, 1) + bytes(116))

    def test_before_approval(self):
        v = self.viewer()
        v.send(extended() + START)
        self.prompt()
        self.assertEqual(self.next_audio(v), REFUSED)
        self.assertEqual((self.sound.records, self.sound.calls), ([], []))
        self.assert_nothing_created()
        self.approve(v)
        v.consumed()
        self.assertEqual(self.sound.records, [])  # the refused start is not remembered
        v.send(START)
        self.record(v.session)

    def test_queued_during_the_prompt(self):
        session, transport = self.display(Collector())
        session.approval_thread.join(0)
        self.prompt().answer()
        wait_until(lambda: session.approved, what="approval")
        session.input_from = 1000
        session.handle(sd.T_AUDIO, *split(START), start=999)
        self.refused(session, transport)

    def test_no_pw_record(self):
        self.sound.no_pw_record = True
        self.failing()

    def test_no_pactl(self):
        self.sound.no_pactl = True
        self.failing()

    def test_default_cannot_be_set(self):
        self.sound.broken.add("set-default-sink")
        self.failing()

    def test_speaker_does_not_appear(self):
        self.patch("AUDIO_SINK_WAIT", 0.1)
        self.sound.hidden = True
        self.failing()

    def test_no_sender_thread(self):
        with mock.patch.object(sd.AudioStream, "start",
                               lambda stream: stream.fail("no thread")):
            self.failing()

    def failing(self):
        session, usb = self.display(Usb())
        with self.assertLogs(sd.log, "WARNING") as logs:
            self.ask(session)
            self.refused(session, usb)
            wait_until(lambda: session.display_audio.stream is None, what="the clean-up")
        self.assertEqual(len(logs.output), 1, logs.output)
        self.assertTrue(all(r.reaped for r in self.sound.records))
        self.assertEqual(session.status()["audio"], "off")
        self.assertIsNotNone(session.monitor)

    def test_capture_dies_while_playing(self):
        v = self.listener()
        v.send(START)
        record = self.record(v.session)
        record.feed(chunk(1))
        self.assertEqual(self.next_audio(v), (0, chunk(1)))
        with self.assertLogs(sd.log, "WARNING"):
            record.kill()
            self.assertEqual(self.next_audio(v), REFUSED)
        self.stopped(v.session, record)
        v.send(START)  # and it may be asked for again
        self.record(v.session)

    def test_start_while_a_failed_stream_is_halting(self):
        session, _ = self.display()
        self.ask(session)
        record = self.record(session)
        audio = session.display_audio
        failed = audio.failed

        def then_start(stream):
            with audio.cond:  # the worker does not get to see the failure alone
                failed(stream)
                audio.request(True, True)
            threading.Event().wait(0.1)  # and looks before the stream is halted

        with mock.patch.object(audio, "failed", then_start), \
                self.assertLogs(sd.log, "WARNING"):
            record.kill()
            wait_until(lambda: len(self.sound.records) == 2, what="a new stream")
        self.assertTrue(record.reaped)
        self.assertEqual(self.running(), [self.record(session)])

    def test_unapproved_gets_no_thread_per_request(self):
        session, transport = self.display(Collector())
        before = threading.active_count()
        for _ in range(200):
            self.ask(session)
        self.assertLessEqual(threading.active_count(), before + 1)
        wait_until(lambda: REFUSED in transport.audio(), what="a refusal")
        self.assertEqual(self.sound.records, [])


class Sending(DisplayAudioCase):
    def started(self, transport=None):
        session, transport = self.display(transport)
        self.ask(session)
        return session, transport, self.record(session)

    def queued(self, session, count):
        wait_until(lambda: len(session.display_audio.stream.queue) == count, what="packets")

    def test_never_inside_a_frame(self):
        class Slow(Collector):
            during = None

            def send(self, header, payload=b""):
                super().send(header, payload)
                if payload == b"part 1" and self.during:
                    self.during()

        session, transport, record = self.started(Slow(trusted=True))

        def during():
            record.feed(chunk(1))
            threading.Event().wait(0.1)  # the sender is waiting by now

        transport.during = during
        parts = [(b"part %d" % n, 0, 0, 16, 16) for n in (1, 2, 3)]
        self.assertTrue(session.send_frame(b"part 4", 16, 16, 0, 0, 16, 16, 3, 70, 2,
                                           session.generation, True, parts))
        wait_until(lambda: transport.audio(), what="audio")
        payloads = [payload for _, payload in transport.messages]
        first = payloads.index(b"part 1")
        self.assertEqual(payloads[first:first + 4], [b"part 1", b"part 2", b"part 3", b"part 4"])
        self.assertLess(first + 3, payloads.index(chunk(1)))

    def test_all_queued_packets_follow_a_frame(self):
        session, transport, record = self.started()
        lock = session.send_lock = CountingLock()
        with lock:  # a video frame is being sent
            record.feed(chunk(1) + chunk(2) + chunk(3))
            self.queued(session, 3)
            lock.taken = 0
        wait_until(lambda: len(transport.audio()) == 3, what="audio")
        self.assertEqual([p for _, p in transport.audio()], [chunk(1), chunk(2), chunk(3)])
        self.assertEqual(lock.taken, 1)  # in one turn

    def test_old_sound_is_dropped(self):
        session, transport, record = self.started()
        self.patch("AUDIO_MAX_AGE", 0.1)
        with session.send_lock:
            record.feed(b"".join(chunk(n) for n in range(1, 101)))
            wait_until(lambda: len(session.display_audio.stream.queue) == sd.AUDIO_QUEUE,
                       what="a full queue")
            threading.Event().wait(0.2)
            self.assertEqual(transport.audio(), [])
        wait_until(lambda: not session.display_audio.stream.queue, what="the queue")
        record.feed(chunk(200))
        wait_until(lambda: transport.audio(), what="new sound")
        self.assertEqual(transport.audio(), [(0, chunk(200))])

    def slow_first_packet(self, during):
        """Three packets queued behind a frame; during() runs while the first is being sent."""
        class Slow(Collector):
            def send(self, header, payload=b""):
                super().send(header, payload)
                if payload == chunk(1):
                    during(session)

        session, transport, record = self.started(Slow(trusted=True))
        with session.send_lock:
            record.feed(chunk(1) + chunk(2) + chunk(3))
            self.queued(session, 3)
        wait_until(lambda: transport.audio(), what="audio")
        with session.send_lock:  # the sender's turn is over
            return transport.audio()

    def test_packets_that_grow_old_during_a_send_are_dropped(self):
        def during(session):
            threading.Event().wait(0.3)

        self.patch("AUDIO_MAX_AGE", 0.2)
        self.assertEqual(self.slow_first_packet(during), [(0, chunk(1))])

    def test_nothing_follows_a_stop_during_a_send(self):
        def during(session):
            session.display_audio.stream.halt()

        self.assertEqual(self.slow_first_packet(during), [(0, chunk(1))])

    def test_stop_while_the_video_is_stuck(self):
        session, transport, record = self.started()
        with session.send_lock:
            record.feed(chunk(1))
            self.ask(session, STOP)
            self.stopped(session, record)
        self.assertEqual(transport.audio(), [])

    def test_close_while_the_video_is_stuck(self):
        session, _, record = self.started()
        self.patch("CLOSE_TIMEOUT", 0.5)
        session.send_lock.acquire()
        self.addCleanup(session.send_lock.release)
        record.feed(chunk(1))
        began = time.monotonic()
        session.close()
        self.assertLess(time.monotonic() - began, 3.0)
        self.assertTrue(record.reaped)
        self.assertEqual(self.sound.default, SPEAKERS)

    def test_close_while_audio_is_stuck(self):
        class Stuck(Collector):
            def __init__(self):
                super().__init__(trusted=True)
                self.sending = threading.Event()

            def send(self, header, payload=b""):
                if struct.unpack_from("<i", header)[0] == sd.T_AUDIO:
                    self.sending.set()
                    self.was_shut_down.wait(5)
                    raise ConnectionError("shut down")
                super().send(header, payload)

        session, transport, record = self.started(Stuck())
        record.feed(chunk(1))
        self.assertTrue(transport.sending.wait(3))
        session.close()
        self.assertTrue(record.reaped)
        self.assertEqual(self.sound.default, SPEAKERS)

    def test_send_error_ends_the_session(self):
        class Broken(Collector):
            def send(self, header, payload=b""):
                if struct.unpack_from("<i", header)[0] == sd.T_AUDIO:
                    raise ConnectionError("broken")
                super().send(header, payload)

        session, transport, record = self.started(Broken(trusted=True))
        with self.assertLogs(sd.log, "WARNING"):
            record.feed(chunk(1))
            self.assertTrue(transport.was_shut_down.wait(3))
        session.close()
        self.assertTrue(record.reaped)
        self.assertEqual(self.sound.default, SPEAKERS)

    def test_input_is_not_held_up_by_pactl(self):
        v = self.listener()
        self.sound.delay = 0.5
        began = time.monotonic()
        v.send(START + key(KEY_A))
        wait_until(lambda: (LINUX_A, 1) in self.key_events(), what="the key")
        self.assertLess(time.monotonic() - began, 0.4)
        v.send(STOP + key(KEY_B))
        wait_until(lambda: (LINUX_B, 1) in self.key_events(), what="the second key")
        self.sound.delay = 0.0
        wait_until(lambda: v.session.display_audio.stream is None and not self.running(),
                   what="audio to stop")


class CountingLock:
    def __init__(self):
        self.lock = threading.Lock()
        self.taken = 0

    def acquire(self, *args, **kwargs):
        got = self.lock.acquire(*args, **kwargs)
        self.taken += got
        return got

    def release(self):
        self.lock.release()

    __enter__ = acquire

    def __exit__(self, *exc):
        self.release()


class Ending(DisplayAudioCase):
    def playing_viewer(self):
        v = self.listener()
        v.send(START)
        return v, self.record(v.session)

    def gone(self, session, record):
        wait_until(session.done.is_set, what="the session to end")
        self.assertTrue(record.reaped)
        self.assertEqual(self.sound.default, SPEAKERS)
        self.assertFalse(session.display_audio.thread.is_alive())

    def test_viewer_leaves(self):
        v, record = self.playing_viewer()
        v.client.close()
        self.gone(v.session, record)

    def test_disconnect_message(self):
        v, record = self.playing_viewer()
        v.send(message(sd.T_DISCONNECT))
        v.read_to_end()
        self.gone(v.session, record)

    def test_disconnect_command(self):
        v, record = self.playing_viewer()
        server = sd.ControlServer(lambda: [v.session], self.gate)
        reply = server.answer(b'{"command": "disconnect", "target": "all"}')
        self.assertEqual(reply["disconnected"], [v.session.number])
        v.read_to_end()
        self.gone(v.session, record)

    def test_server_shutdown(self):
        v, record = self.playing_viewer()
        v.session.thread = v.thread
        sd.end_sessions([v.session])
        self.gone(v.session, record)

    def test_request_after_the_end(self):
        session, usb = self.display()
        session.close()
        self.ask(session)
        session.display_audio.request(True, True)
        self.assertIsNone(session.display_audio.thread)
        self.assertEqual((usb.audio(), self.sound.records), ([], []))

    def test_disconnected_while_starting(self):
        session, usb = self.display()
        claim = self.gate.claim_audio

        def disconnecting(screen):
            old = claim(screen)
            screen.disconnect()
            return old

        with mock.patch.object(self.gate, "claim_audio", disconnecting):
            self.ask(session)
            wait_until(session.done.is_set, what="the session to end")
        self.assertEqual((self.sound.records, usb.audio()), ([], []))
        self.assertFalse(session.audio_on_display)

    def test_stopping_session_starts_nothing(self):
        session, _ = self.display()
        session.stop.set()
        session.display_audio.request(True, True)
        wait_until(lambda: not session.display_audio.wanted, what="the request to be dropped")
        self.assertEqual(self.sound.records, [])


class BothKinds(DisplayAudioCase):
    """A second connection for audio (client type 3) next to the display connection."""

    def test_as_before_while_nothing_plays_on_the_display(self):
        screen = self.listener()
        audio = self.audio()
        record = self.playing(audio)
        record.feed(chunk(1))
        self.assertEqual(self.packet(audio), chunk(1))
        self.assertEqual(screen.session.status()["audio"], "sink")

    def test_display_start_ends_the_audio_connection(self):
        screen = self.listener()
        audio = self.audio()
        first = self.playing(audio)
        screen.send(START)
        second = self.record(screen.session)
        self.ended(audio, first)
        self.assertEqual(self.running(), [second])
        self.assertIsNone(screen.session.audio)
        screen.send(STOP)
        self.stopped(screen.session, second)

    def test_no_audio_connection_while_it_plays_on_the_display(self):
        screen = self.listener()
        screen.send(START)
        record = self.record(screen.session)
        audio = self.audio()
        self.assertEqual(audio.read_to_end(), [])
        self.assertEqual(self.running(), [record])
        record.feed(chunk(1))
        self.assertEqual(self.next_audio(screen), (0, chunk(1)))
        screen.send(STOP)
        self.stopped(screen.session, record)
        self.playing(self.audio())  # and afterwards as before

    def test_refused_start_leaves_the_others_alone(self):
        screen = self.listener(audio="off")
        screen.send(START)
        self.assertEqual(self.next_audio(screen), REFUSED)
        audio = self.audio()
        self.assertEqual(audio.read_to_end(), [])
        self.assertEqual(self.sound.records, [])

    def test_start_while_the_audio_connection_is_being_taken(self):
        screen = self.listener()
        audio = self.viewer()
        inside, resume = threading.Event(), threading.Event()
        self.addCleanup(resume.set)

        def held():
            inside.set()
            resume.wait(3)

        audio.transport.tune_for_audio = held
        audio.send(identification(client_type=3))
        self.assertTrue(inside.wait(3))
        screen.send(START)
        record = self.record(screen.session)
        resume.set()
        self.assertEqual(audio.read_to_end(), [])
        wait_until(audio.session.done.is_set, what="the audio connection to close")
        self.assertEqual(self.running(), [record])
        self.assertEqual(self.sound.default, record.name)
        screen.send(STOP)
        self.stopped(screen.session, record)


class TailscaleSection(AudioMixin, TailscaleCase):
    def setUp(self):
        super().setUp()
        self.fake_sound()

    def test_audio_off(self):
        self.gate.remember_node(NODE, "pixel", True)
        v = self.connect(tailscale_section={"audio": "off"})
        wait_until(lambda: self.gate.screens, what="screen session")
        v.session.caps = BOTH
        v.session.handle(sd.T_AUDIO, *split(START), start=v.session.input_from)
        wait_until(lambda: v.session.display_audio.thread, what="the answer")
        self.assertEqual(self.sound.records, [])


if __name__ == "__main__":
    unittest.main()
