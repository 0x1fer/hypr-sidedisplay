"""Capture after a rotation, and VISIBILITY after a change of settings."""

import re
import threading
import time
import unittest

from helpers import (Case, FakeCapturer, FakeTransport, identification, message, rotation, sd,
                     stream_state, wait_until)

LANDSCAPE, PORTRAIT = (800, 600), (600, 800)


def deliver(session, data):
    hdr, payload = data[:sd.HEADER_SIZE], data[sd.HEADER_SIZE:]
    session.handle(sd.struct.unpack_from("<i", hdr)[0], hdr, payload)


class Base(Case):
    def setUp(self):
        super().setUp()
        self.patch("ACK_TIMEOUT", 30.0)     # nothing is acknowledged here

    def streaming(self, transport=None, window=100, **ident):
        transport = transport or FakeTransport(trusted=True)
        session = self.session(transport, window=window)
        deliver(session, identification(**ident))
        self.settled(0)
        return session, transport

    def settled(self, index):
        """Wait until that capturer has sent its frame and waits for damage."""
        wait_until(lambda: len(FakeCapturer.instances) > index, what="capturer")
        self.assertTrue(FakeCapturer.instances[index].waiting_for_damage.wait(3))


class Rotation(Base):
    def applied(self):
        """(mode, transform) of every monitor configuration sent to Hyprland."""
        found = (re.search(r'mode = "([^"]*)".*transform = (\d)', c[1])
                 for c in self.hypr.calls if c[0] == "eval")
        return [(m[1], int(m[2])) for m in found if m]

    def test_every_rotation_also_changes_the_refresh_rate(self):
        session, transport = self.streaming()
        for index, value in enumerate((2, 3, 4, 1), 1):
            deliver(session, rotation(value))
            self.settled(index)
        self.assertEqual(self.applied(), [("800x600@60", 0), ("800x600@61", 1), ("800x600@60", 2),
                                          ("800x600@61", 3), ("800x600@60", 0)])
        self.assertEqual(transport.sizes, [LANDSCAPE, PORTRAIT, LANDSCAPE, PORTRAIT, LANDSCAPE])
        self.assertEqual((session.stream_params[4], session.monitor.fps), (60, 60))

    def test_no_settings_change_brings_a_new_transform_with_the_old_mode(self):
        session, transport = self.streaming()
        deliver(session, rotation(2))
        self.settled(1)
        deliver(session, identification(quality=30))
        self.settled(2)
        deliver(session, identification(width=1024))
        self.settled(3)
        deliver(session, rotation(1))
        self.settled(4)
        applied = self.applied()
        for (mode, transform), (new_mode, new_transform) in zip(applied, applied[1:]):
            if new_transform != transform:
                self.assertNotEqual(new_mode, mode)
        self.assertEqual(transport.sizes[-3:], [PORTRAIT, (600, 1024), (1024, 600)])

    def held_first_grab(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        class Held(FakeCapturer):
            def grab(self, full):
                if not entered.is_set():
                    entered.set()
                    release.wait(3)
                    return b"old", self.width, self.height, 0, 0, self.width, self.height
                return super().grab(full)

        self.patch("Capturer", Held)
        return entered, release

    def test_the_capturer_is_replaced_even_during_a_full_grab(self):
        entered, release = self.held_first_grab()
        transport = FakeTransport(trusted=True)
        session = self.session(transport)
        deliver(session, identification())
        self.assertTrue(entered.wait(3))
        deliver(session, rotation(2))
        release.set()
        self.settled(1)
        self.assertTrue(FakeCapturer.instances[0].closed)
        self.assertEqual((transport.frames, transport.sizes), ([b"frame"], [PORTRAIT]))

    def test_a_frame_from_before_is_not_sent_while_hyprland_applies_the_rotation(self):
        entered, release = self.held_first_grab()
        transport = FakeTransport(trusted=True)
        session = self.session(transport)
        deliver(session, identification())
        self.assertTrue(entered.wait(3))
        self.hypr.gate = threading.Event()
        self.hypr.in_eval.clear()
        rotating = threading.Thread(target=deliver, args=(session, rotation(3)), daemon=True)
        rotating.start()
        self.assertTrue(self.hypr.in_eval.wait(3))
        release.set()
        time.sleep(0.1)
        sent_meanwhile = list(transport.frames)
        self.hypr.gate.set()
        rotating.join(3)
        self.assertEqual(sent_meanwhile, [])
        wait_until(lambda: transport.frames, what="frame")
        self.assertEqual(transport.frames, [b"frame"])

    def late_hyprland(self):
        """The next `late` capturers still see the previous orientation."""
        class Late(FakeCapturer):
            late = 0

            def __init__(self, *args):
                super().__init__(*args)
                if Late.late:
                    Late.late -= 1
                    self.width, self.height = self.height, self.width

        self.patch("Capturer", Late)
        return Late

    def test_frames_of_the_wrong_orientation_are_retried_and_are_no_failures(self):
        self.patch("SHAPE_RETRY_DELAY", 0.01)
        late = self.late_hyprland()
        for preferred, codec in ((3, "jpeg"), (4, "h264")):
            with self.subTest(codec):
                FakeCapturer.instances = []
                session, transport = self.streaming(preferred=preferred)
                late.late = 5               # more than MAX_RESTARTS
                with self.assertNoLogs("sidedisplay", "WARNING"):
                    deliver(session, rotation(2))
                    self.settled(6)
                self.assertEqual(transport.sizes, [LANDSCAPE, PORTRAIT])
                self.assertEqual([c.codec for c in FakeCapturer.instances], [codec] * 7)
                self.assertTrue(all(c.closed for c in FakeCapturer.instances[:-1]))
                session.close()

    def test_after_ten_retries_the_frame_is_accepted_with_one_warning(self):
        self.patch("SHAPE_RETRY_DELAY", 0.01)
        late = self.late_hyprland()
        session, transport = self.streaming()
        late.late = 100
        with self.assertLogs("sidedisplay", "WARNING") as logs:
            deliver(session, rotation(2))
            self.settled(11)
            deliver(session, stream_state(sd.STREAM_PAUSE))
            deliver(session, stream_state(sd.STREAM_PLAY))
            wait_until(lambda: len(transport.frames) == 3, what="frame after play")
        self.assertEqual(len(logs.records), 1)
        # The first one, one and ten retries after the rotation, and one for play: no retries.
        self.assertEqual(len(FakeCapturer.instances), 13)
        self.assertEqual(transport.sizes, [LANDSCAPE] * 3)

    def test_a_square_screen_is_not_checked(self):
        class Tall(FakeCapturer):
            def __init__(self, *args):
                super().__init__(*args)
                self.width, self.height = PORTRAIT

        self.patch("Capturer", Tall)
        _, transport = self.streaming(width=800, height=800)
        self.assertEqual((transport.sizes, len(FakeCapturer.instances)), ([PORTRAIT], 1))

    def test_close_does_not_wait_for_a_retry(self):
        self.patch("SHAPE_RETRY_DELAY", 30.0)
        late = self.late_hyprland()
        session, _ = self.streaming()
        late.late = 100
        deliver(session, rotation(2))
        wait_until(lambda: len(FakeCapturer.instances) == 2, what="capturer")
        time.sleep(0.05)
        start = time.monotonic()
        session.close()
        self.assertLess(time.monotonic() - start, 1.0)
        self.assertFalse(any(t.is_alive() for t in session.threads))


class KilledCapturer(Base):
    """A capturer killed while no frame is due is reaped then, by the stream thread."""

    def check(self, window, pause):
        closers = []

        class Watched(FakeCapturer):
            def close(self):
                closers.append(threading.current_thread())
                super().close()

        self.patch("Capturer", Watched)
        session = self.session(FakeTransport(trusted=True), window=window)
        transport = session.transport
        deliver(session, identification())
        if window > 1:
            self.settled(0)
        else:
            wait_until(lambda: transport.frames, what="frame")
            time.sleep(0.05)                            # the window is full now
        if pause:
            deliver(session, stream_state(sd.STREAM_PAUSE))
        deliver(session, rotation(2))
        first = FakeCapturer.instances[0]
        wait_until(lambda: first.closed, timeout=1.0, what="the killed capturer to be reaped")
        time.sleep(0.15)
        self.assertEqual(closers, [session.threads[0]])
        self.assertEqual((len(FakeCapturer.instances), len(transport.frames)), (1, 1))
        if pause:
            deliver(session, stream_state(sd.STREAM_PLAY))
        else:
            deliver(session, message(sd.T_FRAMEBUFFER_ACK))
        wait_until(lambda: len(transport.frames) == 2, what="frame of the new capturer")
        self.assertEqual(transport.sizes, [LANDSCAPE, PORTRAIT])

    def test_full_window_and_pause(self):
        self.check(window=1, pause=True)

    def test_full_window(self):
        self.check(window=1, pause=False)

    def test_pause(self):
        self.check(window=100, pause=True)


class Recording(FakeTransport):
    """Notes who sends VISIBILITY, and can hold such a send."""
    trusted = True

    def __init__(self):
        super().__init__()
        self.senders = []
        self.hold = False
        self.holding, self.release = threading.Event(), threading.Event()

    def send(self, header, payload=b""):
        if sd.struct.unpack_from("<i", header)[0] == sd.T_VISIBILITY:
            self.senders.append(threading.current_thread())
            if self.hold:
                self.holding.set()
                self.release.wait(3)
        super().send(header, payload)


class Visibility(Base):
    def recording(self):
        transport = Recording()
        self.addCleanup(transport.release.set)
        return self.streaming(transport)

    def test_the_first_one_precedes_the_first_frame(self):
        _, transport = self.recording()
        kinds = [t for t in transport.sent if t != sd.T_PING]
        self.assertEqual(kinds, [sd.T_VISIBILITY, sd.T_FRAMEBUFFER])

    def test_a_stuck_one_does_not_hold_up_the_viewer_messages(self):
        session, transport = self.recording()
        transport.hold = True
        changing = threading.Thread(target=deliver, args=(session, identification(quality=30)),
                                    daemon=True)
        changing.start()
        self.assertTrue(transport.holding.wait(3))
        changing.join(1.0)
        self.assertFalse(changing.is_alive(), "the receive thread waits for the send")
        deliver(session, stream_state(sd.STREAM_PAUSE))
        deliver(session, message(sd.T_FRAMEBUFFER_ACK))
        self.assertFalse(session.playing.is_set())
        self.assertFalse(transport.release.is_set())
        transport.release.set()

    def test_it_is_sent_at_once_by_another_thread_even_while_paused(self):
        self.patch("PING_INTERVAL", 30.0)
        session, transport = self.recording()
        deliver(session, stream_state(sd.STREAM_PAUSE))
        deliver(session, identification(quality=30))
        wait_until(lambda: transport.sent.count(sd.T_VISIBILITY) == 2, timeout=1.0,
                   what="VISIBILITY")
        self.assertIn(transport.senders[1], session.threads)
        start = time.monotonic()
        session.close()
        self.assertLess(time.monotonic() - start, 1.0)
        self.assertFalse(any(t.is_alive() for t in session.threads))

    def test_a_send_that_fails_in_the_ping_thread_ends_the_session(self):
        class TimingOut(FakeTransport):
            trusted = True
            failing = False

            def send(self, header, payload=b""):
                if self.failing and not payload:
                    raise OSError("USB write timed out")
                super().send(header, payload)

            def recv_exact(self, n):
                self.was_shut_down.wait(5)
                raise ConnectionError("shut down")

        self.patch("PING_INTERVAL", 30.0)
        transport = TimingOut()
        session, _ = self.streaming(transport)
        reader = threading.Thread(target=session.run, daemon=True)
        reader.start()
        transport.failing = True
        with self.assertLogs("sidedisplay", "WARNING") as logs:
            deliver(session, identification(quality=30))    # VISIBILITY is due
            self.assertTrue(transport.was_shut_down.wait(1))
            reader.join(3)
        self.assertIn("USB write timed out", "\n".join(logs.output))
        self.assertTrue(session.done.is_set())
        self.assertEqual(self.hypr.count("output", "remove"), 1)

    def test_a_send_that_fails_while_closing_is_not_reported(self):
        class Closing(FakeTransport):
            def send(self, header, payload=b""):
                session.stop.set()
                raise OSError("shut down")

        transport = Closing(trusted=True)
        session = self.session(transport)
        with self.assertNoLogs("sidedisplay", "WARNING"):
            session.ping_loop()
        self.assertTrue(transport.was_shut_down.is_set())     # as after every failed send

    def test_pings_go_on(self):
        session, transport = self.recording()
        deliver(session, identification(quality=30))
        wait_until(lambda: transport.sent.count(sd.T_VISIBILITY) == 2, what="VISIBILITY")
        pings = transport.sent.count(sd.T_PING)
        wait_until(lambda: transport.sent.count(sd.T_PING) >= pings + 2, what="pings")


if __name__ == "__main__":
    unittest.main()
