#!/usr/bin/env python3
"""hypr-sidedisplay - use an Android tablet or phone as an extra Hyprland monitor.

A display server compatible with the spacedesk Android viewer app:

  * answers the viewer's UDP discovery broadcast on port 28252,
  * accepts the viewer over TCP or USB (Android Open Accessory, see usb_aoa.py),
  * asks on the desktop before a network viewer gets the screen or may send input, and
    before a newly plugged in Android device is switched into accessory mode,
  * creates a headless Hyprland output with the viewer's resolution,
  * streams it as MJPEG or H.264 (captured and encoded by the sdcap helper),
  * injects the viewer's touch, pen and keyboard events through uinput.

See PROTOCOL.md for the wire format.
"""

import argparse
import collections
import fcntl
import html
import itertools
import json
import logging
import math
import os
import select
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unicodedata

PORT = 28252
HEADER_SIZE = 128
IDENT_PAYLOAD_SIZE = 334
DISCOVERY_REQUEST = b"SPACEDESK-NET-CLIENT"
DISCOVERY_REPLY_SIZE = 308

# Header types (offset 0 of every 128-byte header).
T_IDENTIFICATION = 0
T_PING = 1
T_FRAMEBUFFER = 2
T_VISIBILITY = 3
T_DISPLAY_SETTINGS = 4
T_EVT_DISPLAY_SETTINGS = 6
T_FRAMEBUFFER_ACK = 7
T_DISCONNECT = 8
T_ROTATION = 9
T_INPUT_MOUSE = 10
T_INPUT_KEYBOARD = 11
T_INPUT_TOUCH = 12
T_INPUT_PEN = 13
T_AUDIO = 14

COMPRESSION_MJPEG = 3
COMPRESSION_H264 = 4
MAX_PARTS = 4  # FRAMEBUFFER messages of a split frame: exactly this many, else one
SDCF_MAGIC = 0x46434453  # sdcap: the last or only part of a frame
SDCM_MAGIC = 0x4D434453  # sdcap: more parts follow
DISCONNECT_H264_INIT_FAILED = 1
DISCONNECT_H264_FAILED = 2
PING_ECHO_REQUEST = 1
PING_ECHO_REPLY = 2
STREAM_PAUSE = 1
STREAM_PLAY = 2

# Viewer messages that act on the desktop; dropped until the connection is approved.
INPUT_TYPES = frozenset({T_INPUT_MOUSE, T_INPUT_KEYBOARD, T_INPUT_TOUCH, T_INPUT_PEN})

# Connection approval and limits for untrusted (network) viewers. Times are in seconds.
NOTIFY_SEND = "notify-send"
APPROVAL_TIMEOUT = 30.0
PING_INTERVAL = 2.0
IDENT_TIMEOUT = 10.0
DENY_COOLDOWN = 60.0
ABANDON_WINDOW = 60.0  # two prompts abandoned within this time start the cool-down
MAX_UNAPPROVED = 16
MAX_UNAPPROVED_PER_IP = 4
MAX_PROMPTS = 3
MAX_PROMPTS_PER_IP = 1
MAX_DENIED_RECORDS = 1024
MAX_TRUSTED = 100
MAX_STATE_BYTES = 65536  # larger trusted.json or usb.json files are ignored
MAX_PAYLOAD_UNAPPROVED = 4096
MAX_PAYLOAD = 1024 * 1024

# Recovery and teardown. Times are in seconds.
ACK_TIMEOUT = 1.0        # frames are owed an acknowledgement and none arrives
PROBE_INTERVAL = 2.0     # full frames sent to a viewer that stopped acknowledging
SILENCE_TIMEOUT = 30.0   # no byte from a TCP viewer that used to answer pings
WATCH_INTERVAL = 0.1
INPUT_SETTLE = 0.3
PEN_PROXIMITY_TIMEOUT = 0.5  # a pen that is not touching and sends nothing has left
RESTART_WINDOW = 30.0    # more than MAX_RESTARTS capture helper deaths in it end the session
MAX_RESTARTS = 3
SHAPE_RETRY_DELAY = 0.1  # before a new capturer if frames still have the old orientation
MAX_SHAPE_RETRIES = 10
DISCONNECT_TIMEOUT = 0.5
CLOSE_TIMEOUT = 6.0      # longer than the 5 s USB write timeout
SHUTDOWN_TIMEOUT = 5.0   # for all session threads together
FAREWELL_WAIT = 1.5      # at shutdown, for all farewells together
REMOVAL_WAIT = 6.0       # at shutdown, for all monitor removals together
HYPR_TIMEOUT = 5.0
HYPR_REMOVE_TIMEOUT = 2.0
EVENT_RETRY = 1.0         # between connections to Hyprland's event socket
EVENT_BIND_TIMEOUT = 1.0  # for hyprctl there; the teardown waits for it
EVENT_LINE_MAX = 1024     # longer event lines are cut
USB_STOP_TIMEOUT = 4.0   # for the USB watcher to close its prompt

# Kernel liveness checks of TCP viewers (seconds, probes, milliseconds).
KEEPALIVE_IDLE = 10
KEEPALIVE_INTERVAL = 5
KEEPALIVE_COUNT = 4
TCP_USER_TIMEOUT_MS = 30000
MAX_KEY_QUEUE = 256
WTYPE_TIMEOUT = 5.0
DISCOVERY_RETRY = 0.2
DISCOVERY_LOG_INTERVAL = 60.0
MAX_DISCOVERY_SEEN = 1024

HERE = os.path.dirname(os.path.abspath(__file__))
SDCAP = os.path.join(HERE, "build", "sdcap")

log = logging.getLogger("sidedisplay")


# --------------------------------------------------------------------------
# Wire helpers
# --------------------------------------------------------------------------

def header(htype, payload_len=0):
    h = bytearray(HEADER_SIZE)
    struct.pack_into("<iI", h, 0, htype, payload_len)
    return h


def utf16_field(raw):
    """Decode the viewer's ASCII-in-UTF16 identification strings."""
    return raw.decode("utf-16-le", "ignore").split("\x00", 1)[0].strip()


def clean_text(text, limit=40):
    """Make a string from the network safe to log and to show in a notification.

    Drops control, format (including bidirectional overrides) and unassigned characters,
    and backslashes, which notify-send would expand as escape sequences."""
    text = "".join(" " if c.isspace() else c for c in text)
    text = "".join(c for c in text if unicodedata.category(c)[0] != "C" and c != "\\")
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "..."


# --------------------------------------------------------------------------
# uinput
# --------------------------------------------------------------------------

EV_SYN, EV_KEY, EV_ABS = 0x00, 0x01, 0x03
SYN_REPORT = 0
BTN_TOOL_PEN = 0x140
BTN_TOUCH = 0x14A
ABS_X, ABS_Y = 0x00, 0x01
ABS_PRESSURE = 0x18
ABS_MT_SLOT = 0x2F
ABS_MT_POSITION_X = 0x35
ABS_MT_POSITION_Y = 0x36
ABS_MT_TRACKING_ID = 0x39
INPUT_PROP_DIRECT = 0x01
BUS_VIRTUAL = 0x06

UI_SET_EVBIT = 0x40045564
UI_SET_KEYBIT = 0x40045565
UI_SET_ABSBIT = 0x40045567
UI_SET_PROPBIT = 0x4004556E
UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502
UI_DEV_SETUP = 0x405C5503
UI_ABS_SETUP = 0x401C5504

ABS_MAX = 32767
MAX_SLOTS = 10
PRESSURE_MAX = 4095
# libinput takes the tip to be down from about 5 % of the pressure range on.
PRESSURE_FLOOR = PRESSURE_MAX * 8 // 100
PIXELS_PER_MM = 10  # assumed, to give the pen tablet a physical size


class UInputDevice:
    def __init__(self, name, keys=(), abs_axes=(), props=(), resolution=None):
        """resolution: {axis: units per mm}; libinput needs it to accept a tablet."""
        self.fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        try:
            self._setup(name, keys, abs_axes, props, resolution)
        except BaseException:
            os.close(self.fd)
            raise
        self.lock = threading.Lock()

    def _setup(self, name, keys, abs_axes, props, resolution):
        fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_SYN)
        if keys:
            fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_KEY)
            for k in keys:
                fcntl.ioctl(self.fd, UI_SET_KEYBIT, k)
        absmax = [0] * 64
        if abs_axes:
            fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_ABS)
            for axis, maximum in abs_axes:
                fcntl.ioctl(self.fd, UI_SET_ABSBIT, axis)
                absmax[axis] = maximum
        for p in props:
            fcntl.ioctl(self.fd, UI_SET_PROPBIT, p)
        if resolution:  # struct uinput_setup and uinput_abs_setup
            fcntl.ioctl(self.fd, UI_DEV_SETUP, struct.pack(
                "<HHHH80sI", BUS_VIRTUAL, 0x5344, 0x0001, 1, name.encode()[:79], 0))
            for axis, maximum in abs_axes:
                fcntl.ioctl(self.fd, UI_ABS_SETUP, struct.pack(
                    "<H2x6i", axis, 0, 0, maximum, 0, 0, resolution.get(axis, 0)))
        else:  # struct uinput_user_dev (legacy setup interface)
            dev = struct.pack("<80sHHHHi", name.encode()[:79], BUS_VIRTUAL, 0x5344, 0x0001, 1, 0)
            dev += struct.pack("<64i", *absmax) + bytes(64 * 4 * 3)
            os.write(self.fd, dev)
        fcntl.ioctl(self.fd, UI_DEV_CREATE)

    def emit(self, events):
        data = b"".join(struct.pack("<qqHHi", 0, 0, t, c, v) for t, c, v in events)
        data += struct.pack("<qqHHi", 0, 0, EV_SYN, SYN_REPORT, 0)
        with self.lock:
            os.write(self.fd, data)

    def close(self):
        try:
            fcntl.ioctl(self.fd, UI_DEV_DESTROY)
        finally:
            os.close(self.fd)


class TouchScreen:
    """Multi-touch (protocol B) device fed from the viewer's touch packets."""

    def __init__(self, name):
        self.dev = UInputDevice(
            name,
            keys=[BTN_TOUCH],
            abs_axes=[(ABS_X, ABS_MAX), (ABS_Y, ABS_MAX), (ABS_MT_SLOT, MAX_SLOTS - 1),
                      (ABS_MT_TRACKING_ID, 65535), (ABS_MT_POSITION_X, ABS_MAX),
                      (ABS_MT_POSITION_Y, ABS_MAX)],
            props=[INPUT_PROP_DIRECT],
        )
        self.active = {}  # pointer id -> slot
        self.tracking = itertools.count(1)

    def update(self, contacts):
        """contacts: {pointer_id: (x, y)} normalised to 0..ABS_MAX; {} lifts all."""
        ev = []
        for pid in [p for p in self.active if p not in contacts]:
            ev += [(EV_ABS, ABS_MT_SLOT, self.active.pop(pid)), (EV_ABS, ABS_MT_TRACKING_ID, -1)]
        for pid, (x, y) in contacts.items():
            slot = self.active.get(pid)
            if slot is None:
                used = set(self.active.values())
                free = [s for s in range(MAX_SLOTS) if s not in used]
                if not free:
                    continue
                slot = self.active[pid] = free[0]
                ev += [(EV_ABS, ABS_MT_SLOT, slot),
                       (EV_ABS, ABS_MT_TRACKING_ID, next(self.tracking) & 0xFFFF)]
            else:
                ev.append((EV_ABS, ABS_MT_SLOT, slot))
            ev += [(EV_ABS, ABS_MT_POSITION_X, x), (EV_ABS, ABS_MT_POSITION_Y, y)]
        if contacts:
            x, y = next(iter(contacts.values()))
            ev += [(EV_ABS, ABS_X, x), (EV_ABS, ABS_Y, y)]
        ev.append((EV_KEY, BTN_TOUCH, 1 if self.active else 0))
        self.dev.emit(ev)

    def close(self):
        if self.active:
            self.update({})
        self.dev.close()


class Pen:
    """Graphics tablet pen with pressure and hover, fed from the viewer's pen packets.

    The viewer does not tell when the pen leaves, so one worker thread takes it out of
    range once it is not touching and nothing has arrived for a while."""

    def __init__(self, name, width, height):
        # Before the device is opened: a failure here must not leak its descriptor.
        self.cond = threading.Condition()  # guards the state below and writes to the device
        self.worker = threading.Thread(target=self.run, daemon=True)
        self.dev = UInputDevice(
            name,
            keys=[BTN_TOOL_PEN, BTN_TOUCH],
            abs_axes=[(ABS_X, ABS_MAX), (ABS_Y, ABS_MAX), (ABS_PRESSURE, PRESSURE_MAX)],
            props=[INPUT_PROP_DIRECT],
            resolution={ABS_X: max(1, ABS_MAX * PIXELS_PER_MM // width),
                        ABS_Y: max(1, ABS_MAX * PIXELS_PER_MM // height)},
        )
        self.near = False     # in range
        self.down = False     # tip on the surface
        self.deadline = None  # when to leave the range; None while down or out of range
        self.closed = False
        self.failed = False   # a write error has been reported
        try:
            self.worker.start()
        except BaseException:
            self.dev.close()
            raise

    def update(self, x, y, pressure, contact):
        """x, y: 0..ABS_MAX; pressure: 0..1, ignored unless in contact."""
        at = [(EV_ABS, ABS_X, x), (EV_ABS, ABS_Y, y)]
        value = 0
        if contact:
            pressure = max(0.0, min(1.0, pressure)) if math.isfinite(pressure) else 0.0
            value = PRESSURE_FLOOR + round(pressure * (PRESSURE_MAX - PRESSURE_FLOOR))
        with self.cond:
            if self.closed:
                return
            if not self.near:
                # A frame of its own: libinput takes pressure on entering for sensor wear.
                self.near = self._emit(
                    [(EV_KEY, BTN_TOOL_PEN, 1), *at, (EV_ABS, ABS_PRESSURE, 0)])
            if self._emit([*at, (EV_ABS, ABS_PRESSURE, value),
                           (EV_KEY, BTN_TOUCH, 1 if contact else 0)]):
                self.down = bool(contact)
            idle = self.deadline is None
            # No deadline in contact: a pen resting on the surface sends nothing.
            self.deadline = None if contact else time.monotonic() + PEN_PROXIMITY_TIMEOUT
            if idle and not contact:
                self.cond.notify()  # otherwise the worker wakes in time by itself

    def release(self):
        """Lift the tip and leave the range."""
        with self.cond:
            if not self.closed:
                self._leave()

    def _emit(self, events):
        """False if the write failed; only the first failure is logged. The caller holds cond."""
        try:
            self.dev.emit(events)
        except OSError as e:
            if not self.failed:
                self.failed = True
                log.warning("pen input failed: %s", e)
            return False
        return True

    def _leave(self):
        """The caller holds cond."""
        self.deadline = None
        if self.down:
            self._emit([(EV_ABS, ABS_PRESSURE, 0), (EV_KEY, BTN_TOUCH, 0)])
            self.down = False
        if self.near:
            self._emit([(EV_KEY, BTN_TOOL_PEN, 0)])
            self.near = False

    def run(self):
        with self.cond:
            while not self.closed:
                left = None if self.deadline is None else self.deadline - time.monotonic()
                if left is None or left > 0:
                    self.cond.wait(left)
                    continue
                self._leave()

    def close(self):
        with self.cond:
            if self.closed:
                return
            self.closed = True  # the worker writes nothing any more
            self.cond.notify_all()
        self.worker.join(1.0)
        try:
            with self.cond:
                self._leave()
        finally:
            self.dev.close()


# Android KeyEvent keycode -> Linux input keycode.
ANDROID_TO_LINUX = {
    7: 11, 8: 2, 9: 3, 10: 4, 11: 5, 12: 6, 13: 7, 14: 8, 15: 9, 16: 10,       # 0-9
    19: 103, 20: 108, 21: 105, 22: 106, 23: 28,                                # dpad
    24: 115, 25: 114, 164: 113,                                                # volume
    55: 51, 56: 52, 57: 56, 58: 100, 59: 42, 60: 54, 61: 15, 62: 57,
    66: 28, 67: 14, 68: 41, 69: 12, 70: 13, 71: 26, 72: 27, 73: 43, 74: 39,
    75: 40, 76: 53, 92: 104, 93: 109, 111: 1, 112: 111, 113: 29, 114: 97,
    115: 58, 116: 70, 117: 125, 118: 126, 120: 99, 121: 119, 122: 102,
    123: 107, 124: 110, 143: 69,
    131: 59, 132: 60, 133: 61, 134: 62, 135: 63, 136: 64, 137: 65, 138: 66,
    139: 67, 140: 68, 141: 87, 142: 88,                                        # F1-F12
    144: 82, 145: 79, 146: 80, 147: 81, 148: 75, 149: 76, 150: 77, 151: 71,
    152: 72, 153: 73, 154: 98, 155: 55, 156: 74, 157: 78, 158: 83, 160: 96,    # numpad
}
ANDROID_TO_LINUX.update(zip(range(29, 55), [30, 48, 46, 32, 18, 33, 34, 35, 23, 36, 37, 38, 50,
                                            49, 24, 25, 16, 19, 31, 20, 22, 47, 17, 45, 21, 44]))


class Keyboard:
    """Keys (uinput) and characters (wtype), applied in order by one worker thread."""

    def __init__(self, name):
        self.dev = UInputDevice(name, keys=sorted(set(ANDROID_TO_LINUX.values())))
        self.wtype = shutil.which("wtype")
        self.cond = threading.Condition()
        self.queue = collections.deque()  # str: text to type; tuple: (key code, value) pairs
        self.held = set()                 # keys whose press was queued and release was not
        self.pressed = set()              # keys that are down on the device
        self.closing = False
        self.dropping = False
        self.worker = threading.Thread(target=self.run, daemon=True)
        try:
            self.worker.start()
        except BaseException:
            self.dev.close()
            raise

    def key(self, android_code, flags, unicode_char):
        if flags == 4:  # soft keyboard sent a unicode character
            # Surrogates cannot be passed to a program.
            valid = 0 < unicode_char < 0x110000 and not 0xD800 <= unicode_char < 0xE000
            if valid and self.wtype:
                self.put(chr(unicode_char))
            return
        code = ANDROID_TO_LINUX.get(android_code)
        if code is None:
            log.debug("unmapped android keycode %d", android_code)
            return
        if flags == 0:
            self.put(((code, 1),))
        elif flags == 2:
            self.put(((code, 0),))
        else:  # 0x8000 / 0x10000: complete key stroke
            self.put(((code, 1), (code, 0)))

    def put(self, item):
        with self.cond:
            if self.closing:
                return
            single = item[0] if isinstance(item, tuple) and len(item) == 1 else None
            # A queued or applied press must always get its release.
            release = single is not None and single[1] == 0 and single[0] in self.held
            if len(self.queue) >= MAX_KEY_QUEUE and not release:
                if not self.dropping:
                    log.warning("keyboard input arrives too fast, dropping keys")
                self.dropping = True
                return
            self.dropping = False
            if single is not None:
                (self.held.add if single[1] else self.held.discard)(single[0])
            self.queue.append(item)
            self.cond.notify()

    def run(self):
        while True:
            with self.cond:
                self.cond.wait_for(lambda: self.queue or self.closing)
                if self.closing:
                    return
                item = self.queue.popleft()
                while isinstance(item, str) and self.queue and isinstance(self.queue[0], str):
                    item += self.queue.popleft()
            try:
                if isinstance(item, str):
                    self.type_text(item)
                else:
                    for code, value in item:
                        self.emit(code, value)
            except (OSError, ValueError) as e:
                log.warning("keyboard input failed: %s", e)

    def emit(self, code, value):
        self.dev.emit([(EV_KEY, code, value)])
        (self.pressed.add if value else self.pressed.discard)(code)

    def type_text(self, text):
        proc = subprocess.Popen([self.wtype, "--", text], stdin=subprocess.DEVNULL)
        deadline = time.monotonic() + WTYPE_TIMEOUT
        while not self.closing and time.monotonic() < deadline:
            try:
                proc.wait(0.05)
                return
            except subprocess.TimeoutExpired:
                pass
        proc.kill()
        proc.wait()
        if not self.closing:
            log.warning("wtype did not finish in time")

    def close(self):
        with self.cond:
            self.closing = True
            self.queue.clear()
            self.cond.notify_all()
        self.worker.join(1.0)
        try:
            for code in list(self.pressed):
                self.emit(code, 0)
        finally:
            self.dev.close()


# --------------------------------------------------------------------------
# Hyprland virtual monitor
# --------------------------------------------------------------------------

def hypr(*args, check=True, timeout=None):
    timeout = HYPR_TIMEOUT if timeout is None else timeout
    try:
        r = subprocess.run(["hyprctl", *args], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"hyprctl {' '.join(args)}: no answer within {timeout:g} s") from None
    out = (r.stdout + r.stderr).strip()
    if check and (r.returncode != 0 or out not in ("ok", "")):
        raise RuntimeError(f"hyprctl {' '.join(args)}: {out}")
    return out


def lua_str(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def remove_output(name):
    """Remove a virtual monitor; a failure is logged, not raised."""
    try:
        hypr("output", "remove", name, timeout=HYPR_REMOVE_TIMEOUT)
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        log.error("cannot remove %s: %s", name, " ".join(str(e).split()))


class VirtualMonitor:
    def __init__(self, name, width, height, fps, position, scale):
        self.name, self.width, self.height = name, width, height
        self.fps, self.position, self.scale = fps, position, scale
        self.transform = 0
        self.rate_offset = 0  # 0 or 1 Hz above fps, see set_transform()
        try:
            hypr("output", "create", "headless", name)
        except RuntimeError as e:
            if isinstance(e.__context__, subprocess.TimeoutExpired):
                self.remove()  # Hyprland may have created it nevertheless
            raise
        try:
            self.apply()
        except BaseException:
            self.remove()
            raise

    def apply(self):
        hypr("eval",
             "hl.monitor({ output = %s, mode = %s, position = %s, scale = %s, transform = %d })"
             % (lua_str(self.name),
                lua_str(f"{self.width}x{self.height}@{self.fps + self.rate_offset}"),
                lua_str(self.position), self.scale, self.transform))

    def set_transform(self, transform):
        if transform != self.transform:
            self.transform = transform
            # Hyprland (0.57.2) renews the size of capture sessions only when the mode
            # changes; after a new transform alone they may keep the old orientation.
            self.rate_offset ^= 1
            self.apply()

    def bind_device(self, device_name, timeout=None):
        hypr("eval", "hl.device({ name = %s, output = %s })"
             % (lua_str(device_name), lua_str(self.name)), timeout=timeout)

    def remove(self):
        remove_output(self.name)


def event_socket_path():
    """Hyprland's event socket, or None outside of a session."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    instance = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    if runtime and instance:
        return os.path.join(runtime, "hypr", instance, ".socket2.sock")
    return None


class ReloadWatcher:
    """Binds the input devices again when Hyprland has reloaded its configuration, which
    forgets what hyprctl eval has set. The monitor is left as it is."""

    def __init__(self, monitor, device_names, session_stop):
        self.monitor, self.device_names = monitor, device_names
        self.partial = b""  # the start of a line still being received
        self.warned = False
        self.stop = threading.Event()
        self.session_stop = session_stop  # only read here
        self.thread = threading.Thread(target=self.run, daemon=True)

    def stopped(self):
        return self.stop.is_set() or self.session_stop.is_set()

    def start(self):
        if not self.stopped():
            self.thread.start()

    def run(self):
        path = event_socket_path()
        if not path:
            self.warn("XDG_RUNTIME_DIR or HYPRLAND_INSTANCE_SIGNATURE is not set")
            return
        while not self.stopped():
            try:
                with socket.socket(socket.AF_UNIX) as sock:
                    sock.settimeout(WATCH_INTERVAL)
                    sock.connect(path)
                    self.listen(sock)
                self.warn("connection closed")
            except OSError as e:
                self.warn(e)
            self.stop.wait(EVENT_RETRY)

    def warn(self, problem):
        if not (self.warned or self.stopped()):
            self.warned = True
            log.warning("no events from Hyprland (%s): after a config reload, touch and pen "
                        "may act on the wrong screen", problem)

    def listen(self, sock):
        self.bind()  # a reload may have happened while nobody listened
        self.partial = b""
        while not self.stopped():
            try:
                data = sock.recv(4096)
            except TimeoutError:
                continue
            if not data:
                return
            *lines, rest = (self.partial + data).split(b"\n")
            self.partial = rest[:EVENT_LINE_MAX]
            if any(line.startswith(b"configreloaded>>") for line in lines):
                self.bind()

    def bind(self):
        for name in self.device_names:
            if self.stopped():
                return
            try:
                self.monitor.bind_device(name, timeout=EVENT_BIND_TIMEOUT)
            except (RuntimeError, OSError) as e:
                log.warning("cannot bind %s to %s: %s", name, self.monitor.name,
                            " ".join(str(e).split()))

    def close(self):
        """No binding starts or runs after this returns."""
        self.stop.set()
        if self.thread.ident is not None:  # not started for a session that has ended
            self.thread.join()


# --------------------------------------------------------------------------
# Capture helper
# --------------------------------------------------------------------------

class Capturer:
    def __init__(self, output, quality, subsampling, codec, parts=MAX_PARTS):
        self.codec = codec
        self.interrupted = False
        argv = [SDCAP, output, str(quality), str(subsampling), codec]
        if codec == "jpeg":
            argv.append(str(parts))
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def grab(self, full):
        """Returns (data, out_w, out_h, x, y, w, h); data is b'' on capture failure.

        If a JPEG frame is split, the seven values describe its last part and the parts
        before it follow, in order, as further elements (data, x, y, w, h).

        full: JPEG encodes the whole output, H.264 emits an IDR frame."""
        self.proc.stdin.write(b"F" if full else b"D")
        self.proc.stdin.flush()
        earlier = []
        while True:
            hdr = self.proc.stdout.read(32)
            if len(hdr) != 32:
                raise EOFError("sdcap exited")
            magic, length, ow, oh, x, y, w, h = struct.unpack("<8I", hdr)
            more = magic == SDCM_MAGIC
            # A failure is a single empty answer: no part of a split frame is empty.
            if (magic not in (SDCF_MAGIC, SDCM_MAGIC)
                    or (more and len(earlier) == MAX_PARTS - 1)
                    or (not more and len(earlier) not in (0, MAX_PARTS - 1))
                    or (not length and (more or earlier))):
                raise EOFError("sdcap protocol error")
            jpeg = self.proc.stdout.read(length) if length else b""
            if len(jpeg) != length:
                raise EOFError("sdcap exited")
            if not more:
                return (jpeg, ow, oh, x, y, w, h, *earlier)
            earlier.append((jpeg, x, y, w, h))

    def interrupt(self):
        """Make a grab() in progress fail. Unlike close(), safe to call from any thread."""
        self.interrupted = True
        self.proc.kill()

    def close(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        for pipe in (self.proc.stdin, self.proc.stdout):
            try:
                pipe.close()
            except OSError:
                pass


# --------------------------------------------------------------------------
# Transports
# --------------------------------------------------------------------------

class TcpTransport:
    trusted = False  # anyone on the network can connect: needs approval

    def __init__(self, sock, addr):
        self.sock = sock
        self.ip = addr[0]
        self.peer = f"{addr[0]}:{addr[1]}"
        self.closed = False
        self.received = 0  # bytes taken out of the socket so far
        self.last_received = time.monotonic()
        self.count_lock = threading.Lock()
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        # Keep urgent (out-of-band) data in the stream: otherwise FIONREAD only counts up to
        # the urgent mark, and arrived() would miss input queued behind it.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_OOBINLINE, 1)
        # The kernel ends connections to peers that vanished, whether or not they answer pings.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for option, value in ((socket.TCP_KEEPIDLE, KEEPALIVE_IDLE),
                              (socket.TCP_KEEPINTVL, KEEPALIVE_INTERVAL),
                              (socket.TCP_KEEPCNT, KEEPALIVE_COUNT),
                              (socket.TCP_USER_TIMEOUT, TCP_USER_TIMEOUT_MS)):
            sock.setsockopt(socket.IPPROTO_TCP, option, value)

    def send(self, header, payload=b""):
        self.sock.sendall(bytes(header) + payload)

    def send_last(self, header):
        """Send a farewell only as far as that is possible without waiting for the peer."""
        self.sock.send(bytes(header), socket.MSG_DONTWAIT)

    def silent_for(self):
        """Seconds since the peer's last byte; 0 while some are waiting to be read."""
        with self.count_lock:
            queued = fcntl.ioctl(self.sock.fileno(), termios.FIONREAD, bytes(4))
            if struct.unpack("i", queued)[0]:
                return 0.0
            return time.monotonic() - self.last_received

    def recv_exact(self, n):
        buf = bytearray(n)
        view = memoryview(buf)
        got = 0
        while got < n:
            self.sock.recv(1, socket.MSG_PEEK)  # wait for data without holding the lock
            with self.count_lock:
                r = self.sock.recv_into(view[got:], n - got)
                self.received += r
                self.last_received = time.monotonic()
            if r == 0:
                raise ConnectionError("peer closed connection")
            got += r
        return bytes(buf)

    def arrived(self):
        """Stream position up to which the peer's data has reached this host."""
        with self.count_lock:
            queued = fcntl.ioctl(self.sock.fileno(), termios.FIONREAD, bytes(4))
            return self.received + struct.unpack("i", queued)[0]

    def shutdown(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def close(self):
        self.closed = True
        self.sock.close()


# --------------------------------------------------------------------------
# Connection approval
# --------------------------------------------------------------------------

def default_trusted_file():
    base = os.environ.get("XDG_STATE_HOME", "")
    if not os.path.isabs(base):
        base = os.path.expanduser("~/.local/state")
    return os.path.join(base, "hypr-sidedisplay", "trusted.json")


def check_directory(directory):
    st = os.lstat(directory)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise OSError(f"{directory} is not a directory owned by this user")
    return st


def load_records(path, key, field):
    """{ID: flag} from a state file that only this user can write, oldest first.

    The file holds {key: [{"id": text, field: bool}, ...]}. Anything else counts as empty."""
    try:
        directory = os.path.dirname(path)
        if check_directory(directory).st_mode & 0o022:
            raise OSError(f"{directory} is writable by group or others")
        # O_NONBLOCK: opening a FIFO must not hang.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                raise OSError("not a regular file owned by this user")
            if st.st_mode & 0o022:
                raise OSError("writable by group or others")
            with open(fd, "rb", closefd=False) as f:
                raw = f.read(MAX_STATE_BYTES + 1)
        finally:
            os.close(fd)
        if len(raw) > MAX_STATE_BYTES:
            raise ValueError("file too large")
        records = json.loads(raw)[key]
        if not isinstance(records, list) or not all(
                isinstance(r, dict) and isinstance(r.get("id"), str)
                and isinstance(r.get(field), bool) for r in records):
            raise ValueError("unexpected format")
        return {r["id"]: r[field] for r in records}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as e:
        log.warning("ignoring %s: %s", path, e)
        return {}


def save_records(path, key, field, values):
    """Replace a state file with the newest of values ({ID: flag}); see load_records."""
    records = [{"id": g, field: v} for g, v in values.items()][-MAX_TRUSTED:]
    text = json.dumps({key: records})
    while records and len(text) > MAX_STATE_BYTES:  # ASCII: one byte per character
        del records[0]
        text = json.dumps({key: records})
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    check_directory(directory)
    os.chmod(directory, 0o700)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".state-")
    try:
        with os.fdopen(fd, "w") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


class Gatekeeper:
    """Limits and memory shared by all untrusted connections, and the USB decisions."""

    def __init__(self, trusted_file=None):
        self.lock = threading.Lock()
        self.trusted_file = trusted_file or default_trusted_file()
        self.usb_file = os.path.join(os.path.dirname(self.trusted_file), "usb.json")
        self.unapproved = collections.Counter()  # IP -> open, not yet approved connections
        self.prompts = collections.Counter()     # IP -> pending prompts
        self.denied = {}                         # IP -> end of cool-down, oldest first
        self.abandoned = {}                      # IP -> last abandoned prompt, oldest first

    def admit(self, ip):
        with self.lock:
            if (sum(self.unapproved.values()) >= MAX_UNAPPROVED
                    or self.unapproved[ip] >= MAX_UNAPPROVED_PER_IP):
                return False
            self.unapproved[ip] += 1
            return True

    def release(self, ip):
        with self.lock:
            self.unapproved[ip] -= 1
            if self.unapproved[ip] <= 0:
                del self.unapproved[ip]

    def _expire(self):
        now = time.monotonic()
        while self.denied and next(iter(self.denied.values())) <= now:
            del self.denied[next(iter(self.denied))]
        while self.abandoned and next(iter(self.abandoned.values())) <= now - ABANDON_WINDOW:
            del self.abandoned[next(iter(self.abandoned))]

    @staticmethod
    def _record(records, ip, value):
        """Add ip as the newest record, forgetting the oldest beyond the limit."""
        records.pop(ip, None)
        records[ip] = value
        while len(records) > MAX_DENIED_RECORDS:
            del records[next(iter(records))]

    def begin_prompt(self, ip):
        """Reserve a prompt. Returns None, or the reason why none may be shown."""
        with self.lock:
            self._expire()
            if ip in self.denied:
                return "rejected recently"
            if self.prompts[ip] >= MAX_PROMPTS_PER_IP:
                return "a prompt for this address is already open"
            if sum(self.prompts.values()) >= MAX_PROMPTS:
                return "too many open prompts"
            self.prompts[ip] += 1
            return None

    def cancel_prompt(self, ip):
        """Give back a reservation whose prompt was never shown."""
        with self.lock:
            self._unreserve(ip)

    def _unreserve(self, ip):
        """The caller holds the lock."""
        self.prompts[ip] -= 1
        if self.prompts[ip] <= 0:
            del self.prompts[ip]

    def end_prompt(self, ip, allowed):
        """allowed: the answer, or None if the connection ended before there was one."""
        with self.lock:  # no new prompt between giving the reservation back and the record
            self._unreserve(ip)
            self._expire()
            # A single dropped connection is free; repeating it would allow endless prompts.
            repeated = allowed is None and ip in self.abandoned
            if allowed is None and not repeated:
                self._record(self.abandoned, ip, time.monotonic())
                return
            self.abandoned.pop(ip, None)
            if not allowed:
                self._record(self.denied, ip, time.monotonic() + DENY_COOLDOWN)

    def is_trusted(self, guid, with_input):
        """Whether the device was approved, for input too if with_input is set."""
        with self.lock:
            devices = load_records(self.trusted_file, "trusted", "input")
        may_input = devices.get(guid) if guid else None
        return may_input is not None and (may_input or not with_input)

    def remember(self, guid, with_input):
        if not guid:
            return
        with self.lock:
            devices = load_records(self.trusted_file, "trusted", "input")
            devices.pop("", None)
            with_input = devices.pop(guid, False) or with_input  # never downgrade
            devices[guid] = with_input
            try:
                save_records(self.trusted_file, "trusted", "input", devices)
            except OSError as e:
                log.warning("cannot remember device: %s", e)

    # ---- USB devices (see usb_aoa.UsbWatcher) ----
    def usb_decision(self, device_id):
        """True: use it as a display, False: never, None: the user has not decided."""
        with self.lock:
            return load_records(self.usb_file, "devices", "allow").get(device_id)

    def remember_usb(self, device_id, allow):
        with self.lock:
            devices = load_records(self.usb_file, "devices", "allow")
            devices.pop(device_id, None)
            devices[device_id] = allow
            try:
                save_records(self.usb_file, "devices", "allow", devices)
            except OSError as e:
                log.warning("cannot remember USB device: %s", e)

    def ask_usb(self, label, cancel):
        """Ask whether to use a USB device; returns like usb_decision, None meaning not now."""
        name = clean_text(label) or "unknown device"
        answer = run_prompt("USB device connected", f"Use {html.escape(name)} as a display?",
                            {"allow": "Use as display", "never": "Never for this device"}, cancel)
        if answer is None:
            return None  # cancelled
        choice, reason = answer
        if choice is None:
            log.info("not using %s for now (%s); plug it in again to be asked", name,
                     reason or "dismissed")
            return None
        return choice == "allow"


def stop_process(proc):
    """End a notify-send that is still waiting (SIGINT closes its notification) and reap it."""
    if proc.returncode is None:
        proc.send_signal(signal.SIGINT)
        try:
            proc.communicate(timeout=1.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()


def run_prompt(title, body, actions, cancel, keep_alive=None):
    """Show a notification with buttons; actions is {name: label}.

    Returns (name of the chosen action, "") or (None, why there is none), where an empty
    reason means dismissed, or None if cancel was set while waiting. keep_alive() is called
    every PING_INTERVAL. The caller has to clean and escape the body."""
    argv = [NOTIFY_SEND, "--app-name=hypr-sidedisplay", "--urgency=critical"]
    for name, label in actions.items():
        argv += ["-A", f"{name}={label}"]
    argv += ["--", title, body]
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
    except (OSError, ValueError) as e:
        return None, f"cannot run notify-send: {e}"
    deadline = time.monotonic() + APPROVAL_TIMEOUT
    next_ping = 0.0
    try:
        while not cancel.is_set():
            now = time.monotonic()
            if now >= deadline:
                return None, "no answer to the prompt"
            if keep_alive and now >= next_ping:
                keep_alive()
                next_ping = now + PING_INTERVAL
            try:
                out, _ = proc.communicate(timeout=0.1)
            except subprocess.TimeoutExpired:
                continue
            if cancel.is_set():
                break
            if proc.returncode != 0:
                return None, f"notify-send failed with status {proc.returncode}"
            for name in actions:
                if out in (name.encode(), name.encode() + b"\n"):
                    return name, ""
            return None, ""
        return None
    finally:
        stop_process(proc)


def prompt_user(ip, model, view_only, cancel, keep_alive):
    """Ask on the desktop whether a viewer may connect.

    Returns (allowed, reason for refusing), or None if cancel was set while waiting.
    Anything but an explicit "allow" refuses. keep_alive() is called every PING_INTERVAL."""
    name = clean_text(model) or "unknown device"
    wants = "view this screen" + ("" if view_only else " and send keyboard and touch input")
    body = f"{html.escape(name)} at {html.escape(clean_text(ip, 64))} wants to {wants}."
    answer = run_prompt("Allow this viewer?", body, {"allow": "Allow", "deny": "Deny"}, cancel,
                        keep_alive)
    if answer is None:
        return None
    choice, reason = answer
    if choice == "allow":
        return True, ""
    return False, reason or "denied or dismissed"


# --------------------------------------------------------------------------
# One viewer connection
# --------------------------------------------------------------------------

# Viewer instance IDs whose H.264 decoder failed; they get MJPEG from then on.
_h264_failed = set()

_monitor_ids = itertools.count(1)


def free_monitor_index():
    try:
        taken = {m["name"] for m in json.loads(hypr("monitors", "all", "-j", check=False))}
    except ValueError:
        taken = set()
    for n in _monitor_ids:
        if f"SIDEDISPLAY-{n}" not in taken:
            return n


class Session:
    def __init__(self, transport, args, gate):
        self.transport, self.args, self.gate = transport, args, gate
        # Only a transport that says so is trusted (USB: plugged in by hand).
        self.trusted = getattr(transport, "trusted", False) is True
        self.ip = getattr(transport, "ip", transport.peer)
        self.guarded = not self.trusted and args.approval != "off"  # has to be approved
        self.state_lock = threading.Lock()  # approval, resource creation and teardown
        self.approved = False   # resources may exist and input is applied
        self.input_from = 0     # input that arrived before this stream position is stale
        self.identity = None    # (instance, model) the approval is bound to
        self.wanted = None      # latest stream parameters
        self.early_state = {}   # header type -> latest rotation / pause-play before approval
        self.identified = False
        self.counted = False    # holds one of the gate's unapproved slots
        self.ident_timer = None
        self.approval_thread = None
        self.threads = []
        self.send_lock = threading.Lock()
        self.stop = threading.Event()
        self.ping_wake = threading.Event()  # VISIBILITY is due, or the session closes
        self.flow = threading.Condition()
        self.closed = False
        self.sent_times = collections.deque()  # send time of every unacknowledged frame
        self.sending = False    # the newest of them is still being sent; guarded by flow
        self.rtts = []
        self.playing = threading.Event()
        self.playing.set()
        self.need_full = threading.Event()
        self.need_full.set()
        self.monitor = None
        self.touch = None
        self.pen = None         # only with --pen tablet
        self.keyboard = None
        self.watcher = None     # binds touch and pen again after a reload
        self.touch_mode = None
        self.monitor_name = self.touch_name = self.pen_name = self.keyboard_name = None
        self.output = None      # name of the output that still has to be removed
        self.monitor_lock = threading.Lock()
        # Only the stream thread creates, replaces and closes the capturer (and close()).
        # Others change stream_params under this lock and interrupt the grab in progress.
        self.capture_lock = threading.Lock()
        self.capturer = None
        self.stream_params = None
        self.delta_grab = False  # the grab in progress may wait for damage forever
        self.generation = 0      # changes when frames of earlier grabs become stale
        # Acknowledgement state, guarded by flow.
        self.ack_lost = False
        self.last_ack = 0.0
        self.next_probe = 0.0
        self.ack_timeouts = 0
        self.pong_seen = False
        self.instance = ""
        self.thread = None      # runs run(), set by whoever starts it
        self.reader_idle = threading.Event()  # nothing is inside transport.recv_exact()
        self.reader_idle.set()
        self.done = threading.Event()         # teardown is complete

    # ---- sending ----
    def send(self, header, payload=b""):
        with self.send_lock:
            self.transmit([(header, payload)])

    def transmit(self, messages):
        """Send (header, payload) messages. The caller holds send_lock.

        A failure may leave half a message or frame in the stream, so the connection is shut
        down before anyone else can get the lock and write behind it."""
        try:
            for hd, payload in messages:
                self.transport.send(hd, payload)
        except BaseException as e:
            if not self.stop.is_set():  # reported here: the reader may end the session first
                log.warning("cannot send to %s (%s), closing", self.transport.peer, e)
            self.shutdown_socket()
            raise

    def send_visibility(self, visible):
        h = header(T_VISIBILITY)
        struct.pack_into("<i", h, 8, 1 if visible else 0)
        self.send(h)

    def send_ping(self):
        h = header(T_PING)
        struct.pack_into("<I", h, 12, PING_ECHO_REQUEST)
        self.send(h)

    def send_disconnect(self, reason=0):
        """Best effort: skipped rather than waiting for a peer that does not read."""
        h = header(T_DISCONNECT)
        struct.pack_into("<I", h, 8, reason)
        if not self.send_lock.acquire(timeout=DISCONNECT_TIMEOUT):
            return  # a send is stuck; the shutdown that follows ends it
        try:
            getattr(self.transport, "send_last", self.transport.send)(h)
        except OSError:
            self.shutdown_socket()  # as in transmit()
        finally:
            self.send_lock.release()

    def send_frame(self, data, ow, oh, x, y, w, h, compression, quality, subsampling,
                   generation, full, earlier=()):
        """Send and record a frame of that generation; False if it must not be sent any more.

        earlier: the parts (data, x, y, w, h) of a split frame that go before the one given
        by the other arguments. The viewer acknowledges the frame as a whole."""
        # The viewer draws and acknowledges on flag 0, and on every fourth message with flag 1
        # of the connection; flag 0 does not restart that count. So all four parts of a split
        # frame carry 1: a last part with 0 would let the count drift from frame to frame.
        flag = int(bool(earlier))
        messages = []
        for part, px, py, pw, ph in [*earlier, (data, x, y, w, h)]:
            hd = header(T_FRAMEBUFFER, len(part))
            struct.pack_into("<iii", hd, 8, ow, oh, ow * 4)              # width, height, pitch
            struct.pack_into("<iiii", hd, 24, px, py, px + pw, py + ph)  # update rectangle
            struct.pack_into("<iii", hd, 40, compression, subsampling, quality)
            struct.pack_into("<i", hd, 64, flag)                         # 0: whole frame
            messages.append((hd, part))
        # Checked only once it is this frame's turn: waiting for a ping may take long enough
        # for a pause and play. Lock order: send_lock, then flow; nothing waits the other way.
        with self.send_lock:
            with self.flow:
                # Nothing while paused or from before a change, and only full frames while
                # acks are missing.
                if (not self.playing.is_set() or generation != self.generation
                        or (self.ack_lost and not full)):
                    return False
                now = time.monotonic()
                if self.ack_lost:
                    self.sent_times.clear()
                    self.next_probe = now + PROBE_INTERVAL
                self.sent_times.append(now)
                self.sending = True
            try:
                self.transmit(messages)  # without flow: the receive thread needs it
            finally:
                with self.flow:
                    self.sending = False
        return True

    def forget_frames(self):
        """Stop waiting for acks, except for a frame still being sent: the viewer cannot have
        dropped or acknowledged that one yet. The caller holds flow."""
        while len(self.sent_times) > self.sending:
            self.sent_times.popleft()

    # ---- main loop ----
    def run(self):
        log.info("viewer connected from %s", self.transport.peer)
        self.reader_idle.clear()
        try:
            if not self.trusted:
                # A total deadline: unlike a socket timeout, trickled bytes do not extend it
                # and sending is not affected.
                timer = threading.Timer(IDENT_TIMEOUT, self.on_ident_timeout)
                timer.daemon = True
                timer.start()
                self.ident_timer = timer  # only a started timer can be joined
            while not self.stop.is_set():
                start = getattr(self.transport, "received", 0)
                hdr = self.transport.recv_exact(HEADER_SIZE)
                htype, length = struct.unpack_from("<iI", hdr, 0)
                limit = MAX_PAYLOAD if self.approved or self.trusted else MAX_PAYLOAD_UNAPPROVED
                if length > limit:
                    raise ConnectionError(f"payload of {length} bytes is over the limit")
                payload = self.transport.recv_exact(length) if length else b""
                self.handle(htype, hdr, payload, start)
        except (ConnectionError, OSError) as e:
            if not self.stop.is_set():
                log.info("viewer %s disconnected (%s)", self.transport.peer, e)
        except (struct.error, ValueError, RuntimeError) as e:
            log.error("session with %s failed: %s", self.transport.peer, e)
        finally:
            self.reader_idle.set()
            self.close()

    def on_ident_timeout(self):
        if not self.identified and not self.stop.is_set():
            log.info("%s sent no identification in time", self.transport.peer)
            self.stop.set()
            self.shutdown_socket()

    def handle(self, htype, hdr, payload, start=0):
        """start: stream position of this message, see input_from."""
        if htype in INPUT_TYPES and (not self.approved or start < self.input_from):
            return
        if htype == T_IDENTIFICATION:
            self.on_identification(hdr, payload)
        elif htype == T_FRAMEBUFFER_ACK:
            self.on_ack()
        elif htype == T_INPUT_TOUCH:
            self.on_touch(hdr)
        elif htype == T_INPUT_PEN:
            self.on_pen(hdr)
        elif htype == T_INPUT_KEYBOARD:
            code, uchar, flags = struct.unpack_from("<iii", hdr, 8)
            log.debug("key code %d unicode %d flags %#x", code, uchar, flags)
            if self.keyboard:
                self.keyboard.key(code, flags, uchar)
        elif htype in (T_ROTATION, T_EVT_DISPLAY_SETTINGS):
            self.on_viewer_state(htype, struct.unpack_from("<i", hdr, 8)[0])
        elif htype == T_DISCONNECT:
            reason = struct.unpack_from("<i", hdr, 8)[0]
            log.info("viewer requested disconnect (reason %d)", reason)
            if (reason in (DISCONNECT_H264_INIT_FAILED, DISCONNECT_H264_FAILED)
                    and self.approved and self.instance):
                log.warning("viewer could not decode H.264; using MJPEG for it from now on")
                _h264_failed.add(self.instance)
            self.stop.set()
            raise ConnectionError("viewer disconnect")
        elif htype == T_PING:
            if struct.unpack_from("<I", hdr, 12)[0] == PING_ECHO_REPLY:
                self.pong_seen = True
        elif htype == T_INPUT_MOUSE:
            log.debug("mouse packet ignored: %s", hdr[8:28].hex())
        else:
            log.debug("unhandled header type %d", htype)

    def on_viewer_state(self, htype, value):
        """Rotation and pause/play describe the viewer and are not input: before approval
        the latest valid value is kept, to be applied once the monitor exists."""
        valid = range(1, 5) if htype == T_ROTATION else (STREAM_PAUSE, STREAM_PLAY)
        if value not in valid:
            log.debug("invalid value %d for header type %d", value, htype)
            return
        with self.state_lock:  # not between an approval and its use of early_state
            if self.approved:
                self.apply_viewer_state(htype, value)
            else:
                self.early_state[htype] = value

    def apply_viewer_state(self, htype, value):
        if htype == T_ROTATION:
            log.info("viewer rotation: %d", value)
            if self.monitor and value - 1 != self.monitor.transform:
                with self.capture_lock:  # no new capturer while the monitor changes
                    self.generation += 1
                    if self.capturer:
                        self.capturer.interrupt()  # its frame size is fixed when it starts
                    self.monitor.set_transform(value - 1)
        else:
            log.info("viewer stream state: %s", "pause" if value == STREAM_PAUSE else "play")
            if value == STREAM_PAUSE:
                self.playing.clear()
                if self.pen:
                    self.pen.release()
            else:
                self.request_full_frame(stale=True)
                with self.flow:
                    self.forget_frames()  # the viewer may have dropped them
                    self.next_probe = 0.0
                    self.playing.set()
                    self.flow.notify_all()

    def on_identification(self, hdr, payload):
        (ver_major, ver_minor, client_type, os_type, _comp, subsampling, quality,
         preferred_comp, _one) = struct.unpack_from("<iiiiiiihh", hdr, 8)
        fps, _flags = struct.unpack_from("<hh", hdr, 44)
        count = struct.unpack_from("<i", hdr, 48)[0]
        width, height = struct.unpack_from("<i", hdr, 52)[0], struct.unpack_from("<i", hdr, 88)[0]
        instance = utf16_field(payload[:78]) if len(payload) >= 78 else ""
        model = utf16_field(payload[78:334]) if len(payload) >= 334 else ""
        if not payload:
            # Over USB the viewer first sends the header alone, then the full
            # identification; wait for the latter.
            log.debug("identification without payload ignored")
            return
        if self.guarded:
            if len(payload) < IDENT_PAYLOAD_SIZE:
                log.debug("short identification ignored")
                return
            if self.identity is None:
                self.identity = (instance, model)
            elif self.identity != (instance, model):
                self.reject("device identity changed on an open connection")
                return
        self.instance = instance
        log.info("identification: protocol %d.%d, client type %d, os %d, device '%s' %s, "
                 "%dx%d (%d modes), quality %d, subsampling %d, fps %d, preferred compression %d",
                 ver_major, ver_minor, client_type, os_type, clean_text(model),
                 clean_text(instance), width, height, count, quality, subsampling, fps,
                 preferred_comp)
        if client_type != 0:  # does not stop the identification deadline
            log.warning("client type %d (audio?) is not supported", client_type)
            return
        if not (0 < width <= 8192 and 0 < height <= 8192):
            raise ConnectionError(f"invalid resolution {width}x{height}")
        self.identified = True
        if self.ident_timer:
            self.ident_timer.cancel()

        a = self.args
        quality = a.quality or (quality if 1 <= quality <= 100 else 70)
        subsampling = a.subsampling if a.subsampling is not None else (
            subsampling if 0 <= subsampling <= 5 else 2)
        fps = a.fps or (fps if 1 <= fps <= 240 else 60)
        codec = a.codec
        if codec == "auto":
            wants_h264 = preferred_comp in (4, 5)  # H.264 or "choose best"
            codec = "h264" if wants_h264 and instance not in _h264_failed else "mjpeg"
        # The viewer shears JPEGs of odd width, and a rotation turns the height into the width.
        width, height = max(2, width & ~1), max(2, height & ~1)
        params = (width, height, quality, subsampling, fps, codec)

        with self.state_lock:
            if self.closed:
                return  # nothing may be created after teardown
            self.wanted = params
            if self.approved:
                self.configure(params)
            elif self.approval_thread is None and not self.stop.is_set():
                if not self.guarded or (a.approval == "remember" and self.gate.is_trusted(
                        instance, with_input=not a.view_only)):
                    self.activate()
                else:
                    self.request_approval(model)

    # ---- approval ----
    def request_approval(self, model):
        refusal = self.gate.begin_prompt(self.ip)
        if refusal:
            self.reject(refusal)
            return
        log.info("waiting for approval of %s", self.transport.peer)
        try:
            thread = threading.Thread(target=self.await_approval, args=(model,), daemon=True)
            thread.start()
        except (RuntimeError, OSError, MemoryError) as e:
            self.gate.cancel_prompt(self.ip)
            self.reject(f"cannot show a prompt: {e}")
            return
        self.approval_thread = thread

    def await_approval(self, model):
        answer = None
        try:
            answer = prompt_user(self.ip, model, self.args.view_only, self.stop, self.keep_alive)
        except Exception as e:  # noqa: BLE001
            answer = False, f"prompt failed: {e}"
        finally:
            self.gate.end_prompt(self.ip, None if answer is None else answer[0])
        if answer is None:
            return  # the connection ended first
        allowed, reason = answer
        if not allowed:
            self.reject(reason)
            return
        try:
            with self.state_lock:
                if self.closed or self.stop.is_set():
                    return
                log.info("%s approved", self.transport.peer)
                if self.args.approval == "remember":
                    self.gate.remember(self.instance, with_input=not self.args.view_only)
                self.activate(prompted=True)
        except Exception as e:  # noqa: BLE001
            if not self.stop.is_set():
                log.error("cannot start session with %s: %s", self.transport.peer, e)
            self.stop.set()
            self.shutdown_socket()

    def activate(self, prompted=False):
        """Create everything an approved viewer gets. The caller holds state_lock."""
        self.release_slot()
        self.configure(self.wanted)
        if prompted and hasattr(self.transport, "arrived"):
            # Drop whatever was sent while the prompt was open, even if it is still queued.
            self.input_from = self.transport.arrived()
        self.approved = True

    def reject(self, reason):
        log.warning("rejected %s: %s", self.transport.peer, reason)
        self.stop.set()
        if not self.approved:  # afterwards the stream may hold the send lock indefinitely
            self.send_disconnect()
        self.shutdown_socket()

    def keep_alive(self):
        try:
            self.send_ping()
        except OSError:
            pass  # the receive loop notices

    def release_slot(self):
        with self.flow:
            counted, self.counted = self.counted, False
        if counted:
            self.gate.release(self.ip)

    def create_desktop(self, width, height, fps):
        """The virtual monitor and its input devices; all of them or none."""
        a = self.args
        n = free_monitor_index()
        self.monitor_name = f"SIDEDISPLAY-{n}"
        self.touch_name = f"sidedisplay-touch-{n}"
        self.pen_name = f"sidedisplay-pen-{n}"
        self.keyboard_name = f"sidedisplay-keyboard-{n}"
        self.output = self.monitor_name
        try:
            self.monitor = VirtualMonitor(self.monitor_name, width, height, fps,
                                          a.position, a.scale)
        except BaseException:
            self.output = None  # it cleans up after itself
            raise
        try:
            if not a.view_only:
                self.touch = TouchScreen(self.touch_name)
                self.keyboard = Keyboard(self.keyboard_name)
                if a.pen == "tablet":
                    self.pen = Pen(self.pen_name, width, height)
                time.sleep(INPUT_SETTLE)  # let Hyprland pick up the new input devices
                self.monitor.bind_device(self.touch_name)
                if self.pen:
                    self.monitor.bind_device(self.pen_name)
                names = [self.touch_name] + ([self.pen_name] if self.pen else [])
                watcher = ReloadWatcher(self.monitor, names, self.stop)
                watcher.start()
                self.watcher = watcher
            # Before the stream starts, so that an early pause holds back the first frame.
            for htype, value in self.early_state.items():
                self.apply_viewer_state(htype, value)
            self.early_state.clear()
        except BaseException:
            self.remove_devices()
            self.remove_monitor()
            self.monitor = None
            raise

    def configure(self, params):
        """Create or update monitor, input devices and stream parameters."""
        width, height, quality, subsampling, fps, codec = params
        if self.monitor is None:
            self.create_desktop(width, height, fps)
        if params != self.stream_params:
            with self.capture_lock:  # no new capturer while the monitor changes
                if self.capturer:
                    self.capturer.interrupt()  # before the change can make it fail
                if self.stream_params:
                    self.monitor.width, self.monitor.height = width, height
                    self.monitor.fps = fps
                    self.monitor.apply()
                self.stream_params = params
                self.generation += 1
            with self.flow:
                self.forget_frames()
                self.next_probe = 0.0
                self.flow.notify_all()
        if self.threads:
            self.ping_wake.set()  # the receive thread must not wait for a send
        else:
            self.send_visibility(True)  # before the first frame
            for target in (self.stream_loop, self.ping_loop, self.watch_loop):
                thread = threading.Thread(target=target, daemon=True)
                thread.start()
                self.threads.append(thread)
        log.info("streaming %s %dx%d @%dfps, %s quality %d", self.monitor_name, width, height,
                 fps, "H.264" if codec == "h264" else "MJPEG", quality)

    # ---- streaming ----
    def on_ack(self):
        with self.flow:
            now = self.last_ack = time.monotonic()
            if self.sent_times:
                self.rtts.append(now - self.sent_times.popleft())
            if self.ack_lost:
                self.ack_lost = False
                log.info("viewer acknowledges frames again")
            self.flow.notify_all()

    def check_acks(self):
        """Notice a viewer that stopped acknowledging, and have it probed with full frames."""
        with self.flow:
            now = time.monotonic()
            if not self.playing.is_set():
                return
            if not self.ack_lost:
                if (not self.sent_times
                        or now - max(self.sent_times[0], self.last_ack) < ACK_TIMEOUT):
                    return
                self.ack_lost = True
                self.ack_timeouts += 1
                self.next_probe = now
                self.forget_frames()
                self.flow.notify_all()
                log.warning("viewer stopped acknowledging frames, probing with full frames")
            elif now < self.next_probe:
                return
        self.request_full_frame()  # the stream thread may be waiting for damage

    def wait_for_turn(self):
        """Flow control: the viewer acknowledges every rendered frame. Keep up to --window
        frames in flight so capture overlaps network and decoding.

        Returns True if the next frame is a probe of a viewer that stopped acknowledging."""
        window = max(1, self.args.window)
        while True:
            self.reap_capturer()  # not under flow: it takes capture_lock
            with self.flow:
                if self.stop.is_set() or not self.playing.is_set():
                    return False
                delay = WATCH_INTERVAL
                if self.ack_lost:
                    due = self.next_probe - time.monotonic()
                    if due <= 0:
                        return True
                    delay = min(delay, due)
                elif len(self.sent_times) < window:
                    return False
                self.flow.wait(delay)

    def request_full_frame(self, stale=False):
        """Have the next frame be a whole one, without waiting for damage.

        stale: what is being grabbed now shows an outdated state and must not be sent. Not
        for probes: they are requested repeatedly until one has been sent."""
        with self.capture_lock:
            if stale:
                self.generation += 1
            self.need_full.set()
            if self.delta_grab and self.capturer:
                self.capturer.interrupt()

    def discard_capturer(self):
        with self.capture_lock:
            capturer, self.capturer = self.capturer, None
        if capturer:
            capturer.close()

    def reap_capturer(self):
        """Close a capturer that another thread has killed. For the stream thread, which calls
        this while it waits: the helper would stay a zombie until the next frame is due."""
        capturer = self.capturer
        if capturer and capturer.interrupted:
            self.discard_capturer()

    def stream_loop(self):
        n_frames = n_bytes = 0
        t_stat = time.monotonic()
        params = codec = None
        produced = False             # the current capturer has delivered a frame
        deaths = collections.deque()
        layout = None                # (params, transform) that shape_retries counts for
        shape_retries = 0
        try:
            while not self.stop.is_set():
                while not self.stop.is_set() and not self.playing.wait(WATCH_INTERVAL):
                    self.reap_capturer()
                probe = self.wait_for_turn()
                if self.stop.is_set():
                    break
                if not self.playing.is_set():
                    continue
                with self.capture_lock:
                    stale = self.capturer is not None and (params != self.stream_params
                                                           or self.capturer.interrupted)
                if stale:
                    self.discard_capturer()
                t0 = time.monotonic()
                cap = None
                try:
                    with self.capture_lock:
                        if self.closed:
                            break
                        if params != self.stream_params:
                            params = self.stream_params
                            codec = "h264" if params[5] == "h264" else "jpeg"
                        width, height, quality, subsampling, fps, _ = params
                        cap = self.capturer
                        if cap is None:
                            self.need_full.set()
                            produced = False
                            cap = self.capturer = Capturer(self.monitor_name, quality,
                                                           subsampling, codec,
                                                           self.args.jpeg_parts)
                        h264 = cap.codec == "h264"
                        full = (probe or self.need_full.is_set()
                                or (self.args.full_frames and not h264))
                        self.need_full.clear()
                        self.delta_grab = not full
                        generation = self.generation
                        transform = self.monitor.transform
                    jpeg, ow, oh, x, y, w, h, *earlier = cap.grab(full)
                except (EOFError, ValueError, OSError) as e:
                    self.need_full.set()
                    interrupted = cap is not None and cap.interrupted
                    self.discard_capturer()
                    if interrupted or self.stop.is_set() or params != self.stream_params:
                        continue  # on purpose, or bound to happen
                    if codec == "h264" and not produced:
                        log.warning("H.264 encoder unavailable, falling back to MJPEG")
                        codec = "jpeg"
                        continue
                    now = time.monotonic()
                    deaths.append(now)
                    while deaths[0] < now - RESTART_WINDOW:
                        deaths.popleft()
                    if len(deaths) > MAX_RESTARTS:
                        raise RuntimeError(f"capture helper died {len(deaths)} times within "
                                           f"{RESTART_WINDOW:.0f} s: {e}") from e
                    log.warning("capture helper died (%s), restarting it", e)
                    continue
                finally:
                    self.delta_grab = False
                if params != self.stream_params:
                    continue
                if not jpeg:
                    time.sleep(0.05)
                    self.need_full.set()
                    continue
                produced = True
                # Hyprland may apply a rotation late, and the capturer keeps the size it
                # started with.
                if generation == self.generation:
                    if layout != (params, transform):
                        layout, shape_retries = (params, transform), 0
                    if transform % 2:
                        width, height = height, width
                    if (width == height or ow == oh
                            or (ow > oh) == (width > height)):
                        shape_retries = 0
                    elif shape_retries < MAX_SHAPE_RETRIES:
                        shape_retries += 1
                        self.stop.wait(SHAPE_RETRY_DELAY)
                        self.discard_capturer()
                        continue
                    elif shape_retries == MAX_SHAPE_RETRIES:
                        shape_retries += 1  # warn only once
                        log.warning("frames keep the wrong orientation (%dx%d), sending them",
                                    ow, oh)
                if not self.send_frame(jpeg, ow, oh, x, y, w, h,
                                       COMPRESSION_H264 if h264 else COMPRESSION_MJPEG,
                                       quality, subsampling, generation, full, earlier):
                    self.need_full.set()  # a skipped delta frame would be missing
                    continue
                n_frames += 1
                n_bytes += len(jpeg) + sum(len(part[0]) for part in earlier)
                now = time.monotonic()
                if now - t_stat >= 5:
                    with self.flow:
                        rtts, self.rtts = self.rtts, []
                        n_timeouts, self.ack_timeouts = self.ack_timeouts, 0
                    rtt = sum(rtts) / len(rtts) * 1000 if rtts else 0
                    log.info("stream: %.1f fps, %.0f KB/frame, %.1f Mbit/s, ack rtt %.0f ms, "
                             "%d ack timeouts", n_frames / (now - t_stat),
                             n_bytes / max(n_frames, 1) / 1024,
                             n_bytes * 8 / (now - t_stat) / 1e6, rtt, n_timeouts)
                    n_frames = n_bytes = 0
                    t_stat = now
                delay = 1.0 / fps - (time.monotonic() - t0)
                if delay > 0:
                    time.sleep(delay)
        except Exception as e:  # noqa: BLE001
            if not self.stop.is_set():
                log.error("stream error: %s", e)
                self.shutdown_socket()

    def ping_loop(self):
        """Pings, and the VISIBILITY that follows a change of settings."""
        next_ping = time.monotonic() + PING_INTERVAL
        while not self.stop.is_set():
            self.ping_wake.wait(max(0.0, next_ping - time.monotonic()))
            if self.stop.is_set():
                break
            try:
                if self.ping_wake.is_set():
                    self.ping_wake.clear()
                    self.send_visibility(True)
                if time.monotonic() >= next_ping:
                    self.send_ping()
                    next_ping = time.monotonic() + PING_INTERVAL
            except OSError:
                break  # transmit() has ended the connection

    def watch_loop(self):
        """Timeouts that must fire while other threads are blocked. Never sends."""
        silent_for = getattr(self.transport, "silent_for", None)  # TCP only
        while not self.stop.wait(WATCH_INTERVAL):
            if silent_for and self.pong_seen:
                try:
                    silence = silent_for()
                except (OSError, ValueError):
                    break  # the connection is closing
                if silence >= SILENCE_TIMEOUT:
                    log.warning("%s sent nothing for %.0f s, closing", self.transport.peer,
                                silence)
                    self.stop.set()
                    self.shutdown_socket()
                    break
            self.check_acks()

    # ---- input ----
    def on_touch(self, hdr):
        if not self.touch:
            return
        x, y, vw, vh = struct.unpack_from("<iiii", hdr, 8)
        ttype, pid = struct.unpack_from("<hh", hdr, 24)
        extra = struct.unpack_from("<i", hdr, 32)[0]
        if vw <= 0 or vh <= 0:
            return

        def norm(px, py):
            return (max(0, min(ABS_MAX, px * ABS_MAX // vw)),
                    max(0, min(ABS_MAX, py * ABS_MAX // vh)))

        # Multi-touch mode: 3 = down, 1 = move, 5 = up/cancel.
        # Single-touch (mouse-like) mode: 2 = down, 0 = move, 4 = up.
        log.debug("touch action %d id %d at %d,%d of %dx%d (+%d)", ttype, pid, x, y, vw, vh, extra)
        if ttype == 4:
            self.touch.update({})
            return
        contacts = {pid: norm(x, y)}
        # This pointer is lifted on 5, and each extra one marked 5; the rest stay down.
        lifted = {pid} if ttype == 5 else set()
        for i in range(max(0, min(extra, 6))):
            ex, ey, etype, eid = struct.unpack_from("<iihh", hdr, 36 + i * 12)
            if eid == pid:
                continue  # the main fields describe this pointer
            contacts[eid] = norm(ex, ey)
            if etype == 5:
                lifted.add(eid)
        self.touch.update({p: at for p, at in contacts.items() if p not in lifted})

    def on_pen(self, hdr):
        pen, touch = self.pen, self.touch
        if not (pen or touch):
            return
        if pen and not self.playing.is_set():
            return  # a late contact would leave the pen pressed after the release on pause
        px, py = struct.unpack_from("<ff", hdr, 16)
        vw, vh = struct.unpack_from("<ii", hdr, 8)
        in_contact = hdr[36]
        log.debug("pen %.0f,%.0f of %dx%d contact %d", px, py, vw, vh, in_contact)
        if vw <= 0 or vh <= 0 or not (math.isfinite(px) and math.isfinite(py)):
            return
        x = max(0, min(ABS_MAX, int(px * ABS_MAX / vw)))
        y = max(0, min(ABS_MAX, int(py * ABS_MAX / vh)))
        if pen:  # a hover packet and a lift are alike here: not in contact
            pen.update(x, y, struct.unpack_from("<f", hdr, 32)[0], in_contact)
        else:    # --pen touch: the pen is a finger
            touch.update({0: (x, y)} if in_contact else {})

    # ---- teardown ----
    def shutdown_socket(self):
        self.transport.shutdown()

    def remove_devices(self):
        watcher, self.watcher = self.watcher, None
        if watcher:
            watcher.close()  # before the devices it binds are gone
        touch, pen, keyboard = self.touch, self.pen, self.keyboard
        self.touch = self.pen = self.keyboard = None
        for obj in (touch, pen, keyboard):
            if obj:
                try:
                    obj.close()
                except Exception as e:  # noqa: BLE001
                    log.debug("cleanup: %s", e)

    def remove_monitor(self):
        """Safe to call more than once; returns after the output is gone."""
        with self.monitor_lock:
            name, self.output = self.output, None
            if name:
                remove_output(name)

    def close(self):
        with self.flow:
            if self.closed:
                return
            self.closed = True
        self.stop.set()
        watcher = self.watcher
        if watcher:
            watcher.stop.set()
        self.ping_wake.set()
        self.playing.set()
        with self.flow:
            self.flow.notify_all()
        self.shutdown_socket()  # ends blocked sends and reads
        with self.capture_lock:  # from here on the stream thread starts no capturer
            if self.capturer:
                self.capturer.interrupt()
        if self.ident_timer:
            self.ident_timer.cancel()
            self.ident_timer.join(1.0)
        if self.approval_thread and self.approval_thread is not threading.current_thread():
            self.approval_thread.join(5.0)  # it ends and reaps notify-send
        reader_gone = self.reader_idle.wait(CLOSE_TIMEOUT)
        self.playing.set()  # the reader may have handled a pause in the meantime
        # An approval in progress finishes first. If it hangs, tear down regardless.
        locked = self.state_lock.acquire(timeout=CLOSE_TIMEOUT)
        try:
            deadline = time.monotonic() + 2.0
            for thread in self.threads:
                if thread is not threading.current_thread():
                    thread.join(max(0.0, deadline - time.monotonic()))
            self.discard_capturer()  # normally done by the stream thread already
            self.remove_devices()
            self.remove_monitor()
        finally:
            if locked:
                self.state_lock.release()
        # Not while the descriptor is in use.
        if reader_gone and self.send_lock.acquire(timeout=CLOSE_TIMEOUT):
            try:
                self.transport.close()
            finally:
                self.send_lock.release()
        else:
            log.warning("%s is still in use, not closing it", self.transport.peer)
        self.release_slot()
        log.info("session %s closed", self.monitor_name or self.transport.peer)
        self.done.set()


def open_session(transport, args, gate):
    """A Session for a new connection, or None if too many are waiting for approval."""
    session = Session(transport, args, gate)
    if not session.trusted:
        if not gate.admit(session.ip):
            log.debug("too many unapproved connections, closing %s", transport.peer)
            transport.close()
            return None
        session.counted = True
    return session


# --------------------------------------------------------------------------
# Discovery + listener
# --------------------------------------------------------------------------

def discovery_reply(hostname, port):
    buf = bytearray(DISCOVERY_REPLY_SIZE)
    name = hostname[:127].encode("utf-16-le")
    buf[0:len(name)] = name
    struct.pack_into("<I", buf, 0x100, 0)           # IP: viewer fills in the sender address
    struct.pack_into("<H", buf, 0x104, port)
    struct.pack_into("<I", buf, 0x108, 0)           # server OS type: unknown
    struct.pack_into("<II", buf, 0x110, 4, 8)       # protocol version 4.8
    struct.pack_into("<I", buf, 0x118, 0x2B)        # flags; bit 0x10 would demand TLS-PSK
    return bytes(buf)


def discovery_loop(hostname, port, stop):
    reply = discovery_reply(hostname, port)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.bind(("", PORT))  # viewers always probe the default port
    except OSError as e:
        log.error("discovery disabled: cannot bind UDP port %d: %s", PORT, e)
        s.close()
        return
    s.settimeout(1.0)
    seen = {}    # IP -> last request, oldest first
    logged = {}  # error text -> when it was last logged
    while not stop.is_set():
        try:
            data, addr = s.recvfrom(1024)
            if not data.startswith(DISCOVERY_REQUEST):
                continue
            s.sendto(reply, addr)
        except socket.timeout:
            continue
        except OSError as e:
            last = logged.get(str(e))
            if last is None or time.monotonic() - last >= DISCOVERY_LOG_INTERVAL:
                logged[str(e)] = time.monotonic()
                log.warning("discovery: %s", e)
            stop.wait(DISCOVERY_RETRY)
            continue
        last = seen.pop(addr[0], None)
        if last is None or time.monotonic() - last > 30:
            log.info("discovery request from %s", addr[0])
        seen[addr[0]] = time.monotonic()
        while len(seen) > MAX_DISCOVERY_SEEN:
            del seen[next(iter(seen))]
    s.close()


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--name", default=socket.gethostname(), help="name shown in the viewer")
    p.add_argument("--bind", default="0.0.0.0", help="TCP listen address")
    p.add_argument("--port", type=int, default=PORT, help="TCP port (viewers expect 28252)")
    p.add_argument("--position", default="auto-right",
                   help="Hyprland position of the virtual monitor (e.g. auto-right, 4480x0)")
    p.add_argument("--scale", type=float, default=1.0, help="Hyprland scale of the virtual monitor")
    p.add_argument("--quality", type=int, help="JPEG quality 1-100 (default: viewer setting)")
    p.add_argument("--subsampling", type=int, choices=range(6),
                   help="0=4:4:4 1=4:2:2 2=4:2:0 (default: viewer setting)")
    p.add_argument("--fps", type=int, help="frame rate cap (default: viewer setting)")
    p.add_argument("--window", type=int, default=3,
                   help="frames sent ahead of the viewer's acknowledgements (default 3)")
    p.add_argument("--codec", choices=["auto", "mjpeg", "h264"], default="auto",
                   help="auto follows the viewer's compression setting (default)")
    p.add_argument("--no-usb", action="store_true", help="do not accept viewers over USB")
    p.add_argument("--usb-devices", choices=["ask", "all"], default="ask",
                   help="confirm on the desktop before a new Android device is switched into "
                        "accessory mode (default), or switch all of them")
    p.add_argument("--full-frames", action="store_true",
                   help="always send whole frames instead of damaged rectangles")
    p.add_argument("--jpeg-parts", type=int, choices=(1, MAX_PARTS), default=MAX_PARTS,
                   help="split large JPEG frames into this many parts, which the viewer "
                        "decodes in parallel (default 4; 1 disables)")
    p.add_argument("--no-discovery", action="store_true", help="do not answer UDP discovery")
    p.add_argument("--approval", choices=["ask", "remember", "off"], default="ask",
                   help="confirm network viewers on the desktop every time (default), once per "
                        "device, or never")
    p.add_argument("--view-only", action="store_true",
                   help="ignore touch, pen and keyboard input from viewers")
    p.add_argument("--pen", choices=["tablet", "touch"], default="tablet",
                   help="the pen is a drawing tablet with pressure and hover (default), or acts "
                        "as a finger")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


def check_environment(args):
    if not os.path.exists(SDCAP):
        sys.exit(f"{SDCAP} not found - run 'make' first")
    if not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        sys.exit("HYPRLAND_INSTANCE_SIGNATURE is not set - run this inside a Hyprland session")
    if not args.view_only and not os.access("/dev/uinput", os.W_OK):
        sys.exit("/dev/uinput is not writable (add yourself to the 'input' group or a udev rule)")


def main():
    args = parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    check_environment(args)
    if args.approval == "off":
        log.warning("--approval off: anyone who can reach port %d gets this screen%s", args.port,
                    "" if args.view_only else " and can type on this computer")
    elif not shutil.which(NOTIFY_SEND):
        log.warning("notify-send not found: network viewers that need approval are rejected")
    if not args.no_usb and args.usb_devices == "ask" and not shutil.which(NOTIFY_SEND):
        log.warning("notify-send not found: USB devices that are not allowed yet are ignored")
    gate = Gatekeeper()

    stop = threading.Event()
    if not args.no_discovery:
        threading.Thread(target=discovery_loop, args=(args.name, args.port, stop),
                         daemon=True).start()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((args.bind, args.port))
    srv.listen(4)
    log.info("hypr-sidedisplay '%s' listening on %s:%d", args.name, args.bind, args.port)

    sessions = []
    sessions_lock = threading.Lock()

    def start_session(transport):
        sess = open_session(transport, args, gate)
        if sess is None:
            return
        with sessions_lock:
            if not stop.is_set():  # otherwise shutdown would not see this session
                sessions[:] = [s for s in sessions if not s.done.is_set()]
                sessions.append(sess)
                sess.thread = threading.Thread(target=sess.run, daemon=True)
                try:
                    sess.thread.start()
                    return
                except (RuntimeError, OSError, MemoryError) as e:
                    log.error("cannot serve %s: %s", transport.peer, e)
        sess.close()

    watcher = None
    if not args.no_usb:
        try:
            import usb_aoa
            usb = usb_aoa.UsbWatcher(start_session, stop,
                                     gate if args.usb_devices == "ask" else None)
            usb.start()
            watcher = usb
        except OSError as e:
            log.warning("USB support disabled: %s", e)

    def terminate(*_):
        stop.set()  # no exception: repeated signals must not abort the cleanup

    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    try:
        while not stop.is_set():
            r, _, _ = select.select([srv], [], [], 0.5)
            if not r:
                continue
            conn, addr = srv.accept()
            start_session(TcpTransport(conn, addr))
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        with sessions_lock:
            remaining = list(sessions)
        end_sessions(remaining)
        if watcher:
            watcher.join(USB_STOP_TIMEOUT)  # it takes its notify-send with it
        srv.close()


def for_all(action, sessions, timeout):
    """Run action(session) for all of them at once, waiting at most timeout seconds in total."""
    threads = []
    for s in sessions:
        thread = threading.Thread(target=action, args=(s,), daemon=True)
        try:
            thread.start()
        except (RuntimeError, OSError, MemoryError):
            action(s)
        else:
            threads.append(thread)
    deadline = time.monotonic() + timeout
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))


def end_sessions(sessions):
    """Shut every connection down, then wait; virtual monitors are removed in any case."""
    def clean_up(s):
        if not (s.thread and s.thread.is_alive()):
            s.close()  # nothing to do if its own thread got there
        s.remove_monitor()

    for_all(Session.send_disconnect, [s for s in sessions if not s.stop.is_set()], FAREWELL_WAIT)
    for s in sessions:
        s.stop.set()
        s.shutdown_socket()
    deadline = time.monotonic() + SHUTDOWN_TIMEOUT
    for s in sessions:
        if s.thread and s.thread.is_alive():
            s.thread.join(max(0.0, deadline - time.monotonic()))
    for_all(clean_up, sessions, REMOVAL_WAIT)


if __name__ == "__main__":
    main()
