"""Fakes and a base test case: no hyprctl, notify-send, uinput, sdcap or real network."""

import argparse
import atexit
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sidedisplay as sd  # noqa: E402

# No test may read or write the user's configuration, state or runtime directory, also not
# outside of a Case.
_private = tempfile.TemporaryDirectory(prefix="sidedisplay-tests-")
atexit.register(_private.cleanup)
os.environ.update(XDG_CONFIG_HOME=_private.name, XDG_STATE_HOME=_private.name,
                  XDG_RUNTIME_DIR=_private.name)
os.environ.pop("HYPRLAND_INSTANCE_SIGNATURE", None)

KEY_A, KEY_B = 29, 30            # Android key codes
LINUX_A, LINUX_B = 30, 48


def wait_until(predicate, timeout=3.0, what="condition"):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.005)


def make_args(**overrides):
    values = dict(approval="ask", view_only=False, quality=None, subsampling=None, fps=None,
                  window=3, codec="auto", bitrate="auto", full_frames=False,
                  position="auto-right", scale=1.0,
                  jpeg_parts=4, pen="tablet", tailscale="ask", audio="sink",
                  no_remember_layout=True)  # test_layout.py turns it on
    values.update(overrides)
    return argparse.Namespace(**values)


# ---- messages from the viewer ----

def message(htype, payload=b"", fields=()):
    """fields: (offset, struct format, values...) tuples written into the header."""
    h = sd.header(htype, len(payload))
    for offset, fmt, *values in fields:
        struct.pack_into(fmt, h, offset, *values)
    return bytes(h) + payload


def identification(instance="guid-1", model="Pixel Tablet", client_type=0, quality=70,
                   preferred=3, payload=None, width=800, height=600):
    if payload is None:
        payload = (instance.encode("utf-16-le")[:78].ljust(78, b"\0")
                   + model.encode("utf-16-le")[:256].ljust(256, b"\0"))
    return message(sd.T_IDENTIFICATION, payload, [
        (8, "<iiiiiiihh", 4, 8, client_type, 3, 3, 2, quality, preferred, 1),
        (44, "<hh", 60, 4), (48, "<i", 1), (52, "<i", width), (88, "<i", height)])


def key(code, flags=0):
    return message(sd.T_INPUT_KEYBOARD, fields=[(8, "<iii", code, 0, flags)])


def touch():
    return message(sd.T_INPUT_TOUCH, fields=[(8, "<iiii", 10, 10, 800, 600), (24, "<hh", 3, 0)])


def stream_state(state):
    return message(sd.T_EVT_DISPLAY_SETTINGS, fields=[(8, "<i", state)])


def rotation(value):
    return message(sd.T_ROTATION, fields=[(8, "<i", value)])


# ---- fakes ----

class FakeHypr:
    def __init__(self):
        self.calls = []
        self.fail_eval = False
        self.gate = None                  # if set, "eval" blocks until the event is set
        self.in_eval = threading.Event()
        self.modes = {}                   # name -> (width, height, refresh rate)
        self.outputs = {}                 # name -> (width, height, transform) a capturer gets

    def __call__(self, *args, check=True, timeout=None):
        if args[0] == "monitors":
            return "[]"
        self.calls.append(args)
        if args[0] == "eval":
            self.in_eval.set()
            if self.gate:
                self.gate.wait(5)
            if self.fail_eval:
                raise RuntimeError("hyprctl eval failed")
            found = re.search(r'output = "([^"]*)", mode = "(\d+)x(\d+)@(\d+)".*transform = (\d)',
                              args[1])
            if found:
                name, mode = found[1], (int(found[2]), int(found[3]), int(found[4]))
                # Like Hyprland: the capture size is renewed only when the mode changes.
                if self.modes.get(name) != mode:
                    self.modes[name] = mode
                    self.outputs[name] = mode[0], mode[1], int(found[5])
        return "ok"

    def count(self, *prefix):
        return sum(1 for c in self.calls if c[:len(prefix)] == prefix)


class FakeUInput:
    instances = []

    def __init__(self, name, **kwargs):
        self.name, self.events, self.closed = name, [], False
        FakeUInput.instances.append(self)

    def emit(self, events):
        self.events.extend(events)

    def close(self):
        self.closed = True


class FakeWatcher:
    """Listens to nothing; test_reload.py uses the real ReloadWatcher."""

    checks = ()  # no reload is pending

    def __init__(self, monitor, device_names, session_stop, check_monitor=None):
        self.stop = threading.Event()

    def start(self):
        pass

    def close(self):
        pass


class FakeCapturer:
    """A static screen: one full frame per request, damage never arrives.

    Like sdcap, it takes the frame size when it starts and never changes it; the size has the
    orientation the output had at its last mode change."""
    instances = []
    hypr = None                       # the FakeHypr that knows the outputs

    def __init__(self, output, quality, subsampling, codec, parts=4):
        self.codec, self.quality, self.parts = codec, quality, parts
        width, height, transform = self.hypr.outputs.get(output, (800, 600, 0))
        self.width, self.height = (height, width) if transform % 2 else (width, height)
        self.released = threading.Event()
        self.waiting_for_damage = threading.Event()
        self.closed = False
        self.interrupted = False
        self.level = 0
        FakeCapturer.instances.append(self)

    def set_level(self, level):
        self.level = level

    def interrupt(self):
        self.interrupted = True
        self.released.set()

    def grab(self, full):
        if full and not self.released.is_set():
            return b"frame", self.width, self.height, 0, 0, self.width, self.height
        self.waiting_for_damage.set()
        self.released.wait(5)
        raise EOFError("capturer closed")

    def close(self):
        self.closed = True
        self.released.set()


class FakeNotify:
    """Stands in for the notify-send process (subprocess.Popen)."""
    instances = []

    def __init__(self, argv, **kwargs):
        self.argv, self.kwargs = argv, kwargs
        self.returncode = None
        self.signals, self.reaped = [], False
        self.done = threading.Event()
        self.result = (b"", 0)
        FakeNotify.instances.append(self)

    def answer(self, out=b"allow\n", returncode=0):
        self.result = (out, returncode)
        self.done.set()

    def communicate(self, timeout=None):
        if not self.done.wait(timeout):
            raise subprocess.TimeoutExpired(self.argv, timeout)
        self.returncode, self.reaped = self.result[1], True
        return self.result[0], None

    def send_signal(self, number):
        self.signals.append(number)
        self.answer(b"", -number)

    def kill(self):
        self.send_signal(signal.SIGKILL)


class FakeTransport:
    """For tests that call the session directly."""

    def __init__(self, ip="192.0.2.1", trusted=None):
        self.ip, self.peer = ip, f"{ip}:5000"
        if trusted is not None:
            self.trusted = trusted
        self.sent = []                    # header types
        self.frames = []                  # framebuffer payloads
        self.sizes = []                   # framebuffer (width, height)
        self.rects = []                   # framebuffer (flag, left, top, right, bottom)
        self.was_shut_down = threading.Event()
        self.closed = False

    def send(self, header, payload=b""):
        htype = struct.unpack_from("<i", header)[0]
        if htype == sd.T_FRAMEBUFFER:
            self.sizes.append(struct.unpack_from("<ii", header, 8))
            self.frames.append(payload)
            self.rects.append((struct.unpack_from("<i", header, 64)[0],
                               *struct.unpack_from("<iiii", header, 24)))
        self.sent.append(htype)

    def shutdown(self):
        self.was_shut_down.set()

    def close(self):
        self.closed = True


def tcp_pair():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        client = socket.create_connection(listener.getsockname(), timeout=3)
        server, addr = listener.accept()
    return client, server, addr


class ViewerRule:
    """When the viewer draws and acknowledges; n lives as long as the connection."""

    def __init__(self):
        self.n = 0
        self.pending = []

    def take(self, flag, part):
        """The parts drawn (and acknowledged, once) on receiving this one, or None."""
        self.pending.append(part)
        draw = not flag or self.n % 4 == 3
        if flag:
            self.n += 1
        if not draw:
            return None
        drawn, self.pending = self.pending, []
        return drawn


class Viewer:
    """A loopback TCP client connected to a running Session."""

    def __init__(self, args, gate, ip="192.0.2.1", trusted=False):
        self.client, server, addr = tcp_pair()
        self.transport = sd.TcpTransport(server, (ip, addr[1]))
        if trusted:
            self.transport.trusted = True
        self.session = sd.open_session(self.transport, args, gate)
        self.sent_bytes = 0
        self.rule = ViewerRule()
        self.thread = None
        if self.session:
            self.thread = threading.Thread(target=self.session.run, daemon=True)
            self.thread.start()

    def send(self, data):
        self.client.sendall(data)
        self.sent_bytes += len(data)

    def consumed(self):
        """Wait until the session has read everything sent so far."""
        wait_until(lambda: self.transport.received >= self.sent_bytes, what="server to read")

    def read(self):
        """Next message type from the server, or None once it closed the connection."""
        message = self.read_message()
        return message and struct.unpack_from("<i", message[0])[0]

    def read_message(self):
        """Next (header, payload) from the server, or None once it closed the connection."""
        def exact(n):
            data = b""
            while len(data) < n:
                chunk = self.client.recv(n - len(data))
                if not chunk:
                    raise ConnectionError
                data += chunk
            return data
        try:
            header = exact(sd.HEADER_SIZE)
            return header, exact(struct.unpack_from("<I", header, 4)[0])
        except ConnectionError:
            return None

    def read_frame(self):
        """What the viewer draws next, as a list of parts (flag, rectangle, payload),
        acknowledged like the viewer does (see ViewerRule). Messages before the first part
        are skipped; none may come between the parts."""
        while True:
            message = self.read_message()
            if message is None:
                raise AssertionError(f"connection closed after {len(self.rule.pending)} parts")
            header, payload = message
            htype = struct.unpack_from("<i", header)[0]
            if htype != sd.T_FRAMEBUFFER:
                if self.rule.pending:
                    raise AssertionError(f"message {htype} between the parts of a frame")
                continue
            flag = struct.unpack_from("<i", header, 64)[0]
            drawn = self.rule.take(flag, (flag, struct.unpack_from("<iiii", header, 24), payload))
            if drawn:
                self.send(bytes(sd.header(sd.T_FRAMEBUFFER_ACK)))
                return drawn

    def read_until(self, wanted):
        seen = []
        while True:
            seen.append(self.read())
            if seen[-1] == wanted:
                return seen
            if seen[-1] is None:
                raise AssertionError(f"connection closed, saw {seen}")

    def read_to_end(self):
        seen = []
        while (htype := self.read()) is not None:
            seen.append(htype)
        return seen

    def finish(self):
        self.client.close()
        if self.thread:
            self.thread.join(3)
            self.session.close()
            join_session(self.session)


def join_session(session):
    for thread in session.threads:
        thread.join(3)


# ---- base class ----

class Case(unittest.TestCase):
    TIME_LIMIT = 8

    def setUp(self):
        def expired(*_):
            raise TimeoutError(f"test exceeded {self.TIME_LIMIT} s")

        # Cleanups run last-in first-out.
        self.addCleanup(signal.signal, signal.SIGALRM, signal.signal(signal.SIGALRM, expired))
        self.addCleanup(signal.setitimer, signal.ITIMER_REAL, 0)
        signal.setitimer(signal.ITIMER_REAL, self.TIME_LIMIT)
        self.addCleanup(self._no_threads_left, set(threading.enumerate()))
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for cls in (FakeUInput, FakeCapturer, FakeNotify):
            cls.instances = []
        self.hypr = FakeCapturer.hypr = FakeHypr()
        self.patch("hypr", self.hypr)
        self.patch("UInputDevice", FakeUInput)
        self.patch("Capturer", FakeCapturer)
        self.patch("ReloadWatcher", FakeWatcher)
        self.patch_popen(FakeNotify)
        self.patch("PING_INTERVAL", 0.05)
        self.patch("INPUT_SETTLE", 0.0)
        # Nothing may reach the user's Hyprland.
        env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.tmp.name,
                                           "XDG_STATE_HOME": self.tmp.name,
                                           "XDG_RUNTIME_DIR": self.tmp.name,
                                           "HYPRLAND_INSTANCE_SIGNATURE": "test"})
        env.start()
        self.addCleanup(env.stop)
        self.gate = sd.Gatekeeper()

    def patch(self, name, value):
        p = mock.patch.object(sd, name, value)
        p.start()
        self.addCleanup(p.stop)

    def patch_popen(self, value):
        p = mock.patch.object(sd.subprocess, "Popen", value)
        p.start()
        self.addCleanup(p.stop)

    def _no_threads_left(self, before):
        extra = [t for t in threading.enumerate() if t not in before]
        for t in extra:
            t.join(2)
        self.assertEqual([t.name for t in extra if t.is_alive()], [], "threads left behind")

    def viewer(self, ip="192.0.2.1", trusted=False, **args):
        v = Viewer(make_args(**args), self.gate, ip, trusted)
        self.addCleanup(v.finish)
        return v

    def session(self, transport, **args):
        """A Session that is not running its receive loop."""
        s = sd.Session(transport, make_args(**args), self.gate)
        self.addCleanup(join_session, s)
        self.addCleanup(s.close)
        return s

    def prompt(self, index=0):
        wait_until(lambda: len(FakeNotify.instances) > index, what="prompt")
        return FakeNotify.instances[index]

    def approve(self, viewer, index=0):
        self.prompt(index).answer()
        wait_until(lambda: viewer.session.approved, what="approval")

    def key_events(self):
        return [(code, value) for d in FakeUInput.instances for etype, code, value in d.events
                if etype == sd.EV_KEY]

    def assert_nothing_created(self):
        self.assertEqual(self.hypr.calls, [])
        self.assertEqual(FakeUInput.instances, [])
        self.assertEqual(FakeCapturer.instances, [])
