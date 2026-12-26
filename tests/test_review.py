"""Stale frames, hyprctl time limits, shutdown and TCP liveness."""

import socket
import subprocess
import threading
import time
import types
import unittest
from unittest import mock

from helpers import (Case, FakeCapturer, FakeTransport, identification, rotation, sd,
                     stream_state, tcp_pair, wait_until)

REAL_HYPR = sd.hypr


def parts(data):
    return data[:sd.HEADER_SIZE], data[sd.HEADER_SIZE:]


def deliver(session, data):
    hdr, payload = parts(data)
    session.handle(sd.struct.unpack_from("<i", hdr)[0], hdr, payload)


class Base(Case):
    def usb_session(self):
        transport = FakeTransport(trusted=True)
        session = self.session(transport)
        deliver(session, identification())
        return session, transport


class StaleFrames(Base):
    def setUp(self):
        super().setUp()
        self.patch("ACK_TIMEOUT", 30.0)     # nothing is acknowledged here

    def static_screen(self):
        session, transport = self.usb_session()
        wait_until(lambda: FakeCapturer.instances, what="capturer")
        self.assertTrue(FakeCapturer.instances[0].waiting_for_damage.wait(3))
        return session, transport

    def test_rotation_ends_the_wait_for_damage(self):
        session, transport = self.static_screen()
        deliver(session, rotation(2))
        wait_until(lambda: len(transport.frames) == 2, timeout=1.0, what="frame after rotation")

    def test_unchanged_rotation_does_not_interrupt(self):
        session, transport = self.static_screen()
        deliver(session, rotation(1))
        self.assertFalse(FakeCapturer.instances[0].interrupted)
        self.assertFalse(session.need_full.is_set())

    def held_grab(self, full):
        """The first grab of that kind returns only when told to, whatever happens meanwhile:
        its data was already on the way."""
        state = types.SimpleNamespace(entered=threading.Event(), release=threading.Event())
        self.addCleanup(state.release.set)

        class Held(FakeCapturer):
            def grab(self, wanted):
                if wanted == full and not state.entered.is_set():
                    state.entered.set()
                    state.release.wait(3)
                    return b"stale", 800, 600, 0, 0, 800, 600
                return super().grab(wanted)

        self.patch("Capturer", Held)
        return state

    def pause_play(self, session):
        deliver(session, stream_state(sd.STREAM_PAUSE))
        deliver(session, stream_state(sd.STREAM_PLAY))

    def rotate(self, session):
        deliver(session, rotation(3))

    def change_settings_and_back(self, session):
        deliver(session, identification(quality=30))
        deliver(session, identification())

    def test_a_grab_started_before_a_change_is_not_sent(self):
        for full in (True, False):
            for change in (self.pause_play, self.rotate, self.change_settings_and_back):
                with self.subTest(change.__name__, full=full):
                    state = self.held_grab(full)
                    session, transport = self.usb_session()
                    self.assertTrue(state.entered.wait(3))
                    change(session)
                    state.release.set()
                    expected = [b"frame"] if full else [b"frame", b"frame"]
                    wait_until(lambda: transport.frames.count(b"frame") == len(expected),
                               what="full frame after the change")
                    self.assertEqual(transport.frames, expected)
                    session.close()

    def test_a_frame_waiting_for_the_send_lock_is_checked_after_getting_it(self):
        delta_entered, delta_ready = threading.Event(), threading.Event()
        self.addCleanup(delta_ready.set)

        class OneDelta(FakeCapturer):
            def grab(self, full):
                if not full and not delta_entered.is_set():
                    delta_entered.set()
                    delta_ready.wait(3)
                    return b"delta", 800, 600, 0, 0, 800, 600
                return super().grab(full)

        class WatchedLock:
            def __init__(self):
                self.lock = threading.Lock()
                self.watched, self.wanted = None, threading.Event()

            def __enter__(self):
                if threading.current_thread() is self.watched:
                    self.wanted.set()
                self.lock.acquire()

            def __exit__(self, *exc):
                self.lock.release()

            def acquire(self, *args, **kwargs):
                return self.lock.acquire(*args, **kwargs)

            def release(self):
                self.lock.release()

        self.patch("Capturer", OneDelta)
        transport = FakeTransport(trusted=True)
        session = self.session(transport)
        send_lock = session.send_lock = WatchedLock()
        deliver(session, identification(preferred=4))
        self.assertTrue(delta_entered.wait(3))
        with send_lock:     # as held by a ping that is being sent
            send_lock.watched = session.threads[0]      # the stream thread
            delta_ready.set()
            self.assertTrue(send_lock.wanted.wait(3))
            self.pause_play(session)
        wait_until(lambda: transport.frames.count(b"frame") == 2, what="full frame after play")
        self.assertEqual(transport.frames, [b"frame", b"frame"])
        self.assertEqual(len(session.sent_times), 1)    # only the frame sent since play

    def test_a_stuck_frame_blocks_neither_the_viewer_messages_nor_close(self):
        sending, returned = threading.Event(), threading.Event()

        class Stuck(FakeTransport):
            def send(self, header, payload=b""):
                if payload:
                    sending.set()
                    self.was_shut_down.wait(5)
                    returned.set()
                    raise OSError("shut down")
                super().send(header, payload)

        session = self.session(Stuck(trusted=True))
        deliver(session, identification())
        self.assertTrue(sending.wait(3))
        self.pause_play(session)
        deliver(session, sd.header(sd.T_FRAMEBUFFER_ACK))
        self.assertFalse(returned.is_set(), "a viewer message waited for the send")
        start = time.monotonic()
        session.close()
        self.assertLess(time.monotonic() - start, 2.0)
        self.assertTrue(session.transport.closed)

    def test_probes_slower_than_the_watcher_are_not_thrown_away(self):
        class Slow(FakeCapturer):
            def grab(self, full):
                if full and not self.released.is_set():
                    time.sleep(0.1)
                return super().grab(full)

        self.patch("Capturer", Slow)
        self.patch("ACK_TIMEOUT", 0.15)
        self.patch("PROBE_INTERVAL", 0.3)
        self.patch("WATCH_INTERVAL", 0.02)
        with self.assertLogs("sidedisplay", "WARNING"):
            _, transport = self.usb_session()
            wait_until(lambda: len(transport.frames) >= 3, what="probes")


class Hyprctl:
    """Stands in for subprocess.run of hyprctl; a hanging one lasts exactly its time limit."""

    def __init__(self):
        self.calls = []             # (arguments, time limit)
        self.hang = set()           # commands ("output create", "eval", ...) that hang

    def __call__(self, argv, timeout=None, **kwargs):
        if timeout is None:
            raise AssertionError(f"no time limit for {argv}")
        args = argv[1:]
        self.calls.append((args, timeout))
        command = " ".join(args[:2]) if args[0] == "output" else args[0]
        if command in self.hang:
            time.sleep(timeout)
            raise subprocess.TimeoutExpired(argv, timeout)
        out = "[]" if args[0] == "monitors" else "ok"
        return subprocess.CompletedProcess(argv, 0, out, "")


class HyprTimeouts(Base):
    TIME_LIMIT = 20

    def setUp(self):
        super().setUp()
        self.patch("hypr", REAL_HYPR)
        self.hyprctl = Hyprctl()
        p = mock.patch.object(sd.subprocess, "run", self.hyprctl)
        p.start()
        self.addCleanup(p.stop)

    def test_every_call_has_a_time_limit(self):
        session, _ = self.usb_session()
        deliver(session, rotation(2))
        session.close()
        limits = {" ".join(args[:2]) if args[0] == "output" else args[0]: limit
                  for args, limit in self.hyprctl.calls}
        # The last look at the monitors is the one after a rule, with the shorter limit.
        self.assertEqual(limits, {"monitors": sd.LAYOUT_TIMEOUT, "output create": 5.0, "eval": 5.0,
                                  "output remove": 2.0})

    def test_a_timeout_is_a_runtime_error(self):
        self.patch("HYPR_TIMEOUT", 0.05)
        self.hyprctl.hang = {"eval"}
        with self.assertRaises(RuntimeError):
            sd.hypr("eval", "x")

    def test_a_create_that_timed_out_is_removed(self):
        self.patch("HYPR_TIMEOUT", 0.05)
        self.hyprctl.hang = {"output create"}
        session = self.session(FakeTransport(trusted=True))
        with self.assertRaises(RuntimeError):
            deliver(session, identification())
        self.assertEqual([args[1] for args, _ in self.hyprctl.calls if args[0] == "output"],
                         ["create", "remove"])

    def test_failing_removal_is_logged_in_one_line(self):
        self.patch("HYPR_REMOVE_TIMEOUT", 0.05)
        session, _ = self.usb_session()
        self.hyprctl.hang = {"output remove"}
        with self.assertLogs("sidedisplay", "ERROR") as logs:
            session.close()
        self.assertEqual(len(logs.records), 1)
        self.assertNotIn("\n", logs.output[0])

    def test_refused_removal_is_logged_in_one_line(self):
        session, _ = self.usb_session()

        def refuse(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, "no such\noutput", "")

        with mock.patch.object(sd.subprocess, "run", refuse), \
                self.assertLogs("sidedisplay", "ERROR") as logs:
            session.close()
        self.assertEqual(len(logs.records), 1)
        self.assertNotIn("\n", logs.output[0])

    def test_shutdown_with_hanging_hyprctl_and_many_sessions(self):
        self.shut_down_while_hyprctl_hangs()

    def test_shutdown_with_hanging_hyprctl_while_positions_are_remembered(self):
        self.shut_down_while_hyprctl_hangs(no_remember_layout=False)

    def shut_down_while_hyprctl_hangs(self, **args):
        class Waiting(FakeTransport):
            def recv_exact(self, n):
                self.was_shut_down.wait(15)
                raise ConnectionError("shut down")

        sessions, stuck = [], []
        for n in range(10):
            session = self.session(Waiting(ip=f"192.0.2.{n + 1}", trusted=True), **args)
            deliver(session, identification())
            if n < 2:       # the others have no thread of their own that would clean up
                session.thread = threading.Thread(target=session.run, daemon=True)
                session.thread.start()
            sessions.append(session)
        for session in sessions:            # no farewell can be sent either
            session.send_lock.acquire()
            stuck.append(session.send_lock)
        release = threading.Timer(3.0, lambda: [lock.release() for lock in stuck])
        release.start()
        self.addCleanup(release.join)
        self.hyprctl.hang = {"output remove", "eval", "monitors", "output create"}
        with self.assertLogs("sidedisplay", "ERROR") as logs:
            start = time.monotonic()
            sd.end_sessions(sessions)
            elapsed = time.monotonic() - start
        self.assertLess(elapsed, 15.0)
        removed = [args[2] for args, _ in self.hyprctl.calls if args[:2] == ["output", "remove"]]
        self.assertEqual(sorted(removed), sorted(s.monitor_name for s in sessions))
        self.assertEqual(len([r for r in logs.records if "cannot remove" in r.getMessage()]), 10)
        for session in sessions:
            self.assertTrue(session.done.wait(5))


class Liveness(Case):
    def test_kernel_notices_a_dead_peer(self):
        client, server, addr = tcp_pair()
        self.addCleanup(client.close)
        self.addCleanup(server.close)
        sd.TcpTransport(server, addr)
        self.assertEqual(server.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE), 1)
        for name, value in (("TCP_KEEPIDLE", 10), ("TCP_KEEPINTVL", 5), ("TCP_KEEPCNT", 4),
                            ("TCP_USER_TIMEOUT", 30000)):
            with self.subTest(name):
                self.assertEqual(server.getsockopt(socket.IPPROTO_TCP, getattr(socket, name)),
                                 value)


if __name__ == "__main__":
    unittest.main()
