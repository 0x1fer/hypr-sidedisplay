#!/usr/bin/env python3
"""hypr-sidedisplay - use an Android tablet or phone as an extra Hyprland monitor.

A display server compatible with the spacedesk Android viewer app:

  * answers the viewer's UDP discovery broadcast on port 28252,
  * accepts the viewer over TCP or USB (Android Open Accessory, see usb_aoa.py),
  * asks on the desktop before a network viewer gets the screen or may send input, and
    before a newly plugged in Android device is switched into accessory mode,
  * recognises Tailscale devices by their WireGuard node identity and can remember them,
  * creates a headless Hyprland output with the viewer's resolution,
  * streams it as MJPEG or H.264 (captured and encoded by the sdcap helper),
  * sends the desktop's audio to a viewer that asks for it (pw-record),
  * injects the viewer's touch, pen and keyboard events through uinput.

Viewers that announce the hypr-sidedisplay extension also get pen tilt, eraser and side
buttons, and audio on the display connection, over USB too.

"sidedisplay.py status", "disconnect" and "forget-tailscale" talk to a running server.
See PROTOCOL.md for the wire format.
"""

import argparse
import collections
import contextlib
import fcntl
import html
import ipaddress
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
import statistics
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tomllib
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
CLIENT_AUDIO = 3  # IDENTIFICATION client type of the viewer's audio connection

# The hypr-sidedisplay extension (see PROTOCOL.md): announced in IDENTIFICATION.
EXTENSION_MAGIC = b"HSD1"
CAP_PEN = 1             # PEN messages carry tilt and flags
CAP_AUDIO = 2           # AUDIO on the display connection
PEN_ERASER = 1          # flags of a PEN message
PEN_BUTTON = 2
PEN_BUTTON2 = 4
PEN_LEFT = 8            # the pen has left the range
AUDIO_STOP = 0          # AUDIO from the viewer
AUDIO_START = 1
AUDIO_REFUSED = 1       # AUDIO without payload from the server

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
PEN_RETRY_INTERVAL = 0.25  # before a release that could not be written is tried again
PEN_RETRY_LIMIT = 5        # tries by itself; then it waits for the next pen event or release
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
RELOAD_CHECKS = (0.2, 0.6, 1.2, 2.5)  # after a reload: when to look at the monitor
LAYOUT_POLL = 2.0         # and otherwise, to know where it was before the next one
USB_STOP_TIMEOUT = 4.0   # for the USB watcher to close its prompt

# H.264 frame size limits over the network (see RateControl). Times are in seconds.
LEVEL_KIB = (0, 208, 125, 80, 50, 30, 20)  # sdcap's frame budgets by level; 0: no limit
RATE_HISTORY = 10.0         # the shortest round trip in this time is that of an idle link
RATE_RECENT = 0.5           # acknowledgements that are judged,
RATE_SAMPLES = 3            # but at least this many
RATE_QUEUE_DELAY = 0.06     # round trips this much longer than the shortest mean a queue
RATE_SMALL_FRAME = 20 * 1024  # smaller frames are not what fills a link
RATE_MIN_INTERVAL = 2.0     # between two changes
RATE_RAISE_AFTER = 10.0     # without congestion before the limit is eased by one level
RATE_RAISE_MAX = 120.0      # that wait doubles when easing fails,
RATE_RAISE_FAILED = 5.0     # which is when the limit is tightened again this soon

# Kernel liveness checks of TCP viewers (seconds, probes, milliseconds).
KEEPALIVE_IDLE = 10
KEEPALIVE_INTERVAL = 5
KEEPALIVE_COUNT = 4
TCP_USER_TIMEOUT_MS = 30000
MAX_KEY_QUEUE = 256
WTYPE_TIMEOUT = 5.0
KEY_CANCEL_WAIT = 0.2  # for the key or text the keyboard worker is in the middle of
DISCOVERY_RETRY = 0.2
DISCOVERY_LOG_INTERVAL = 60.0
MAX_DISCOVERY_SEEN = 1024

# Audio: raw s16le PCM, 48 kHz stereo, in packets of 10 ms.
PW_RECORD = "pw-record"
PACTL = "pactl"
AUDIO_CHUNK = 1920
AUDIO_QUEUE = 8          # packets kept for a viewer that falls behind; older ones are dropped
AUDIO_MAX_AGE = 0.1      # seconds; a packet that has waited longer is not sent
AUDIO_SNDBUF = 16384     # the kernel doubles it
AUDIO_NOTSENT = 2048     # unsent bytes the kernel takes; with the queue at most 100 ms
DISPLAY_NOTSENT = 16384  # the same for a display connection while it carries audio
AUDIO_SINK_WAIT = 3.0    # for the virtual speaker to appear
PACTL_TIMEOUT = 2.0
PACTL_SHUTDOWN_TIMEOUT = 2.0  # for all pactl calls together while the server shuts down
AUDIO_JOIN = 5.0         # for a capture thread; it may be waiting for pactl
SPEAKER_PREFIX = "sidedisplay-audio-"  # node names of the virtual speakers

# Settings. The ranges apply to the command line and the configuration file alike.
RANGES = {"port": (1, 65535), "quality": (1, 100), "fps": (1, 240), "window": (1, 64),
          "scale": (0.1, 10.0)}
# What a [device."MODEL"] section may set. The viewer names its own model, so nothing that
# decides who gets in or what the server does belongs here.
DEVICE_SETTINGS = frozenset({"position", "scale", "quality", "subsampling", "fps", "window",
                             "codec", "bitrate", "jpeg_parts", "full_frames", "pen",
                             "view_only", "audio"})
# What the [tailscale] section may set, for verified Tailscale connections.
TAILSCALE_SETTINGS = frozenset({"codec", "bitrate", "fps", "quality", "subsampling", "window",
                                "scale", "jpeg_parts", "full_frames", "view_only", "audio"})

# Tailscale identity. A connection counts only if it also arrived on this interface.
TAILSCALE = "tailscale"
TAILSCALE_INTERFACE = "tailscale0"
TAILSCALE_NETWORK = ipaddress.ip_network("100.64.0.0/10")
WHOIS_TIMEOUT = 3.0
STATE_LOCK_TIMEOUT = 2.0  # for another process that is changing the saved Tailscale nodes
NOTIFY_TIMEOUT = 10.0  # for an informational notify-send
IP_PKTINFO = 8         # linux/in.h; not in the socket module
IP_PKTOPTIONS = 9

# Remembered monitor positions.
MAX_LAYOUTS = 32
MAX_COORDINATE = 100000
LAYOUT_TIMEOUT = 0.5  # for hyprctl while a session ends or changes its monitor
PLACEMENT_WAIT = 2.0  # for another session's new monitor, before taking the default position
CREATE_WAIT = 3.0     # for a monitor still being created when it has to go

# Control socket.
CONTROL_SOCKET = "hypr-sidedisplay.sock"
CONTROL_TIMEOUT = 1.0          # for a client to send its request, and again to take the answer
CONTROL_CLIENTS = 8            # served at once
CONTROL_MAX_REQUEST = 1024
CONTROL_MAX_REPLY = 1024 * 1024
CONTROL_CLIENT_TIMEOUT = 5.0   # for status and disconnect to get their answer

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


def capabilities(hdr):
    """The extension's capability bits of an IDENTIFICATION header; unknown ones are dropped."""
    magic, bits = struct.unpack_from("<4sI", hdr, 120)
    return bits & (CAP_PEN | CAP_AUDIO) if magic == EXTENSION_MAGIC else 0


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
BTN_TOOL_RUBBER = 0x141
BTN_TOUCH = 0x14A
BTN_STYLUS = 0x14B
BTN_STYLUS2 = 0x14C
ABS_X, ABS_Y = 0x00, 0x01
ABS_PRESSURE = 0x18
ABS_TILT_X, ABS_TILT_Y = 0x1A, 0x1B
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
TILT_MAX = 90       # tilt axes are in degrees, -90..90
# libinput takes the resolution of a tilt axis as units per radian.
TILT_RESOLUTION = round(180 / math.pi)


class UInputDevice:
    def __init__(self, name, keys=(), abs_axes=(), props=(), resolution=None):
        """abs_axes: (axis, maximum) or (axis, maximum, minimum); a minimum needs resolution.
        resolution: {axis: units per mm, or per radian for tilt}; libinput needs it to accept
        a tablet."""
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
            for axis, maximum, *_ in abs_axes:
                fcntl.ioctl(self.fd, UI_SET_ABSBIT, axis)
                absmax[axis] = maximum
        for p in props:
            fcntl.ioctl(self.fd, UI_SET_PROPBIT, p)
        if resolution:  # struct uinput_setup and uinput_abs_setup
            fcntl.ioctl(self.fd, UI_DEV_SETUP, struct.pack(
                "<HHHH80sI", BUS_VIRTUAL, 0x5344, 0x0001, 1, name.encode()[:79], 0))
            for axis, maximum, *minimum in abs_axes:
                fcntl.ioctl(self.fd, UI_ABS_SETUP, struct.pack(
                    "<H2x6i", axis, 0, minimum[0] if minimum else 0, maximum, 0, 0,
                    resolution.get(axis, 0)))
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


def tilt_degrees(value):
    """A tilt from the viewer as an axis value; 0 if it is not a finite number."""
    return round(max(-TILT_MAX, min(TILT_MAX, value))) if math.isfinite(value) else 0


class Pen:
    """Graphics tablet pen with pressure and hover, fed from the viewer's pen packets.

    An extended pen also has tilt, two side buttons and an eraser end, which is a tool of its
    own. spacedesk does not tell when the pen leaves, so one worker thread takes it out of
    range once it is not touching and nothing has arrived for a while."""

    def __init__(self, name, width, height, extended=False):
        # Before the device is opened: a failure here must not leak its descriptor.
        self.cond = threading.Condition()  # guards the state below and writes to the device
        self.worker = threading.Thread(target=self.run, daemon=True)
        self.extended = extended
        keys = [BTN_TOOL_PEN, BTN_TOUCH]
        abs_axes = [(ABS_X, ABS_MAX), (ABS_Y, ABS_MAX), (ABS_PRESSURE, PRESSURE_MAX)]
        resolution = {ABS_X: max(1, ABS_MAX * PIXELS_PER_MM // width),
                      ABS_Y: max(1, ABS_MAX * PIXELS_PER_MM // height)}
        if extended:
            keys += [BTN_TOOL_RUBBER, BTN_STYLUS, BTN_STYLUS2]
            abs_axes += [(ABS_TILT_X, TILT_MAX, -TILT_MAX), (ABS_TILT_Y, TILT_MAX, -TILT_MAX)]
            resolution.update({ABS_TILT_X: TILT_RESOLUTION, ABS_TILT_Y: TILT_RESOLUTION})
        self.dev = UInputDevice(name, keys=keys, abs_axes=abs_axes, props=[INPUT_PROP_DIRECT],
                                resolution=resolution)
        self.near = False     # in range
        self.tool = BTN_TOOL_PEN  # which one, while in range
        self.held = []        # side buttons that are down
        self.down = False     # tip on the surface
        self.deadline = None  # when the worker calls _leave(); None if it has nothing to do
        self.retries = 0      # of a failed release, since the last event or release()
        self.closed = False
        self.failed = False   # a write error has been reported
        try:
            self.worker.start()
        except BaseException:
            self.dev.close()
            raise

    def update(self, x, y, pressure, contact, tilt=(0.0, 0.0), flags=0):
        """x, y: 0..ABS_MAX; pressure: 0..1, ignored unless in contact.

        tilt (degrees) and flags (PEN_ERASER and the buttons) count for an extended pen only."""
        at = [(EV_ABS, ABS_X, x), (EV_ABS, ABS_Y, y)]
        tool, buttons = BTN_TOOL_PEN, ()
        if self.extended:
            at += [(EV_ABS, ABS_TILT_X, tilt_degrees(tilt[0])),
                   (EV_ABS, ABS_TILT_Y, tilt_degrees(tilt[1]))]
            if flags & PEN_ERASER:
                tool = BTN_TOOL_RUBBER
            buttons = ((BTN_STYLUS, int(bool(flags & PEN_BUTTON))),
                       (BTN_STYLUS2, int(bool(flags & PEN_BUTTON2))))
        value = 0
        if contact:
            pressure = max(0.0, min(1.0, pressure)) if math.isfinite(pressure) else 0.0
            value = PRESSURE_FLOOR + round(pressure * (PRESSURE_MAX - PRESSURE_FLOOR))
        with self.cond:
            if self.closed:
                return
            self.retries = 0
            if self.near and self.tool != tool:
                self._leave()  # one tool has to leave before the other one comes
                if self.near:
                    return     # it could not: never two tools at once
            if not self.near:
                # A frame of its own: libinput takes pressure on entering for sensor wear.
                self.tool = tool
                self.near = self._emit([(EV_KEY, tool, 1), *at, (EV_ABS, ABS_PRESSURE, 0)])
            if self._emit([*at, (EV_ABS, ABS_PRESSURE, value),
                           (EV_KEY, BTN_TOUCH, 1 if contact else 0),
                           *((EV_KEY, code, held) for code, held in buttons)]):
                self.down = bool(contact)
                self.held = [code for code, held in buttons if held]
            idle = self.deadline is None
            # No deadline in contact: a pen resting on the surface sends nothing.
            self.deadline = None if contact else time.monotonic() + PEN_PROXIMITY_TIMEOUT
            if idle and not contact:
                self.cond.notify()  # otherwise the worker wakes in time by itself

    def release(self):
        """Lift the tip, let go of the buttons and leave the range."""
        with self.cond:
            if not self.closed:
                self.retries = 0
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
        """The caller holds cond.

        What could not be written stays recorded, and the worker tries again a few times."""
        self.deadline = None
        lift = [(EV_ABS, ABS_PRESSURE, 0), (EV_KEY, BTN_TOUCH, 0)] if self.down else []
        lift += [(EV_KEY, code, 0) for code in self.held]
        if lift:
            if not self._emit(lift):
                self._retry()
                return  # the tool does not leave while something is down
            self.down, self.held = False, []
        if self.near:
            self.near = not self._emit([(EV_KEY, self.tool, 0)])
            if self.near:
                self._retry()

    def _retry(self):
        """The caller holds cond. A new pen event replaces the deadline set here."""
        if self.retries < PEN_RETRY_LIMIT:
            self.retries += 1
            self.deadline = time.monotonic() + PEN_RETRY_INTERVAL
            self.cond.notify()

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
        self.typing = None                # the latest wtype process
        self.applying = threading.Lock()  # held by the worker while it presses or types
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
                with self.applying:  # after cancel(), only releases get through
                    if not isinstance(item, str):
                        for code, value in item:
                            with self.cond:  # the last look before a key goes down
                                if value and self.closing:
                                    continue
                            self.emit(code, value)  # not under the lock: it may hang
                    elif not self.closing:
                        self.type_text(item)
            except (OSError, ValueError) as e:
                log.warning("keyboard input failed: %s", e)

    def emit(self, code, value):
        self.dev.emit([(EV_KEY, code, value)])
        (self.pressed.add if value else self.pressed.discard)(code)

    def type_text(self, text):
        with self.cond:  # cancel() either finds the process or it is never started
            if self.closing:
                return
            proc = self.typing = subprocess.Popen([self.wtype, "--", text],
                                                  stdin=subprocess.DEVNULL)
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

    def cancel(self):
        """Press and type nothing any more; close() releases what is down. Waits briefly for
        a key or text the worker is in the middle of; False if that is still going on."""
        with self.cond:
            self.closing = True
            self.queue.clear()
            if self.typing:
                self.typing.kill()  # does nothing once it has been waited for
            self.cond.notify_all()
        if not self.applying.acquire(timeout=KEY_CANCEL_WAIT):
            return False
        self.applying.release()
        return True

    def close(self):
        self.cancel()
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
    def __init__(self, name, width, height, fps, position, scale, transform=0):
        self.name, self.width, self.height = name, width, height
        self.fps, self.position, self.scale = fps, position, scale
        self.configured_scale = scale  # scale becomes the user's after a reload
        self.transform = transform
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

    def apply(self, timeout=None):
        """Give Hyprland the monitor's rule."""
        hypr("eval",
             "hl.monitor({ output = %s, mode = %s, position = %s, scale = %s, transform = %d })"
             % (lua_str(self.name),
                lua_str(f"{self.width}x{self.height}@{self.fps + self.rate_offset}"),
                lua_str(self.position), self.scale, self.transform),
             timeout=timeout)

    def mode_lost(self, listed):
        """Whether an entry of hyprctl monitors -j shows a mode other than ours. The rate may
        be the 1 Hz higher one of set_transform(), and is reported with rounding errors."""
        size = listed.get("width", self.width), listed.get("height", self.height)
        above = listed.get("refreshRate", self.fps) - self.fps
        return size != (self.width, self.height) or not -0.5 < above < 1.5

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
    forgets what hyprctl eval has set, and has the monitor checked: a few times shortly
    after a reload, as its mode may change late, and every LAYOUT_POLL otherwise.

    check_monitor(reloaded) is called for that, on this watcher's thread."""

    def __init__(self, monitor, device_names, session_stop, check_monitor=None):
        self.monitor, self.device_names = monitor, device_names
        self.check_monitor = check_monitor
        self.checks = []      # when to look at the monitor after a reload
        self.next_poll = 0.0  # and when once those are done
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
            log.warning("no events from Hyprland (%s): a config reload may reset the monitor "
                        "and let touch and pen act on the wrong screen", problem)

    def listen(self, sock):
        self.poll()      # first: what to go back to
        self.reloaded()  # a reload may have happened while nobody listened
        self.partial = b""
        while not self.stopped():
            self.look()
            try:
                data = sock.recv(4096)
            except TimeoutError:
                continue
            if not data:
                return
            *lines, rest = (self.partial + data).split(b"\n")
            self.partial = rest[:EVENT_LINE_MAX]
            if any(line.startswith(b"configreloaded>>") for line in lines):
                self.reloaded()

    def reloaded(self):
        now = time.monotonic()
        self.checks = [now + delay for delay in RELOAD_CHECKS]  # first: binding may take long
        self.bind()

    def look(self):
        """Have the monitor checked if that is due. Never waits."""
        now = time.monotonic()
        if not self.checks:
            if now >= self.next_poll:
                self.poll()
        elif now >= self.checks[0]:
            self.checks = [due for due in self.checks if due > now]
            self.check(True)

    def poll(self):
        self.next_poll = time.monotonic() + LAYOUT_POLL
        self.check(False)

    def check(self, reloaded):
        if self.check_monitor and not self.stopped():
            self.check_monitor(reloaded)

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
        """No binding or check starts or runs after this returns."""
        self.stop.set()
        if self.thread.ident is not None:  # not started for a session that has ended
            self.thread.join()


# --------------------------------------------------------------------------
# Frame size control
# --------------------------------------------------------------------------

def h264_is_idr(data):
    """Whether an Annex-B access unit is an IDR frame; SPS and PPS lead those."""
    start = data.find(b"\0\0\1")
    return 0 <= start < len(data) - 3 and data[start + 3] & 0x1F in (5, 7)


class RateControl:
    """Picks sdcap's H.264 frame size level from the viewer's acknowledgements.

    Frames that queue on a slow link show as round trips longer than usual: the limit is then
    tightened to what the measured throughput carries, and eased again step by step. The
    caller passes the time in and serialises the calls."""

    def __init__(self, network):
        self.network = network  # otherwise there is never a limit
        self.level = 1          # kept across capture helpers
        self.active = False     # the current stream is limited
        self.fps = 60
        self.changed = self.raised = float("-inf")
        self.raise_after = RATE_RAISE_AFTER
        self.reset()

    def reset(self):
        """Forget the measurements, not the level."""
        # (time of the ack, round trip, size, is IDR, bytes per second)
        self.samples = collections.deque()
        self.quiet_since = None  # no congestion seen since then

    def select(self, codec, setting, fps):
        """The level for the next frame of such a stream; setting is --bitrate."""
        self.active = self.network and codec == "h264" and setting == "auto"
        self.fps = min(fps, 60)
        return self.level if self.active else 0

    def ack(self, now, rtt, size, idr):
        """A frame of size bytes was acknowledged after rtt. Returns the level if it
        changed, else None."""
        if not self.active:
            return None
        while self.samples and self.samples[0][0] < now - RATE_HISTORY:
            self.samples.popleft()
        # What was acknowledged since this frame left was on the way with it.
        delivered = size
        for acked, _, earlier, _, _ in reversed(self.samples):
            if acked <= now - rtt:
                break
            delivered += earlier
        self.samples.append((now, rtt, size, idr, delivered / max(rtt, 1e-3)))
        if self.quiet_since is None:
            self.quiet_since = now
        recent = self.recent(now)
        if self.congested(recent):
            self.quiet_since = now
            if self.level < len(LEVEL_KIB) - 1 and now - self.changed >= RATE_MIN_INTERVAL:
                return self.tighten(now, recent)
        elif (self.level > 1
              and now - max(self.quiet_since, self.changed) >= self.raise_after):
            self.level -= 1
            self.changed = self.raised = now
            return self.level
        return None

    def recent(self, now):
        """The latest samples that say something about the current level."""
        recent = []
        for sample in reversed(self.samples):
            acked, rtt, _, idr, _ = sample
            if (acked < now - RATE_MIN_INTERVAL
                    or (acked < now - RATE_RECENT and len(recent) >= RATE_SAMPLES)):
                break
            # IDR frames are large whatever the limit, and frames sent before a change
            # were encoded at the old level.
            if not idr and acked - rtt >= self.changed:
                recent.append(sample)
        return recent

    def congested(self, recent):
        if len(recent) < RATE_SAMPLES:
            return False
        delay = statistics.median(s[1] for s in recent) - min(s[1] for s in self.samples)
        return (delay > RATE_QUEUE_DELAY
                and statistics.fmean(s[2] for s in recent) > RATE_SMALL_FRAME)

    def tighten(self, now, recent):
        # The loosest level whose frames the link carries at the full frame rate, but at
        # least one tighter than now.
        # Only frames that had to queue measure the link; the others say what was sent. The
        # median: while the queue fills, single samples are off in either direction.
        idle = min(s[1] for s in self.samples)
        budget = statistics.median(s[4] for s in recent
                                   if s[1] - idle > RATE_QUEUE_DELAY) / self.fps
        fits = next((n for n in range(1, len(LEVEL_KIB)) if LEVEL_KIB[n] * 1024 <= budget),
                    len(LEVEL_KIB) - 1)
        self.level = max(self.level + 1, fits)
        if now - self.raised < RATE_RAISE_FAILED:
            self.raise_after = min(2 * self.raise_after, RATE_RAISE_MAX)
        else:
            self.raise_after = RATE_RAISE_AFTER
        self.raised = float("-inf")
        self.changed = now
        return self.level


# --------------------------------------------------------------------------
# Capture helper
# --------------------------------------------------------------------------

class Capturer:
    def __init__(self, output, quality, subsampling, codec, parts=MAX_PARTS):
        self.codec = codec
        self.interrupted = False
        self.level = self.sent_level = 0  # H.264 frame size level, see sdcap
        argv = [SDCAP, output, str(quality), str(subsampling), codec]
        if codec == "jpeg":
            argv.append(str(parts))
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def set_level(self, level):
        """Limit H.264 frames from the next grab() on. For the thread that grabs: grab()
        alone writes to sdcap."""
        self.level = level

    def grab(self, full):
        """Returns (data, out_w, out_h, x, y, w, h); data is b'' on capture failure.

        If a JPEG frame is split, the seven values describe its last part and the parts
        before it follow, in order, as further elements (data, x, y, w, h).

        full: JPEG encodes the whole output, H.264 emits an IDR frame."""
        request = b"F" if full else b"D"
        if self.level != self.sent_level:
            request = b"%d" % self.level + request
            self.sent_level = self.level
        self.proc.stdin.write(request)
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
        self.interface = arrival_interface(sock)  # None if the kernel does not say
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

    def tune_for_audio(self):
        """Keep little audio queued in the kernel: what waits there only adds delay."""
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, AUDIO_SNDBUF)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NOTSENT_LOWAT, AUDIO_NOTSENT)

    def send(self, header, payload=b""):
        self.sock.sendall(bytes(header) + payload)

    def limit_unsent(self, limit):
        """Unsent bytes the kernel takes before a send has to wait; 0: the system's default."""
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NOTSENT_LOWAT, limit)

    def send_last(self, header):
        """Send a farewell only as far as that is possible without waiting for the peer."""
        with contextlib.suppress(OSError):
            self.limit_unsent(0)  # the limit for audio would leave no room behind a frame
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
# Audio
# --------------------------------------------------------------------------

_audio_ids = itertools.count(1)
_captures = set()                  # pw-record processes not reaped yet
_captures_lock = threading.Lock()
_pactl_deadline = None             # set while the server shuts down


def pactl(*args):
    """The output of a pactl command; OSError or RuntimeError if it fails."""
    timeout = PACTL_TIMEOUT
    if _pactl_deadline is not None:
        timeout = min(timeout, _pactl_deadline - time.monotonic())
        if timeout <= 0:
            raise RuntimeError(f"pactl {' '.join(args)}: no time left at shutdown")
    try:
        r = subprocess.run([PACTL, *args], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"pactl {' '.join(args)}: no answer within {timeout:.2g} s") from None
    if r.returncode != 0:
        raise RuntimeError(f"pactl {' '.join(args)}: {' '.join(r.stderr.split())}")
    return r.stdout.strip()


def sink_names():
    lines = pactl("list", "short", "sinks").splitlines()
    return {fields[1] for fields in (line.split("\t") for line in lines) if len(fields) > 1}


def speaker_description(model):
    """The viewer's model name, safe inside a quoted string of a PipeWire property list."""
    name = "".join(c for c in clean_text(model) if c not in "\"'\\{}")
    return name.strip() or "Android device"


class AudioStream:
    """What a viewer that listens gets: a pw-record process and the thread that sends its PCM,
    here over an audio connection of its own (see DisplayStream for the other way).

    In "sink" mode the process is a virtual speaker, made the default output for as long as it
    runs; in "mirror" mode it records what the default output plays."""

    def __init__(self, session, mode, model):
        self.session, self.mode = session, mode
        self.gate = session.gate
        self.name = f"{SPEAKER_PREFIX}{next(_audio_ids)}"
        self.description = speaker_description(model)
        self.previous = None    # default output before the speaker existed, "sink" mode only
        self.proc = None
        self.reader = None
        self.cond = threading.Condition()  # guards the queue and the flags
        self.queue = collections.deque(maxlen=AUDIO_QUEUE)
        self.ended = False      # the capture is over
        self.closing = False
        self.failed = False     # the one warning has been logged
        self.close_lock = threading.Lock()
        self.closed = False
        self.thread = threading.Thread(target=self.run, daemon=True)

    def start(self):
        try:
            self.thread.start()
        except (RuntimeError, OSError, MemoryError) as e:
            self.fail(e)

    def argv(self):
        if self.mode == "sink":
            properties = ('{ media.class = "Audio/Sink" node.name = "%s" node.description = "%s" '
                          'node.virtual = true }' % (self.name, self.description))
        else:
            properties = "{ stream.capture.sink = true }"
        return [PW_RECORD, "--raw", "--rate", "48000", "--channels", "2", "--format", "s16",
                "--latency", "10ms", "-P", properties, "-"]

    def stopping(self):
        return self.closing or self.session.stop.is_set()

    def fail(self, reason):
        """End the sound; the screen session is not affected."""
        with self.cond:
            if self.failed or self.stopping():
                return
            self.failed = True
        log.warning("audio for %s stopped: %s", self.session.transport.peer,
                    " ".join(str(reason).split()))
        self.give_up()

    def give_up(self):
        """After a failure: end the audio connection."""
        self.session.stop.set()
        self.session.shutdown_socket()

    def halt(self):
        """Send nothing more, without waiting; close() does the rest."""
        with self.cond:
            self.closing = True
            self.cond.notify_all()

    def run(self):
        try:
            if self.mode == "sink":  # before there is a speaker that could become the default
                self.previous = pactl("get-default-sink")
            with _captures_lock:
                if self.stopping() or _pactl_deadline is not None:
                    return
                # Its own process group: Ctrl+C must not remove the speaker before the
                # default output has been restored.
                self.proc = subprocess.Popen(self.argv(), stdin=subprocess.DEVNULL,
                                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                             start_new_session=True)
                _captures.add(self.proc)
            reader = threading.Thread(target=self.read, daemon=True)
            reader.start()  # at once: the pipe has to drain while the speaker appears
            self.reader = reader
            if self.mode == "sink":
                self.make_default()
            self.send_loop()
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, MemoryError) as e:
            self.fail(e)

    def read(self):
        silence = bytes(AUDIO_CHUNK)
        try:
            while len(chunk := self.proc.stdout.read(AUDIO_CHUNK)) == AUDIO_CHUNK:
                if chunk != silence:  # not sent: the viewer catches up during the gap
                    with self.cond:
                        self.queue.append((time.monotonic(), chunk))  # full: drops the oldest
                        self.cond.notify_all()
        except (OSError, ValueError) as e:
            log.debug("audio capture: %s", e)
        self.fail("pw-record ended")
        with self.cond:
            self.ended = True
            self.cond.notify_all()

    def send_loop(self):
        while True:
            with self.cond:
                self.cond.wait_for(lambda: self.queue or self.ended or self.closing)
                if self.ended or self.closing:
                    return
            if not self.send_queued():
                return

    def send_queued(self):
        """Send from the queue, which is not empty; False once no more can be sent."""
        with self.cond:
            captured, chunk = self.queue.popleft()
        if self.session.stop.is_set():
            return False
        if time.monotonic() - captured > AUDIO_MAX_AGE:
            return True  # sending had stalled: old sound would only add delay
        try:
            self.session.send(header(T_AUDIO, len(chunk)), chunk)
        except OSError:  # logged, and the connection shut down, by transmit()
            self.session.stop.set()
            return False
        return True

    def make_default(self):
        """Wait for the speaker to appear, then make it the default output."""
        deadline = time.monotonic() + AUDIO_SINK_WAIT
        while self.name not in sink_names():
            if self.stopping() or self.proc.poll() is not None:
                return  # read() reports a process that has ended
            if time.monotonic() >= deadline:
                raise RuntimeError("the virtual speaker did not appear")
            time.sleep(0.05)
        with self.gate.sink_lock:
            if self.stopping():
                return
            try:  # what to go back to, read right before the change
                current = pactl("get-default-sink")
            except (OSError, RuntimeError, subprocess.SubprocessError) as e:
                if not self.gate.speakers:
                    raise  # nothing known yet that is recent enough to go back to
                log.warning("cannot read the default audio output: %s", " ".join(str(e).split()))
                current = self.previous
            if current == self.name:  # became the default on its own: says nothing of the user
                current = self.previous
            if not current.startswith(SPEAKER_PREFIX):
                self.gate.base_sink = current
            elif not self.gate.speakers:
                self.gate.base_sink = self.previous
            self.gate.speakers.append(self.name)  # first: a call that times out may still act
            pactl("set-default-sink", self.name)

    def restore_default(self):
        """If the default is still this speaker, go back to the newest other one, or else to
        the output the user had. Any other default is the user's choice and stays."""
        with self.gate.sink_lock:
            speakers = self.gate.speakers
            if self.name not in speakers:
                return
            speakers.remove(self.name)
            try:
                sinks = sink_names()
                current = pactl("get-default-sink")  # last, right before a change
                if current == self.name:
                    for target in (*reversed(speakers), self.gate.base_sink):
                        if target in sinks:
                            pactl("set-default-sink", target)
                            break
                # Without the speaker it is the sound system that has chosen, not the user.
                elif self.name in sinks and not current.startswith(SPEAKER_PREFIX):
                    self.gate.base_sink = current
            except (OSError, RuntimeError, subprocess.SubprocessError) as e:
                log.warning("cannot restore the default audio output: %s",
                            " ".join(str(e).split()))
            finally:
                if not speakers:
                    self.gate.base_sink = None

    def close(self):
        """Restore the default output and reap pw-record. For an audio connection the caller
        has shut it down, so that no send is blocked. A second caller waits for the first."""
        with self.close_lock:
            if self.closed:
                return
            self.halt()
            if self.thread.ident is not None:
                self.thread.join(AUDIO_JOIN)
            self.restore_default()  # while the speaker still exists
            if self.proc:
                if self.proc.poll() is None:
                    self.proc.kill()
                self.proc.wait()
                with _captures_lock:
                    _captures.discard(self.proc)
                if self.reader:
                    self.reader.join(1.0)
                if not (self.reader and self.reader.is_alive()):
                    self.proc.stdout.close()
            self.closed = True


class DisplayStream(AudioStream):
    """An AudioStream on the display connection: its packets go between the video messages,
    and a failure ends the sound only."""

    def __init__(self, owner, mode, model):
        super().__init__(owner.session, mode, model)
        self.owner = owner

    def stopping(self):
        return self.closing or self.session.ended()

    def give_up(self):
        self.owner.failed(self)  # first: a halted stream that is still wanted gets replaced
        self.halt()
        self.owner.wake()  # a start may have come in between: the worker has to see the halt

    def send_queued(self):
        lock = self.session.send_lock
        while not lock.acquire(timeout=WATCH_INTERVAL):  # a video frame may take long
            if self.stopping():
                return False
        try:
            with self.cond:
                packets = list(self.queue)  # all: the next turn may be a whole frame away
                self.queue.clear()
            if self.stopping():
                return False
            self.session.transmit(self.fresh(packets))
        except OSError:  # logged, and the connection shut down, by transmit()
            return False
        finally:
            lock.release()
        return True

    def fresh(self, packets):
        """The messages of those packets, each one judged right before it is sent: what has
        waited behind the video or a slow packet is dropped, and nothing follows a stop."""
        for captured, chunk in packets:
            if self.stopping():
                return
            if time.monotonic() - captured <= AUDIO_MAX_AGE:
                yield header(T_AUDIO, len(chunk)), chunk


class DisplayAudio:
    """The sound a viewer asks for on its display connection (see PROTOCOL.md).

    A worker thread carries out the requests, so that the receive thread never waits for
    pactl or for a send. The thread starts with the first request."""

    def __init__(self, session):
        self.session = session
        self.cond = threading.Condition()  # guards the state below
        self.wanted = False    # the viewer's latest request is a start that was allowed
        self.refuse = False    # a refusal has to be sent
        self.stream = None     # the DisplayStream; set and removed by the worker only
        self.retired = False   # the session takes no more audio
        self.thread = None

    def request(self, start, allowed):
        with self.cond:
            if self.retired:
                return
            self.wanted = start and allowed
            if start:
                self.refuse = not allowed
            if self.thread is None:
                if not start:
                    return
                thread = threading.Thread(target=self.run, daemon=True)
                try:
                    thread.start()
                except (RuntimeError, OSError, MemoryError) as e:
                    log.warning("no audio for %s: %s", self.session.transport.peer, e)
                    return
                self.thread = thread
            self.cond.notify_all()

    def failed(self, stream):
        """Called by a stream that cannot go on."""
        with self.cond:
            if stream is self.stream:
                self.wanted, self.refuse = False, True
                self.cond.notify_all()

    def wake(self):
        """Have the worker look at the state again."""
        with self.cond:
            self.cond.notify_all()

    def retire(self):
        """Take no more requests and send nothing more, without waiting."""
        with self.cond:
            self.retired = True
            stream = self.stream
            self.cond.notify_all()
        if stream:
            stream.halt()

    def close(self):
        """Returns once the default output is restored and pw-record is gone."""
        self.retire()
        if self.thread:
            self.thread.join(CLOSE_TIMEOUT)

    def work_due(self):
        """The caller holds cond."""
        if self.retired or self.refuse:
            return True
        if self.stream is None:
            return self.wanted
        return not self.wanted or self.stream.closing

    def run(self):
        while True:
            with self.cond:
                self.cond.wait_for(self.work_due)
                if self.retired:
                    break
                refuse, self.refuse = self.refuse, False
                stale = self.stream and (not self.wanted or self.stream.closing)
            if stale:
                self.end_stream()
            if refuse:
                self.send_refusal()  # after the last packet of the stream it ends
            with self.cond:
                begin = self.wanted and self.stream is None and not self.retired
            if begin:
                self.begin()
        self.end_stream()

    def begin(self):
        session = self.session
        old = session.gate.claim_audio(session)  # no audio connection joins from now on
        if old:
            old.stop_audio()  # first: it restores the default output the new stream reads
        stream = DisplayStream(self, session.args.audio, session.model)
        with self.cond:
            start = self.wanted and not self.retired and not session.ended()
            if start:
                self.stream = stream
            else:
                self.wanted = False
        if not start:
            session.gate.unclaim_audio(session)
            return
        self.limit_unsent(DISPLAY_NOTSENT)
        log.info("audio (%s) to %s", stream.mode, session.transport.peer)
        stream.start()

    def end_stream(self):
        stream = self.stream
        if stream is None:
            return
        stream.close()  # restores the default output
        with self.cond:
            self.stream = None
        self.limit_unsent(0)
        self.session.gate.unclaim_audio(self.session)

    def limit_unsent(self, limit):
        limit_unsent = getattr(self.session.transport, "limit_unsent", None)  # TCP only
        if limit_unsent:
            try:
                limit_unsent(limit)
            except OSError as e:
                log.debug("cannot tune the connection for audio: %s", e)

    def send_refusal(self):
        if self.session.ended():
            return
        h = header(T_AUDIO)
        struct.pack_into("<i", h, 8, AUDIO_REFUSED)
        try:
            self.session.send(h)
        except OSError:
            pass  # transmit() has ended the connection


# --------------------------------------------------------------------------
# Tailscale identity
# --------------------------------------------------------------------------

# A node as "tailscale whois" reports it; name and login are cleaned for display.
TailscaleNode = collections.namedtuple("TailscaleNode", "id name login")


def in_tailscale_range(ip):
    try:
        return ipaddress.ip_address(ip) in TAILSCALE_NETWORK
    except ValueError:
        return False


def arrival_interface(sock):
    """Index of the interface an accepted TCP connection came in on, or None.

    The listening socket needs IP_PKTINFO; the kernel then keeps the interface of the
    handshake and reports it as a control message in IP_PKTOPTIONS."""
    try:
        data = sock.getsockopt(socket.IPPROTO_IP, IP_PKTOPTIONS, 256)
    except OSError:
        return None
    head, align = struct.calcsize("@Nii"), struct.calcsize("@N")
    offset = 0
    while offset + head <= len(data):
        length, level, kind = struct.unpack_from("@Nii", data, offset)
        if length < head or offset + length > len(data):
            break
        # struct in_pktinfo: interface index, then two addresses
        if level == socket.IPPROTO_IP and kind == IP_PKTINFO and length >= head + 12:
            return struct.unpack_from("@i", data, offset + head)[0]
        offset += (length + align - 1) // align * align
    return None


def from_tailscale_interface(transport, ip):
    """Whether this can be a Tailscale connection: right address range and, according to the
    kernel, received on the Tailscale interface. Only whois makes it a verified one."""
    index = getattr(transport, "interface", None)
    if index is None or not in_tailscale_range(ip):
        return False
    try:
        return index == socket.if_nametoindex(TAILSCALE_INTERFACE)
    except OSError:
        return False


def parse_whois(out, ip):
    """The TailscaleNode in the output of "tailscale whois --json"; raises ValueError and
    the like unless it has a stable ID and ip is one of its own addresses."""
    data = json.loads(out)
    node = data["Node"]
    node_id, addresses = node["StableID"], node["Addresses"]
    if not isinstance(node_id, str) or not node_id:
        raise ValueError("no stable node ID")
    if not isinstance(addresses, list) or not all(isinstance(a, str) for a in addresses):
        raise ValueError("no node addresses")
    if ipaddress.ip_network(ip) not in [ipaddress.ip_network(a) for a in addresses]:
        raise ValueError("the address is not one of the node's")
    profile = data.get("UserProfile")
    login = profile.get("LoginName") if isinstance(profile, dict) else None
    name = node.get("ComputedName") or str(node.get("Name") or "").rstrip(".")
    return TailscaleNode(node_id, clean_text(str(name)) or "unknown device",
                         clean_text(str(login or ""), 64) or "unknown account")


def tailscale_whois(ip, cancel):
    """The verified node behind ip, or None: on any failure, or once cancel is set."""
    try:
        proc = subprocess.Popen([TAILSCALE, "whois", "--json", ip], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except (OSError, ValueError) as e:
        log.warning("cannot run tailscale whois: %s", e)
        return None
    deadline = time.monotonic() + WHOIS_TIMEOUT
    try:
        while not cancel.is_set():
            if time.monotonic() >= deadline:
                log.warning("tailscale whois %s timed out", ip)
                return None
            try:
                out, _ = proc.communicate(timeout=0.05)
            except subprocess.TimeoutExpired:
                continue
            if proc.returncode != 0:
                log.warning("tailscale whois %s failed with status %s", ip, proc.returncode)
                return None
            try:
                return parse_whois(out, ip)
            except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as e:
                log.warning("tailscale whois %s: unusable answer (%s)", ip, e)
                return None
        return None
    finally:
        if proc.returncode is None:
            proc.kill()
            proc.communicate()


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


def read_state(path):
    """The JSON value in a state file that only this user can write; raises otherwise."""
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
    return json.loads(raw)


def load_records(path, key, field):
    """{ID: flag} from a state file that only this user can write, oldest first.

    The file holds {key: [{"id": text, field: bool}, ...]}. Anything else counts as empty."""
    try:
        records = read_state(path)[key]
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


def load_names(path, key):
    """{ID: name} of the records that have one, for a file that load_records() accepts."""
    try:
        return {r["id"]: r["name"] for r in read_state(path)[key]
                if isinstance(r.get("name"), str)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return {}  # load_records() reports what is wrong with the file


def save_records(path, key, field, values, names=None):
    """Replace a state file with the newest of values ({ID: flag}); see load_records."""
    records = [{"id": g, field: v} for g, v in values.items()][-MAX_TRUSTED:]
    for r in records if names else ():
        if r["id"] in names:
            r["name"] = names[r["id"]]
    text = json.dumps({key: records})
    while records and len(text) > MAX_STATE_BYTES:  # ASCII: one byte per character
        del records[0]
        text = json.dumps({key: records})
    write_state(path, text)


def write_state(path, text):
    """Replace a state file atomically; only this user can read it."""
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


def lock_state(path, operation, timeout=None):
    """The descriptor of a lock file in the state directory, locked until it is closed.

    BlockingIOError if another process keeps it for too long, OSError if it is unusable."""
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    check_directory(directory)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            raise OSError(f"{path} is not a regular file owned by this user")
        os.fchmod(fd, 0o600)
        deadline = time.monotonic() + (STATE_LOCK_TIMEOUT if timeout is None else timeout)
        while True:
            try:
                fcntl.flock(fd, operation | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise BlockingIOError(f"{path} is locked by another process") from None
                time.sleep(0.02)
    except BaseException:
        os.close(fd)
        raise


@contextlib.contextmanager
def state_locked(path):
    """Holds the lock file exclusively, for reading and replacing a state file."""
    fd = lock_state(path, fcntl.LOCK_EX)
    try:
        yield fd
    finally:
        os.close(fd)


def server_running(path):
    """Whether a server holds its lock on path; None if that cannot be found out."""
    try:
        os.close(lock_state(path, fcntl.LOCK_EX, timeout=0))
    except BlockingIOError:
        return True
    except OSError:
        return None
    return False


# --------------------------------------------------------------------------
# Remembered monitor layout
# --------------------------------------------------------------------------

def valid_layout(x, y, scale):
    """Whether these can be a monitor's position and scale. NaN fails every comparison."""
    low, high = RANGES["scale"]
    return (all(type(v) is int and abs(v) <= MAX_COORDINATE for v in (x, y))
            and type(scale) in (int, float) and low <= scale <= high)


def load_layouts(path):
    """{device ID: (x, y, scale)}, oldest first; broken records are left out."""
    try:
        records = read_state(path)["layouts"]
        if not isinstance(records, list):
            raise ValueError("unexpected format")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as e:
        log.warning("ignoring %s: %s", path, e)
        return {}
    layouts = {}
    for r in records:
        if isinstance(r, dict) and isinstance(r.get("id"), str) and r["id"]:
            x, y, scale = r.get("x"), r.get("y"), r.get("scale")
            if valid_layout(x, y, scale):
                layouts[r["id"]] = x, y, float(scale)
    return layouts


def snap_scale(scale):
    """Hyprland scales are multiples of 1/120, which hyprctl reports with two decimals."""
    exact = round(scale * 120) / 120
    return exact if abs(exact - scale) <= 0.005 else scale


def logical_size(width, height, scale, transform):
    if transform % 2:  # turned by 90 or 270 degrees
        width, height = height, width
    scale = snap_scale(scale)
    return round(width / scale), round(height / scale)


def fits_layout(x, y, width, height, monitors):
    """Whether a monitor of this logical size at x, y overlaps none of the enabled monitors
    (as listed by hyprctl monitors -j) and shares part of an edge with at least one."""
    touches = False
    for m in monitors:
        if m.get("disabled") or m.get("mirrorOf", "none") != "none":
            continue
        w, h = logical_size(m["width"], m["height"], m["scale"], m.get("transform", 0))
        common_x = min(x + width, m["x"] + w) - max(x, m["x"])
        common_y = min(y + height, m["y"] + h) - max(y, m["y"])
        if common_x > 0 and common_y > 0:
            return False
        if (common_x == 0 and common_y > 0) or (common_y == 0 and common_x > 0):
            touches = True
    return touches


# --------------------------------------------------------------------------
# Limits and remembered decisions
# --------------------------------------------------------------------------

class Gatekeeper:
    """Limits and memory shared by all untrusted connections, and the USB decisions."""

    def __init__(self, trusted_file=None):
        self.lock = threading.Lock()
        self.trusted_file = trusted_file or default_trusted_file()
        self.usb_file = os.path.join(os.path.dirname(self.trusted_file), "usb.json")
        self.layout_file = os.path.join(os.path.dirname(self.trusted_file), "layouts.json")
        self.tailscale_file = os.path.join(os.path.dirname(self.trusted_file), "tailscale.json")
        # Lock files: for changes to tailscale_file, and held by a server as long as it runs.
        self.tailscale_lock_file = os.path.join(os.path.dirname(self.trusted_file),
                                                "tailscale.lock")
        self.server_lock_file = os.path.join(os.path.dirname(self.trusted_file), "server.lock")
        self.layout_lock = threading.Lock()
        self.placement_lock = threading.Lock()  # one new monitor at a time
        self.unapproved = collections.Counter()  # IP -> open, not yet approved connections
        self.prompts = collections.Counter()     # IP -> pending prompts
        self.denied = {}                         # IP -> end of cool-down, oldest first
        self.abandoned = {}                      # IP -> last abandoned prompt, oldest first
        self.audio_lock = threading.Lock()       # screens and their audio connections
        self.screens = []                        # approved network sessions, oldest first
        self.sink_lock = threading.Lock()        # the default audio output and the two below
        self.speakers = []                       # our speakers in use, newest last
        self.base_sink = None                    # the user's output while there are any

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

    # ---- audio connections belong to a screen session ----
    def open_screen(self, screen):
        with self.audio_lock:
            if not screen.ended() and screen not in self.screens:
                self.screens.append(screen)

    def close_screen(self, screen):
        """No audio connection can join it any more; returns the one it had."""
        with self.audio_lock:
            if screen in self.screens:
                self.screens.remove(screen)
            audio, screen.audio = screen.audio, None
        return audio

    def pair_audio(self, audio, guid):
        """(screen session, audio connection it replaces), or (None, None) if no screen
        session may take this one."""
        with self.audio_lock:
            for screen in reversed(self.screens):
                if guid and screen.instance == guid and screen.takes_audio(audio):
                    old, screen.audio, audio.screen = screen.audio, audio, screen
                    return screen, old
        return None, None

    def unpair_audio(self, audio):
        with self.audio_lock:
            if audio.screen and audio.screen.audio is audio:
                audio.screen.audio = None

    def claim_audio(self, screen):
        """Sound goes over the screen's own connection from now on: no audio connection may
        join it. Returns the one it had, which the caller has to stop."""
        with self.audio_lock:
            screen.audio_on_display = True
            old, screen.audio = screen.audio, None
        return old

    def unclaim_audio(self, screen):
        with self.audio_lock:
            screen.audio_on_display = False

    # ---- Tailscale nodes, by stable node ID ----
    def is_node_trusted(self, node_id, with_input):
        """Like is_trusted(), for a verified Tailscale node; read from the file every time."""
        with self.lock:
            nodes = load_records(self.tailscale_file, "nodes", "input")
        may_input = nodes.get(node_id)
        return may_input is not None and (may_input or not with_input)

    def forget_mark(self):
        """Changes with every forget_nodes(), in any process; None if it cannot be read."""
        try:
            with state_locked(self.tailscale_lock_file) as fd:
                return os.pread(fd, 64, 0)
        except OSError as e:
            log.warning("cannot read %s: %s", self.tailscale_lock_file, e)
            return None

    def remember_node(self, node_id, name, with_input, since=False):
        """since: forget_mark() from before the approval began; nothing is saved if nodes
        have been forgotten after that."""
        try:
            with state_locked(self.tailscale_lock_file) as fd:
                if since is not False and os.pread(fd, 64, 0) != since:
                    log.warning("not remembering %s: saved permissions were removed while it "
                                "was being approved", name)
                    return
                nodes = load_records(self.tailscale_file, "nodes", "input")
                names = load_names(self.tailscale_file, "nodes")
                with_input = nodes.pop(node_id, False) or with_input  # never downgrade
                nodes[node_id], names[node_id] = with_input, name
                save_records(self.tailscale_file, "nodes", "input", nodes, names)
        except OSError as e:
            log.warning("cannot remember Tailscale device: %s", e)

    def nodes(self):
        """The saved nodes as [{"id", "name", "input"}]."""
        with self.lock:
            nodes = load_records(self.tailscale_file, "nodes", "input")
            names = load_names(self.tailscale_file, "nodes")
        return [{"id": i, "name": clean_text(names.get(i, "")), "input": may_input}
                for i, may_input in nodes.items()]

    def forget_nodes(self, ids):
        """Remove these nodes and return the IDs that were saved; OSError if that fails."""
        with state_locked(self.tailscale_lock_file) as fd:
            os.pwrite(fd, os.urandom(16).hex().encode(), 0)  # see forget_mark()
            nodes = load_records(self.tailscale_file, "nodes", "input")
            removed = [i for i in nodes if i in ids]
            if removed:
                for i in removed:
                    del nodes[i]
                save_records(self.tailscale_file, "nodes", "input", nodes,
                             load_names(self.tailscale_file, "nodes"))
        return removed

    # ---- monitor positions ----
    def layout(self, guid):
        """(x, y, scale) of the device's monitor when it last ended, or None."""
        with self.layout_lock:
            return load_layouts(self.layout_file).get(guid)

    def remember_layout(self, guid, x, y, scale):
        with self.layout_lock:
            layouts = load_layouts(self.layout_file)
            layouts.pop(guid, None)
            layouts[guid] = x, y, scale
            records = [{"id": g, "x": px, "y": py, "scale": s}
                       for g, (px, py, s) in layouts.items()][-MAX_LAYOUTS:]
            try:
                write_state(self.layout_file, json.dumps({"layouts": records}))
            except OSError as e:
                log.warning("cannot remember the monitor position: %s", e)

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


def notify(title, body):
    """Show an informational notification without waiting for it. The caller has to clean and
    escape the body."""
    try:
        proc = subprocess.Popen([NOTIFY_SEND, "--app-name=hypr-sidedisplay", "--", title, body],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    except (OSError, ValueError) as e:
        log.info("cannot run notify-send: %s", e)
        return

    def reap():
        try:
            proc.communicate(timeout=NOTIFY_TIMEOUT)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()

    try:
        threading.Thread(target=reap, daemon=True).start()
    except (RuntimeError, OSError, MemoryError):
        reap()


def prompt_user(ip, model, view_only, cancel, keep_alive, node=None):
    """Ask on the desktop whether a viewer may connect.

    Returns (allowed, reason for refusing), or None if cancel was set while waiting.
    Anything but an explicit "allow" refuses. keep_alive() is called every PING_INTERVAL.
    For a verified Tailscale node there is also "Always allow", returned as (True, "always")."""
    name = clean_text(model) or "unknown device"
    wants = "view this screen" + ("" if view_only else " and send keyboard and touch input")
    # The viewer chooses its name, so what is verified is said in the title, and the name gets
    # a line of its own, in quotes it cannot close.
    quoted = name.replace("“", '"').replace("”", '"')
    body = f"A viewer at {html.escape(clean_text(ip, 64))} wants to {wants}."
    title = "Allow this unverified viewer?"
    actions = {"allow": "Allow", "deny": "Deny"}
    if node:
        title = "Allow verified Tailscale device?"
        body += (f"\nVerified Tailscale device {html.escape(clean_text(node.name))} of "
                 f"{html.escape(clean_text(node.login, 64))}.")
        actions = {"allow": "Allow", "always": "Always allow", "deny": "Deny"}
    body += f"\nCalls itself: “{html.escape(quoted)}”"
    answer = run_prompt(title, body, actions, cancel, keep_alive)
    if answer is None:
        return None
    choice, reason = answer
    if choice == "allow":
        return True, ""
    if choice == "always" and node:
        return True, "always"
    return False, reason or "denied or dismissed"


# --------------------------------------------------------------------------
# One viewer connection
# --------------------------------------------------------------------------

# Viewer instance IDs whose H.264 decoder failed; they get MJPEG from then on.
_h264_failed = set()

_monitor_ids = itertools.count(1)
_session_ids = itertools.count(1)


class SessionEnded(Exception):
    """The session was closed while its desktop was being set up."""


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
        self.own_args = False  # args becomes this session's copy once the model is known
        self.number = next(_session_ids)  # names the session on the control socket
        self.connected_at = time.monotonic()
        self.model = ""
        self.caps = 0           # extension capabilities of the first identification
        self.codec = None       # of the capture helper in use
        self.last_fps = None
        self.last_rtt = None    # milliseconds
        self.leaving = False    # disconnect() was called
        # Held while input is applied, and by disconnect() to set leaving.
        self.input_lock = threading.Lock()
        # Only a transport that says so is trusted (USB: plugged in by hand).
        self.trusted = getattr(transport, "trusted", False) is True
        self.ip = getattr(transport, "ip", transport.peer)
        self.guarded = not self.trusted and args.approval != "off"  # has to be approved
        self.state_lock = threading.Lock()  # approval, resource creation and teardown
        self.approved = False   # resources may exist and input is applied
        self.input_from = 0     # input that arrived before this stream position is stale
        self.identity = None    # (instance, model) the approval is bound to
        self.via_tailscale = False  # came in over Tailscale: to be verified with whois
        self.node = None        # TailscaleNode, once whois has verified it
        self.verifying = False  # whois has not answered yet; guarded by input_lock
        self.forgets = []       # from "forget-tailscale" meanwhile: which nodes it meant
        self.forget_mark = None  # see Gatekeeper.forget_mark()
        self.applied_scale = None  # of the monitor, as Hyprland took a configured one
        self.applied_position = None  # (x, y) Hyprland made of the configured position
        self.offer= None       # the viewer's latest stream wishes, see stream_settings()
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
        self.sent_frames = collections.deque()  # (size, is IDR) of each of them
        self.rtts = []
        # Frame size limit, for network viewers only (USB has no address); guarded by flow.
        ip = getattr(transport, "ip", None)  # the server listens on IPv4 only
        self.rate = RateControl(not self.trusted and ip is not None and not ip.startswith("127."))
        self.playing = threading.Event()
        self.playing.set()
        self.need_full = threading.Event()
        self.need_full.set()
        self.monitor = None
        self.touch = None
        self.pen = None         # only with --pen tablet
        self.keyboard = None
        self.watcher = None     # repairs what a reload of Hyprland resets
        # Held while the monitor gets a new rule, and while check_monitor() looks at it.
        self.rule_lock = threading.Lock()
        self.seen_layout = None  # (x, y, scale) of the monitor, seen since our last rule
        self.touch_mode = None
        self.monitor_name = self.touch_name = self.pen_name = self.keyboard_name = None
        self.output = None      # name of the output that still has to be removed
        self.monitor_lock = threading.Lock()
        self.monitor_retired = False  # remove_monitor() ran; guarded by monitor_lock
        self.created = threading.Event()  # no monitor is being created
        self.created.set()
        self.restored = None    # (x, y) of the monitor, if its position came from the record
        self.moved_by_hand = False
        self.device_lock = threading.Lock()  # who owns the input devices and the watcher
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
        self.audio_only = False  # an audio connection: it never gets a screen or input
        self.stream = None       # its AudioStream, once a screen session has taken it
        self.screen = None       # that screen session
        self.audio = None        # of a screen session: its audio connection
        self.display_audio = DisplayAudio(self)  # sound on this connection
        self.audio_on_display = False  # it is in use; guarded by gate.audio_lock
        self.thread = None     # runs run(), set by whoever starts it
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
        if self.audio_only:
            return  # the viewer expects nothing but AUDIO there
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
                    self.sent_frames.clear()
                    self.next_probe = now + PROBE_INTERVAL
                self.sent_times.append(now)
                self.sent_frames.append((
                    sum(len(part) for _, part in messages),
                    compression == COMPRESSION_H264 and h264_is_idr(data)))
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
            self.sent_frames.popleft()
        self.rate.reset()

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
        if self.audio_only and htype != T_DISCONNECT:
            return  # an audio connection has no say about the screen or input
        if htype in INPUT_TYPES:
            with self.input_lock:
                if self.approved and start >= self.input_from and not self.leaving:
                    self.on_input(htype, hdr)
        elif htype == T_IDENTIFICATION:
            self.on_identification(hdr, payload)
        elif htype == T_AUDIO and self.caps & CAP_AUDIO:
            self.on_audio_request(hdr, payload, start)
        elif htype == T_FRAMEBUFFER_ACK:
            self.on_ack()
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
        else:
            log.debug("unhandled header type %d", htype)

    def on_input(self, htype, hdr):
        """The caller holds input_lock."""
        if htype == T_INPUT_TOUCH:
            self.on_touch(hdr)
        elif htype == T_INPUT_PEN:
            self.on_pen(hdr)
        elif htype == T_INPUT_KEYBOARD:
            code, uchar, flags = struct.unpack_from("<iii", hdr, 8)
            log.debug("key code %d unicode %d flags %#x", code, uchar, flags)
            if self.keyboard:
                self.keyboard.key(code, flags, uchar)
        else:
            log.debug("mouse packet ignored: %s", hdr[8:28].hex())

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
                with self.placing() as placed, self.rule_lock:
                    self.keep_layout_of_reload()
                    self.refit_position(self.monitor.width, self.monitor.height, value - 1,
                                        placed)
                    with self.capture_lock:  # no new capturer while the monitor changes
                        self.generation += 1
                        if self.capturer:
                            self.capturer.interrupt()  # its frame size is fixed when it starts
                        self.monitor.set_transform(value - 1)
                    self.note_rule()
        else:
            log.info("viewer stream state: %s", "pause" if value == STREAM_PAUSE else "play")
            if value == STREAM_PAUSE:
                self.playing.clear()
                pen = self.pen  # disconnect() may remove it meanwhile
                if pen:
                    pen.release()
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
        # Before the length check: the audio identification may be shorter. A connection that
        # has asked for a screen stays one, and there is no audio over USB.
        if client_type == CLIENT_AUDIO and hasattr(self.transport, "ip") and self.offer is None:
            self.on_audio_identification(utf16_field(payload[:78]))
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
            log.warning("client type %d is not supported", client_type)
            return
        if not (0 < width <= 8192 and 0 < height <= 8192):
            raise ConnectionError(f"invalid resolution {width}x{height}")
        self.identified = True
        if self.ident_timer:
            self.ident_timer.cancel()

        if not self.own_args:  # once: the prompt and the devices must agree on view-only
            self.args, self.own_args = session_args(self.args, model), True
            self.model = model
            self.caps = capabilities(hdr)  # once: the pen device is made for them
            if not self.trusted:
                # Restricting needs no proof: the address range is enough.
                if in_tailscale_range(self.ip):
                    section = getattr(self.args, "tailscale_section", {})
                    self.args.view_only = self.args.view_only or section.get("view_only", False)
                self.via_tailscale = (getattr(self.args, "tailscale", "ask") != "off"
                                      and from_tailscale_interface(self.transport, self.ip))

        with self.state_lock:
            if self.closed or self.leaving:
                return  # nothing may be created after teardown
            self.offer = width, height, quality, subsampling, fps, preferred_comp
            self.wanted = self.stream_settings()
            a = self.args
            if self.approved:
                self.configure(self.wanted)
            elif self.approval_thread is None and not self.stop.is_set():
                if self.via_tailscale:
                    log.info("checking the Tailscale identity of %s", self.transport.peer)
                    with self.input_lock:
                        self.verifying = True
                    self.start_approval(self.check_tailscale, model)
                # In Tailscale's address range a device ID never lets anyone in.
                elif not self.guarded or (a.approval == "remember"
                        and not in_tailscale_range(self.ip)
                        and self.gate.is_trusted(instance, with_input=not a.view_only)):
                    self.activate()
                else:
                    self.request_approval(model)

    # ---- audio ----
    def on_audio_identification(self, guid):
        """This is an audio connection. It never asks: it is taken only by an approved screen
        session of the same device."""
        log.info("audio connection from %s", self.transport.peer)
        self.audio_only = self.identified = True
        if self.ident_timer:
            self.ident_timer.cancel()
        self.via_tailscale = (getattr(self.args, "tailscale", "ask") != "off"
                              and from_tailscale_interface(self.transport, self.ip))
        with self.state_lock:
            if self.ended():
                return
            if self.via_tailscale:
                self.start_approval(self.check_audio, guid)
            else:
                self.join_screen(guid)

    def check_audio(self, guid):
        """In the approval thread: verify the node behind an audio connection."""
        try:
            node = tailscale_whois(self.ip, self.stop)
            with self.state_lock:
                if not self.ended():
                    self.node = node
                    self.join_screen(guid)
        except Exception as e:  # noqa: BLE001
            if not self.stop.is_set():
                log.error("cannot start audio for %s: %s", self.transport.peer, e)
            self.stop.set()
            self.shutdown_socket()

    def join_screen(self, guid):
        """Start the audio if a screen session takes this connection, else close it without
        a word. The caller holds state_lock."""
        screen, old = self.gate.pair_audio(self, guid)
        if screen is None:
            log.info("no approved screen session takes audio from %s, closing",
                     self.transport.peer)
            self.stop.set()
            self.shutdown_socket()
            return
        if old:
            old.stop_audio()  # first: it restores the default output the new one reads
        self.release_slot()
        tune = getattr(self.transport, "tune_for_audio", None)
        if tune:
            try:
                tune()
            except OSError as e:
                log.debug("cannot tune the audio connection: %s", e)
        self.stream = AudioStream(self, screen.args.audio, screen.model)
        self.stream.start()
        log.info("audio (%s) to %s", screen.args.audio, self.transport.peer)

    def may_play(self):
        """Whether this screen session may be heard at all."""
        return bool(self.approved and self.monitor and not self.monitor_retired
                    and not self.ended() and self.args.audio != "off")

    def on_audio_request(self, hdr, payload, start):
        """AUDIO on the display connection: start or stop."""
        value = struct.unpack_from("<i", hdr, 8)[0]
        if payload or value not in (AUDIO_STOP, AUDIO_START):
            log.debug("invalid audio request %d with %d bytes", value, len(payload))
            return
        with self.state_lock:  # not in the middle of an approval
            # Like input, what was sent while the prompt was open does not count.
            allowed = start >= self.input_from and self.may_play()
        if value == AUDIO_START and not allowed:
            log.info("no audio for %s: not allowed", self.transport.peer)
        self.display_audio.request(value == AUDIO_START, allowed)

    def takes_audio(self, audio):
        """Whether this screen session may have that audio connection."""
        if not (self.ip == audio.ip and self.may_play() and not audio.ended()
                and not self.audio_on_display):
            return False
        if self.via_tailscale or audio.via_tailscale:  # then both have to be that very node
            return bool(self.node and audio.node and self.node.id == audio.node.id)
        return True

    def stop_audio(self):
        """End this audio connection; returns after its speaker is gone."""
        self.stop.set()
        self.shutdown_socket()
        stream = self.stream
        if stream:
            stream.close()

    def drop_audio(self):
        """Of a screen session: take no more audio, and end what there is without waiting."""
        self.display_audio.retire()
        audio = self.gate.close_screen(self)
        if audio:
            audio.stop.set()
            audio.shutdown_socket()

    def stream_settings(self):
        """Stream parameters from the viewer's wishes and this session's settings."""
        width, height, quality, subsampling, fps, preferred_comp = self.offer
        a = self.args
        quality = a.quality or (quality if 1 <= quality <= 100 else 70)
        subsampling = a.subsampling if a.subsampling is not None else (
            subsampling if 0 <= subsampling <= 5 else 2)
        fps = a.fps or (fps if 1 <= fps <= 240 else 60)
        codec = a.codec
        if codec == "auto":
            # H.264 or "choose best"; over Tailscale also if no codec is set anywhere, as
            # MJPEG can take far more than a remote link carries.
            wants_h264 = preferred_comp in (4, 5) or (
                self.node is not None and "codec" not in getattr(a, "given", ()))
            codec = "h264" if wants_h264 and self.instance not in _h264_failed else "mjpeg"
        # The viewer shears JPEGs of odd width, and a rotation turns the height into the width.
        width, height = max(2, width & ~1), max(2, height & ~1)
        return width, height, quality, subsampling, fps, codec

    # ---- approval ----
    def request_approval(self, model):
        refusal = self.gate.begin_prompt(self.ip)
        if refusal:
            self.reject(refusal)
            return
        log.info("waiting for approval of %s", self.transport.peer)
        if not self.start_approval(self.await_approval, model):
            self.gate.cancel_prompt(self.ip)

    def start_approval(self, target, model):
        try:
            thread = threading.Thread(target=target, args=(model,), daemon=True)
            thread.start()
        except (RuntimeError, OSError, MemoryError) as e:
            self.reject(f"cannot show a prompt: {e}")
            return False
        self.approval_thread = thread
        return True

    def check_tailscale(self, model):
        """In the approval thread: verify the node, then let a saved one in or ask."""
        try:
            self.forget_mark = self.gate.forget_mark()  # before the approval begins
            node = tailscale_whois(self.ip, self.stop)
            with self.state_lock:
                with self.input_lock:  # disconnect() comes wholly before or after this
                    if self.ended():
                        return
                    # Set before the saved permissions are read: "forget-tailscale" removes
                    # them and then looks for sessions of the node.
                    self.node = node
                    self.verifying = False
                    forgotten = node is not None and any(meant(node) for meant in self.forgets)
                if forgotten:
                    self.disconnect()
                    return
                if node:
                    self.args = tailscale_args(self.args)
                    self.wanted = self.stream_settings()
                else:
                    log.warning("%s is not verified as a Tailscale device; treating it as an "
                                "ordinary network connection", self.transport.peer)
                passes = not self.guarded or (node is not None and self.gate.is_node_trusted(
                    node.id, with_input=not self.args.view_only))
                if passes:
                    self.activate(prompted=True)
                    if node and self.approved:
                        log.info("Tailscale device %s (%s) connected without asking",
                                 node.name, node.login)
                        notify("Viewer connected", html.escape(
                            f"Tailscale device {node.name} of {node.login} connected without "
                            "asking."))
            if passes:
                return
            refusal = self.gate.begin_prompt(self.ip)
            if refusal:
                self.reject(refusal)
                return
            log.info("waiting for approval of %s", self.transport.peer)
            self.await_approval(model)
        except Exception as e:  # noqa: BLE001
            if not self.stop.is_set():
                log.error("cannot start session with %s: %s", self.transport.peer, e)
            self.stop.set()
            self.shutdown_socket()

    def await_approval(self, model):
        answer = None
        try:
            answer = prompt_user(self.ip, model, self.args.view_only, self.stop, self.keep_alive,
                                 node=self.node)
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
                with self.input_lock:  # disconnect() comes wholly before or after this
                    if self.ended():
                        return
                    log.info("%s approved", self.transport.peer)
                    if self.node:  # over Tailscale a plain "Allow" is for once
                        if reason == "always":
                            self.gate.remember_node(self.node.id, self.node.name,
                                                    with_input=not self.args.view_only,
                                                    since=self.forget_mark)
                    elif self.args.approval == "remember" and not in_tailscale_range(self.ip):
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
        with self.input_lock:
            self.approved = not self.leaving
        if self.approved and hasattr(self.transport, "ip"):
            self.gate.open_screen(self)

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

    def remembers_layout(self):
        return bool(self.instance) and not getattr(self.args, "no_remember_layout", False)

    def placement(self, width, height, transform, may_move):
        """Position and scale of a new monitor: as set, else as this device had them.

        may_move: whether no other session is creating a monitor, so that the saved position
        can be checked against the others."""
        self.restored, self.moved_by_hand = None, False
        a = self.args
        position, scale = a.position, a.scale
        if not self.remembers_layout():
            return position, scale
        try:
            saved = self.gate.layout(self.instance)
            if saved is None:
                return position, scale
            x, y, saved_scale = saved
            given = getattr(a, "given", ())
            if "scale" not in given:
                scale = snap_scale(saved_scale)
            if "position" not in given and may_move:
                monitors = json.loads(hypr("monitors", "-j", check=False))
                size = logical_size(width, height, scale, transform)
                if fits_layout(x, y, *size, monitors):
                    position = f"{x}x{y}"
                    self.restored = x, y
        except Exception as e:  # noqa: BLE001 - never worth losing the session over
            log.warning("cannot restore the monitor position: %s", " ".join(str(e).split()))
        return position, scale

    @contextlib.contextmanager
    def placing(self, needed=True):
        """Holds the placement lock around a monitor change. Yields False if another session
        did not give it up in time."""
        locked = needed and self.gate.placement_lock.acquire(timeout=PLACEMENT_WAIT)
        try:
            yield locked or not needed
        finally:
            if locked:
                self.gate.placement_lock.release()

    def refit_position(self, width, height, transform, placed):
        """Before a new monitor rule: a restored position that no longer fits the new size
        gives way to the default, and a monitor moved by hand stays where it is.

        placed: whether the placement lock is held; without it no restored position is kept."""
        if self.restored is None:
            return
        try:
            monitors = json.loads(hypr("monitors", "-j", check=False, timeout=LAYOUT_TIMEOUT))
            own = next(m for m in monitors if m["name"] == self.monitor_name)
            x, y = own["x"], own["y"]
            if self.monitor.mode_lost(own):  # reset by a reload, not moved by the user
                x, y = self.seen_layout[:2] if self.seen_layout else self.restored
            if (x, y) != self.restored:
                self.restored, self.moved_by_hand = (x, y), True
                self.monitor.position = f"{x}x{y}"
            elif not self.moved_by_hand:
                others = [m for m in monitors if m is not own]
                size = logical_size(width, height, self.monitor.scale, transform)
                if not (placed and fits_layout(x, y, *size, others)):
                    self.restored, self.monitor.position = None, self.args.position
        except Exception as e:  # noqa: BLE001 - never worth losing the session over
            log.warning("cannot check the monitor position: %s", " ".join(str(e).split()))
            m = self.monitor
            changed = (width, height, transform) != (m.width, m.height, m.transform)
            if not self.moved_by_hand and (changed or not placed):  # it may no longer fit
                self.restored, m.position = None, self.args.position

    def reload_pending(self):
        """Whether the checks after a reload are still running: the mode may yet be reset."""
        watcher = self.watcher
        return watcher is not None and bool(watcher.checks)

    def note_rule(self, restoring=False):
        """After a monitor rule: Hyprland makes coordinates of a position like auto-left and
        may take a scale near the configured one. Neither may pass for a change by the user
        (see adopt_seen_layout and scale_to_save).

        A new rule may move the monitor, so the layout seen is dropped. It is replaced by what
        the rule gave instead if the rule restores the monitor or a reload is pending."""
        monitor = self.monitor
        keep = restoring or self.reload_pending()
        if not keep:
            self.seen_layout = None
        symbolic = monitor.position == self.args.position
        if not symbolic:
            self.applied_position = None
        configured = monitor.scale == monitor.configured_scale  # else the user's
        if not (keep or symbolic or configured and "scale" in getattr(self.args, "given", ())):
            return  # nothing to learn
        layout = None
        try:
            for m in json.loads(hypr("monitors", "-j", check=False, timeout=LAYOUT_TIMEOUT)):
                if (m["name"] == self.monitor_name and not monitor.mode_lost(m)
                        and valid_layout(m["x"], m["y"], m["scale"])):
                    layout = m["x"], m["y"], m["scale"]
        except Exception as e:  # noqa: BLE001 - never worth losing the session over
            log.debug("cannot read the layout of the monitor: %s", e)
        if keep:
            if layout is None:
                return  # what was known still belongs together
            self.seen_layout = layout
        if symbolic:
            self.applied_position = layout and layout[:2]
        if configured:
            self.applied_scale = layout and float(layout[2])

    def scale_to_save(self, scale):
        """A configured scale is not remembered, only one the user changed to: otherwise the
        saved one stays, or the default where there is none."""
        if "scale" not in getattr(self.args, "given", ()):
            return scale
        ours = snap_scale(self.monitor.configured_scale), self.applied_scale
        # Without the applied one there is no telling whether the user changed anything.
        if self.applied_scale is not None and all(abs(scale - s) > 0.01 for s in ours):
            return scale
        saved = self.gate.layout(self.instance)
        return saved[2] if saved else 1.0

    def read_layout(self, name):
        """(x, y, scale) of the monitor that is about to be removed, or None."""
        if not (self.approved and self.monitor and self.remembers_layout()):
            return None
        try:
            for m in json.loads(hypr("monitors", "-j", check=False, timeout=LAYOUT_TIMEOUT)):
                if m["name"] == name:
                    if self.monitor.mode_lost(m):  # reset by a reload: not the user's layout
                        return self.seen_layout
                    layout = m["x"], m["y"], m["scale"]
                    if not valid_layout(*layout):
                        raise ValueError(f"unusable position or scale {layout}")
                    return layout
        except Exception as e:  # noqa: BLE001 - the monitor has to be removed in any case
            log.warning("cannot read the position of %s: %s", name, " ".join(str(e).split()))
        return None

    def check_monitor(self, reloaded):
        """For the ReloadWatcher. While the monitor has our mode, remember its position and
        scale; once a reload has taken the mode away, give it our rule again, with these.

        reloaded: Hyprland has just reloaded. What the monitor shows is not remembered yet, as
        it may still be about to change."""
        with self.rule_lock:
            monitor = self.monitor
            if monitor is None or self.monitor_retired or self.ended():
                return
            try:
                monitors = json.loads(hypr("monitors", "-j", check=False, timeout=LAYOUT_TIMEOUT))
                own = next((m for m in monitors if m["name"] == monitor.name), None)
                if own is None:
                    return
                if monitor.mode_lost(own):
                    if reloaded:
                        self.restore_monitor(monitor)
                elif not reloaded:
                    layout = own["x"], own["y"], own["scale"]
                    if valid_layout(*layout):
                        self.seen_layout = layout
            except Exception as e:  # noqa: BLE001 - never worth losing the session over
                log.log(logging.WARNING if reloaded else logging.DEBUG, "cannot check %s: %s",
                        monitor.name, " ".join(str(e).split()))

    def restore_monitor(self, monitor):
        """Give the monitor its rule again after a reload. The caller holds rule_lock."""
        self.adopt_seen_layout()
        with self.monitor_lock:  # not for a monitor that is being removed
            if self.monitor_retired or self.ended():
                return
            with self.capture_lock:  # as for any other change of the mode
                self.generation += 1
                if self.capturer:
                    self.capturer.interrupt()
                monitor.apply(timeout=EVENT_BIND_TIMEOUT)
        log.info("reload reset %s: restored %dx%d@%d at %s, scale %g", monitor.name,
                 monitor.width, monitor.height, monitor.fps, monitor.position, monitor.scale)
        self.note_rule(restoring=True)

    def adopt_seen_layout(self):
        """Make the position and scale last seen those of the monitor's rule, also for later
        rules. The caller holds rule_lock."""
        if not self.seen_layout:  # not seen since our last rule, which therefore still says it
            return
        x, y, scale = self.seen_layout
        monitor = self.monitor
        # What Hyprland made of our configured position and scale is not a change by the user.
        monitor.position = (self.args.position if (x, y) == self.applied_position
                            else f"{x}x{y}")
        ours = self.applied_scale is not None and abs(scale - self.applied_scale) <= 0.01
        monitor.scale = monitor.configured_scale if ours else snap_scale(scale)

    def keep_layout_of_reload(self):
        """Before a new rule, which must not drop the user's layout to a reload. While one is
        pending, the mode may not have been reset yet; otherwise a reset that check_monitor()
        has not dealt with shows in the mode. The caller holds rule_lock."""
        if not self.seen_layout:
            return
        try:
            if not self.reload_pending():
                monitors = json.loads(hypr("monitors", "-j", check=False,
                                           timeout=LAYOUT_TIMEOUT))
                own = next(m for m in monitors if m["name"] == self.monitor_name)
                if not self.monitor.mode_lost(own):
                    return
            self.adopt_seen_layout()
        except Exception as e:  # noqa: BLE001 - never worth losing the session over
            log.warning("cannot check %s: %s", self.monitor_name, " ".join(str(e).split()))

    def ended(self):
        """Whether nothing may be set up any more: closed, or about to be."""
        return self.closed or self.leaving or self.stop.is_set()

    def check_open(self):
        if self.ended():
            raise SessionEnded

    def keep(self, attribute, resource):
        """Store a new input device or watcher where remove_devices() finds it. If the session
        has ended in the meantime, close it instead and raise SessionEnded."""
        with self.device_lock:
            if not self.ended():
                setattr(self, attribute, resource)
                return
        resource.close()
        raise SessionEnded

    def create_desktop(self, width, height, fps):
        """The virtual monitor and its input devices; all of them or none.

        False if the session was closed meanwhile: close() may have given up waiting for this,
        so whatever was created is removed here."""
        a = self.args
        n = free_monitor_index()
        self.monitor_name = f"SIDEDISPLAY-{n}"
        self.touch_name = f"sidedisplay-touch-{n}"
        self.pen_name = f"sidedisplay-pen-{n}"
        self.keyboard_name = f"sidedisplay-keyboard-{n}"
        transform = self.early_state.get(T_ROTATION, 1) - 1  # a rotation before approval
        # Held from the look at the other monitors until this one exists: two sessions must
        # not take the same place.
        placing = self.gate.placement_lock.acquire(timeout=PLACEMENT_WAIT)
        try:
            position, scale = self.placement(width, height, transform, placing)
            with self.monitor_lock:  # either remove_monitor() sees this, or nothing is made
                if self.monitor_retired or self.ended():
                    return False
                self.output = self.monitor_name
                self.created.clear()
            try:
                self.monitor = VirtualMonitor(self.monitor_name, width, height, fps,
                                              position, scale, transform)
            except BaseException:
                self.output = None  # it cleans up after itself
                raise
            finally:
                self.created.set()
        finally:
            if placing:
                self.gate.placement_lock.release()
        try:
            with self.monitor_lock:
                # A removal that ran while the monitor was being created may have missed it.
                missed, self.output = self.output is None, self.monitor_name
            if missed:
                raise SessionEnded
            self.check_open()
            self.note_rule()
            names = []  # of the input devices that are bound to the monitor
            if not a.view_only:
                self.keep("touch",TouchScreen(self.touch_name))
                self.keep("keyboard", Keyboard(self.keyboard_name))
                if a.pen == "tablet":
                    self.keep("pen", Pen(self.pen_name, width, height,
                                         extended=bool(self.caps & CAP_PEN)))
                time.sleep(INPUT_SETTLE)  # let Hyprland pick up the new input devices
                self.check_open()
                self.monitor.bind_device(self.touch_name)
                self.check_open()
                if self.pen:
                    self.monitor.bind_device(self.pen_name)
                names = [self.touch_name] + ([self.pen_name] if self.pen else [])
            self.check_open()
            watcher = ReloadWatcher(self.monitor, names, self.stop, self.check_monitor)
            watcher.start()
            self.keep("watcher", watcher)
            # Before the stream starts, so that an early pause holds back the first frame.
            self.check_open()
            for htype, value in self.early_state.items():
                self.apply_viewer_state(htype, value)
            self.early_state.clear()
            self.check_open()
        except BaseException as e:
            self.remove_devices()
            self.remove_monitor()
            self.monitor = None
            if isinstance(e, SessionEnded):
                return False
            raise
        return True

    def configure(self, params):
        """Create or update monitor, input devices and stream parameters."""
        width, height, quality, subsampling, fps, codec = params
        if self.monitor is None and not self.create_desktop(width, height, fps):
            return
        if params != self.stream_params:
            with self.placing(bool(self.stream_params)) as placed, self.rule_lock:
                if self.stream_params:
                    self.keep_layout_of_reload()  # before the new size is ours
                    self.refit_position(width, height, self.monitor.transform, placed)
                with self.capture_lock:  # no new capturer while the monitor changes
                    if self.capturer:
                        self.capturer.interrupt()  # before the change can make it fail
                    if self.stream_params:
                        self.monitor.width, self.monitor.height = width, height
                        self.monitor.fps = fps
                        self.monitor.apply()
                    self.stream_params = params
                    self.generation += 1
                if self.threads:  # a new rule for a new size
                    self.note_rule()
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
        level = None
        with self.flow:
            now = self.last_ack = time.monotonic()
            if self.sent_times:
                rtt = now - self.sent_times.popleft()
                size, idr = self.sent_frames.popleft()
                self.rtts.append(rtt)
                if not self.ack_lost:  # it may be a late one, for a frame given up on
                    level = self.rate.ack(now, rtt, size, idr)
            if self.ack_lost:
                self.ack_lost = False
                log.info("viewer acknowledges frames again")
            self.flow.notify_all()
        if level is not None:
            log.info("H.264 frames limited to %d KiB (level %d)", LEVEL_KIB[level], level)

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
                        self.codec = cap.codec
                        h264 = cap.codec == "h264"
                        full = (probe or self.need_full.is_set()
                                or (self.args.full_frames and not h264))
                        self.need_full.clear()
                        self.delta_grab = not full
                        generation = self.generation
                        transform = self.monitor.transform
                    with self.flow:
                        cap.set_level(self.rate.select(cap.codec, self.args.bitrate, fps))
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
                    self.last_fps = n_frames / (now - t_stat)
                    self.last_rtt = rtt if rtts else None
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
        tilt_x, tilt_y, flags = 0.0, 0.0, 0
        if self.caps & CAP_PEN:
            tilt_x, tilt_y, flags = struct.unpack_from("<ffI", hdr, 40)
            if flags & PEN_LEFT:  # whatever else the message says
                if pen:
                    pen.release()
                else:
                    touch.update({})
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
            pen.update(x, y, struct.unpack_from("<f", hdr, 32)[0], in_contact,
                       (tilt_x, tilt_y), flags)
        else:    # --pen touch: the pen is a finger
            touch.update({0: (x, y)} if in_contact else {})

    # ---- teardown ----
    def shutdown_socket(self):
        self.transport.shutdown()

    def remove_devices(self):
        with self.device_lock:
            watcher, self.watcher = self.watcher, None
            touch, pen, keyboard = self.touch, self.pen, self.keyboard
            self.touch = self.pen = self.keyboard = None
        if watcher:
            watcher.close()  # before the devices it binds are gone
        for obj in (touch, pen, keyboard):
            if obj:
                try:
                    obj.close()
                except Exception as e:  # noqa: BLE001
                    log.debug("cleanup: %s", e)

    def remove_monitor(self):
        """Safe to call more than once; returns after the output is gone.

        No monitor is created afterwards. One that is being created is waited for, but not
        for ever: create_desktop() removes what appears later than that."""
        with self.monitor_lock:
            self.monitor_retired = True
        self.created.wait(CREATE_WAIT)  # not under the lock
        with self.monitor_lock:
            name, self.output = self.output, None
            if name:
                layout = self.read_layout(name)
                remove_output(name)
                if layout:  # under the lock: shutdown waits for it here
                    x, y, scale = layout
                    self.gate.remember_layout(self.instance, x, y, self.scale_to_save(scale))

    # ---- control socket ----
    def status(self):
        """What "status" shows, or None for a connection that is not a viewer (any more)."""
        params = self.stream_params or self.wanted
        if not params or self.closed or self.leaving or self.stop.is_set():
            return None
        width, height, _, _, _, codec = params
        monitor = self.monitor
        if monitor and monitor.transform % 2:
            width, height = height, width
        if not self.approved:
            state = "approval"
        else:
            state = "streaming" if self.playing.is_set() else "paused"
        node = self.node
        found = {"id": self.number,
                 "monitor": self.monitor_name if monitor else None,
                 "model": clean_text(self.model),
                 "link": "ip" if hasattr(self.transport, "ip") else "usb",
                 "state": state,
                 "width": width, "height": height,
                 "codec": "h264" if (self.codec or codec) == "h264" else "mjpeg",
                 "fps": None if self.last_fps is None else round(self.last_fps, 1),
                 "rtt_ms": None if self.last_rtt is None else round(self.last_rtt),
                 "seconds": int(time.monotonic() - self.connected_at),
                 "view_only": bool(self.args.view_only)}
        if node:
            found.update(link="tailscale", tailscale=node.name)
        audio = self.audio
        stream = audio.stream if audio and not audio.stop.is_set() else None
        own = self.display_audio.stream
        if own and not own.closing:
            stream = own
        found["audio"] = stream.mode if stream else "off"
        return found

    def disconnect(self):
        """End the session for the user, without making the caller wait for it. No input is
        applied and no approval takes effect after this returns. False if a key is still being
        written, which nothing can stop."""
        stopped = True
        with self.input_lock:
            threading.Thread(target=self.end, daemon=True).start()  # if it fails, no change
            self.leaving = True  # status leaves it out from now on
            with self.device_lock:
                if self.keyboard:
                    stopped = self.keyboard.cancel()  # what is still queued
        self.drop_audio()
        return stopped

    def end(self):
        log.info("disconnecting %s on request", self.transport.peer)
        with self.input_lock:
            pass  # disconnect() has marked the session
        self.remove_devices()  # first: lifts what is down, however long the rest takes
        if not self.stop.is_set():
            self.send_disconnect()
        self.stop.set()
        self.shutdown_socket()
        self.close()

    def close(self):
        with self.flow:
            if self.closed:
                return
            self.closed = True
        self.stop.set()
        self.drop_audio()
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
            if self.stream:  # an audio connection
                self.stream.close()
                self.gate.unpair_audio(self)
            self.discard_capturer()  # normally done by the stream thread already
            self.remove_devices()
            self.remove_monitor()
            self.display_audio.close()  # after the monitor: pactl may be slow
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


# --------------------------------------------------------------------------
# Control socket: "status", "disconnect" and "forget-tailscale"
# --------------------------------------------------------------------------

def control_socket_path():
    """None outside of a session."""
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    return os.path.join(runtime, CONTROL_SOCKET) if os.path.isabs(runtime) else None


def peer_uid(sock):
    credentials = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", credentials)[1]


class ControlServer:
    """Answers one JSON request per connection with one JSON object, for this user only."""

    def __init__(self, sessions, gate=None):
        self.sessions = sessions  # returns the current sessions
        self.gate = gate or Gatekeeper()
        self.path = control_socket_path()
        self.sock = None
        self.identity = None      # (device, inode) of the socket file this server made
        self.running = None       # descriptor of the lock that shows this server is running
        self.stop = threading.Event()
        self.slots = threading.BoundedSemaphore(CONTROL_CLIENTS)
        self.thread = threading.Thread(target=self.run, daemon=True)

    def start(self):
        """Without the socket the server works as well, so problems are only warnings."""
        try:
            if not self.path:
                raise OSError("XDG_RUNTIME_DIR is not set")
            self.listen()
            self.thread.start()
        except (OSError, RuntimeError, MemoryError) as e:
            log.warning("status and disconnect are not available: %s", e)
            self.close()
        try:  # with or without the socket, for "forget-tailscale" without one
            self.running = lock_state(self.gate.server_lock_file, fcntl.LOCK_SH)
        except OSError as e:
            log.warning("forget-tailscale cannot tell that this server is running: %s", e)

    def listen(self):
        # Only one server at a time may look for a stale socket and replace it.
        fd = os.open(self.path + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.remove_stale()
            self.sock = socket.socket(socket.AF_UNIX)
            self.sock.bind(self.path)
            os.chmod(self.path, 0o600)  # before listen(): nobody can connect yet
            st = os.lstat(self.path)
            self.identity = st.st_dev, st.st_ino
            self.sock.listen(CONTROL_CLIENTS)
            self.sock.settimeout(WATCH_INTERVAL)
        finally:
            os.close(fd)

    def remove_stale(self):
        try:
            st = os.lstat(self.path)
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid():
            raise OSError(f"{self.path} is not a socket of this user")
        with socket.socket(socket.AF_UNIX) as probe:
            probe.settimeout(CONTROL_TIMEOUT)
            try:
                probe.connect(self.path)
            except ConnectionRefusedError:
                os.unlink(self.path)  # nobody listens any more
                return
        raise OSError(f"another server is using {self.path}")

    def run(self):
        clients = []
        while not self.stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except TimeoutError:
                continue
            except OSError as e:
                if not self.stop.is_set():
                    log.warning("control socket: %s", e)
                    self.stop.wait(EVENT_RETRY)
                continue
            if not self.slots.acquire(blocking=False):
                conn.close()
                continue
            thread = threading.Thread(target=self.serve, args=(conn,), daemon=True)
            try:
                thread.start()
            except (RuntimeError, OSError, MemoryError):
                conn.close()
                self.slots.release()
                continue
            clients = [t for t in clients if t.is_alive()] + [thread]
        deadline = time.monotonic() + CONTROL_TIMEOUT
        for thread in clients:
            thread.join(max(0.0, deadline - time.monotonic()))

    def serve(self, conn):
        try:
            with conn:
                if peer_uid(conn) != os.getuid():
                    return
                # A total deadline: trickled bytes do not extend it.
                deadline = time.monotonic() + CONTROL_TIMEOUT
                data = b""
                while b"\n" not in data and len(data) <= CONTROL_MAX_REQUEST:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        return
                    conn.settimeout(left)
                    chunk = conn.recv(CONTROL_MAX_REQUEST + 1 - len(data))
                    if not chunk:
                        return
                    data += chunk
                if len(data) > CONTROL_MAX_REQUEST:
                    reply = {"ok": False, "error": "request too long"}
                else:
                    reply = self.answer(data.split(b"\n")[0])
                conn.settimeout(CONTROL_TIMEOUT)
                conn.sendall(json.dumps(reply).encode() + b"\n")
        except OSError as e:
            log.debug("control client: %s", e)
        finally:
            self.slots.release()

    def answer(self, line):
        try:
            request = json.loads(line)
            command = request["command"]
            if command == "status":
                found = [s.status() for s in self.sessions()]
                return {"ok": True, "sessions": [f for f in found if f],
                        "saved": self.gate.nodes()}
            if command == "forget-tailscale":
                return forget_tailscale(self.gate, str(request["target"]), self.sessions)
            if command == "disconnect":
                target = str(request["target"])
                chosen = [s for s in self.sessions()  # audio ends with its screen session
                          if not (s.closed or s.leaving or s.audio_only)
                          and target in ("all", str(s.number))]
                if not chosen and target != "all":
                    return {"ok": False, "error": f"no session {clean_text(target)}"}
                done, closing = [], []
                for s in chosen:
                    (done if s.disconnect() else closing).append(s.number)
                return {"ok": True, "disconnected": done, "closing": closing}
            return {"ok": False, "error": "unknown command"}
        except (ValueError, KeyError, TypeError, RecursionError):
            return {"ok": False, "error": "bad request"}
        except (RuntimeError, OSError, MemoryError) as e:  # no thread for a disconnect
            return {"ok": False, "error": str(e)}

    def close(self):
        """Stop answering and remove the socket, unless it is no longer this server's."""
        self.stop.set()
        if self.running is not None:
            os.close(self.running)
            self.running = None
        # Before the socket is closed: until then its inode cannot be used by another file.
        if self.identity:
            try:
                st = os.lstat(self.path)
                if (st.st_dev, st.st_ino) == self.identity:
                    os.unlink(self.path)
            except OSError:
                pass
            self.identity = None
        if self.thread.ident is not None:
            self.thread.join()
        if self.sock:
            self.sock.close()


def forget_tailscale(gate, target, sessions):
    """Remove the saved permission of a node, given by name, stable ID or "all", and end its
    sessions; returns the answer for the control socket."""
    def is_target(node_id, name):
        return target in ("all", node_id) or target.casefold() == name.casefold()

    saved = {d["id"]: d["name"] for d in gate.nodes()}
    ids = {i for i, name in saved.items() if is_target(i, name)}
    ids |= {s.node.id for s in sessions() if s.node and is_target(s.node.id, s.node.name)}
    chosen, closing, verifying = [], [], []

    def meant(node):
        return node.id in ids or is_target(node.id, node.name)

    def disconnect():
        for s in sessions():
            if s.closed or s.leaving or s.audio_only:
                continue
            with s.input_lock:  # check_tailscale() sets the node under it
                if s.node:
                    hit = meant(s.node)
                else:  # "all" needs no answer from whois; a name or ID is checked then
                    hit = s.verifying and target == "all"
                    if s.verifying and not hit:
                        s.forgets.append(meant)
                        verifying.append(s.number)
            if hit:
                (chosen if s.disconnect() else closing).append(s)

    try:
        disconnect()  # first: an open prompt must not save the node again
    finally:
        removed = gate.forget_nodes(ids)
    disconnect()      # one that was verified meanwhile
    if not (ids or chosen or closing or verifying) and target != "all":
        return {"ok": False,
                "error": f"no saved or connected Tailscale device {clean_text(target)}"}
    return {"ok": True, "forgotten": [saved.get(i) or i for i in removed],
            "disconnected": [s.number for s in chosen],
            "closing": [s.number for s in closing], "verifying": sorted(set(verifying))}


def control_request(request):
    """The running server's answer; OSError or ValueError if there is none."""
    path = control_socket_path()
    if not path:
        raise OSError("XDG_RUNTIME_DIR is not set")
    deadline = time.monotonic() + CONTROL_CLIENT_TIMEOUT
    data = b""
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(CONTROL_CLIENT_TIMEOUT)
        sock.connect(path)
        sock.sendall(json.dumps(request).encode() + b"\n")
        while chunk := sock.recv(65536):
            data += chunk
            if len(data) > CONTROL_MAX_REPLY or time.monotonic() > deadline:
                raise OSError("answer too long")
    return json.loads(data)


def status_table(sessions):
    if not sessions:
        return "no viewers connected"

    def text(value, unit=""):
        return "-" if value in (None, "") else f"{value}{unit}"

    rows = [("ID", "MONITOR", "MODEL", "LINK", "STATE", "SIZE", "CODEC", "FPS", "RTT", "TIME",
             "INPUT", "AUDIO")]
    for s in sessions:
        minutes, seconds = divmod(s["seconds"], 60)
        link = s["link"]
        if "tailscale" in s:
            link += f" ({clean_text(s['tailscale'])})"
        rows.append((str(s["id"]), text(s["monitor"]), text(clean_text(s["model"])), link,
                     s["state"], f"{s['width']}x{s['height']}", s["codec"], text(s["fps"]),
                     text(s["rtt_ms"], " ms"), f"{minutes // 60}:{minutes % 60:02}:{seconds:02}",
                     "view-only" if s["view_only"] else "yes", s.get("audio", "off")))
    widths = [max(map(len, column)) for column in zip(*rows)]
    return "\n".join("  ".join(v.ljust(w) for v, w in zip(row, widths)).rstrip()
                     for row in rows)


def saved_table(saved):
    rows = [f"  {clean_text(d['name']) or '-'}  {clean_text(d['id'], 64)}  "
            f"{'screen and input' if d['input'] else 'view-only'}" for d in saved]
    return "\n".join(["saved Tailscale devices:", *rows])


def control_command(argv):
    """"status", "disconnect" and "forget-tailscale": they need neither Hyprland, sdcap nor
    uinput."""
    p = argparse.ArgumentParser(prog="sidedisplay.py",
                                description="Talk to the running server.")
    commands = p.add_subparsers(dest="command", required=True)
    status = commands.add_parser("status", help="list the connected viewers")
    status.add_argument("--json", action="store_true", help="machine-readable output")
    disconnect = commands.add_parser("disconnect", help="disconnect a viewer")
    disconnect.add_argument("target", metavar="ID|all", help="session number from status")
    forget = commands.add_parser("forget-tailscale",
                                 help="remove a saved Tailscale device and disconnect it")
    forget.add_argument("target", metavar="NAME|ID|all", help="name or stable ID from status")
    args = p.parse_args(argv)
    request = {"command": args.command}
    if args.command != "status":
        request["target"] = args.target
    try:
        reply = control_request(request)
    except (FileNotFoundError, ConnectionRefusedError):
        if args.command != "forget-tailscale":
            sys.exit("hypr-sidedisplay is not running (or has no control socket)")
        gate = Gatekeeper()
        running = server_running(gate.server_lock_file)
        if running:
            state = ("warning: hypr-sidedisplay is running without a usable control socket: "
                     "open sessions were not closed")
        elif running is None:
            state = ("warning: cannot tell whether hypr-sidedisplay is running: open sessions, "
                     "if any, were not closed")
        else:
            state = "hypr-sidedisplay is not running"
        print(f"{state}; only the saved file is changed")
        try:
            reply = forget_tailscale(gate, args.target, lambda: [])
        except OSError as e:
            sys.exit(f"cannot forget: {e}")
    except (OSError, ValueError) as e:
        sys.exit(f"no answer from hypr-sidedisplay: {e}")
    if not reply.get("ok"):
        sys.exit(f"error: {reply.get('error')}")
    closing = ", ".join(map(str, reply.get("closing", ())))
    if closing:
        closing = f"closing {closing}: a key is still being written and may yet arrive"
    if args.command == "disconnect":
        done = ", ".join(map(str, reply["disconnected"]))
        if done or not closing:
            print(f"disconnected {done}" if done else "no viewers connected")
        if closing:
            print(closing)
    elif args.command == "forget-tailscale":
        names = ", ".join(clean_text(n, 64) for n in reply["forgotten"])
        print(f"forgot {names}" if names else "no saved permission to remove")
        if reply["disconnected"]:
            print("disconnected " + ", ".join(map(str, reply["disconnected"])))
        if closing:
            print(closing)
        if reply.get("verifying"):
            waiting = ", ".join(map(str, reply["verifying"]))
            print(f"still verifying {waiting}: disconnected if it turns out to be that device")
    elif args.json:
        print(json.dumps(reply["sessions"]))
    else:
        print(status_table(reply["sessions"]))
        if reply.get("saved"):
            print(saved_table(reply["saved"]))


# --------------------------------------------------------------------------
# Settings: command line and configuration file
# --------------------------------------------------------------------------

class ConfigError(Exception):
    pass


def number(kind, name):
    """An argparse type for a number within RANGES."""
    low, high = RANGES[name]

    def convert(text):
        value = kind(text)
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be between {low:g} and {high:g}")
        return value

    convert.__name__, convert.kind = kind.__name__, kind  # argparse shows the name
    return convert


def build_parser():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                epilog="Commands for a running server: status [--json], "
                                       "disconnect ID|all, forget-tailscale NAME|ID|all")
    p.add_argument("--config",
                   help="configuration file (default: ~/.config/hypr-sidedisplay/config.toml)")
    p.add_argument("--name", default=socket.gethostname(), help="name shown in the viewer")
    p.add_argument("--bind", default="0.0.0.0", help="TCP listen address")
    p.add_argument("--port", type=number(int, "port"), default=PORT,
                   help="TCP port (viewers expect 28252)")
    p.add_argument("--position", default="auto-right",
                   help="Hyprland position of the virtual monitor (e.g. auto-right, 4480x0)")
    p.add_argument("--scale", type=number(float, "scale"), default=1.0,
                   help="Hyprland scale of the virtual monitor")
    p.add_argument("--no-remember-layout", action="store_true",
                   help="do not restore a device's last monitor position and scale")
    p.add_argument("--quality", type=number(int, "quality"),
                   help="JPEG quality 1-100 (default: viewer setting)")
    p.add_argument("--subsampling", type=int, choices=range(6),
                   help="0=4:4:4 1=4:2:2 2=4:2:0 (default: viewer setting)")
    p.add_argument("--fps", type=number(int, "fps"),
                   help="frame rate cap (default: viewer setting)")
    p.add_argument("--window", type=number(int, "window"), default=3,
                   help="frames sent ahead of the viewer's acknowledgements (default 3)")
    p.add_argument("--codec", choices=["auto", "mjpeg", "h264"], default="auto",
                   help="auto follows the viewer's compression setting (default)")
    p.add_argument("--bitrate", choices=["auto", "off"], default="auto",
                   help="shrink H.264 frames while a network link is congested (default), or "
                        "keep a constant quality")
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
    p.add_argument("--tailscale", choices=["ask", "off"], default="ask",
                   help="verify devices connecting over Tailscale and offer to always allow "
                        "them (default), or treat them like any network device")
    p.add_argument("--view-only", action="store_true",
                   help="ignore touch, pen and keyboard input from viewers")
    p.add_argument("--audio", choices=["sink", "mirror", "off"], default="sink",
                   help="audio for a viewer that asks: play into a virtual speaker on the "
                        "device (default), copy the default output, or none")
    p.add_argument("--pen", choices=["tablet", "touch"], default="tablet",
                   help="the pen is a drawing tablet with pressure and hover (default), or acts "
                        "as a finger")
    p.add_argument("-v", "--verbose", action="store_true")
    return p


def parse_args(argv=None):
    """The command line; .explicit and .given name the settings it contains."""
    p = build_parser()
    args = p.parse_args(argv)
    for action in p._actions:
        action.default = argparse.SUPPRESS
    args.explicit = args.given = frozenset(vars(p.parse_args(argv)))
    args.devices, args.tailscale_section = {}, {}
    return args


def default_config_file():
    base = os.environ.get("XDG_CONFIG_HOME", "")
    if not os.path.isabs(base):
        base = os.path.expanduser("~/.config")
    return os.path.join(base, "hypr-sidedisplay", "config.toml")


def config_value(action, value):
    """value as the command line would have produced it for this option."""
    if action.nargs == 0:  # a switch
        if type(value) is not bool:
            raise ConfigError("must be true or false")
        return value
    kind = getattr(action.type, "kind", action.type or str)
    if type(value) not in ((int, float) if kind is float else (kind,)):
        raise ConfigError("must be " + {int: "an integer", float: "a number",
                                        str: "a string"}[kind])
    if action.dest in RANGES:
        low, high = RANGES[action.dest]
        if not low <= value <= high:
            raise ConfigError(f"must be between {low:g} and {high:g}")
    if action.choices is not None and value not in action.choices:
        raise ConfigError("must be one of " + ", ".join(map(str, action.choices)))
    return kind(value)


def config_section(table, prefix, options, allowed, kind="device"):
    """{setting: value} from a table of the file; prefix names it in error messages."""
    values = {}
    for key, value in table.items():
        dest = key.replace("-", "_")
        try:
            if dest not in options:
                raise ConfigError("unknown key")
            if dest not in allowed:
                raise ConfigError(f"not allowed in a {kind} section")
            if dest in values:
                raise ConfigError("set twice")
            values[dest] = config_value(options[dest], value)
        except ConfigError as e:
            raise ConfigError(f"{prefix}{key!r}: {e}") from None
    return values


def apply_config(args):
    """Read the configuration file into args, once, at startup.

    The command line wins over the [tailscale] section (see tailscale_args), which wins over a
    [device."MODEL"] section (see session_args), which wins over the top level of the file,
    which wins over the defaults. "tailscale" as a string is the --tailscale option."""
    path = args.config if args.config is not None else default_config_file()
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError as e:
        if args.config is None:
            return
        raise ConfigError(f"config {path}: {e.strerror}") from None
    except (OSError, ValueError, RecursionError) as e:
        raise ConfigError(f"config {path}: {' '.join(str(e).split())}") from None
    options = {a.dest: a for a in build_parser()._actions if a.dest not in ("help", "config")}
    try:
        sections = data.pop("device", {})
        if not isinstance(sections, dict) or not all(
                isinstance(s, dict) for s in sections.values()):
            raise ConfigError("'device': must hold [device.\"MODEL\"] sections")
        section = data.pop("tailscale") if isinstance(data.get("tailscale"), dict) else {}
        section = config_section(section, "tailscale.", options, TAILSCALE_SETTINGS,
                                 "tailscale")
        top = config_section(data, "", options, options.keys())
        devices = {model: config_section(table, f"device.{model!r}.", options, DEVICE_SETTINGS)
                   for model, table in sections.items()}
    except ConfigError as e:
        raise ConfigError(f"config {path}: {e}") from None
    for dest, value in top.items():
        if dest not in args.explicit:
            setattr(args, dest, value)
    args.given = args.explicit | top.keys()
    args.devices = devices
    args.tailscale_section = section


def session_args(args, model):
    """A copy of args with the settings for this model. args itself stays as it is."""
    return with_section(args, getattr(args, "devices", {}).get(model, {}))


def tailscale_args(args):
    """A copy of a session's args with the settings for a verified Tailscale connection."""
    return with_section(args, getattr(args, "tailscale_section", {}))


def with_section(args, section):
    own = argparse.Namespace(**vars(args))
    for dest, value in section.items():
        if dest == "view_only":
            own.view_only = own.view_only or value  # a section may only restrict
        elif dest not in getattr(args, "explicit", ()):
            setattr(own, dest, value)
    own.given = frozenset(getattr(args, "given", ())) | section.keys()
    return own


def check_environment(args):
    if not os.path.exists(SDCAP):
        sys.exit(f"{SDCAP} not found - run 'make' first")
    if not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        sys.exit("HYPRLAND_INSTANCE_SIGNATURE is not set - run this inside a Hyprland session")
    if not args.view_only and not os.access("/dev/uinput", os.W_OK):
        sys.exit("/dev/uinput is not writable (add yourself to the 'input' group or a udev rule)")


def main():
    if sys.argv[1:2] in (["status"], ["disconnect"], ["forget-tailscale"]):
        control_command(sys.argv[1:])
        return
    args = parse_args()
    try:
        apply_config(args)
    except ConfigError as e:
        sys.exit(str(e))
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
    try:  # accepted connections then tell which interface they came in on
        srv.setsockopt(socket.IPPROTO_IP, IP_PKTINFO, 1)
    except OSError as e:
        log.warning("Tailscale devices cannot be recognised: %s", e)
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

    def current_sessions():
        with sessions_lock:
            return [s for s in sessions if not s.done.is_set()]

    control = ControlServer(current_sessions, gate)
    control.start()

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
        control.close()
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
    """Shut every connection down, then wait; virtual monitors are removed and pw-record
    processes are reaped in any case."""
    global _pactl_deadline

    def clean_up(s):
        if not (s.thread and s.thread.is_alive()):
            s.close()  # nothing to do if its own thread got there
        s.remove_monitor()

    _pactl_deadline = time.monotonic() + PACTL_SHUTDOWN_TIMEOUT
    try:
        for_all(Session.send_disconnect, [s for s in sessions if not s.stop.is_set()],
                FAREWELL_WAIT)
        for s in sessions:
            s.stop.set()
            s.shutdown_socket()
        deadline = time.monotonic() + SHUTDOWN_TIMEOUT
        for s in sessions:
            if s.thread and s.thread.is_alive():
                s.thread.join(max(0.0, deadline - time.monotonic()))
        for_all(clean_up, sessions, REMOVAL_WAIT)
    finally:
        # A speaker whose default could not be restored in time just disappears.
        with _captures_lock:
            for proc in _captures:
                proc.kill()
                proc.wait()
            _captures.clear()
            _pactl_deadline = None


if __name__ == "__main__":
    main()
