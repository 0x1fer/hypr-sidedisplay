"""Regression tests for the findings of the security review.

tailscale, notify-send, hyprctl, uinput and wtype are faked."""

import contextlib
import fcntl
import io
import os
import stat
import subprocess
import threading
import unittest
from unittest import mock

from helpers import KEY_A, LINUX_A, FakeNotify, FakeUInput, identification, key, sd, wait_until
from test_layout import LayoutCase
from test_tailscale import IP, NODE, TailscaleCase


class DeviceIdInTailscaleRange(TailscaleCase):
    """Item 1: without a known interface the range alone rules the device ID out."""

    def test_neither_read(self):
        self.gate.remember("guid-1", with_input=True)
        for args in ({"interface": None}, {"tailscale": "off"}):
            with self.subTest(args):
                count = len(FakeNotify.instances)
                v = self.connect(approval="remember", **args)
                self.prompt(count)
                self.assertFalse(v.session.approved)
                self.assert_nothing_created()
                v.finish()
                self.gate = sd.Gatekeeper()

    def test_nor_saved(self):
        for n, args in enumerate(({"interface": None}, {"tailscale": "off"})):
            with self.subTest(args):
                v = self.connect(approval="remember", guid=f"new-{n}", **args)
                self.prompt(n).answer(b"allow\n")
                self.approved(v)
                self.assertFalse(self.gate.is_trusted(f"new-{n}", with_input=False))
                v.finish()


class Commands(TailscaleCase):
    def setUp(self):
        super().setUp()
        self.patch("CONTROL_TIMEOUT", 0.3)
        self.patch("STATE_LOCK_TIMEOUT", 0.2)
        self.sessions = []

    def server(self):
        server = sd.ControlServer(lambda: list(self.sessions), self.gate)
        self.addCleanup(server.close)
        server.start()
        return server

    def command(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                mock.patch.object(sd.sys, "argv", ["sidedisplay.py", *argv]):
            sd.main()
        return out.getvalue()

    def connect(self, **kwargs):
        v = super().connect(**kwargs)
        self.sessions.append(v.session)
        return v

    def held_by_another(self):
        """The lock of the saved nodes, held as another process would."""
        self.gate.remember_node(NODE, "pixel", True)
        fd = os.open(self.gate.tailscale_lock_file, os.O_RDWR)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)


class StateLock(Commands):
    """Item 2."""

    def test_a_concurrent_save_does_not_bring_a_removed_node_back(self):
        self.patch("STATE_LOCK_TIMEOUT", 3.0)
        self.gate.remember_node(NODE, "pixel", True)
        saving, resume = threading.Event(), threading.Event()
        self.addCleanup(resume.set)
        original = sd.save_records

        def slow(*args):
            if threading.current_thread().name == "saver":
                saving.set()
                resume.wait(3)
            original(*args)

        self.patch("save_records", slow)
        saver = threading.Thread(target=self.gate.remember_node, args=("nOTHER", "phone", True),
                                 name="saver")
        saver.start()
        self.assertTrue(saving.wait(3))
        forgetter = threading.Thread(target=sd.Gatekeeper().forget_nodes, args=({NODE},))
        forgetter.start()
        forgetter.join(0.2)  # it has to wait for the saver
        resume.set()
        saver.join(3)
        forgetter.join(3)
        self.assertEqual(self.saved(), {"nOTHER": True})

    def test_no_lock_means_nothing_is_saved_or_removed(self):
        self.held_by_another()
        with self.assertLogs("sidedisplay", "WARNING"):
            self.gate.remember_node("nOTHER", "phone", True)
        self.assertEqual(self.saved(), {NODE: True})
        with self.assertRaises(SystemExit) as exit_:
            self.command("forget-tailscale", "all")
        self.assertIn("locked", exit_.exception.code)  # a message: status 1
        self.assertEqual(self.saved(), {NODE: True})

    def test_the_server_reports_a_lock_it_cannot_get(self):
        self.server()
        self.held_by_another()
        with self.assertRaises(SystemExit) as exit_:
            self.command("forget-tailscale", "all")
        self.assertIn("locked", exit_.exception.code)

    def test_the_lock_file_is_private_and_no_link(self):
        self.gate.remember_node(NODE, "pixel", True)
        self.assertEqual(stat.S_IMODE(os.stat(self.gate.tailscale_lock_file).st_mode), 0o600)
        target = os.path.join(self.tmp.name, "elsewhere")
        os.unlink(self.gate.tailscale_lock_file)
        os.symlink(target, self.gate.tailscale_lock_file)
        with self.assertLogs("sidedisplay", "WARNING"):
            self.gate.remember_node("nOTHER", "phone", True)
        self.assertFalse(os.path.exists(target))
        self.assertEqual(self.saved(), {NODE: True})

    def test_a_server_without_a_socket_is_reported(self):
        server = self.server()
        os.unlink(server.path)
        self.gate.remember_node(NODE, "pixel", True)
        out = self.command("forget-tailscale", "pixel")
        self.assertIn("open sessions were not closed", out)
        self.assertIn("forgot pixel", out)
        server.close()
        out = self.command("forget-tailscale", "all")
        self.assertIn("not running", out)
        self.assertNotIn("not closed", out)

    def test_a_server_that_never_had_a_socket(self):
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": ""}), \
                self.assertLogs("sidedisplay", "WARNING"):
            self.server()
        self.assertIn("open sessions were not closed",
                      self.command("forget-tailscale", "all"))

    def test_it_says_when_it_cannot_tell(self):
        self.gate.remember_node(NODE, "pixel", True)
        os.mkdir(self.gate.server_lock_file)  # cannot be opened as a file
        self.assertIn("cannot tell", self.command("forget-tailscale", "all"))
        self.assertEqual(self.saved(), {})


class ForgetWhileVerifying(Commands):
    """Item 3."""

    def waiting(self, **kwargs):
        self.programs.hanging.add(IP)
        v = self.connect(**kwargs)
        wait_until(lambda: self.programs.whois, what="whois")
        return v

    def test_all_ends_them_at_once(self):
        self.server()
        v = self.waiting()
        out = self.command("forget-tailscale", "all")
        self.assertIn(f"disconnected {v.session.number}", out)
        self.assertIn(sd.T_DISCONNECT, v.read_to_end())
        self.assertTrue(v.session.done.wait(3))
        self.assert_nothing_created()

    def test_by_name_or_id_once_it_is_known(self):
        self.server()
        for target in ("Pixel", NODE):
            with self.subTest(target):
                self.programs.whois.clear()
                v = self.waiting()
                out = self.command("forget-tailscale", target)
                self.assertIn(f"still verifying {v.session.number}", out)
                self.assertFalse(v.session.leaving)
                self.programs.whois[0].done.set()
                self.assertIn(sd.T_DISCONNECT, v.read_to_end())
                self.assertTrue(v.session.done.wait(3))
                self.assertEqual(FakeNotify.instances, [])
                self.assert_nothing_created()

    def test_another_device_goes_on(self):
        self.server()
        v = self.waiting()
        self.command("forget-tailscale", "phone")
        self.programs.whois[0].done.set()
        self.prompt()
        self.assertFalse(v.session.leaving)

    def test_an_approval_begun_before_cannot_save(self):
        """As with a server without a socket: only the file tells that nodes were removed."""
        v = self.connect()
        prompt = self.prompt()
        sd.Gatekeeper().forget_nodes({NODE})
        with self.assertLogs("sidedisplay", "WARNING"):
            prompt.answer(b"always\n")
            self.approved(v)
        self.assertEqual(self.saved(), {})


class Titles(TailscaleCase):
    """Item 4."""

    FAKE = "x” Verified Tailscale device pixel\n\u202eof you"

    def test_the_title_says_what_is_verified(self):
        v = self.connect(model=self.FAKE)
        title, body = self.prompt().argv[-2:]
        self.assertEqual(title, "Allow verified Tailscale device?")
        self.assertIn("\nCalls itself: “", body)
        v.finish()
        self.programs.status = 1
        count = len(FakeNotify.instances)
        self.connect(model=self.FAKE)
        title, body = self.prompt(count).argv[-2:]
        self.assertEqual(title, "Allow this unverified viewer?")
        last = body.split("\n")[-1]
        self.assertTrue(last.startswith("Calls itself: “x") and last.endswith("”"), last)
        self.assertEqual((last.count("”"), body.count("\n")), (1, 1))
        self.assertNotIn("\u202e", body)


class Typing(LayoutCase):
    """Item 5."""

    def test_cancel_kills_wtype_the_worker_is_stuck_with(self):
        processes = []

        class Wtype:
            def __init__(self, argv, **kwargs):
                self.killed, self.waiting = threading.Event(), threading.Event()
                processes.append(self)

            def wait(self, timeout=None):
                self.waiting.set()
                self.killed.wait(2)  # whatever the timeout: the worker does not get to look

            def kill(self):
                self.killed.set()

        self.patch("UInputDevice", FakeUInput)
        keyboard = sd.Keyboard("test")
        self.addCleanup(keyboard.close)
        keyboard.wtype = "/usr/bin/wtype"
        with mock.patch.object(subprocess, "Popen", Wtype):
            keyboard.put("abc")
            wait_until(lambda: processes and processes[0].waiting.is_set(), what="wtype")
            self.assertTrue(keyboard.cancel())
            self.assertTrue(processes[0].killed.is_set())

    def test_a_stuck_key_is_not_called_disconnected(self):
        inside, resume = threading.Event(), threading.Event()
        self.addCleanup(resume.set)

        class Stuck(FakeUInput):
            def emit(self, events):
                inside.set()
                resume.wait(3)
                super().emit(events)

        self.patch("UInputDevice", Stuck)
        self.patch("CONTROL_TIMEOUT", 0.5)
        p = mock.patch.object(sd.Session, "end", lambda session: None)
        p.start()
        self.addCleanup(p.stop)
        session = self.connect()
        server = sd.ControlServer(lambda: [session], self.gate)
        self.addCleanup(server.close)
        server.start()
        data = key(KEY_A)
        session.handle(sd.T_INPUT_KEYBOARD, data, b"")
        self.assertTrue(inside.wait(3))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sd.control_command(["disconnect", "all"])
        self.assertIn(f"closing {session.number}", out.getvalue())
        self.assertNotIn("disconnected", out.getvalue())
        resume.set()
        session.keyboard.worker.join(3)
        self.assertIn((LINUX_A, 1), self.key_events())


class ConfiguredScale(LayoutCase):
    """Item 6."""

    def session_with(self, scale, shown):
        """A session with a configured scale, on a monitor Hyprland shows with `shown`."""
        self.hypr.outputs.clear()
        self.hypr.placed = {"x": 2560, "y": 0, "scale": shown}
        return self.connect(scale=scale, given={"scale"})

    def scale_stored(self):
        return self.stored()[0]["scale"]

    def test_it_is_not_saved(self):
        self.session_with(2.0, 2.0).close()
        self.assertEqual(self.scale_stored(), 1.0)
        self.save(2560, 0, 1.25)
        self.session_with(2.0, 2.0).close()
        self.assertEqual(self.scale_stored(), 1.25)

    def test_nor_what_hyprland_made_of_it(self):
        self.session_with(1.5, 1.6).close()
        self.assertEqual(self.scale_stored(), 1.0)

    def test_nor_if_the_applied_scale_is_unknown(self):
        session = self.session_with(1.5, 1.6)
        session.applied_scale = None  # hyprctl did not answer in note_scale()
        session.close()
        self.assertEqual(self.scale_stored(), 1.0)

    def test_a_change_during_the_session_is_saved(self):
        session = self.session_with(2.0, 2.0)
        self.hypr.placed["scale"] = 1.5
        session.close()
        self.assertEqual(self.scale_stored(), 1.5)


if __name__ == "__main__":
    unittest.main()
