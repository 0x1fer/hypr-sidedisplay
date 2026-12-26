"""The control socket and the "status" and "disconnect" commands."""

import contextlib
import io
import json
import os
import socket
import stat
import threading
import time
import unittest
from unittest import mock

from helpers import (KEY_A, KEY_B, LINUX_A, LINUX_B, Case, FakeTransport, FakeUInput,
                     identification, key, message, sd, stream_state, touch, wait_until)


def pen():
    """The tip on the surface."""
    return message(sd.T_INPUT_PEN, fields=[(8, "<ii", 800, 600), (16, "<ff", 10.0, 10.0),
                                           (32, "<f", 0.5), (36, "<B", 1)])


class ControlCase(Case):
    def setUp(self):
        super().setUp()
        self.patch("CONTROL_TIMEOUT", 0.3)
        self.patch("CONTROL_CLIENT_TIMEOUT", 2.0)
        self.sessions = []

    def server(self):
        server = sd.ControlServer(lambda: list(self.sessions))
        self.addCleanup(server.close)
        server.start()
        return server

    def client(self):
        sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(sock.close)
        sock.settimeout(3)
        sock.connect(sd.control_socket_path())
        return sock

    def raw(self, data):
        sock = self.client()
        sock.sendall(data)
        return json.loads(sock.makefile("rb").read())

    def command(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                mock.patch.object(sd.sys, "argv", ["sidedisplay.py", *argv]):
            sd.main()
        return out.getvalue()

    def connected(self, model="Pixel Tablet", **args):
        v = self.viewer(ip=f"192.0.2.{len(self.sessions) + 1}", **args)
        self.sessions.append(v.session)
        v.send(identification(model=model))
        return v


class Status(ControlCase):
    def test_fields_and_states(self):
        self.server()
        v = self.connected(model="Evil\u202e\x1b[2J tab")
        v.consumed()
        self.prompt()
        wait_until(lambda: self.sessions[0].status(), what="identification")
        [found] = json.loads(self.command("status", "--json"))
        self.assertEqual(found["state"], "approval")
        self.assertEqual(found["model"], "Evil[2J tab")
        self.assertIsNone(found["monitor"])
        self.assertEqual((found["link"], found["width"], found["height"], found["codec"]),
                         ("ip", 800, 600, "mjpeg"))
        self.assertEqual((found["id"], found["view_only"]), (v.session.number, False))
        self.assertIsNone(found["fps"])
        self.approve(v)
        [found] = json.loads(self.command("status", "--json"))
        self.assertEqual(found["state"], "streaming")
        self.assertTrue(found["monitor"].startswith("SIDEDISPLAY-"))
        v.send(stream_state(sd.STREAM_PAUSE))
        wait_until(lambda: not v.session.playing.is_set(), what="pause")
        self.assertIn("paused", self.command("status"))

    def test_usb_link_and_no_viewers(self):
        self.server()
        self.assertEqual(self.command("status"), "no viewers connected\n")
        transport = FakeTransport(trusted=True)
        del transport.ip
        session = self.session(transport)
        self.sessions.append(session)
        self.assertEqual(json.loads(self.command("status", "--json")), [])  # not identified
        data = identification()
        session.on_identification(data[:sd.HEADER_SIZE], data[sd.HEADER_SIZE:])
        self.assertEqual(json.loads(self.command("status", "--json"))[0]["link"], "usb")

    def test_no_server(self):
        for argv in (("status",), ("disconnect", "all")):
            with self.subTest(argv), self.assertRaises(SystemExit) as exit_:
                self.command(*argv)
            self.assertIn("not running", exit_.exception.code)  # a message: status 1


class Disconnect(ControlCase):
    def test_one_session(self):
        self.server()
        first, second = self.connected(), self.connected()
        self.approve(first, 0)
        self.approve(second, 1)
        number = first.session.number
        self.assertEqual(self.command("disconnect", str(number)), f"disconnected {number}\n")
        self.assertIn(sd.T_DISCONNECT, first.read_to_end())
        self.assertTrue(first.session.done.wait(3))
        self.assertTrue(all(d.closed for d in FakeUInput.instances[:3]))
        self.assertFalse(second.session.closed)

    def test_a_viewer_waiting_for_approval(self):
        self.server()
        v = self.connected()
        prompt = self.prompt()
        self.assertIn("disconnected", self.command("disconnect", "all"))
        self.assertIn(sd.T_DISCONNECT, v.read_to_end())
        self.assertTrue(v.session.done.wait(3))
        self.assertTrue(prompt.reaped)
        self.assert_nothing_created()

    def test_unknown_id(self):
        self.server()
        for target in ("999999", "x"):
            with self.subTest(target), self.assertRaises(SystemExit) as exit_:
                self.command("disconnect", target)
            self.assertIn("no session", exit_.exception.code)

    def test_a_stuck_session_is_not_waited_for(self):
        self.patch("CLOSE_TIMEOUT", 0.1)
        self.patch("DISCONNECT_TIMEOUT", 1.0)
        self.server()
        session = self.session(FakeTransport(trusted=True))
        self.sessions.append(session)
        session.send_lock.acquire()  # a send that never returns
        session.state_lock.acquire()
        self.addCleanup(session.state_lock.release)
        started = time.monotonic()
        self.command("disconnect", str(session.number))
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(json.loads(self.command("status", "--json")), [])
        self.assertTrue(session.done.wait(4))
        session.send_lock.release()


class NoInputAfterTheAnswer(ControlCase):
    def held_end(self):
        """Nothing is torn down: only what disconnect() does itself counts."""
        p = mock.patch.object(sd.Session, "end", lambda session: None)
        p.start()
        self.addCleanup(p.stop)

    def deliver(self, session, data):
        session.handle(sd.struct.unpack_from("<i", data)[0], data[:sd.HEADER_SIZE],
                       data[sd.HEADER_SIZE:])

    def streaming(self):
        session = self.session(FakeTransport(trusted=True))
        self.sessions.append(session)
        self.deliver(session, identification())
        return session

    def input_events(self):
        return [event for d in FakeUInput.instances for event in d.events]

    def test_input_is_ignored_from_the_answer_on(self):
        self.held_end()
        self.server()
        session = self.streaming()
        self.command("disconnect", "all")
        for data in (key(KEY_A), touch(), pen()):
            self.deliver(session, data)
        time.sleep(0.05)
        self.assertEqual(self.input_events(), [])

    def test_queued_keys_are_dropped(self):
        inside, resume = threading.Event(), threading.Event()
        self.addCleanup(resume.set)

        class Slow(FakeUInput):
            def emit(self, events):
                inside.set()
                resume.wait(3)
                super().emit(events)

        self.patch("UInputDevice", Slow)
        self.held_end()
        self.server()
        session = self.streaming()
        self.deliver(session, key(KEY_A))
        self.assertTrue(inside.wait(3))
        self.deliver(session, key(KEY_B))       # waits behind the first one
        timer = threading.Timer(0.05, resume.set)
        timer.start()
        self.addCleanup(timer.cancel)
        self.command("disconnect", "all")
        self.assertEqual(self.key_events(), [(LINUX_A, 1)])  # finished, not still to come
        session.keyboard.worker.join(3)
        self.assertEqual(self.key_events(), [(LINUX_A, 1)])

    def test_nothing_is_pressed_after_a_stuck_key(self):
        inside, resume = threading.Event(), threading.Event()
        self.addCleanup(resume.set)

        class Stuck(FakeUInput):
            def emit(self, events):
                inside.set()
                resume.wait(3)
                super().emit(events)

        self.patch("UInputDevice", Stuck)
        self.held_end()
        session = self.streaming()
        keyboard = session.keyboard
        keyboard.put(((LINUX_A, 1), (LINUX_B, 1), (LINUX_A, 0)))
        self.assertTrue(inside.wait(3))
        started = time.monotonic()
        session.disconnect()
        self.assertLess(time.monotonic() - started, 1.0)  # not for as long as it hangs
        resume.set()
        keyboard.worker.join(3)
        self.assertEqual(self.key_events(), [(LINUX_A, 1), (LINUX_A, 0)])

    def test_text_is_stopped_before_disconnect_returns(self):
        inside = threading.Event()
        processes = []

        class Wtype:
            def __init__(self, argv, **kwargs):
                self.killed = False
                processes.append(self)

            def wait(self, timeout=None):
                if not self.killed:
                    inside.set()
                    time.sleep(timeout)
                    raise sd.subprocess.TimeoutExpired("wtype", timeout)

            def kill(self):
                self.killed = True

        self.held_end()
        session = self.streaming()
        session.keyboard.wtype = "/usr/bin/wtype"
        with mock.patch.object(sd.subprocess, "Popen", Wtype):
            self.deliver(session, message(sd.T_INPUT_KEYBOARD,
                                          fields=[(8, "<iii", 0, ord("a"), 4)]))
            self.assertTrue(inside.wait(3))
            session.disconnect()
            self.assertTrue(processes[0].killed)

    def test_what_is_down_is_lifted_while_a_send_is_stuck(self):
        self.patch("DISCONNECT_TIMEOUT", 2.5)
        self.patch("CLOSE_TIMEOUT", 0.1)
        self.server()
        session = self.streaming()
        for data in (key(KEY_A), touch(), pen()):
            self.deliver(session, data)
        wait_until(lambda: (LINUX_A, 1) in self.key_events(), what="key press")
        session.send_lock.acquire()
        self.addCleanup(session.send_lock.release)
        self.command("disconnect", "all")
        wait_until(lambda: all(d.closed for d in FakeUInput.instances), timeout=1.0,
                   what="devices to be released")
        events = self.key_events()
        for code in (LINUX_A, sd.BTN_TOUCH, sd.BTN_TOOL_PEN):
            self.assertEqual([v for c, v in events if c == code][-1], 0)
        self.assertTrue(session.done.wait(5))

    def test_a_pending_approval_cannot_be_given(self):
        self.held_end()
        self.server()
        session = self.session(FakeTransport(), approval="remember")
        self.sessions.append(session)
        self.deliver(session, identification())
        prompt = self.prompt()
        self.command("disconnect", "all")
        prompt.answer()
        session.approval_thread.join(3)
        self.assertFalse(session.approved)
        self.assertFalse(self.gate.is_trusted("guid-1", with_input=False))
        self.assert_nothing_created()

    def test_an_identification_after_the_answer_creates_nothing(self):
        self.held_end()
        self.server()
        session = self.session(FakeTransport(trusted=True))
        self.sessions.append(session)
        self.command("disconnect", "all")
        self.deliver(session, identification())
        self.assert_nothing_created()


class Socket(ControlCase):
    def test_private_and_removed_on_close(self):
        server = self.server()
        st = os.stat(server.path)
        self.assertTrue(stat.S_ISSOCK(st.st_mode))
        self.assertEqual(st.st_mode & 0o777, 0o600)
        server.close()
        self.assertFalse(os.path.exists(server.path))

    def test_stale_socket_is_replaced(self):
        with socket.socket(socket.AF_UNIX) as dead:
            dead.bind(sd.control_socket_path())
        self.server()
        self.assertTrue(self.raw(b'{"command": "status"}\n')["ok"])

    def test_a_live_server_keeps_its_socket(self):
        first = self.server()
        with self.assertLogs("sidedisplay", "WARNING"):
            second = self.server()
        second.close()
        self.assertTrue(os.path.exists(first.path))
        self.assertTrue(self.raw(b'{"command": "status"}\n')["ok"])

    def test_only_its_own_socket_is_removed(self):
        first = self.server()
        os.unlink(first.path)
        second = self.server()
        first.close()
        self.assertTrue(os.path.exists(second.path))

    def test_a_file_in_the_way_is_left_alone(self):
        with open(sd.control_socket_path(), "w") as f:
            f.write("mine")
        with self.assertLogs("sidedisplay", "WARNING"):
            self.server().close()
        with open(sd.control_socket_path()) as f:
            self.assertEqual(f.read(), "mine")

    def test_no_runtime_directory(self):
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": ""}), \
                self.assertLogs("sidedisplay", "WARNING"):
            self.server()

    def test_hanging_clients_do_not_stop_others(self):
        self.server()
        hanging = [self.client() for _ in range(sd.CONTROL_CLIENTS - 1)]
        hanging[0].sendall(b'{"command": ')
        started = time.monotonic()
        self.assertTrue(self.raw(b'{"command": "status"}\n')["ok"])
        self.assertLess(time.monotonic() - started, 0.25)
        for sock in hanging:  # dropped after the deadline
            self.assertEqual(sock.recv(1), b"")

    def test_bad_requests(self):
        self.server()
        for data in (b"x\n", b"[]\n", b"{}\n", b'{"command": "quit"}\n',
                     b'{"command": "disconnect"}\n', b"x" * (sd.CONTROL_MAX_REQUEST + 1)):
            with self.subTest(data[:30]):
                self.assertFalse(self.raw(data)["ok"])

    def test_other_users_get_nothing(self):
        self.server()
        with mock.patch.object(sd, "peer_uid", return_value=os.getuid() + 1):
            sock = self.client()
            self.assertEqual(sock.recv(1), b"")


if __name__ == "__main__":
    unittest.main()
