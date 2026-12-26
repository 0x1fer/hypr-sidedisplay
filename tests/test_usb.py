"""USB: consent before switching a device, error handling and shutdown. No hardware: a fake
sysfs tree and a fake libusb."""

import contextlib
import json
import os
import shutil
import signal
import stat
import threading
import time
import unittest
from unittest import mock

from helpers import Case, FakeNotify, FakeTransport, identification, sd, wait_until

import usb_aoa

PTP = (0x06, 0x01, 0x01)
ADB = (0xFF, 0x42, 0x01)
VENDOR = (0xFF, 0xFF, 0x00)
HID = (0x03, 0x01, 0x01)
TIMEOUT, BUSY = usb_aoa.LIBUSB_ERROR_TIMEOUT, -6


class FakeLib:
    def __init__(self):
        self.bulk_calls = []          # (endpoint, length, timeout in ms)
        self.bulk = lambda endpoint, length: (0, length)  # -> (result, bytes transferred)
        self.requests = []            # (handle, request) of control transfers
        self.claim = 0

    def libusb_control_transfer(self, handle, rtype, request, value, index, data, length, ms):
        self.requests.append((handle, request))
        if request == usb_aoa.AOA_GET_PROTOCOL:
            data.raw = b"\x02\x00"
        return length

    def libusb_claim_interface(self, handle, number):
        return self.claim

    def libusb_release_interface(self, handle, number):
        return 0

    def libusb_bulk_transfer(self, handle, endpoint, data, length, done, ms):
        self.bulk_calls.append((endpoint, length, ms))
        rc, done._obj.value = self.bulk(endpoint, length)
        return rc


class FakeUsb:
    def __init__(self):
        self.lib = FakeLib()
        self.opened, self.closed = [], []   # device nodes, handles
        self.open_error = None

    def err(self, code):
        return f"error {code}"

    def open(self, devnode):
        self.opened.append(devnode)
        if self.open_error:
            raise self.open_error
        return -1, devnode

    def close(self, fd, handle):
        self.closed.append(handle)


class UsbCase(Case):
    def setUp(self):
        super().setUp()
        self.addCleanup(os.umask, os.umask(0o022))
        self.sysfs = os.path.join(self.tmp.name, "sysfs")
        os.mkdir(self.sysfs)
        self.usb = FakeUsb()
        for name, value in (("SYSFS", self.sysfs), ("LibUsb", lambda: self.usb)):
            p = mock.patch.object(usb_aoa, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.now = 1000.0
        self.transports = []

    def watcher(self, ask=True):
        w = usb_aoa.UsbWatcher(self.transports.append, threading.Event(),
                               self.gate if ask else None)
        w.clock = lambda: self.now
        self.addCleanup(w.close)
        return w

    @staticmethod
    def write(path, text):
        with open(path, "w") as f:
            f.write(text + "\n")

    def plug(self, name="1-1", dev=5, vid=0x18D1, pid=0x4EE1, serial="SER1",
             interfaces=(PTP,), interface_name="", manufacturer="Google", product="Pixel"):
        self.unplug(name)
        path = os.path.join(self.sysfs, name)
        os.mkdir(path)
        for key, value in (("idVendor", f"{vid:04x}"), ("idProduct", f"{pid:04x}"),
                           ("busnum", "1"), ("devnum", str(dev)), ("serial", serial),
                           ("manufacturer", manufacturer), ("product", product)):
            self.write(os.path.join(path, key), value)
        for number, (cls, sub, proto) in enumerate(interfaces):
            ipath = os.path.join(path, f"{name}:1.{number}")
            os.mkdir(ipath)
            for key, value in (("bInterfaceClass", cls), ("bInterfaceSubClass", sub),
                               ("bInterfaceProtocol", proto), ("bInterfaceNumber", number)):
                self.write(os.path.join(ipath, key), f"{value:02x}")
            if interface_name:
                self.write(os.path.join(ipath, "interface"), interface_name)
        return path

    def plug_accessory(self, name="1-1", dev=9):
        path = self.plug(name, dev, pid=0x2D00, interfaces=(VENDOR,))
        for endpoint, direction in (("ep_81", "in"), ("ep_01", "out")):
            epath = os.path.join(path, f"{name}:1.0", endpoint)
            os.mkdir(epath)
            self.write(os.path.join(epath, "type"), "Bulk")
            self.write(os.path.join(epath, "direction"), direction)

    def unplug(self, name="1-1"):
        shutil.rmtree(os.path.join(self.sysfs, name), ignore_errors=True)

    def answered(self, watcher, index=0, out=b"allow\n", returncode=0):
        """Answer a prompt and let the watcher act on it."""
        self.prompt(index).answer(out, returncode)
        watcher.prompt.join(3)
        watcher.poll()

    def stored(self):
        try:
            with open(self.gate.usb_file) as f:
                return {r["id"]: r["allow"] for r in json.load(f)["devices"]}
        except FileNotFoundError:
            return None

    def started(self):
        """Device nodes that were told to become accessories."""
        return [h for h, request in self.usb.lib.requests if request == usb_aoa.AOA_START]

    def assert_untouched(self):
        self.assertEqual((self.usb.opened, self.usb.lib.requests), ([], []))


class Consent(UsbCase):
    def test_nothing_is_sent_before_the_answer(self):
        self.plug()
        w = self.watcher()
        w.poll()
        argv = self.prompt().argv
        w.poll()
        w.poll()
        self.assert_untouched()
        self.assertEqual(len(FakeNotify.instances), 1)
        self.assertEqual(argv[0], "notify-send")
        for option in ("--urgency=critical", "--app-name=hypr-sidedisplay",
                       "allow=Use as display", "never=Never for this device"):
            self.assertIn(option, argv)
        self.assertEqual(argv.index("--"), len(argv) - 3)
        self.assertEqual(argv[-1], "Use Google Pixel as a display?")
        self.answered(w)
        self.assertEqual(self.started(), ["/dev/bus/usb/001/005"])
        self.assertEqual(self.stored(), {"18d1:4ee1:SER1": True})
        self.assertEqual(stat.S_IMODE(os.stat(self.gate.usb_file).st_mode), 0o600)
        self.assertEqual(os.path.basename(self.gate.usb_file), "usb.json")
        self.assertFalse(os.path.exists(self.gate.trusted_file))

    def test_allowed_device_is_not_asked_again(self):
        self.gate.remember_usb("18d1:4ee1:SER1", True)
        self.plug()
        w = self.watcher()
        w.poll()
        w.poll()
        self.assertEqual(len(self.started()), 1)
        self.assertEqual(FakeNotify.instances, [])

    def test_never(self):
        self.plug()
        w = self.watcher()
        w.poll()
        self.answered(w, out=b"never\n")
        self.assertEqual(self.stored(), {"18d1:4ee1:SER1": False})
        self.plug(dev=6)
        w.poll()
        again = self.watcher()
        again.poll()
        self.assertEqual(len(FakeNotify.instances), 1)
        self.assert_untouched()

    def test_no_answer_means_not_until_plugged_in_again(self):
        answers = {"dismissed": (b"", 0), "other": (b"deny\n", 0), "failed": (b"allow\n", 1)}
        for n, (name, answer) in enumerate(answers.items()):
            with self.subTest(name):
                FakeNotify.instances = []
                self.plug(dev=10 + n * 2)
                w = self.watcher()
                w.poll()
                self.answered(w, 0, *answer)
                w.poll()
                w.poll()
                self.assertEqual(len(FakeNotify.instances), 1)
                self.plug(dev=11 + n * 2)
                w.poll()
                self.prompt(1)
                w.close()
                self.assert_untouched()
                self.assertIsNone(self.stored())

    def test_unplug_and_replug_between_polls_without_the_same_number(self):
        self.plug()
        w = self.watcher()
        w.poll()
        self.answered(w, out=b"")
        self.unplug()
        w.poll()
        self.plug()                        # same port and number again
        w.poll()
        self.prompt(1)

    def test_timeout(self):
        self.patch("APPROVAL_TIMEOUT", 0.2)
        self.plug()
        w = self.watcher()
        w.poll()
        w.prompt.join(3)
        w.poll()
        w.poll()
        self.assertEqual(self.prompt().signals, [signal.SIGINT])
        self.assertTrue(self.prompt().reaped)
        self.assertEqual(len(FakeNotify.instances), 1)
        self.assert_untouched()
        self.assertIsNone(self.stored())

    def test_notify_send_missing(self):
        def missing(*args, **kwargs):
            raise FileNotFoundError("notify-send")
        self.patch_popen(missing)
        self.plug()
        w = self.watcher()
        with self.assertLogs("sidedisplay", "INFO") as logs:
            w.poll()
            w.prompt.join(3)
            w.poll()
            w.poll()
        self.assertEqual("\n".join(logs.output).count("cannot run notify-send"), 1)
        self.assert_untouched()

    def test_without_a_serial_number_only_this_plug_in_counts(self):
        self.plug(serial="")
        w = self.watcher()
        w.poll()
        self.answered(w)
        w.poll()
        self.assertEqual(len(self.started()), 1)
        self.assertIsNone(self.stored())
        self.plug(serial="", dev=6)
        w.poll()
        self.prompt(1)
        self.assertEqual(len(self.started()), 1)

    def test_never_without_a_serial_number_is_not_stored(self):
        self.plug(serial="")
        w = self.watcher()
        w.poll()
        self.answered(w, out=b"never\n")
        w.poll()
        self.assertEqual(len(FakeNotify.instances), 1)
        self.assertIsNone(self.stored())
        self.assert_untouched()

    def test_one_prompt_at_a_time(self):
        self.gate.remember_usb("18d1:4ee1:KNOWN", True)
        self.plug("1-1", 5, serial="A", product="First")
        self.plug("1-2", 6, serial="B", product="Second")
        w = self.watcher()
        w.poll()
        w.poll()
        self.assertEqual(len(FakeNotify.instances), 1)
        self.plug("1-3", 7, serial="KNOWN")     # an allowed device does not have to wait
        w.poll()
        self.assertEqual(self.started(), ["/dev/bus/usb/001/007"])
        self.assertEqual(len(FakeNotify.instances), 1)
        self.answered(w, out=b"")
        self.prompt(1)
        bodies = {p.argv[-1] for p in FakeNotify.instances}
        self.assertEqual(bodies, {"Use Google First as a display?",
                                  "Use Google Second as a display?"})

    def test_unplugging_closes_the_prompt(self):
        for n, change in enumerate((self.unplug, lambda: self.plug(dev=6, serial="OTHER"))):
            with self.subTest(n):
                FakeNotify.instances = []
                self.plug()
                w = self.watcher()
                w.poll()
                prompt, thread = self.prompt(), w.prompt
                change()
                w.poll()
                thread.join(3)
                self.assertEqual(prompt.signals, [signal.SIGINT])
                self.assertTrue(prompt.reaped)
                w.poll()
                self.assertIsNone(self.stored())
                self.assert_untouched()
                w.close()

    def test_answer_for_a_device_that_is_gone(self):
        self.plug()
        w = self.watcher()
        w.poll()
        self.prompt().answer()
        w.prompt.join(3)
        self.unplug()
        w.poll()
        self.assertEqual(self.stored(), {"18d1:4ee1:SER1": True})   # it was answered
        self.assert_untouched()

    def test_stopping_the_watcher_ends_the_prompt(self):
        self.plug()
        w = self.watcher()
        w.interval = 0.02
        w.start()
        prompt = self.prompt()
        w.stop.set()
        w.join(3)
        self.assertFalse(w.is_alive())
        self.assertFalse(w.prompt.is_alive())
        self.assertEqual(prompt.signals, [signal.SIGINT])
        self.assertTrue(prompt.reaped)
        self.assert_untouched()

    def test_program_exit_ends_the_prompt(self):
        self.plug()

        def interrupted(*args):
            self.prompt()
            raise KeyboardInterrupt

        args = sd.parse_args(["--no-discovery"])
        with mock.patch.object(sd, "parse_args", return_value=args), \
                mock.patch.object(sd, "check_environment"), \
                mock.patch.object(sd.logging, "basicConfig"), \
                mock.patch.object(sd.signal, "signal"), \
                mock.patch.object(sd.socket, "socket"), \
                mock.patch.object(sd.select, "select", interrupted):
            sd.main()
        self.assertEqual(self.prompt().signals, [signal.SIGINT])
        self.assertTrue(self.prompt().reaped)
        self.assert_untouched()

    def test_main_passes_the_mode_on(self):
        for argv, asks in (([], True), (["--usb-devices", "all"], False)):
            with self.subTest(argv):
                args = sd.parse_args(["--no-discovery", *argv])
                with mock.patch.object(usb_aoa, "UsbWatcher") as watcher, \
                        mock.patch.object(sd, "parse_args", return_value=args), \
                        mock.patch.object(sd, "check_environment"), \
                        mock.patch.object(sd, "Gatekeeper", return_value=self.gate), \
                        mock.patch.object(sd.logging, "basicConfig"), \
                        mock.patch.object(sd.signal, "signal"), \
                        mock.patch.object(sd.socket, "socket"), \
                        mock.patch.object(sd.select, "select", side_effect=KeyboardInterrupt):
                    sd.main()
                self.assertIs(watcher.call_args.args[2], self.gate if asks else None)
                watcher.return_value.join.assert_called_once()

    def test_device_text_is_cleaned_and_escaped(self):
        self.plug(manufacturer="<b>Evil</b> & \u202egnp\\074", product="\x1b[2J" + "x" * 100)
        w = self.watcher()
        w.poll()
        body = self.prompt().argv[-1]
        self.assertIn("Use &lt;b&gt;Evil&lt;/b&gt; &amp; gnp", body)
        for bad in ("<", ">", "\u202e", "\x1b", "\\", "x" * 41):
            self.assertNotIn(bad, body)

    def test_which_devices_are_asked_about(self):
        cases = (("ptp", (PTP,), "", True, True), ("adb", (ADB,), "", True, True),
                 ("mtp vendor", (VENDOR,), "MTP", True, True),
                 ("other vendor", (VENDOR,), "", False, True),
                 ("other name", (VENDOR,), "Serial", False, True),
                 ("vendor and adb", (VENDOR, ADB), "", True, True),
                 ("keyboard", (HID,), "MTP", False, False))
        for n, (name, interfaces, iface_name, asked, probed_by_all) in enumerate(cases):
            with self.subTest(name):
                FakeNotify.instances = []
                self.usb.lib.requests = []
                self.plug(dev=20 + n, serial=f"S{n}", interfaces=interfaces,
                          interface_name=iface_name)
                w = self.watcher()
                w.poll()
                self.assertEqual(w.prompt is not None, asked)
                w.close()
                self.assertEqual(self.usb.lib.requests, [])
                self.watcher(ask=False).poll()
                self.assertEqual(len(self.started()), int(probed_by_all))

    def test_accessory_is_opened_without_asking(self):
        self.plug_accessory()
        w = self.watcher()
        w.poll()
        w.poll()
        self.assertEqual(len(self.transports), 1)
        self.assertIs(self.transports[0].trusted, True)
        self.assertEqual(FakeNotify.instances, [])
        self.transports[0].close()

    def test_all_switches_without_asking_and_ignores_never(self):
        self.gate.remember_usb("18d1:4ee1:SER1", False)
        self.plug()
        w = self.watcher(ask=False)
        w.poll()
        w.poll()
        self.assertEqual(len(self.started()), 1)
        self.assertEqual(FakeNotify.instances, [])

    def test_default_is_to_ask(self):
        self.assertEqual(sd.parse_args([]).usb_devices, "ask")

    def test_unsafe_file_means_asking(self):
        self.gate.remember_usb("18d1:4ee1:SER1", True)
        os.chmod(self.gate.usb_file, 0o666)
        self.plug()
        w = self.watcher()
        with self.assertLogs("sidedisplay", "WARNING"):
            w.poll()
        self.prompt()
        self.assert_untouched()

    def test_both_kinds_of_record_keep_to_their_files(self):
        self.gate.remember("guid-1", True)
        self.gate.remember_usb("1111:2222:x", True)
        self.gate.remember_usb("1111:2222:y", False)
        self.assertTrue(self.gate.is_trusted("guid-1", True))
        self.assertFalse(self.gate.is_trusted("1111:2222:x", False))
        self.assertIsNone(self.gate.usb_decision("guid-1"))
        self.assertEqual(self.stored(), {"1111:2222:x": True, "1111:2222:y": False})

    def test_long_serial_numbers_do_not_make_the_file_unreadable(self):
        serial = "\u4e00" * 126                # the longest a USB string can be
        for n in range(sd.MAX_TRUSTED):
            self.gate.remember_usb(f"1111:2222:{n}{serial}", True)
        self.assertLessEqual(os.path.getsize(self.gate.usb_file), sd.MAX_STATE_BYTES)
        self.assertTrue(self.gate.usb_decision(f"1111:2222:{sd.MAX_TRUSTED - 1}{serial}"))


class Failures(UsbCase):
    TIME_LIMIT = 8

    def poll_at(self, watcher, seconds):
        """Poll once a second up to the given time; returns the times of the attempts."""
        attempts = []
        while self.now < 1000.0 + seconds:
            before = len(self.usb.opened)
            watcher.poll()
            if len(self.usb.opened) > before:
                attempts.append(int(self.now - 1000))
            self.now += 1
        return attempts

    def test_accessory_that_cannot_be_opened(self):
        self.plug_accessory()
        self.usb.open_error = PermissionError("denied")
        w = self.watcher()
        with self.assertLogs("sidedisplay.usb", "WARNING") as logs:
            attempts = self.poll_at(w, 125)
        self.assertEqual(attempts, [0, 1, 3, 7, 15, 31, 61, 91, 121])
        self.assertEqual(len(logs.output), 1)
        self.assertIn("udev", logs.output[0])

    def test_a_different_error_and_a_new_plug_in_are_logged(self):
        self.plug_accessory()
        self.usb.open_error = OSError("first")
        w = self.watcher()
        with self.assertLogs("sidedisplay.usb", "WARNING") as logs:
            self.poll_at(w, 4)
            self.usb.open_error = OSError("second")
            self.poll_at(w, 20)
            self.plug_accessory(dev=10)
            self.assertEqual(self.poll_at(w, 22), [20, 21])     # no delay carried over
        self.assertEqual([line.split(": ")[-1] for line in logs.output],
                         ["first", "second", "second"])

    def test_success_ends_the_back_off(self):
        self.plug_accessory()
        self.usb.lib.claim = BUSY
        w = self.watcher()
        with self.assertLogs("sidedisplay.usb", "WARNING"):
            self.poll_at(w, 2)
        self.usb.lib.claim = 0
        self.poll_at(w, 4)
        self.assertEqual(len(self.transports), 1)
        self.assertEqual(w.failures, {})
        self.transports[0].close()

    def test_no_permission_to_switch(self):
        self.plug(serial="")
        w = self.watcher()
        w.poll()
        self.usb.open_error = PermissionError("denied")
        with self.assertLogs("sidedisplay.usb", "WARNING") as logs:
            self.answered(w)
            self.now += 1
            attempts = self.poll_at(w, 10)
        self.assertEqual(attempts, [1, 3, 7])
        self.assertEqual(len(logs.output), 1)
        self.usb.open_error = None
        self.poll_at(w, 20)
        self.assertEqual(len(self.started()), 1)                # the answer still counts
        self.assertEqual(len(FakeNotify.instances), 1)

    def test_a_device_that_fails_the_switch_is_not_retried(self):
        self.plug()
        self.usb.open_error = OSError("broken")
        self.assertEqual(self.poll_at(self.watcher(ask=False), 40), [0])


class Stopping(UsbCase):
    """Once shutdown has begun no device is switched and no transport is started."""

    def test_stop_during_the_scan(self):
        self.gate.remember_usb("18d1:4ee1:SER1", True)
        self.plug()
        self.plug_accessory("1-2")
        w = self.watcher()
        scan = usb_aoa.scan_devices

        def stopping():
            yield from scan()
            w.stop.set()

        with mock.patch.object(usb_aoa, "scan_devices", stopping):
            w.poll()
        self.assert_untouched()
        self.assertEqual((self.transports, FakeNotify.instances), ([], []))

    def test_stop_between_two_devices(self):
        self.plug_accessory("1-1", 5)
        self.plug_accessory("1-2", 6)
        w = self.watcher()
        w.on_transport = lambda t: (self.transports.append(t), w.stop.set())
        w.poll()
        self.assertEqual((len(self.transports), len(self.usb.opened)), (1, 1))
        self.transports[0].close()

    def test_stop_just_before_the_switch(self):
        self.gate.remember_usb("18d1:4ee1:SER1", True)
        self.plug()
        w = self.watcher()
        decide = self.gate.usb_decision
        with mock.patch.object(self.gate, "usb_decision",
                               lambda key: (w.stop.set(), decide(key))[1]):
            w.poll()
        self.assert_untouched()

    def open_and_stop(self, watcher):
        opening = self.usb.open

        def open_(devnode):
            watcher.stop.set()
            return opening(devnode)

        self.usb.open = open_

    def test_stop_while_the_device_is_being_prepared(self):
        self.plug()
        w = self.watcher(ask=False)
        self.open_and_stop(w)
        w.poll()
        self.assertEqual(self.started(), [])
        self.assertEqual(len(self.usb.closed), 1)

    def test_stop_while_the_accessory_is_being_opened(self):
        self.plug_accessory()
        w = self.watcher()
        self.open_and_stop(w)
        w.poll()
        self.assertEqual(self.transports, [])
        self.assertEqual(len(self.usb.closed), 1)


class Transport(UsbCase):
    def transport(self):
        self.plug_accessory()
        device = next(usb_aoa.scan_devices())
        t = usb_aoa.AccessoryTransport(self.usb, device)
        self.addCleanup(t.close)
        return t

    def stall(self, seconds=0.0):
        def transfer(endpoint, length):
            time.sleep(seconds)
            return TIMEOUT, 0
        self.usb.lib.bulk = transfer

    def test_a_stalled_write_fails_after_five_seconds_worth_of_slices(self):
        t = self.transport()
        self.stall()
        with self.assertRaises(ConnectionError):
            t.send(sd.header(sd.T_PING))
        self.assertEqual([ms for _, _, ms in self.usb.lib.bulk_calls], [500] * 10)

    def test_a_slow_write_continues_where_it_stopped(self):
        t = self.transport()
        results = [(TIMEOUT, 100), *[(TIMEOUT, 0)] * 9, (TIMEOUT, 1), *[(TIMEOUT, 0)] * 9,
                   (0, 27)]
        self.usb.lib.bulk = lambda endpoint, length: results.pop(0)
        t.send(sd.header(sd.T_PING))
        lengths = [length for _, length, _ in self.usb.lib.bulk_calls]
        self.assertEqual((lengths[0], lengths[1], lengths[-1], results), (128, 28, 27, []))

    def test_shutdown_ends_a_stalled_write(self):
        t = self.transport()
        self.stall(0.01)
        errors = []

        def send():
            try:
                t.send(sd.header(sd.T_PING))
            except ConnectionError as e:
                errors.append(e)

        thread = threading.Thread(target=send, daemon=True)
        thread.start()
        wait_until(lambda: self.usb.lib.bulk_calls, what="write")
        t.shutdown()
        thread.join(1)
        self.assertEqual(len(errors), 1)
        self.assertLess(len(self.usb.lib.bulk_calls), 10)

    def test_farewell_has_a_short_time_limit(self):
        t = self.transport()
        self.stall()
        with self.assertRaises(ConnectionError):
            t.send_last(sd.header(sd.T_DISCONNECT))
        (_, length, ms), = self.usb.lib.bulk_calls
        self.assertEqual(length, sd.HEADER_SIZE)
        self.assertTrue(0 < ms <= 500, ms)

    def test_farewell_does_not_wait_long_for_another_write(self):
        t = self.transport()
        with t.send_lock:
            began = time.monotonic()
            with self.assertRaises(ConnectionError):
                t.send_last(sd.header(sd.T_DISCONNECT))
            self.assertLess(time.monotonic() - began, 1.0)
        self.assertEqual(self.usb.lib.bulk_calls, [])

    def test_the_session_sends_the_farewell_that_way(self):
        t = self.transport()
        session = self.session(t)
        session.send_disconnect()
        self.assertEqual(len(self.usb.lib.bulk_calls), 1)
        self.assertLessEqual(self.usb.lib.bulk_calls[0][2], 500)

    def held_during(self, operation):
        """close() while operation is inside a transfer: the handle stays open until then."""
        t = self.transport()
        inside, leave = threading.Event(), threading.Event()

        def transfer(endpoint, length):
            inside.set()
            leave.wait(3)
            return TIMEOUT, 0

        self.usb.lib.bulk = transfer

        def run():
            with contextlib.suppress(ConnectionError):
                operation(t)

        user = threading.Thread(target=run, daemon=True)
        user.start()
        self.assertTrue(inside.wait(3))
        closer = threading.Thread(target=t.close, daemon=True)
        closer.start()
        closer.join(0.2)
        self.assertTrue(closer.is_alive())
        self.assertEqual(self.usb.closed, [])
        leave.set()
        closer.join(3)
        user.join(3)
        self.assertFalse(user.is_alive())
        self.assertEqual(len(self.usb.closed), 1)

    def test_not_closed_during_a_read(self):
        self.held_during(lambda t: t.recv_exact(1))

    def test_not_closed_during_a_write(self):
        self.held_during(lambda t: t.send(sd.header(sd.T_PING)))

    def test_not_closed_during_a_farewell(self):
        self.held_during(lambda t: t.send_last(sd.header(sd.T_DISCONNECT)))

    def test_shutdown_does_not_wait_for_a_viewer_that_does_not_read(self):
        t = self.transport()
        stuck = threading.Event()

        def transfer(endpoint, length):
            if endpoint & 0x80:
                time.sleep(0.02)
                return TIMEOUT, 0
            if length != len(b"frame") and not stuck.is_set():
                return 0, length        # everything up to the first frame is taken
            stuck.set()
            time.sleep(0.5)             # one slice of the write timeout
            return TIMEOUT, 0

        self.usb.lib.bulk = transfer
        session = sd.open_session(t, sd.parse_args([]), self.gate)
        data = identification()
        session.on_identification(data[:sd.HEADER_SIZE], data[sd.HEADER_SIZE:])
        self.assertTrue(stuck.wait(3))
        session.thread = threading.Thread(target=session.run, daemon=True)
        session.thread.start()
        began = time.monotonic()
        sd.end_sessions([session])
        self.assertLess(time.monotonic() - began, 2.5)      # the write alone would take 5 s
        self.assertTrue(session.done.wait(3))
        self.assertEqual(len(self.usb.closed), 1)

    def test_fake_transport_has_no_farewell_of_its_own(self):
        transport = FakeTransport()
        self.session(transport).send_disconnect()
        self.assertEqual(transport.sent, [sd.T_DISCONNECT])


if __name__ == "__main__":
    unittest.main()
