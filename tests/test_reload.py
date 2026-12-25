"""Touch and pen are bound again after Hyprland reloads its configuration."""

import contextlib
import os
import select
import socket
import threading
import time
import unittest
from unittest import mock

from helpers import Case, FakeTransport, FakeUInput, identification, sd, touch, wait_until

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

    def test_view_only(self):
        server = self.serve()
        session = self.started(view_only=True)
        self.assertIsNone(session.watcher)
        self.assertEqual(select.select([server], [], [], 0.1)[0], [])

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


if __name__ == "__main__":
    unittest.main()
