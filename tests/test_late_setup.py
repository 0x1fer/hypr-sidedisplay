"""A setup that close() gave up waiting for must not leave anything behind."""

import threading
import unittest
from unittest import mock

from helpers import Case, FakeTransport, FakeUInput, identification, sd


class LateSetup(Case):
    def overtaken(self, target, attribute):
        """Close the session while setup is inside target.attribute, then let setup go on."""
        self.patch("CLOSE_TIMEOUT", 0.05)
        self.patch("CREATE_WAIT", 0.05)
        session = self.session(FakeTransport(trusted=True))
        inside, resume = threading.Event(), threading.Event()
        original = getattr(target, attribute)

        def stall(*args, **kwargs):
            inside.set()
            resume.wait(3)
            return original(*args, **kwargs)

        data = identification()
        setup = threading.Thread(target=session.on_identification,
                                 args=(data[:sd.HEADER_SIZE], data[sd.HEADER_SIZE:]))
        with mock.patch.object(target, attribute, stall):
            setup.start()
            self.assertTrue(inside.wait(3))
            session.close()
            resume.set()
            setup.join(3)
        self.assertFalse(setup.is_alive())
        self.assertTrue(all(d.closed for d in FakeUInput.instances))
        self.assertEqual((session.touch, session.pen, session.keyboard, session.watcher,
                          session.monitor, session.output), (None,) * 6)
        self.assertEqual(session.threads, [])
        return session

    def test_monitor_created_after_close(self):
        # The removal by close() came too early; the last hyprctl call must be another one.
        self.overtaken(sd.VirtualMonitor, "apply")
        outputs = [c[1] for c in self.hypr.calls if c[0] == "output"]
        self.assertEqual(outputs[-1], "remove")
        self.assertEqual(FakeUInput.instances, [])

    def held_before(self, command):
        """(inside, resume): the hyprctl call that starts so is held before it takes effect."""
        inside, resume = threading.Event(), threading.Event()
        self.addCleanup(resume.set)
        original = self.hypr

        def held(*args, **kwargs):
            if args[:len(command)] == command and not inside.is_set():
                inside.set()
                resume.wait(3)
            return original(*args, **kwargs)

        self.patch("hypr", held)
        return inside, resume

    def setting_up(self, **args):
        """A session whose own thread is setting it up, as end_sessions() finds it."""
        self.patch("SHUTDOWN_TIMEOUT", 0.05)
        session = self.session(FakeTransport(trusted=True), **args)
        data = identification()
        session.thread = threading.Thread(target=session.on_identification, daemon=True,
                                          args=(data[:sd.HEADER_SIZE], data[sd.HEADER_SIZE:]))
        return session

    def outputs(self):
        return [c[1] for c in self.hypr.calls if c[0] == "output"]

    def test_a_create_that_takes_effect_after_close_gave_up_is_removed(self):
        self.patch("CLOSE_TIMEOUT", 0.05)
        self.patch("CREATE_WAIT", 0.05)
        inside, resume = self.held_before(("output", "create"))
        session = self.setting_up()
        session.thread.start()
        self.assertTrue(inside.wait(3))
        session.close()
        self.assertEqual(self.outputs(), ["remove"])     # nothing to remove yet
        resume.set()
        session.thread.join(3)
        self.assertEqual(self.outputs(), ["remove", "create", "remove"])
        self.assertEqual((session.monitor, session.output), (None, None))

    def test_shutdown_waits_for_a_monitor_being_created(self):
        inside, resume = self.held_before(("output", "create"))
        session = self.setting_up()
        session.thread.start()
        self.assertTrue(inside.wait(3))
        later = threading.Timer(0.3, resume.set)
        later.start()
        self.addCleanup(later.join)
        sd.end_sessions([session])
        self.assertEqual(self.outputs()[:2], ["create", "remove"])
        session.thread.join(3)

    def test_no_monitor_is_created_after_shutdown(self):
        self.gate.remember_layout("guid-1", 2560, 0, 1.0)
        inside, resume = self.held_before(("monitors",))
        session = self.setting_up(no_remember_layout=False)
        session.thread.start()
        self.assertTrue(inside.wait(3))
        sd.end_sessions([session])
        resume.set()
        session.thread.join(3)
        self.assertEqual(self.outputs(), [])

    def test_no_monitor_is_created_after_it_was_removed(self):
        session = self.session(FakeTransport(trusted=True))
        session.remove_monitor()
        data = identification()
        session.on_identification(data[:sd.HEADER_SIZE], data[sd.HEADER_SIZE:])
        self.assertEqual(self.outputs(), [])

    def test_devices_created_after_close(self):
        for name in ("TouchScreen", "Keyboard", "Pen"):
            with self.subTest(name):
                FakeUInput.instances = []
                self.overtaken(sd, name)
                self.assertTrue(FakeUInput.instances)


if __name__ == "__main__":
    unittest.main()
