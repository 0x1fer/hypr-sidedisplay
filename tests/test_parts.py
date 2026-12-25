"""JPEG frames split into parts: sdcap's answers, the messages to the viewer, one ack."""

import contextlib
import io
import struct
import threading
import unittest

from helpers import (Case, FakeCapturer, FakeTransport, ViewerRule, identification, message, sd,
                     stream_state, wait_until)

REAL_CAPTURER = sd.Capturer
MORE, LAST = sd.SDCM_MAGIC, sd.SDCF_MAGIC
# Three parts before the last one, then the last: (data, x, y, w, h) each.
EARLIER = [(b"one", 0, 0, 800, 144), (b"two", 0, 144, 800, 160), (b"three", 0, 304, 800, 144)]
FINAL = (b"four", 0, 448, 800, 152)
SPLIT = (FINAL[0], 800, 600, *FINAL[1:], *EARLIER)   # what grab() returns for them
RECTS = [(1, 0, 0, 800, 144), (1, 0, 144, 800, 304), (1, 0, 304, 800, 448),
         (1, 0, 448, 800, 600)]
PAYLOADS = [b"one", b"two", b"three", b"four"]


def answer(magic, data, x=0, y=0, w=800, h=64):
    return struct.pack("<8I", magic, len(data), 800, 600, x, y, w, h) + data


class FakeSdcap:
    """Stands in for the sdcap process (subprocess.Popen)."""
    output = b""
    instances = []

    def __init__(self, argv, **kwargs):
        self.argv = argv
        self.stdin, self.stdout = io.BytesIO(), io.BytesIO(type(self).output)
        FakeSdcap.instances.append(self)


class SplitScreen(FakeCapturer):
    """A screen that changes all the time and is large enough to be split."""

    def grab(self, full):
        if self.released.is_set():
            raise EOFError("capturer closed")
        return SPLIT


class Helper(Case):
    def capturer(self, output=b"", codec="jpeg", **kwargs):
        FakeSdcap.instances = []
        self.patch_popen(type("Sdcap", (FakeSdcap,), {"output": output}))
        return REAL_CAPTURER("HEADLESS-1", 70, 2, codec, **kwargs)

    def test_only_jpeg_is_asked_for_parts(self):
        for codec, kwargs, extra in (("jpeg", {}, ["4"]), ("jpeg", {"parts": 1}, ["1"]),
                                     ("h264", {}, [])):
            with self.subTest(codec=codec, **kwargs):
                self.capturer(codec=codec, **kwargs)
                self.assertEqual(FakeSdcap.instances[0].argv,
                                 [sd.SDCAP, "HEADLESS-1", "70", "2", codec, *extra])

    def test_the_parts_of_a_frame_are_read_in_order(self):
        output = b"".join(answer(MORE, *part) for part in EARLIER) + answer(LAST, *FINAL)
        cap = self.capturer(output + answer(LAST, b"next"))
        self.assertEqual(cap.grab(True), SPLIT)
        self.assertEqual(cap.grab(False), (b"next", 800, 600, 0, 0, 800, 64))

    def test_a_helper_without_parts_is_understood(self):
        cap = self.capturer(answer(LAST, b"whole", h=600) + answer(LAST, b""))
        self.assertEqual(cap.grab(True), (b"whole", 800, 600, 0, 0, 800, 600))
        self.assertEqual(cap.grab(False)[0], b"")       # a failed capture

    def check_error(self, output, message):
        with self.assertRaisesRegex(EOFError, message):
            self.capturer(output).grab(True)

    def test_more_than_four_parts(self):
        more = answer(MORE, b"x")
        self.check_error(more * 4 + answer(LAST, b"x"), "sdcap protocol error")
        self.check_error(more * 100, "sdcap protocol error")

    def test_two_or_three_parts(self):
        for count in (2, 3):
            with self.subTest(parts=count):
                self.check_error(answer(MORE, b"x") * (count - 1) + answer(LAST, b"x"),
                                 "sdcap protocol error")

    def test_empty_parts_and_unknown_answers(self):
        more = answer(MORE, b"x")
        for output in (answer(MORE, b"") + answer(LAST, b"x"), more + answer(LAST, b""),
                       more + answer(0x12345678, b"x")):
            with self.subTest(output=output[:4]):
                self.check_error(output, "sdcap protocol error")

    def test_a_cut_off_frame(self):
        first, second = answer(MORE, b"first"), answer(LAST, b"second")
        for cut in (0, 1, 31, 32, len(second) - 1):
            with self.subTest(cut=cut):
                self.check_error(first * 3 + second[:cut], "sdcap exited")
        self.check_error(first[:-1], "sdcap exited")


class Sending(Case):
    def send_split(self, session, generation=None, full=True):
        jpeg, ow, oh, x, y, w, h, *earlier = SPLIT
        return session.send_frame(jpeg, ow, oh, x, y, w, h, sd.COMPRESSION_MJPEG, 70, 2,
                                  session.generation if generation is None else generation,
                                  full, earlier)

    def test_flags_rectangles_and_one_record_per_frame(self):
        transport = FakeTransport(trusted=True)
        session = self.session(transport)
        self.assertTrue(self.send_split(session))
        self.assertEqual(transport.rects, RECTS)
        self.assertEqual(transport.frames, PAYLOADS)
        self.assertEqual(len(session.sent_times), 1)
        session.on_ack()
        self.assertEqual((len(session.sent_times), len(session.rtts)), (0, 1))

    def test_every_frame_is_drawn_whole_and_acknowledged_once(self):
        transport = FakeTransport(trusted=True)
        session = self.session(transport)
        rule, acks = ViewerRule(), 0
        frames = [True, False, True, True, False, False, True] * 4     # split or not
        for split in frames:
            start = len(transport.frames)
            if split:
                self.assertTrue(self.send_split(session))
            else:
                self.assertTrue(session.send_frame(b"whole", 800, 600, 0, 0, 800, 600,
                                                   sd.COMPRESSION_MJPEG, 70, 2,
                                                   session.generation, True))
            flags = [rect[0] for rect in transport.rects[start:]]
            drawn = [d for d in map(rule.take, flags, transport.frames[start:]) if d]
            # One draw, on the last message of the frame, with all of it and nothing else.
            self.assertEqual((drawn, rule.pending), ([PAYLOADS if split else [b"whole"]], []))
            acks += len(drawn)
        self.assertEqual(acks, len(frames))

    def test_a_frame_without_parts_is_a_single_last_one(self):
        transport = FakeTransport(trusted=True)
        session = self.session(transport)
        self.assertTrue(session.send_frame(b"whole", 800, 600, 0, 0, 800, 600,
                                           sd.COMPRESSION_MJPEG, 70, 2, session.generation, True))
        self.assertEqual(transport.rects, [(0, 0, 0, 800, 600)])

    def test_nothing_of_a_stale_frame_is_sent(self):
        transport = FakeTransport(trusted=True)
        session = self.session(transport)
        self.assertFalse(self.send_split(session, generation=session.generation - 1))
        session.playing.clear()
        self.assertFalse(self.send_split(session))
        self.assertEqual((transport.sent, len(session.sent_times)), ([], 0))

    def test_a_started_frame_is_completed(self):
        session = None

        class Pausing(FakeTransport):
            def send(self, header, payload=b""):
                super().send(header, payload)
                session.playing.clear()
                session.generation += 1

        transport = Pausing(trusted=True)
        session = self.session(transport)
        self.assertTrue(self.send_split(session))
        self.assertEqual(transport.rects, RECTS)

    def test_no_other_message_gets_between_the_parts(self):
        others = []
        session = None

        class Contended(FakeTransport):
            def send(self, header, payload=b""):
                super().send(header, payload)
                if payload == b"one":
                    for target in (session.send_ping, lambda: session.send_visibility(True)):
                        thread = threading.Thread(target=target, daemon=True)
                        thread.start()
                        thread.join(0.05)      # it has to wait for the whole frame
                        others.append(thread)

        transport = Contended(trusted=True)
        session = self.session(transport)
        self.send_split(session)
        for thread in others:
            thread.join(3)
        self.assertEqual(transport.sent[:4], [sd.T_FRAMEBUFFER] * 4)
        self.assertCountEqual(transport.sent[4:], [sd.T_PING, sd.T_VISIBILITY])


class Streaming(Case):
    def test_the_viewer_acknowledges_each_split_frame_once(self):
        self.patch("Capturer", SplitScreen)
        self.patch("ACK_TIMEOUT", 30.0)
        self.patch("PING_INTERVAL", 0.001)      # pings compete with the frames all the time
        v = self.viewer(trusted=True, window=1)
        v.send(identification())
        for _ in range(20):                     # each needs the ack of the one before
            parts = v.read_frame()
            self.assertEqual([(flag, *rect) for flag, rect, _ in parts], RECTS)
            self.assertEqual([payload for _, _, payload in parts], PAYLOADS)

    def test_a_window_of_one_holds_one_whole_frame(self):
        self.patch("Capturer", SplitScreen)
        self.patch("ACK_TIMEOUT", 30.0)
        transport = FakeTransport(trusted=True)
        session = self.session(transport, window=1)
        session.handle(sd.T_IDENTIFICATION, *self.split(identification()))
        wait_until(lambda: len(transport.frames) == 4, what="first frame")
        self.assertFalse(session.stop.wait(0.2))
        self.assertEqual((len(transport.frames), len(session.sent_times)), (4, 1))
        session.on_ack()
        wait_until(lambda: len(transport.frames) == 8, what="second frame")

    @staticmethod
    def split(data):
        return data[:sd.HEADER_SIZE], data[sd.HEADER_SIZE:]

    def test_the_option_reaches_the_capturer(self):
        for parts in (1, 4):
            with self.subTest(parts=parts):
                FakeCapturer.instances = []
                v = self.viewer(trusted=True, jpeg_parts=parts)
                v.send(identification())
                v.read_until(sd.T_FRAMEBUFFER)
                self.assertEqual(FakeCapturer.instances[0].parts, parts)
                v.finish()


def deliver(session, data):
    """Hand a message from the viewer to the session, as its receive loop does."""
    header = data[:sd.HEADER_SIZE]
    session.handle(struct.unpack_from("<i", header)[0], header, data[sd.HEADER_SIZE:])


class Failing(FakeTransport):
    """Fails in the middle of a message while others wait to send. Like the real transports
    it sends nothing after shutdown()."""

    def __init__(self, fails):
        super().__init__(trusted=True)
        self.fails, self.session, self.waiting = fails, None, []

    def send(self, header, payload=b""):
        if self.was_shut_down.is_set():
            raise ConnectionError("shut down")
        if not self.waiting and self.fails(payload):
            for target in (self.session.send_ping, lambda: self.session.send_visibility(True),
                           self.session.send_disconnect):
                def attempt(target=target):
                    with contextlib.suppress(OSError):
                        target()
                thread = threading.Thread(target=attempt, daemon=True)
                self.waiting.append(thread)
                thread.start()
                thread.join(0.05)      # it has to wait for the lock
            raise ConnectionError("write timed out")
        super().send(header, payload)


class FailedSend(Case):
    def check(self, fails, send, sent):
        transport = Failing(fails)
        session = transport.session = self.session(transport)
        with self.assertLogs("sidedisplay", "WARNING"), self.assertRaises(ConnectionError):
            send(session)
        for thread in transport.waiting:
            thread.join(3)
        self.assertTrue(transport.was_shut_down.is_set())
        self.assertEqual((len(transport.waiting), transport.sent), (3, sent))
        self.assertFalse(session.sending)

    def test_nothing_is_written_behind_half_a_frame(self):
        def send(session):
            jpeg, ow, oh, x, y, w, h, *earlier = SPLIT
            session.send_frame(jpeg, ow, oh, x, y, w, h, sd.COMPRESSION_MJPEG, 70, 2,
                               session.generation, True, earlier)

        self.check(lambda payload: payload == b"two", send, [sd.T_FRAMEBUFFER])

    def test_nothing_is_written_behind_half_a_message(self):
        self.check(lambda payload: True, lambda session: session.send_ping(), [])

    def test_a_failed_farewell_ends_the_connection(self):
        class Full(FakeTransport):
            def send(self, header, payload=b""):
                raise BlockingIOError("send buffer full")

        transport = Full(trusted=True)
        self.session(transport).send_disconnect()
        self.assertTrue(transport.was_shut_down.is_set())


class Held(FakeTransport):
    """Stays in the middle of the first frame until told to go on."""

    def __init__(self):
        super().__init__(trusted=True)
        self.inside, self.resume = threading.Event(), threading.Event()

    def send(self, header, payload=b""):
        super().send(header, payload)
        if payload == b"one" and not self.inside.is_set():
            self.inside.set()
            self.resume.wait(3)


class AckOfAFrameBeingSent(Case):
    def held(self, ack_timeout=30.0):
        self.patch("Capturer", SplitScreen)
        self.patch("ACK_TIMEOUT", ack_timeout)
        transport = Held()
        session = self.session(transport, window=1)
        self.addCleanup(transport.resume.set)
        deliver(session, identification())
        self.assertTrue(transport.inside.wait(3))
        return session, transport

    def pause_play(self, session):
        deliver(session, stream_state(sd.STREAM_PAUSE))
        deliver(session, stream_state(sd.STREAM_PLAY))

    def check_one_at_a_time(self, session, transport):
        transport.resume.set()
        for frames in (1, 2):
            wait_until(lambda: len(transport.frames) >= 4 * frames, what="frame")
            self.assertFalse(session.stop.wait(0.2))    # the next one needs this one's ack
            self.assertEqual((len(transport.frames), len(session.sent_times)), (4 * frames, 1))
            if frames == 1:
                deliver(session, message(sd.T_FRAMEBUFFER_ACK))

    def test_pause_and_play_during_a_frame_keep_its_record(self):
        session, transport = self.held()
        self.pause_play(session)
        self.check_one_at_a_time(session, transport)
        self.pause_play(session)       # between frames the record is dropped, as before
        wait_until(lambda: len(transport.frames) == 12, what="frame after play")

    def test_new_settings_during_a_frame_keep_its_record(self):
        session, transport = self.held()
        deliver(session, identification(quality=30))
        self.check_one_at_a_time(session, transport)

    def test_an_ack_timeout_during_a_frame_keeps_its_record(self):
        session, transport = self.held(ack_timeout=0.05)
        wait_until(lambda: session.ack_lost, what="ack timeout")
        self.assertEqual(len(session.sent_times), 1)
        deliver(session, message(sd.T_FRAMEBUFFER_ACK))
        self.assertEqual((session.ack_lost, len(session.sent_times)), (False, 0))

    def test_a_kept_record_that_is_never_acknowledged_is_recovered_from(self):
        session, transport = self.held(ack_timeout=0.2)
        self.pause_play(session)
        transport.resume.set()
        wait_until(lambda: len(transport.frames) >= 8, what="probe")
        self.assertTrue(session.ack_lost)


class EvenSize(Case):
    """The viewer shears JPEGs of odd width, and sdcap cannot widen a full frame."""

    def sizes(self):
        return [mode[:2] for mode in self.hypr.modes.values()]

    def test_the_monitor_gets_even_sizes_when_created_and_changed(self):
        session = self.session(FakeTransport(trusted=True))
        for asked, made in (((801, 601), (800, 600)), ((1023, 768), (1022, 768)),
                            ((8192, 8191), (8192, 8190)), ((1, 3), (2, 2))):
            with self.subTest(asked=asked):
                deliver(session, identification(width=asked[0], height=asked[1]))
                self.assertEqual(self.sizes(), [made])
        self.assertEqual(self.hypr.count("output", "create"), 1)

    def test_the_smallest_size_does_not_become_zero(self):
        deliver(self.session(FakeTransport(trusted=True)), identification(width=1, height=1))
        self.assertEqual(self.sizes(), [(2, 2)])


class Option(unittest.TestCase):
    def test_bounds(self):
        self.assertEqual(sd.parse_args([]).jpeg_parts, 4)
        for value in (1, 4):
            self.assertEqual(sd.parse_args(["--jpeg-parts", str(value)]).jpeg_parts, value)
        for value in ("0", "2", "3", "5", "-1", "two"):
            with self.subTest(value=value), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    sd.parse_args(["--jpeg-parts", value])


if __name__ == "__main__":
    unittest.main()
