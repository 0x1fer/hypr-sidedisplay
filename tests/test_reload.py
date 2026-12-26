"""What a reload of Hyprland's configuration resets is set again: the bindings of touch and
pen, and the monitor's rule."""

import contextlib
import json
import os
import re
import select
import socket
import threading
import time
import unittest
from unittest import mock

from helpers import (Case, FakeCapturer, FakeHypr, FakeTransport, FakeUInput, identification,
                     rotation, sd, touch, wait_until)

REAL_WATCHER = sd.ReloadWatcher  # before a test replaces it
RELOAD = b"configreloaded>>\n"


class Chunks:
    """A socket that returns these reads and then closes."""

    def __init__(self, watcher, *chunks):
        self.watcher, self.chunks, self.longest = watcher, list(chunks), 0

    def recv(self, size):
        self.longest = max(self.longest, len(self.watcher.partial))
        return self.chunks.pop(0) if self.chunks else b""


class ReloadCase(Case):
    def setUp(self):
        super().setUp()
        self.patch("ReloadWatcher", REAL_WATCHER)
        self.retry = sd.EVENT_RETRY
        self.patch("EVENT_RETRY", 0.05)
        self.path = sd.event_socket_path()
        self.assertTrue(self.path.startswith(self.tmp.name))
        os.makedirs(os.path.dirname(self.path))

    def serve(self):
        """A fake event socket; connections wait in its backlog until accepted."""
        server = socket.socket(socket.AF_UNIX)
        self.addCleanup(server.close)
        server.bind(self.path)
        server.listen(4)
        server.settimeout(3)
        return server

    def accept(self, server):
        connection, _ = server.accept()
        self.addCleanup(connection.close)
        return connection

    def started(self, **args):
        session = self.session(FakeTransport(trusted=True), **args)
        data = identification()
        session.on_identification(data[:sd.HEADER_SIZE], data[sd.HEADER_SIZE:])
        return session

    def binds(self, kind):
        return sum(1 for c in self.hypr.calls
                   if "hl.device" in c[-1] and f"sidedisplay-{kind}-" in c[-1])

    def wait_binds(self, touch_count, pen_count):
        wait_until(lambda: (self.binds("touch"), self.binds("pen")) == (touch_count, pen_count),
                   what=f"{touch_count} touch and {pen_count} pen bindings")

    def monitor_calls(self):
        return [c for c in self.hypr.calls if "hl.monitor" in c[-1] or c[0] == "output"]


class Reload(ReloadCase):
    def test_binds_touch_and_pen_again(self):
        server = self.serve()
        session = self.started()
        events = self.accept(server)
        self.wait_binds(2, 2)  # at setup, and once listening
        before = self.monitor_calls()
        for count in (3, 4):
            events.sendall(RELOAD)
            self.wait_binds(count, count)
        bound = [c[-1] for c in self.hypr.calls if "hl.device" in c[-1]]
        self.assertTrue(all(session.monitor_name in call for call in bound))
        self.assertEqual(self.monitor_calls(), before)

    def test_pen_as_touch(self):
        server = self.serve()
        self.started(pen="touch")
        events = self.accept(server)
        self.wait_binds(2, 0)
        events.sendall(RELOAD)
        self.wait_binds(3, 0)

    def test_view_only_listens_and_binds_nothing(self):
        server = self.serve()
        session = self.started(view_only=True)
        events = self.accept(server)
        events.sendall(RELOAD)
        self.assertEqual(session.watcher.device_names, [])
        time.sleep(0.15)
        self.assertEqual((self.binds("touch"), self.binds("pen")), (0, 0))

    def test_socket_closes_and_comes_back(self):
        server = self.serve()
        with self.assertLogs(sd.log, "WARNING") as logs:
            session = self.started()
            events = self.accept(server)
            self.wait_binds(2, 2)
            server.close()
            os.unlink(self.path)
            events.close()
            wait_until(lambda: logs.records, what="warning")
            events = self.accept(self.serve())
            self.wait_binds(3, 3)
            events.sendall(RELOAD)
            self.wait_binds(4, 4)
            session.close()
        self.assertEqual(len(logs.records), 1)

    def test_no_socket(self):
        with self.assertLogs(sd.log, "WARNING") as logs:
            with mock.patch.object(sd.socket, "socket", wraps=socket.socket) as attempts:
                session = self.started()
                wait_until(lambda: attempts.call_count >= 3, what="retries")
            session.on_touch(touch())
            self.assertTrue(any(d.events for d in FakeUInput.instances))
            self.assertFalse(session.stop.is_set())
            self.accept(self.serve())
            self.wait_binds(2, 2)
        self.assertEqual(len(logs.records), 1)

    def test_retries_are_spaced(self):
        self.assertGreaterEqual(self.retry, 1.0)
        self.patch("EVENT_RETRY", 0.2)
        server = self.serve()
        with self.assertLogs(sd.log, "WARNING"):
            self.started()
            first = self.accept(server)
            closed = time.monotonic()
            first.close()
            self.accept(server)
        self.assertGreaterEqual(time.monotonic() - closed, 0.15)

    def test_environment_not_set(self):
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": ""}), \
                self.assertLogs(sd.log, "WARNING") as logs:
            session = self.started()
            session.watcher.thread.join(1)
            self.assertFalse(session.watcher.thread.is_alive())
        self.assertEqual(len(logs.records), 1)

    def test_binding_errors(self):
        server = self.serve()
        session = self.started()
        events = self.accept(server)
        self.wait_binds(2, 2)
        failures = [RuntimeError("no answer"), OSError("no hyprctl")]
        with self.assertLogs(sd.log, "WARNING") as logs, \
                mock.patch.object(session.monitor, "bind_device", side_effect=failures):
            events.sendall(RELOAD)
            wait_until(lambda: len(logs.records) == 2, what="both warnings")
        self.assertFalse(session.stop.is_set())
        events.sendall(RELOAD)
        self.wait_binds(3, 3)


class Lines(ReloadCase):
    def listen(self, *chunks):
        """How many reloads were seen in these reads, and the longest partial line kept."""
        monitor = mock.Mock()
        watcher = sd.ReloadWatcher(monitor, ["a"], threading.Event())
        reads = Chunks(watcher, *chunks)
        watcher.listen(reads)
        return monitor.bind_device.call_count - 1, reads.longest  # one is from connecting

    def test_split_and_joined_lines(self):
        for name, chunks in (
                ("split", [b"workspace>>1\nconfigre", b"loaded>", b">", b"\n"]),
                ("joined", [b"workspace>>1\n" + RELOAD + b"workspace>>2\n"]),
                ("bad UTF-8", [b"activewindow>>\xff\xfe\n\xc3", b"\n" + RELOAD])):
            with self.subTest(name):
                self.assertEqual(self.listen(*chunks)[0], 1)

    def test_other_events(self):
        self.assertEqual(self.listen(b"configreloadedx>>\nactivewindow>>configreloaded>>\n",
                                     b"monitoradded>>x\n\n", b"configreloaded>>")[0], 0)

    def test_long_line(self):
        chunk = b"x" * 4096
        seen, longest = self.listen(chunk, chunk, chunk, RELOAD, RELOAD)
        self.assertEqual(seen, 1)  # the first one is the end of the long line
        self.assertEqual(longest, sd.EVENT_LINE_MAX)


class Teardown(ReloadCase):
    def test_close_ends_the_listener_before_the_devices(self):
        server = self.serve()
        session = self.started()
        self.accept(server)
        self.wait_binds(2, 2)
        thread, alive_at_close = session.watcher.thread, []
        for device in FakeUInput.instances:
            device.close = lambda: alive_at_close.append(thread.is_alive())
        started = time.monotonic()
        session.close()
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(alive_at_close, [False, False, False])

    def test_close_while_waiting_to_reconnect(self):
        self.patch("EVENT_RETRY", 60.0)
        with self.assertLogs(sd.log, "WARNING") as logs:
            session = self.started()
            wait_until(lambda: logs.records, what="warning")
            thread = session.watcher.thread
            session.close()
        self.assertFalse(thread.is_alive())

    def test_close_during_setup_leaves_no_listener(self):
        self.patch("CLOSE_TIMEOUT", 0.05)
        server = self.serve()
        session = self.session(FakeTransport(trusted=True))
        binding, resume = threading.Event(), threading.Event()

        def stall(*_, **__):
            binding.set()
            resume.wait(3)

        data = identification()
        setup = threading.Thread(target=session.on_identification,
                                 args=(data[:sd.HEADER_SIZE], data[sd.HEADER_SIZE:]))
        with mock.patch.object(sd.VirtualMonitor, "bind_device", side_effect=stall) as bind:
            setup.start()
            self.assertTrue(binding.wait(3))
            session.close()  # gives up waiting for the setup
            resume.set()
            setup.join(3)
            self.assertFalse(setup.is_alive())
            watcher = session.watcher
            if watcher:
                self.addCleanup(watcher.close)
                self.assertFalse(watcher.thread.is_alive())
        self.assertEqual(bind.call_count, 1)  # the one close() overtook
        self.assertEqual(select.select([server], [], [], 0)[0], [])

    def test_forced_monitor_removal_ends_the_listener(self):
        self.patch("SHUTDOWN_TIMEOUT", 0.05)
        server = self.serve()
        session = self.started()
        events = self.accept(server)
        self.wait_binds(2, 2)
        stuck = threading.Event()
        session.thread = threading.Thread(target=stuck.wait, args=(3,), daemon=True)
        session.thread.start()
        self.addCleanup(session.thread.join)
        self.addCleanup(stuck.set)
        sd.end_sessions([session])
        self.assertEqual(self.hypr.count("output", "remove"), 1)
        self.assertFalse(session.closed)  # only the monitor was taken away
        with contextlib.suppress(OSError):  # the listener may have hung up already
            events.sendall(RELOAD)
        session.watcher.thread.join(1)
        self.assertFalse(session.watcher.thread.is_alive())
        self.assertEqual((self.binds("touch"), self.binds("pen")), (2, 2))

    def test_no_binding_once_stopped(self):
        monitor = mock.Mock()
        watcher = sd.ReloadWatcher(monitor, ["a", "b"], threading.Event())
        monitor.bind_device.side_effect = lambda *_, **__: watcher.stop.set()
        watcher.bind()
        monitor.bind_device.assert_called_once_with("a", timeout=sd.EVENT_BIND_TIMEOUT)
        self.assertLessEqual(sd.EVENT_BIND_TIMEOUT, 1.0)


DEFAULT = {"width": 1920, "height": 1080, "refreshRate": 60.0, "x": 4000, "y": 0,
           "scale": 1.0}  # what a headless output gets without a rule
USERS = 'position = "-800x100", scale = 1.25,'  # where MonitorCase.moved() puts it


class MonitorHypr(FakeHypr):
    """Lists the virtual monitors as their last rule, or a reload, has left them."""

    def __init__(self):
        super().__init__()
        self.listed = {}
        self.broken = None
        self.hold = None                 # if set, "monitors" blocks until the event is set
        self.queried = threading.Event()

    def __call__(self, *args, check=True, timeout=None):
        if args[:2] == ("monitors", "-j"):
            self.queried.set()
            if self.hold:
                self.hold.wait(3)
            if self.broken:
                raise self.broken
            return json.dumps([{"name": name, **m} for name, m in self.listed.items()])
        out = super().__call__(*args, check=check, timeout=timeout)
        found = re.search(r'output = "([^"]*)", mode = "(\d+)x(\d+)@(\d+)", '
                          r'position = "([^"]*)", scale = ([^,]+),', args[-1])
        if found:
            position = re.fullmatch(r"(-?\d+)x(-?\d+)", found[5])
            if position:
                x, y = map(int, position.groups())
            elif found[5] == "auto-left":  # right edge at 0, by the logical width
                turned = re.search(r"transform = [13]", args[-1])
                x, y = -round(int(found[3 if turned else 2]) / float(found[6])), 0
            else:
                x, y = 2560, 0
            self.listed[found[1]] = {"width": int(found[2]), "height": int(found[3]),
                                     "refreshRate": float(found[4]), "x": x, "y": y,
                                     "scale": float(found[6])}
        return out

    def reload(self):
        for name in self.listed:
            self.listed[name] = dict(DEFAULT)

    def rules(self):
        return [c[1] for c in self.calls if c[0] == "eval" and "hl.monitor" in c[1]]


class MonitorCase(ReloadCase):
    def setUp(self):
        super().setUp()
        self.hypr = FakeCapturer.hypr = MonitorHypr()
        self.patch("hypr", self.hypr)

    def moved(self, session, x=-800, y=100, scale=1.25):
        """The user puts the monitor elsewhere."""
        self.hypr.listed[session.monitor_name].update(x=x, y=y, scale=scale)

    def assert_restored(self, session, position="-800x100", scale=1.25):
        rule = self.hypr.rules()[-1]
        self.assertIn('mode = "800x600@6', rule)  # 60, or 61 after a rotation
        self.assertIn(f'position = "{position}", scale = {scale},', rule)


class Watched(MonitorCase):
    """With the real watcher and a fake event socket."""

    def setUp(self):
        super().setUp()
        self.patch("RELOAD_CHECKS", (0.02, 0.1, 0.5))
        self.patch("LAYOUT_POLL", 0.02)
        self.server = self.serve()

    def settled(self, session, **args):
        """Wait until the user's new place of the monitor has been noticed."""
        self.moved(session, **args)
        wait_until(lambda: session.seen_layout
                   == tuple(self.hypr.listed[session.monitor_name][k] for k in
                            ("x", "y", "scale")), what="the layout to be seen")

    def connected(self, **args):
        session = self.started(**args)
        events = self.accept(self.server)
        wait_until(lambda: not session.watcher.checks, what="the first checks")
        return session, events

    def reload(self, events, session):
        self.hypr.reload()
        events.sendall(RELOAD)

    def test_a_lost_rule_is_given_again(self):
        for view_only in (False, True):
            with self.subTest(view_only=view_only):
                session, events = self.connected(view_only=view_only)
                self.settled(session)
                before = len(self.hypr.rules())
                with self.assertLogs(sd.log, "INFO") as logs:
                    self.reload(events, session)
                    wait_until(lambda: len(self.hypr.rules()) > before, what="rule")
                    time.sleep(0.6)  # the later checks leave it alone
                self.assert_restored(session)
                self.assertEqual(len(self.hypr.rules()), before + 1)
                # The fake viewer acknowledges no frames, which may be logged as well.
                self.assertEqual([r.levelname for r in logs.records
                                  if "acknowledg" not in r.getMessage()], ["INFO"])
                session.close()

    def test_a_mode_that_changes_late_is_noticed(self):
        session, events = self.connected()
        self.settled(session)
        before = len(self.hypr.rules())
        events.sendall(RELOAD)
        time.sleep(0.15)
        self.assertEqual(len(self.hypr.rules()), before)
        self.hypr.reload()
        wait_until(lambda: len(self.hypr.rules()) > before, what="rule")
        self.assert_restored(session)

    def test_a_kept_mode_leaves_the_monitor_to_the_user(self):
        session, events = self.connected()
        self.settled(session)
        before = len(self.hypr.rules())
        events.sendall(RELOAD)
        self.settled(session, x=900, y=0, scale=2.0)  # a named rule of the user's
        time.sleep(0.6)
        self.assertEqual(len(self.hypr.rules()), before)
        self.reload(events, session)
        wait_until(lambda: len(self.hypr.rules()) > before, what="rule")
        self.assert_restored(session, "900x0", 2.0)

    def test_a_reload_while_nobody_listened(self):
        with self.assertLogs(sd.log, "WARNING"):
            session, events = self.connected()
            self.settled(session)
            before = len(self.hypr.rules())
            self.patch("EVENT_RETRY", 0.2)
            events.close()
            time.sleep(0.05)
            self.hypr.reload()
            self.accept(self.server)
            wait_until(lambda: len(self.hypr.rules()) > before, what="rule")
        self.assert_restored(session)

    def test_a_rotation_before_a_late_reset(self):
        self.patch("RELOAD_CHECKS", (0.02, 0.3, 0.6))
        session, events = self.connected()
        self.settled(session)
        events.sendall(RELOAD)
        wait_until(lambda: session.watcher.checks, what="the reload to be noticed")
        session.handle(sd.T_ROTATION, rotation(2), b"")
        self.assertIn(USERS, self.hypr.rules()[-1])
        before = len(self.hypr.rules())
        self.hypr.reload()
        wait_until(lambda: len(self.hypr.rules()) > before, what="rule")
        self.assert_restored(session)

    def test_close_ends_the_checks(self):
        session, events = self.connected()
        before = len(self.hypr.rules())
        self.reload(events, session)
        session.close()
        time.sleep(0.4)
        self.assertLessEqual(len(self.hypr.rules()), before + 1)
        self.assertFalse(session.watcher)
        self.assertEqual(self.hypr.count("output", "create"), 1)


class Checked(MonitorCase):
    """check_monitor() called by the test, without a watcher."""

    def setUp(self):
        super().setUp()
        self.patch("ReloadWatcher", sd.ReloadWatcher)
        self.patch("event_socket_path", lambda: None)

    def seen(self, move=True, **args):
        with self.assertLogs(sd.log, "WARNING"):  # there is no event socket
            session = self.started(**args)
            session.watcher.thread.join(1)
        if move:
            self.moved(session)
        session.check_monitor(False)
        return session

    def reload_pending(self, session):
        """configreloaded has arrived and the checks after it are not done."""
        session.watcher.checks = [0.0]

    def placed(self, session):
        listed = self.hypr.listed[session.monitor_name]
        return listed["x"], listed["y"], listed["scale"]

    def test_a_new_rule_before_a_late_reset_keeps_the_layout(self):
        for name, change in (("rotation", self.rotate), ("configure", self.resize)):
            for checked in (True, False):
                with self.subTest(name, checked=checked):
                    self.hypr.listed.clear()
                    session = self.seen(no_remember_layout=False)
                    self.reload_pending(session)
                    change(session)  # the mode is still ours
                    self.assertIn(USERS, self.hypr.rules()[-1])
                    self.hypr.reload()
                    if checked:
                        session.check_monitor(True)
                        self.assertIn(USERS, self.hypr.rules()[-1])
                    session.close()
                    self.assertEqual(self.gate.layout("guid-1"), (-800, 100, 1.25))

    def test_auto_left_stays_so_and_leaves_no_gap(self):
        session = self.seen(move=False, position="auto-left")
        self.assertEqual(self.placed(session), (-800, 0, 1.0))
        self.reload_pending(session)
        self.rotate(session)
        self.assertIn('position = "auto-left"', self.hypr.rules()[-1])
        self.assertEqual(self.placed(session), (-600, 0, 1.0))
        for _ in range(2):  # the late reset, and one more
            self.hypr.reload()
            session.check_monitor(True)
            self.assertIn('position = "auto-left"', self.hypr.rules()[-1])
            self.assertEqual(self.placed(session), (-600, 0, 1.0))

    def test_auto_left_after_a_reset_that_shows(self):
        for checked in (True, False):
            with self.subTest(checked=checked):
                self.hypr.listed.clear()
                session = self.seen(move=False, position="auto-left")
                self.hypr.reload()
                if checked:
                    session.check_monitor(True)
                self.rotate(session)
                self.assertIn('position = "auto-left"', self.hypr.rules()[-1])
                self.assertEqual(self.placed(session), (-600, 0, 1.0))
                session.close()

    def test_a_monitor_moved_from_auto_left_keeps_its_coordinates(self):
        session = self.seen(position="auto-left")
        self.reload_pending(session)
        self.rotate(session)
        self.assertIn(USERS, self.hypr.rules()[-1])
        self.hypr.reload()
        session.check_monitor(True)
        self.assertIn(USERS, self.hypr.rules()[-1])

    def test_mode_comparison(self):
        monitor = self.seen().monitor
        for width, rate, lost in ((800, 60.0, False), (800, 61.0, False), (800, 59.94, False),
                                  (800, 60.997, False), (800, 59.0, True), (800, 62.0, True),
                                  (1920, 60.0, True)):
            with self.subTest((width, rate)):
                listed = {"width": width, "height": 600, "refreshRate": rate}
                self.assertEqual(monitor.mode_lost(listed), lost)

    def test_only_a_reload_brings_our_mode_back(self):
        session = self.seen()
        before = len(self.hypr.rules())
        self.hypr.reload()
        session.check_monitor(False)  # a mode set by hand is left alone
        self.assertEqual((len(self.hypr.rules()), session.seen_layout), (before, (-800, 100, 1.25)))

    def test_without_a_known_layout_the_rule_is_repeated(self):
        session = self.seen()
        session.seen_layout = None
        self.hypr.reload()
        session.check_monitor(True)
        self.assert_restored(session, "auto-right", 1.0)

    def test_the_capturer_is_replaced(self):
        session = self.seen()
        wait_until(lambda: FakeCapturer.instances, what="capturer")
        first, generation = FakeCapturer.instances[-1], session.generation
        self.hypr.reload()
        session.check_monitor(True)
        self.assertEqual(session.generation, generation + 1)
        wait_until(lambda: FakeCapturer.instances[-1] is not first, what="new capturer")

    def test_rotation_is_restored_with_the_rest(self):
        session = self.seen()
        session.handle(sd.T_ROTATION, rotation(2), b"")
        self.assertIsNone(session.seen_layout)  # the new rule may have moved it
        self.moved(session)
        session.check_monitor(False)
        self.hypr.reload()
        session.check_monitor(True)
        self.assert_restored(session)
        self.assertIn('@61", ', self.hypr.rules()[-1])
        self.assertIn("transform = 1", self.hypr.rules()[-1])

    def test_a_failing_query_or_rule_is_a_warning(self):
        session = self.seen()
        self.hypr.broken = RuntimeError("no answer")
        with self.assertLogs(sd.log, "WARNING"):
            session.check_monitor(True)
        self.hypr.broken = None
        self.hypr.reload()
        self.hypr.fail_eval = True
        with self.assertLogs(sd.log, "WARNING"):
            session.check_monitor(True)
        self.assertFalse(session.stop.is_set())
        self.hypr.fail_eval = False
        session.check_monitor(True)
        self.assert_restored(session)

    def test_a_reset_layout_is_not_saved(self):
        session = self.seen(no_remember_layout=False)
        self.hypr.reload()
        session.close()  # before any check
        self.assertEqual(self.gate.layout("guid-1"), (-800, 100, 1.25))

    def test_a_reset_position_does_not_pass_for_a_move_by_hand(self):
        session = self.seen(no_remember_layout=False)
        session.restored, session.monitor.position = (-800, 100), "-800x100"
        self.hypr.reload()
        session.refit_position(800, 600, 0, False)
        self.assertEqual((session.moved_by_hand, session.monitor.position), (False, "auto-right"))

    def while_querying(self, session, action):
        """Run action while a check after a reload is waiting for hyprctl."""
        self.hypr.reload()
        self.hypr.hold = threading.Event()
        self.addCleanup(self.hypr.hold.set)
        self.hypr.queried.clear()
        check = threading.Thread(target=session.check_monitor, args=(True,), daemon=True)
        check.start()
        self.assertTrue(self.hypr.queried.wait(3))
        other = threading.Thread(target=action, daemon=True)
        other.start()
        time.sleep(0.05)
        before = len(self.hypr.rules())
        self.hypr.hold.set()
        for thread in (check, other):
            thread.join(3)
            self.assertFalse(thread.is_alive())
        return self.hypr.rules()[before:]

    def test_a_rotation_waits_for_the_check(self):
        session = self.seen()
        rules = self.while_querying(
            session, lambda: session.handle(sd.T_ROTATION, rotation(2), b""))
        self.assertEqual(len(rules), 2)
        for rule in rules:
            self.assertIn(USERS, rule)
        self.assertIn("transform = 0", rules[0])
        self.assertIn("transform = 1", rules[1])

    def test_a_new_size_waits_for_the_check(self):
        session = self.seen()
        rules = self.while_querying(session, lambda: self.resize(session))
        self.assertEqual(['mode = "800x600@' in rules[0], 'mode = "640x480@' in rules[1]],
                         [True, True])
        for rule in rules:
            self.assertIn(USERS, rule)

    def resize(self, session):
        data = identification(width=640, height=480)
        session.on_identification(data[:sd.HEADER_SIZE], data[sd.HEADER_SIZE:])

    def rotate(self, session):
        session.handle(sd.T_ROTATION, rotation(2), b"")

    def test_a_new_rule_before_the_check_keeps_the_layout(self):
        for name, change in (("rotation", self.rotate), ("new size", self.resize)):
            with self.subTest(name):
                self.hypr.listed.clear()
                session = self.seen(no_remember_layout=False)
                self.hypr.reload()
                before = len(self.hypr.rules())
                change(session)
                session.check_monitor(True)  # the mode is ours again: nothing to restore
                rules = self.hypr.rules()[before:]
                self.assertEqual(len(rules), 1)
                self.assertIn(USERS, rules[0])
                session.close()
                self.assertEqual(self.gate.layout("guid-1"), (-800, 100, 1.25))

    def test_a_configured_scale_gives_way_to_the_users_over_a_reload(self):
        for check_first in (True, False):
            with self.subTest(check_first=check_first):
                self.hypr.listed.clear()
                session = self.seen(no_remember_layout=False, scale=2.0,
                                    given=frozenset({"scale"}))
                self.hypr.reload()
                if check_first:
                    session.check_monitor(True)
                self.rotate(session)
                self.resize(session)
                self.assertIn(USERS, self.hypr.rules()[-1])
                session.close()
                self.assertEqual(self.gate.layout("guid-1"), (-800, 100, 1.25))

    def test_no_rule_for_a_monitor_that_is_going(self):
        for going in ("remove_monitor", "close"):
            with self.subTest(going):
                self.hypr.hold = None
                self.hypr.listed.clear()
                session = self.seen()
                self.assertEqual(self.while_querying(session, getattr(session, going)), [])
                before = len(self.hypr.rules())
                session.check_monitor(True)
                self.assertEqual(len(self.hypr.rules()), before)
                session.close()


if __name__ == "__main__":
    unittest.main()
