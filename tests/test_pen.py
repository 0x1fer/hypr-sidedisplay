"""The pen as a graphics tablet: pressure, hover, leaving the range, setup and teardown."""

import struct
import threading
import unittest
from unittest import mock

from helpers import (Case, FakeTransport, FakeUInput, identification, message, sd, stream_state,
                     touch, wait_until)

REAL_UINPUT = sd.UInputDevice  # before a test replaces it

TOOL = (sd.EV_KEY, sd.BTN_TOOL_PEN)
TIP = (sd.EV_KEY, sd.BTN_TOUCH)
PRESSURE = (sd.EV_ABS, sd.ABS_PRESSURE)
AT_X, AT_Y = (sd.EV_ABS, sd.ABS_X), (sd.EV_ABS, sd.ABS_Y)
LIFT = [(sd.EV_ABS, sd.ABS_PRESSURE, 0), (sd.EV_KEY, sd.BTN_TOUCH, 0)]
OUT_OF_RANGE = [(sd.EV_KEY, sd.BTN_TOOL_PEN, 0)]

DOWN = dict(contact=1, pressure=0.5)
HOVER = dict(hover=1)


class FramedUInput(FakeUInput):
    """Also keeps the SYN frames apart and notes writes to a closed device."""

    def __init__(self, name, **kwargs):
        super().__init__(name, **kwargs)
        self.frames, self.late = [], False

    def emit(self, events):
        self.late |= self.closed
        self.frames.append(list(events))
        super().emit(events)


def split(data):
    return data[:sd.HEADER_SIZE], data[sd.HEADER_SIZE:]


def pen_packet(x=400.0, y=300.0, pressure=0.0, contact=0, hover=0, width=800, height=600):
    return message(sd.T_INPUT_PEN, fields=[
        (8, "<ii", width, height), (16, "<ff", x, y), (32, "<f", pressure),
        (36, "<B", contact), (39, "<B", hover)])


def state(*frames):
    """{(type, code): value} after these frames."""
    return {(etype, code): value for frame in frames for etype, code, value in frame}


class PenCase(Case):
    def setUp(self):
        super().setUp()
        self.patch("UInputDevice", FramedUInput)
        self.patch("PEN_PROXIMITY_TIMEOUT", 60.0)  # only the tests of it let it expire

    def pen(self):
        pen = sd.Pen("sidedisplay-pen-1", 800, 600)
        self.addCleanup(pen.close)
        return pen

    def started(self, **args):
        session = self.session(FakeTransport(trusted=True), **args)
        session.on_identification(*split(identification()))
        return session

    def send(self, session, **fields):
        session.on_pen(pen_packet(**fields))

    def device(self, kind):
        found = [d for d in FakeUInput.instances if f"-{kind}-" in d.name]
        self.assertEqual(len(found), 1, kind)
        return found[0]


class Pressure(PenCase):
    def test_mapping(self):
        floor, top = sd.PRESSURE_FLOOR, sd.PRESSURE_MAX
        self.assertGreater(floor, top * 5 // 100)
        pen = self.pen()
        for given, expected in ((0.0, floor), (0.5, floor + round((top - floor) / 2)),
                                (1.0, top), (1.3, top), (-0.2, floor), (float("nan"), floor),
                                (float("inf"), floor), (float("-inf"), floor)):
            with self.subTest(given):
                pen.update(1, 2, given, 1)
                self.assertEqual(state(pen.dev.frames[-1])[PRESSURE], expected)

    def test_none_without_contact(self):
        pen = self.pen()
        pen.update(1, 2, 0.8, 0)
        last = state(pen.dev.frames[-1])
        self.assertEqual((last[PRESSURE], last[TIP]), (0, 0))

    def test_non_finite_pressure_keeps_the_session(self):
        session = self.started()
        self.send(session, contact=1, pressure=float("nan"))
        self.assertEqual(state(*self.device("pen").frames)[PRESSURE], sd.PRESSURE_FLOOR)
        self.assertFalse(session.stop.is_set())


class Range(PenCase):
    def test_entering_is_a_frame_before_the_contact(self):
        pen = self.pen()
        pen.update(100, 200, 1.0, 1)
        enter, contact = pen.dev.frames
        self.assertEqual(state(enter), {TOOL: 1, AT_X: 100, AT_Y: 200, PRESSURE: 0})
        self.assertEqual((state(contact)[PRESSURE], state(contact)[TIP]), (sd.PRESSURE_MAX, 1))
        pen.update(101, 200, 1.0, 1)
        self.assertEqual(len(pen.dev.frames), 3)  # in range already

    def test_lift_stays_in_range(self):
        session = self.started()
        self.send(session, **DOWN)
        self.send(session)
        now = state(*self.device("pen").frames)
        self.assertEqual((now[TOOL], now[TIP], now[PRESSURE]), (1, 0, 0))

    def test_hover(self):
        session = self.started()
        self.send(session, x=200.0, y=150.0, **HOVER)
        self.send(session, x=600.0, y=450.0, **HOVER)
        frames = self.device("pen").frames
        now = state(*frames)
        self.assertEqual((now[TOOL], now[TIP], now[PRESSURE]), (1, 0, 0))
        self.assertEqual((now[AT_X], now[AT_Y]), (sd.ABS_MAX * 3 // 4, sd.ABS_MAX * 3 // 4))
        self.assertEqual(sum(TOOL in state(f) for f in frames), 1)

    def test_hover_ends_a_cancelled_contact(self):
        session = self.started()
        self.send(session, **DOWN)
        self.send(session, **HOVER)
        now = state(*self.device("pen").frames)
        self.assertEqual((now[TOOL], now[TIP], now[PRESSURE]), (1, 0, 0))

    def test_invalid_position_or_size_is_ignored(self):
        session = self.started()
        for fields in (dict(x=float("nan")), dict(y=float("inf")), dict(width=0),
                       dict(height=-1)):
            self.send(session, **DOWN, **fields)
        self.assertEqual(self.device("pen").frames, [])

    def test_leaves_after_a_silence(self):
        self.patch("PEN_PROXIMITY_TIMEOUT", 0.02)
        for contact_first in (False, True):
            with self.subTest(contact_first=contact_first):
                pen = self.pen()
                if contact_first:
                    pen.update(1, 2, 0.5, 1)
                pen.update(1, 2, 0.0, 0)
                wait_until(lambda: pen.dev.frames[-1] == OUT_OF_RANGE, what="leaving")
                count = len(pen.dev.frames)
                pen.update(1, 2, 0.0, 0)  # and it enters again
                self.assertEqual(state(pen.dev.frames[count])[TOOL], 1)
                pen.close()

    def test_packets_start_no_threads(self):
        pen = self.pen()
        threads = threading.active_count()
        for n in range(500):
            pen.update(n, n, 0.0, 0)
        self.assertEqual(threading.active_count(), threads)
        self.assertNotIn(OUT_OF_RANGE, pen.dev.frames)

    def test_resting_contact_never_leaves(self):
        self.patch("PEN_PROXIMITY_TIMEOUT", 0.02)
        held, clock = self.pen(), self.pen()
        held.update(1, 2, 0.0, 0)    # a deadline is pending
        held.update(1, 2, 0.5, 1)    # and the contact cancels it
        for _ in range(3):           # several timeouts pass
            clock.update(1, 2, 0.0, 0)
            wait_until(lambda: not clock.near, what="the other pen to leave")
        self.assertTrue(held.near and held.down)
        self.assertNotIn(OUT_OF_RANGE, held.dev.frames)

    def test_close(self):
        pen = self.pen()
        pen.update(1, 2, 0.5, 1)
        pen.close()
        self.assertEqual(pen.dev.frames[-2:], [LIFT, OUT_OF_RANGE])
        self.assertTrue(pen.dev.closed)
        self.assertFalse(pen.worker.is_alive())
        count = len(pen.dev.frames)
        pen.update(1, 2, 0.5, 1)
        pen.release()
        pen.close()
        self.assertEqual((len(pen.dev.frames), pen.dev.late), (count, False))

    def test_close_with_a_deadline_pending(self):
        pen = self.pen()
        pen.update(1, 2, 0.0, 0)
        pen.close()  # must not wait for the deadline
        self.assertFalse(pen.worker.is_alive())
        self.assertEqual((pen.dev.frames[-1], pen.dev.late), (OUT_OF_RANGE, False))


class InSession(PenCase):
    def test_setup_and_teardown(self):
        session = self.started()
        self.assertEqual(sorted(d.name.rsplit("-", 1)[0] for d in FakeUInput.instances),
                         ["sidedisplay-keyboard", "sidedisplay-pen", "sidedisplay-touch"])
        pen = self.device("pen")
        self.assertEqual(pen.name.rsplit("-", 1)[1], session.monitor_name.rsplit("-", 1)[1])
        bound = [c[-1] for c in self.hypr.calls if "hl.device" in c[-1]]
        for name in (pen.name, self.device("touch").name):
            self.assertTrue(any(name in call and session.monitor_name in call for call in bound))
        session.close()
        self.assertTrue(all(d.closed for d in FakeUInput.instances))

    def test_pause(self):
        session = self.started()
        self.send(session, **DOWN)
        session.handle(sd.T_EVT_DISPLAY_SETTINGS, *split(stream_state(sd.STREAM_PAUSE)))
        self.assertEqual(self.device("pen").frames[-2:], [LIFT, OUT_OF_RANGE])

    def test_packets_while_paused_are_ignored(self):
        session = self.started()
        self.send(session, **DOWN)
        session.handle(sd.T_EVT_DISPLAY_SETTINGS, *split(stream_state(sd.STREAM_PAUSE)))
        pen = self.device("pen")
        count = len(pen.frames)
        for fields in (DOWN, HOVER):  # sent before the pause, arriving after it
            session.handle(sd.T_INPUT_PEN, *split(pen_packet(**fields)))
        self.assertEqual(len(pen.frames), count)
        session.handle(sd.T_EVT_DISPLAY_SETTINGS, *split(stream_state(sd.STREAM_PLAY)))
        self.send(session, **DOWN)
        self.assertEqual(state(*pen.frames)[TIP], 1)

    def test_pen_as_touch_while_paused(self):
        session = self.started(pen="touch")
        session.handle(sd.T_EVT_DISPLAY_SETTINGS, *split(stream_state(sd.STREAM_PAUSE)))
        self.send(session, **DOWN)
        self.assertEqual(state(self.device("touch").events)[TIP], 1)

    def test_write_errors_are_reported_once(self):
        session = self.started()
        pen = self.device("pen")
        with mock.patch.object(pen, "emit", side_effect=OSError("write failed")), \
                self.assertLogs(sd.log, "WARNING") as logs:
            for fields in (DOWN, DOWN, {}, HOVER):
                self.send(session, **fields)
            session.pen.release()
        self.assertEqual(len(logs.records), 1)
        self.assertFalse(session.stop.is_set())

    def test_write_error_on_release(self):
        session = self.started()
        self.send(session, **DOWN)
        with mock.patch.object(self.device("pen"), "emit", side_effect=OSError("write failed")), \
                self.assertLogs(sd.log, "WARNING") as logs:
            session.handle(sd.T_EVT_DISPLAY_SETTINGS, *split(stream_state(sd.STREAM_PAUSE)))
        self.assertEqual(len(logs.records), 1)
        self.assertFalse(session.stop.is_set())

    def test_failed_lift_is_sent_on_release(self):
        pen = self.pen()
        pen.update(1, 2, 0.5, 1)
        with mock.patch.object(pen.dev, "emit", side_effect=OSError("write failed")), \
                self.assertLogs(sd.log, "WARNING"):
            pen.update(1, 2, 0.0, 0)
        pen.release()
        self.assertEqual(pen.dev.frames[-2:], [LIFT, OUT_OF_RANGE])

    def test_failed_release_is_tried_again(self):
        pen = sd.Pen("sidedisplay-pen-1", 800, 600, extended=True)
        self.addCleanup(pen.close)
        pen.update(1, 2, 0.5, 1, flags=sd.PEN_BUTTON)
        with mock.patch.object(pen.dev, "emit", side_effect=OSError("write failed")), \
                self.assertLogs(sd.log, "WARNING"):
            pen.release()
        pen.release()
        self.assertEqual(pen.dev.frames[-2:],
                         [[*LIFT, (sd.EV_KEY, sd.BTN_STYLUS, 0)], OUT_OF_RANGE])
        count = len(pen.dev.frames)
        pen.release()  # nothing is left to let go of
        self.assertEqual(len(pen.dev.frames), count)

    def test_failed_leaving_is_tried_again(self):
        pen = self.pen()
        pen.update(1, 2, 0.0, 0)
        with mock.patch.object(pen.dev, "emit", side_effect=OSError("write failed")), \
                self.assertLogs(sd.log, "WARNING"):
            pen.release()
        pen.release()
        self.assertEqual(pen.dev.frames[-1], OUT_OF_RANGE)

    def test_worker_retries_a_failed_release(self):
        self.patch("PEN_RETRY_INTERVAL", 0.01)
        for contact, expected in ((1, [LIFT, OUT_OF_RANGE]), (0, [OUT_OF_RANGE])):
            with self.subTest(contact=contact):
                pen = self.pen()
                pen.update(1, 2, 0.5, contact)
                real, failures = pen.dev.emit, [OSError("write failed")] * 2

                def flaky(events):
                    if failures:
                        raise failures.pop()
                    real(events)

                with mock.patch.object(pen.dev, "emit", side_effect=flaky), \
                        self.assertLogs(sd.log, "WARNING"):
                    pen.release()  # once: the rest is up to the worker
                    wait_until(lambda: not pen.near, what="the retry")
                self.assertEqual(pen.dev.frames[-len(expected):], expected)

    def test_retries_are_limited(self):
        self.patch("PEN_RETRY_INTERVAL", 0.01)
        pen = self.pen()
        pen.update(1, 2, 0.5, 1)
        with mock.patch.object(pen.dev, "emit", side_effect=OSError("write failed")) as emit, \
                self.assertLogs(sd.log, "WARNING") as logs:
            pen.release()
            wait_until(lambda: pen.deadline is None, what="giving up")
            self.assertEqual(emit.call_count, 1 + sd.PEN_RETRY_LIMIT)
        self.assertEqual(len(logs.records), 1)
        self.assertTrue(pen.near and pen.down)  # for the next event or release

    def test_a_new_event_replaces_the_retry(self):
        self.patch("PEN_RETRY_INTERVAL", 30.0)
        pen = self.pen()
        pen.update(1, 2, 0.5, 1)
        with mock.patch.object(pen.dev, "emit", side_effect=OSError("write failed")), \
                self.assertLogs(sd.log, "WARNING"):
            pen.release()
        pen.update(1, 2, 0.5, 1)
        self.assertIsNone(pen.deadline)
        self.assertTrue(pen.near and pen.down)

    def test_close_does_not_wait_for_a_retry(self):
        self.patch("PEN_RETRY_INTERVAL", 30.0)
        pen = self.pen()
        pen.update(1, 2, 0.5, 1)
        with mock.patch.object(pen.dev, "emit", side_effect=OSError("write failed")), \
                self.assertLogs(sd.log, "WARNING"):
            pen.release()
        pen.close()
        self.assertFalse(pen.worker.is_alive())
        self.assertEqual(pen.dev.frames[-2:], [LIFT, OUT_OF_RANGE])

    def test_close_tries_a_failing_release_once(self):
        pen = self.pen()
        pen.update(1, 2, 0.5, 1)
        with mock.patch.object(pen.dev, "emit", side_effect=OSError("write failed")) as emit, \
                self.assertLogs(sd.log, "WARNING"):
            pen.close()
        self.assertEqual(emit.call_count, 1)
        self.assertTrue(pen.dev.closed)

    def test_session_end(self):
        v = self.viewer(trusted=True)
        v.send(identification() + pen_packet(**DOWN))
        wait_until(lambda: any("-pen-" in d.name and d.events for d in FakeUInput.instances),
                   what="pen input")
        pen = self.device("pen")
        v.client.close()
        self.assertTrue(v.session.done.wait(5))
        self.assertEqual(pen.frames[-2:], [LIFT, OUT_OF_RANGE])
        self.assertEqual((pen.closed, pen.late), (True, False))

    def test_pen_and_finger_are_independent(self):
        session = self.started()
        finger, pen = self.device("touch"), self.device("pen")
        session.on_touch(touch())
        touched = list(finger.events)
        self.send(session, **DOWN)
        self.send(session)
        self.assertEqual(finger.events, touched)
        self.assertEqual(state(finger.events)[TIP], 1)
        self.send(session, **DOWN)
        drawn = list(pen.events)
        session.on_touch(message(sd.T_INPUT_TOUCH,
                                 fields=[(8, "<iiii", 10, 10, 800, 600), (24, "<hh", 5, 0)]))
        self.assertEqual(state(finger.events)[TIP], 0)
        self.assertEqual(pen.events, drawn)

    def test_pen_as_touch(self):
        session = self.started(pen="touch")
        self.assertIsNone(session.pen)
        self.assertEqual(len(FakeUInput.instances), 2)
        self.assertFalse(any("sidedisplay-pen" in c[-1] for c in self.hypr.calls))
        finger = self.device("touch")
        self.send(session, **DOWN)
        now = state(finger.events)
        self.assertEqual((now[TIP], now[AT_X]), (1, sd.ABS_MAX // 2))
        self.send(session, **HOVER)
        self.assertEqual(state(finger.events)[TIP], 0)

    def test_view_only(self):
        session = self.started(view_only=True)
        self.send(session, **DOWN)
        self.assertEqual(FakeUInput.instances, [])

    def test_option(self):
        self.assertEqual(sd.parse_args([]).pen, "tablet")
        self.assertEqual(sd.parse_args(["--pen", "touch"]).pen, "touch")

    def test_half_done_setup_leaves_no_device_open(self):
        for failing in ("touch", "keyboard", "pen", "bind"):
            with self.subTest(failing):
                FakeUInput.instances = []
                self.hypr.calls = []
                self.hypr.fail_eval = False
                hypr = self.hypr

                class Failing(FramedUInput):
                    def __init__(self, name, **kwargs):
                        if f"-{failing}-" in name:
                            raise OSError("no uinput")
                        super().__init__(name, **kwargs)
                        if failing == "bind" and "-pen-" in name:
                            hypr.fail_eval = True  # binding is next

                self.patch("UInputDevice", Failing)
                session = self.session(FakeTransport(trusted=True))
                with self.assertRaises((OSError, RuntimeError)):
                    session.on_identification(*split(identification()))
                self.assertTrue(all(d.closed for d in FakeUInput.instances))
                self.assertEqual((session.touch, session.pen, session.keyboard),
                                 (None, None, None))
                self.assertEqual(self.hypr.count("output", "remove"), 1)


class Setup(PenCase):
    def test_no_device_left_open_without_a_worker(self):
        for failing in ("Condition", "Thread"):
            with self.subTest(failing):
                with mock.patch.object(sd.threading, failing, side_effect=RuntimeError), \
                        self.assertRaises(RuntimeError):
                    sd.Pen("sidedisplay-pen-1", 800, 600)
                self.assertTrue(all(d.closed for d in FakeUInput.instances))

    def create(self, width, height):
        """The ioctls of a real UInputDevice for a pen."""
        self.patch("UInputDevice", REAL_UINPUT)
        with mock.patch.object(sd.os, "open", return_value=99), \
                mock.patch.object(sd.os, "close"), \
                mock.patch.object(sd.os, "write") as write, \
                mock.patch.object(sd.fcntl, "ioctl") as ioctl:
            sd.Pen("sidedisplay-pen-1", width, height).close()
        write.assert_not_called()  # no legacy setup, no events
        return [c.args[1:] for c in ioctl.call_args_list]

    def test_ioctl_data(self):
        calls = self.create(2560, 1600)
        self.assertEqual({c[1] for c in calls if c[0] == sd.UI_SET_KEYBIT},
                         {sd.BTN_TOOL_PEN, sd.BTN_TOUCH})
        self.assertIn((sd.UI_SET_PROPBIT, sd.INPUT_PROP_DIRECT), calls)
        [setup] = [c[1] for c in calls if c[0] == sd.UI_DEV_SETUP]
        self.assertEqual(struct.unpack("<HHHH80sI", setup)[4].rstrip(b"\0"),
                         b"sidedisplay-pen-1")
        axes = {a[0]: a[1:] for a in (struct.unpack("<H2x6i", c[1]) for c in calls
                                      if c[0] == sd.UI_ABS_SETUP)}
        self.assertEqual(axes, {  # value, minimum, maximum, fuzz, flat, resolution
            sd.ABS_X: (0, 0, sd.ABS_MAX, 0, 0, sd.ABS_MAX * 10 // 2560),
            sd.ABS_Y: (0, 0, sd.ABS_MAX, 0, 0, sd.ABS_MAX * 10 // 1600),
            sd.ABS_PRESSURE: (0, 0, sd.PRESSURE_MAX, 0, 0, 0)})
        order = [c[0] for c in calls]
        self.assertLess(max(i for i, r in enumerate(order) if r == sd.UI_ABS_SETUP),
                        order.index(sd.UI_DEV_CREATE))

    def test_resolution_is_never_zero(self):
        calls = self.create(10 ** 7, 10 ** 7)
        axes = [struct.unpack("<H2x6i", c[1]) for c in calls if c[0] == sd.UI_ABS_SETUP]
        self.assertEqual([a[-1] for a in axes if a[0] in (sd.ABS_X, sd.ABS_Y)], [1, 1])


if __name__ == "__main__":
    unittest.main()
