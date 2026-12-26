"""The H.264 frame size control: RateControl, and how a session drives it."""

import collections
import io
import struct
import unittest
from unittest import mock

from helpers import (Case, FakeCapturer, FakeTransport, identification, make_args, sd,
                     wait_until)

REAL_CAPTURER = sd.Capturer

KIB = 1024
IDR = b"\0\0\0\1\x67" + bytes(20)    # SPS first
DELTA = b"\0\0\0\1\x41" + bytes(20)  # non-IDR slice


class Link:
    """Feeds a RateControl with acknowledgements at a clock of its own."""

    def __init__(self, rate=None, codec="h264", setting="auto", fps=60):
        self.rate = rate or sd.RateControl(True)
        self.stream_kind = codec, setting, fps
        self.level = self.rate.select(*self.stream_kind)
        self.now = 1000.0
        self.changes = []  # (time, level)

    def ack(self, rtt, size, idr):
        level = self.rate.ack(self.now, rtt, size, idr)
        if level is not None:
            self.changes.append((self.now, level))

    def run(self, seconds, rtt, size, idr=False, every=0.05):
        """Acknowledgements as given, whatever the level is."""
        end = self.now + seconds - every / 2
        while self.now < end:
            self.now += every
            self.ack(rtt, size, idr)

    def idle_link(self, seconds=1):
        self.run(seconds, 0.02, 2 * KIB)

    def stream(self, seconds, capacity, content, base=0.02):
        """A moving picture over a link of capacity bytes/s: frames of content bytes, cut
        to the level's budget, with 3 of them in flight."""
        fps = self.stream_kind[2]
        flight = collections.deque()  # (time of the ack, time sent, size, IDR)
        end, free, due = self.now + seconds, self.now, self.now
        while True:
            send = max(self.now, due) if len(flight) < 3 else float("inf")
            ack = flight[0][0] if flight else float("inf")
            if min(send, ack) > end:
                self.now = end
                return
            self.now = min(send, ack)
            if send <= ack:
                level = self.rate.select(*self.stream_kind)
                size = min(content, sd.LEVEL_KIB[level] * KIB) if level else content
                free = max(free, send) + size / capacity
                flight.append((free + base, send, size, level != self.level))
                self.level, due = level, send + 1 / fps
            else:
                _, sent, size, idr = flight.popleft()
                self.ack(ack - sent, size, idr)
                due = max(due, ack + 0.002)  # capturing and encoding the next one


class Control(unittest.TestCase):
    def test_a_network_stream_starts_at_level_1(self):
        self.assertEqual(sd.RateControl(True).select("h264", "auto", 60), 1)

    def test_no_limit_without_a_network_for_jpeg_or_when_off(self):
        for network, codec, setting in ((False, "h264", "auto"), (True, "jpeg", "auto"),
                                        (True, "h264", "off")):
            with self.subTest(network=network, codec=codec, setting=setting):
                link = Link(sd.RateControl(network), codec, setting)
                link.idle_link()
                link.run(3, 0.4, 300 * KIB)
                self.assertEqual(link.changes, [])
                self.assertEqual(link.rate.select(codec, setting, 60), 0)

    def test_congestion_jumps_to_the_level_the_throughput_carries(self):
        # Wi-Fi at 30 Mbit/s carries 61 KiB a frame at 60 fps: the 50 KiB level, at once.
        link = Link()
        link.idle_link()
        link.stream(20, 3.75e6, 425 * KIB)
        self.assertEqual(link.changes[0][1], 4)
        self.assertLess(link.changes[0][0] - 1001, 0.5)
        # From there it only probes upwards and comes back.
        self.assertLessEqual({level for _, level in link.changes}, {3, 4})

    def test_a_slower_link_gets_a_tighter_level(self):
        link = Link()
        link.idle_link()
        link.stream(8, 1.0e6, 425 * KIB)  # 16 KiB a frame: the tightest
        self.assertEqual(link.rate.level, 6)

    def test_a_fast_link_is_left_alone(self):
        link = Link()
        link.idle_link()
        link.stream(10, 40e6, 425 * KIB, base=0.005)
        self.assertEqual(link.changes, [])

    def test_a_lower_frame_rate_allows_larger_frames(self):
        link = Link(fps=30)  # 26 Mbit/s carry 104 KiB a frame: the 80 KiB level
        link.idle_link()
        link.stream(1, 3.2e6, 425 * KIB)
        self.assertEqual([level for _, level in link.changes], [3])

    def test_at_least_one_level_and_never_past_the_last(self):
        link = Link()
        link.idle_link()
        for _ in range(12):
            link.run(2, 0.2, 500 * KIB, every=0.005)  # fast, yet queueing
            link.idle_link(0.1)
        levels = [level for _, level in link.changes]
        self.assertEqual(levels[:2], [2, 3])
        self.assertEqual(levels[-1], 6)
        self.assertEqual(levels, sorted(set(levels)))

    def test_small_frames_do_not_tighten(self):
        link = Link()
        link.idle_link()
        link.run(5, 0.4, 20 * KIB)  # Wi-Fi jitter: smaller frames would not help
        self.assertEqual(link.changes, [])

    def test_a_delay_of_60_ms_is_tolerated(self):
        link = Link()
        link.idle_link()
        link.run(5, 0.075, 200 * KIB)
        self.assertEqual(link.changes, [])

    def test_idr_frames_alone_are_no_evidence(self):
        link = Link()
        link.idle_link()
        link.run(5, 0.4, 400 * KIB, idr=True)
        self.assertEqual(link.changes, [])

    def test_one_slow_frame_is_no_evidence(self):
        link = Link()
        link.idle_link()
        link.run(0.05, 0.4, 200 * KIB)
        link.idle_link()
        self.assertEqual(link.changes, [])

    def test_few_frames_a_second_are_still_judged(self):
        link = Link()
        link.idle_link()
        link.run(3, 0.4, 400 * KIB, every=0.3)
        self.assertGreater(link.rate.level, 1)

    def test_changes_are_at_least_2_s_apart(self):
        link = Link()
        link.idle_link()
        link.run(9, 0.4, 500 * KIB, every=0.005)
        times = [t for t, _ in link.changes]
        self.assertGreater(len(times), 2)
        self.assertGreaterEqual(min(b - a for a, b in zip(times, times[1:])), 2.0)

    def congested(self):
        link = Link()
        link.idle_link()
        link.stream(1, 3.75e6, 425 * KIB)
        self.assertEqual(link.rate.level, 4)
        return link

    def test_eases_one_level_after_10_quiet_seconds(self):
        link = self.congested()
        del link.changes[:]
        link.run(8, 0.02, 30 * KIB)
        self.assertEqual(link.changes, [])
        link.run(3, 0.02, 30 * KIB)
        self.assertEqual([level for _, level in link.changes], [3])
        link.run(40, 0.02, 30 * KIB)
        self.assertEqual([level for _, level in link.changes], [3, 2, 1])  # and no further

    def fail_a_raise(self, link):
        """Wait for the next step up, then congest the link at once."""
        level, start = link.rate.level, link.now
        while link.rate.level == level:
            link.run(0.1, 0.02, 30 * KIB)
            self.assertLess(link.now - start, 200)
        link.run(2.5, 0.4, 100 * KIB)
        self.assertGreaterEqual(link.rate.level, level)

    def test_a_failed_raise_doubles_the_wait_up_to_2_minutes(self):
        link = self.congested()
        self.fail_a_raise(link)
        for wait in (20, 40, 80, 120, 120):
            self.fail_a_raise(link)
            self.assertEqual(link.rate.raise_after, min(2 * wait, 120))

    def test_a_raise_that_held_resets_the_wait(self):
        link = self.congested()
        self.fail_a_raise(link)
        self.assertEqual(link.rate.raise_after, 20)
        link.run(30, 0.02, 30 * KIB)
        link.run(2.5, 0.4, 200 * KIB)  # long after the step up
        self.assertEqual(link.rate.raise_after, 10)

    def test_reset_forgets_the_measurements_but_not_the_level(self):
        link = self.congested()
        link.rate.reset()
        self.assertEqual((link.rate.level, len(link.rate.samples)), (4, 0))
        del link.changes[:]
        link.now += 60  # the pause is not quiet time of the link
        link.run(9, 0.02, 30 * KIB)
        self.assertEqual(link.changes, [])


class IdrDetection(unittest.TestCase):
    def test_access_units(self):
        self.assertTrue(sd.h264_is_idr(IDR))
        self.assertTrue(sd.h264_is_idr(b"\0\0\1\x65\x88"))
        self.assertFalse(sd.h264_is_idr(DELTA))
        for data in (b"", b"frame", b"\0\0\1"):
            self.assertFalse(sd.h264_is_idr(data))


class Commands(unittest.TestCase):
    def test_the_level_goes_to_sdcap_before_the_next_request_only_when_it_changes(self):
        frame = struct.pack("<8I", sd.SDCF_MAGIC, 1, 2, 2, 0, 0, 2, 2) + b"x"
        proc = mock.Mock(stdin=io.BytesIO(), stdout=io.BytesIO(frame * 5))
        with mock.patch.object(sd.subprocess, "Popen", return_value=proc):
            capturer = REAL_CAPTURER("OUT", 70, 2, "h264")
        capturer.grab(True)
        for level in (3, 3, 0):
            capturer.set_level(level)
            capturer.grab(False)
        capturer.set_level(1)
        capturer.grab(True)
        self.assertEqual(proc.stdin.getvalue(), b"F3DD0D1F")


class Endless(FakeCapturer):
    """An H.264 screen that always has another frame."""

    def grab(self, full):
        return (IDR if full else DELTA), self.width, self.height, 0, 0, self.width, self.height


class Sessions(Case):
    def start(self, ip="192.0.2.1", preferred=4, **args):
        self.patch("Capturer", Endless)
        transport = FakeTransport(ip)
        session = self.session(transport, approval="off", **args)
        msg = identification(preferred=preferred)
        session.handle(sd.T_IDENTIFICATION, msg[:sd.HEADER_SIZE], msg[sd.HEADER_SIZE:])
        wait_until(lambda: transport.frames, what="frame")
        return session

    def capturer(self):
        return FakeCapturer.instances[-1]

    def test_who_is_limited(self):
        for ip, preferred, args, level in (("192.0.2.1", 4, {}, 1),
                                           ("127.0.0.1", 4, {}, 0),
                                           ("192.0.2.1", 3, {}, 0),
                                           ("192.0.2.1", 4, {"bitrate": "off"}, 0)):
            with self.subTest(ip=ip, preferred=preferred, **args):
                session = self.start(ip, preferred, **args)
                self.assertEqual(self.capturer().level, level)
                session.close()

    def test_usb_is_not_limited(self):
        transport = FakeTransport(trusted=True)
        del transport.ip
        self.assertFalse(self.session(transport).rate.network)
        self.assertFalse(self.session(FakeTransport(trusted=True)).rate.network)

    def test_sent_frames_are_recorded_and_fed_back(self):
        session = self.start()
        wait_until(lambda: len(session.sent_frames) == 3, what="full window")
        self.assertEqual(list(session.sent_frames),
                         [(len(IDR), True), (len(DELTA), False), (len(DELTA), False)])
        session.on_ack()
        self.assertEqual([s[2:4] for s in session.rate.samples], [(len(IDR), True)])

    def test_a_change_is_logged_and_reaches_the_capturer(self):
        session = self.start()
        with mock.patch.object(session.rate, "ack", side_effect=self.tighten(session, 4)):
            with self.assertLogs("sidedisplay", "INFO") as logs:
                session.on_ack()
        self.assertIn("limited to 50 KiB (level 4)", "\n".join(logs.output))
        wait_until(lambda: self.capturer().level == 4, what="level")

    def tighten(self, session, level):
        def ack(*_):
            session.rate.level = level
            return level
        return ack

    def test_a_new_capturer_keeps_the_level(self):
        session = self.start()
        with session.flow:
            session.rate.level = 3
        first = self.capturer()
        session.offer = (1024, 768, *session.offer[2:])
        session.configure(session.stream_settings())
        wait_until(lambda: self.capturer() is not first and self.capturer().level == 3,
                   what="new capturer at level 3")

    def test_pause_resets_the_measurements_but_not_the_level(self):
        session = self.start()
        session.on_ack()
        with session.flow:
            session.rate.level = 3
        self.assertTrue(session.rate.samples)
        session.on_viewer_state(sd.T_EVT_DISPLAY_SETTINGS, sd.STREAM_PAUSE)
        session.on_viewer_state(sd.T_EVT_DISPLAY_SETTINGS, sd.STREAM_PLAY)
        self.assertEqual((len(session.rate.samples), session.rate.level), (0, 3))
        self.assertEqual(len(session.sent_frames), len(session.sent_times))


class Option(unittest.TestCase):
    def test_default_and_choices(self):
        self.assertEqual(sd.parse_args([]).bitrate, "auto")
        self.assertEqual(sd.parse_args(["--bitrate", "off"]).bitrate, "off")

    def test_sections_may_set_it_and_the_command_line_wins(self):
        for explicit, expected in ((False, "off"), (True, "auto")):
            args = make_args(explicit=frozenset({"bitrate"} if explicit else ()),
                             devices={"Tab": {"bitrate": "off"}},
                             tailscale_section={"bitrate": "off"})
            self.assertEqual(sd.session_args(args, "Tab").bitrate, expected)
            self.assertEqual(sd.tailscale_args(args).bitrate, expected)
        self.assertIn("bitrate", sd.DEVICE_SETTINGS & sd.TAILSCALE_SETTINGS)


if __name__ == "__main__":
    unittest.main()
