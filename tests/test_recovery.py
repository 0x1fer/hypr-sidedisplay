"""Capture restarts, lost acknowledgements, dead links, teardown, discovery and input."""

import os
import signal
import socket
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

from helpers import (Case, FakeCapturer, FakeTransport, FakeUInput, identification, message,
                     sd, stream_state, tcp_pair, wait_until)

REAL_POPEN = subprocess.Popen
REAL_CAPTURER = sd.Capturer
ENTER = 66


def parts(data):
    return data[:sd.HEADER_SIZE], data[sd.HEADER_SIZE:]


def deliver(session, data):
    hdr, payload = parts(data)
    session.handle(sd.struct.unpack_from("<i", hdr)[0], hdr, payload)


def ack(session):
    deliver(session, message(sd.T_FRAMEBUFFER_ACK))


class ScriptedCapturer(FakeCapturer):
    """Each instance produces `frames` frames and then dies on its own."""
    frames = 0

    def __init__(self, *args):
        super().__init__(*args)
        self.left = type(self).frames

    def grab(self, full):
        if not self.left:
            raise EOFError("sdcap exited")
        self.left -= 1
        return b"frame", 800, 600, 0, 0, 800, 600


class BusyCapturer(FakeCapturer):
    """A screen that changes all the time."""

    def grab(self, full):
        if self.released.is_set():
            raise EOFError("capturer closed")
        return b"full" if full else b"delta", 800, 600, 0, 0, 800, 600


class Base(Case):
    def usb(self, window=3, **ident):
        transport = FakeTransport(trusted=True)
        session = self.session(transport, window=window)
        session.on_identification(*parts(identification(**ident)))
        return session, transport


class Capture(Base):
    def setUp(self):
        super().setUp()
        self.patch("ACK_TIMEOUT", 30.0)     # nothing is acknowledged here

    def scripted(self, frames, preferred):
        self.patch("Capturer", type("Scripted", (ScriptedCapturer,), {"frames": frames}))
        with self.assertLogs("sidedisplay", "WARNING") as logs:
            session, transport = self.usb(window=100, preferred=preferred)
            self.assertTrue(transport.was_shut_down.wait(3))
        session.close()
        self.assertTrue(all(c.closed for c in FakeCapturer.instances))
        return [c.codec for c in FakeCapturer.instances], "\n".join(logs.output)

    def test_h264_that_never_produced_a_frame_falls_back(self):
        codecs, logs = self.scripted(0, 4)
        self.assertEqual(codecs, ["h264"] + ["jpeg"] * 4)
        self.assertIn("falling back to MJPEG", logs)

    def test_h264_that_worked_is_restarted_a_limited_number_of_times(self):
        codecs, logs = self.scripted(2, 4)
        self.assertEqual(codecs, ["h264"] * 4)
        self.assertNotIn("MJPEG", logs)
        self.assertIn("4 times", logs)

    def test_mjpeg_restarts_are_limited_too(self):
        for frames in (0, 1):
            with self.subTest(frames):
                FakeCapturer.instances = []
                self.assertEqual(self.scripted(frames, 3)[0], ["jpeg"] * 4)

    def test_old_deaths_do_not_count(self):
        self.patch("RESTART_WINDOW", 0.0)
        self.patch("Capturer", type("Scripted", (ScriptedCapturer,), {"frames": 1}))
        with self.assertLogs("sidedisplay", "WARNING"):
            session, transport = self.usb(window=100)
            wait_until(lambda: len(FakeCapturer.instances) > 8, what="restarts")
            session.close()

    def test_only_the_stream_thread_creates_capturers(self):
        threads = []

        class Recording(FakeCapturer):
            def __init__(self, *args):
                super().__init__(*args)
                threads.append(threading.current_thread())

        self.patch("Capturer", Recording)
        session, _ = self.usb()
        wait_until(lambda: threads, what="capturer")
        session.on_identification(*parts(identification(quality=20)))
        wait_until(lambda: len(threads) > 1, what="new capturer")
        self.assertEqual(set(threads), {session.threads[0]})

    def test_no_frame_is_sent_while_paused(self):
        release, entered = threading.Event(), threading.Event()

        class Damage(FakeCapturer):
            def grab(self, full):
                if full:
                    return b"full", 800, 600, 0, 0, 800, 600
                entered.set()
                release.wait(3)
                release.clear()
                return b"delta", 800, 600, 0, 0, 800, 600

            def interrupt(self):
                super().interrupt()
                release.set()

        self.patch("Capturer", Damage)
        session, transport = self.usb()
        self.assertTrue(entered.wait(3))
        deliver(session, stream_state(sd.STREAM_PAUSE))
        release.set()                                   # damage while paused
        time.sleep(0.15)
        self.assertEqual(transport.frames, [b"full"])

    def test_interrupt_ends_a_blocked_grab_of_the_real_capturer(self):
        helper = os.path.join(self.tmp.name, "helper")
        with open(helper, "w") as f:
            f.write(f"#!{sys.executable} -I\nimport time\ntime.sleep(30)\n")
        os.chmod(helper, 0o700)
        self.patch("SDCAP", helper)
        self.patch_popen(REAL_POPEN)
        capturer = REAL_CAPTURER("output", 70, 2, "jpeg")
        self.addCleanup(capturer.close)
        threading.Timer(0.05, capturer.interrupt).start()
        with self.assertRaises((EOFError, OSError)):
            capturer.grab(False)


class Acknowledgements(Base):
    def setUp(self):
        super().setUp()
        self.patch("ACK_TIMEOUT", 0.15)
        self.patch("PROBE_INTERVAL", 0.4)
        self.patch("WATCH_INTERVAL", 0.02)

    def test_static_screen_is_probed_until_acknowledged(self):
        with self.assertLogs("sidedisplay", "INFO") as logs:
            session, transport = self.usb()
            wait_until(lambda: len(transport.frames) == 2, timeout=1.0, what="first probe")
            start = time.monotonic()
            wait_until(lambda: len(transport.frames) == 4, what="further probes")
            self.assertGreater(time.monotonic() - start, 0.7)   # two probe intervals
            ack(session)
            time.sleep(0.6)
            self.assertEqual(len(transport.frames), 4)
        text = "\n".join(logs.output)
        self.assertEqual(text.count("stopped acknowledging"), 1)
        self.assertEqual(text.count("acknowledges frames again"), 1)

    def test_acknowledged_static_screen_is_left_alone(self):
        session, transport = self.usb()
        wait_until(lambda: transport.frames, what="frame")
        ack(session)
        time.sleep(0.5)
        self.assertEqual(len(transport.frames), 1)
        self.assertEqual(len(FakeCapturer.instances), 1)

    def test_no_delta_frames_between_probes(self):
        self.patch("Capturer", BusyCapturer)
        with self.assertLogs("sidedisplay", "WARNING"):
            session, transport = self.usb()
            wait_until(lambda: len(transport.frames) >= 5, what="probes")
        self.assertEqual(transport.frames[:5], [b"full", b"delta", b"delta", b"full", b"full"])
        ack(session)
        wait_until(lambda: transport.frames[-1] == b"delta", what="normal streaming")


class DeadLink(Case):
    def setUp(self):
        super().setUp()
        self.patch("SILENCE_TIMEOUT", 0.3)

    def streaming(self):
        v = self.viewer(approval="off")
        v.send(identification())
        v.read_until(sd.T_FRAMEBUFFER)
        return v

    def pong(self, v):
        v.send(message(sd.T_PING, fields=[(12, "<I", 2)]))

    def test_silent_viewer_that_answered_pings_is_dropped(self):
        v = self.streaming()
        with self.assertLogs("sidedisplay", "WARNING") as logs:
            self.pong(v)
            v.read_to_end()
            v.thread.join(3)
        self.assertTrue(v.session.closed)
        self.assertIn("sent nothing", "\n".join(logs.output))

    def test_viewer_that_never_answered_pings_is_kept(self):
        v = self.streaming()
        v.thread.join(0.7)
        self.assertTrue(v.thread.is_alive())

    def test_any_byte_counts(self):
        v = self.streaming()
        self.pong(v)
        data = message(99)
        for i in range(6):
            v.send(data[i:i + 1])
            v.thread.join(0.1)
        self.assertTrue(v.thread.is_alive())


class Teardown(Case):
    def stalled_viewer(self):
        """A loopback client that never reads, with a frame too large for the buffers."""
        class Huge(FakeCapturer):
            def grab(self, full):
                if full and not self.released.is_set():
                    return bytes(16 * 1024 * 1024), 800, 600, 0, 0, 800, 600
                return super().grab(full)

        self.patch("Capturer", Huge)
        client, server, addr = tcp_pair()
        self.addCleanup(client.close)
        client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        transport = sd.TcpTransport(server, addr)
        transport.trusted = True
        return client, transport

    def test_disconnect_does_not_block_on_a_full_buffer(self):
        client, server, addr = tcp_pair()
        self.addCleanup(client.close)
        session = self.session(sd.TcpTransport(server, addr))
        server.setblocking(False)
        try:
            while True:
                server.send(bytes(65536))
        except BlockingIOError:
            pass
        server.setblocking(True)
        start = time.monotonic()
        session.send_disconnect()
        self.assertLess(time.monotonic() - start, 0.3)

    def test_close_is_not_held_up_by_a_stalled_send(self):
        client, transport = self.stalled_viewer()
        session = self.session(transport)
        session.on_identification(*parts(identification()))
        wait_until(session.send_lock.locked, what="send")
        time.sleep(0.05)
        start = time.monotonic()
        session.close()
        self.assertLess(time.monotonic() - start, 2.0)
        self.assertEqual(self.hypr.count("output", "remove"), 1)

    def test_transport_is_closed_only_after_the_reader_left(self):
        inside, violations = threading.Event(), []

        class Usb(FakeTransport):
            trusted = True
            reading = False

            def recv_exact(self, n):
                self.reading = True
                inside.set()
                self.was_shut_down.wait(3)
                time.sleep(0.2)                         # a bulk transfer returns later
                self.reading = False
                raise ConnectionError("shut down")

            def close(self):
                if self.reading:
                    violations.append("closed during a read")
                super().close()

        transport = Usb()
        session = self.session(transport)
        reader = threading.Thread(target=session.run, daemon=True)
        reader.start()
        self.assertTrue(inside.wait(3))
        session.close()
        reader.join(3)
        self.assertTrue(transport.closed)
        self.assertEqual(violations, [])

    def test_sigterm_removes_the_monitor_of_a_stalled_viewer(self):
        client, transport = self.stalled_viewer()
        for number in (signal.SIGTERM, signal.SIGINT):
            self.addCleanup(signal.signal, number, signal.getsignal(number))
        started = []

        class Watcher:
            def __init__(self, start_session, stop, approval):
                self.start_session = start_session

            def join(self, timeout=None):
                pass

            def start(self):
                self.start_session(transport)

        def terminate():
            wait_until(lambda: started and transport.sock.fileno() >= 0, what="start")
            time.sleep(0.3)                             # the send is stuck by now
            started.append(time.monotonic())
            os.kill(os.getpid(), signal.SIGTERM)

        def ready(*args):
            if not started:
                started.append(True)
                client.sendall(identification())
                killer.start()
            time.sleep(0.02)
            return [], [], []

        killer = threading.Thread(target=terminate, daemon=True)
        args = sd.parse_args(["--no-discovery"])
        import usb_aoa
        with mock.patch.object(usb_aoa, "UsbWatcher", Watcher), \
                mock.patch.object(sd, "parse_args", return_value=args), \
                mock.patch.object(sd, "check_environment"), \
                mock.patch.object(sd.logging, "basicConfig"), \
                mock.patch.object(sd.socket, "socket"), \
                mock.patch.object(sd.select, "select", ready):
            sd.main()
        self.assertLess(time.monotonic() - started[-1], 3.0)
        self.assertEqual(self.hypr.count("output", "remove"), 1)
        self.assertTrue(all(c.closed for c in FakeCapturer.instances))
        self.assertTrue(all(d.closed for d in FakeUInput.instances))


class Setup(Case):
    def test_input_device_failure_removes_monitor_and_devices(self):
        for failing in ("touch", "keyboard"):
            with self.subTest(failing):
                FakeUInput.instances = []
                self.hypr.calls = []

                class Failing(FakeUInput):
                    def __init__(self, name, **kwargs):
                        if failing in name:
                            raise OSError("no uinput")
                        super().__init__(name, **kwargs)

                self.patch("UInputDevice", Failing)
                session = self.session(FakeTransport(trusted=True))
                with self.assertRaises(OSError):
                    session.on_identification(*parts(identification()))
                self.assertEqual(self.hypr.count("output", "remove"), 1)
                self.assertTrue(all(d.closed for d in FakeUInput.instances))
                session.close()
                self.assertEqual(self.hypr.count("output", "remove"), 1)


class Discovery(Case):
    def run_loop(self, sock, addresses):
        stop = threading.Event()
        requests = [(sd.DISCOVERY_REQUEST, (ip, 1)) for ip in addresses]

        def recvfrom(_):
            if requests:
                item = requests.pop(0)
                return item
            stop.set()
            raise socket.timeout

        sock.recvfrom.side_effect = recvfrom
        with mock.patch.object(sd.socket, "socket", return_value=sock):
            sd.discovery_loop("host", sd.PORT, stop)

    def test_receive_and_send_errors_are_logged_once(self):
        self.patch("DISCOVERY_RETRY", 0.0)
        sock = mock.Mock()
        sock.sendto.side_effect = OSError("unreachable")
        with self.assertLogs("sidedisplay", "WARNING") as logs:
            self.run_loop(sock, ["192.0.2.1"] * 5)
        self.assertEqual(sock.sendto.call_count, 5)
        self.assertEqual(len(logs.output), 1)
        stop = threading.Event()
        errors = [OSError("down"), OSError("down")]

        def recvfrom(_):
            if errors:
                raise errors.pop()
            stop.set()
            raise socket.timeout

        sock.recvfrom.side_effect = recvfrom
        with mock.patch.object(sd.socket, "socket", return_value=sock), \
                self.assertLogs("sidedisplay", "WARNING") as logs:
            sd.discovery_loop("host", sd.PORT, stop)
        self.assertEqual(len(logs.output), 1)

    def test_bind_failure_is_one_line(self):
        sock = mock.Mock()
        sock.bind.side_effect = OSError("address in use")
        with mock.patch.object(sd.socket, "socket", return_value=sock), \
                self.assertLogs("sidedisplay", "ERROR") as logs:
            sd.discovery_loop("host", sd.PORT, threading.Event())
        self.assertEqual(len(logs.records), 1)
        self.assertNotIn("\n", logs.output[0])

    def test_remembered_addresses_are_bounded(self):
        self.patch("MAX_DISCOVERY_SEEN", 2)
        with self.assertLogs("sidedisplay", "INFO") as logs:
            self.run_loop(mock.Mock(), ["a", "b", "b", "c", "a"])
        self.assertEqual([line.rsplit(" ", 1)[1] for line in logs.output], ["a", "b", "c", "a"])


class MultiTouch(Case):
    def setUp(self):
        super().setUp()
        self.screen = sd.TouchScreen("touch")
        self.touching = self.session(FakeTransport(trusted=True))
        self.touching.touch = self.screen

    def touch(self, action, pid, extras=()):
        fields = [(8, "<iiii", 10, 10, 800, 600), (24, "<hh", action, pid),
                  (32, "<i", len(extras))]
        fields += [(36 + 12 * i, "<iihh", 20, 20, a, p) for i, (p, a) in enumerate(extras)]
        deliver_input = message(sd.T_INPUT_TOUCH, fields=fields)
        self.touching.on_touch(deliver_input[:sd.HEADER_SIZE])

    def two_fingers(self):
        self.touch(3, 0)
        self.touch(3, 1, [(0, 1)])
        self.assertEqual(sorted(self.screen.active), [0, 1])

    def test_one_of_two_fingers_is_lifted(self):
        for lifted, other in ((0, 1), (1, 0)):
            with self.subTest(lifted):
                self.two_fingers()
                self.touch(5, lifted, [(other, 1)])
                self.assertEqual(list(self.screen.active), [other])
                self.touch(5, other)
                self.assertEqual(self.screen.active, {})

    def test_extra_pointers_that_are_up_are_lifted_one_by_one(self):
        # Whatever the main pointer does: down, move or up.
        for action, remaining in ((3, [0]), (1, [0]), (5, [])):
            with self.subTest(action):
                self.touch(4, 0)
                self.two_fingers()
                self.touch(3, 2, [(0, 1), (1, 1)])
                slot = self.screen.active[0]
                self.touch(1, 0, [(1, 5), (2, 1)])
                self.assertEqual(sorted(self.screen.active), [0, 2])
                self.touch(action, 0, [(2, 5)])
                self.assertEqual(list(self.screen.active), remaining)
                if remaining:
                    self.assertEqual(self.screen.active[0], slot)

    def test_an_extra_entry_for_the_main_pointer_is_ignored(self):
        self.two_fingers()
        self.touch(1, 0, [(0, 5), (1, 1)])
        self.assertEqual(sorted(self.screen.active), [0, 1])

    def test_single_touch_up_lifts_all(self):
        self.two_fingers()
        self.touch(4, 0, [(1, 1)])
        self.assertEqual(self.screen.active, {})


class Typing(Case):
    """wtype and uinput keys are applied in the order they arrived."""

    def setUp(self):
        super().setUp()
        test = self
        self.log = []                   # ("text", s) and ("key", code, value)
        self.release = threading.Event()
        self.release.set()
        self.started = threading.Event()
        self.processes = []

        class Wtype:
            def __init__(self, argv, **kwargs):
                self.text, self.killed, self.reaped = argv[-1], False, False
                test.processes.append(self)
                test.started.set()

            def wait(self, timeout=None):
                if not self.killed and not test.release.wait(timeout):
                    raise subprocess.TimeoutExpired("wtype", timeout)
                if not self.killed and not self.reaped:
                    test.log.append(("text", self.text))
                self.reaped = True

            def kill(self):
                self.killed = True

        class Device(FakeUInput):
            def emit(self, events):
                test.log.extend(("key", c, v) for t, c, v in events if t == sd.EV_KEY)

        self.patch_popen(Wtype)
        self.patch("UInputDevice", Device)
        with mock.patch.object(sd.shutil, "which", return_value="/usr/bin/wtype"):
            self.keyboard = sd.Keyboard("keyboard")
        self.addCleanup(self.close)
        self.closed = False

    def close(self):
        if not self.closed:
            self.closed = True
            self.keyboard.close()

    def char(self, c):
        self.keyboard.key(0, 4, ord(c))

    def test_order_is_kept_and_text_is_merged(self):
        self.release.clear()
        self.char("a")
        self.assertTrue(self.started.wait(3))
        self.char("b")
        self.char("c")
        self.keyboard.key(ENTER, 0x8000, 0)
        time.sleep(0.05)
        self.assertEqual(self.log, [])
        self.release.set()
        wait_until(lambda: len(self.log) == 4, what="input")
        self.assertEqual(self.log, [("text", "a"), ("text", "bc"), ("key", 28, 1),
                                    ("key", 28, 0)])
        self.assertTrue(all(p.reaped for p in self.processes))

    def test_a_hanging_wtype_is_killed_and_reaped(self):
        self.patch("WTYPE_TIMEOUT", 0.1)
        self.release.clear()
        with self.assertLogs("sidedisplay", "WARNING"):
            self.char("a")
            self.keyboard.key(ENTER, 0, 0)
            wait_until(lambda: self.log, what="the next key")
        self.assertTrue(self.processes[0].killed and self.processes[0].reaped)

    def test_queue_is_bounded_but_releases_get_through(self):
        self.patch("MAX_KEY_QUEUE", 4)
        self.keyboard.key(ENTER, 0, 0)
        wait_until(lambda: self.log, what="press")
        self.release.clear()
        self.char("a")
        self.assertTrue(self.started.wait(3))
        with self.assertLogs("sidedisplay", "WARNING"):
            for _ in range(20):
                self.char("x")
        self.keyboard.key(ENTER, 2, 0)
        self.assertEqual(len(self.keyboard.queue), 5)
        self.release.set()
        wait_until(lambda: ("key", 28, 0) in self.log, what="release")

    def test_close_drops_the_queue_and_releases_keys(self):
        self.keyboard.key(ENTER, 0, 0)
        wait_until(lambda: self.log, what="press")
        self.release.clear()
        self.char("a")
        self.assertTrue(self.started.wait(3))
        self.keyboard.key(29, 0x8000, 0)
        start = time.monotonic()
        self.close()
        self.assertLess(time.monotonic() - start, 0.5)
        self.assertEqual(self.log, [("key", 28, 1), ("key", 28, 0)])
        self.assertTrue(self.processes[0].killed and self.processes[0].reaped)
        self.assertFalse(self.keyboard.worker.is_alive())
        self.assertTrue(self.keyboard.dev.closed)


if __name__ == "__main__":
    unittest.main()
