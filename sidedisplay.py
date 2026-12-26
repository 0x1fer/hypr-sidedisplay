#!/usr/bin/env python3
"""hypr-sidedisplay - use an Android tablet or phone as an extra Hyprland monitor.

A display server compatible with the spacedesk Android viewer app:

  * answers the viewer's UDP discovery broadcast on port 28252,
  * accepts the viewer over TCP or USB (Android Open Accessory, see usb_aoa.py),
  * creates a headless Hyprland output with the viewer's resolution,
  * streams it as MJPEG or H.264 (captured and encoded by the sdcap helper),
  * injects the viewer's touch and keyboard events through uinput.

See PROTOCOL.md for the wire format.
"""

import argparse
import collections
import fcntl
import itertools
import json
import logging
import os
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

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
DISCONNECT_H264_INIT_FAILED = 1
DISCONNECT_H264_FAILED = 2
PING_ECHO_REQUEST = 1
STREAM_PAUSE = 1
STREAM_PLAY = 2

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


def recv_exact(sock, n):
    buf = bytearray(n)
    view = memoryview(buf)
    got = 0
    while got < n:
        r = sock.recv_into(view[got:], n - got)
        if r == 0:
            raise ConnectionError("peer closed connection")
        got += r
    return bytes(buf)


def utf16_field(raw):
    """Decode the viewer's ASCII-in-UTF16 identification strings."""
    return raw.decode("utf-16-le", "ignore").split("\x00", 1)[0].strip()


# --------------------------------------------------------------------------
# uinput
# --------------------------------------------------------------------------

EV_SYN, EV_KEY, EV_ABS = 0x00, 0x01, 0x03
SYN_REPORT = 0
BTN_TOUCH = 0x14A
ABS_X, ABS_Y = 0x00, 0x01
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

ABS_MAX = 32767
MAX_SLOTS = 10


class UInputDevice:
    def __init__(self, name, keys=(), abs_axes=(), props=()):
        self.fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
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
        # struct uinput_user_dev (legacy setup interface)
        dev = struct.pack("<80sHHHHi", name.encode()[:79], BUS_VIRTUAL, 0x5344, 0x0001, 1, 0)
        dev += struct.pack("<64i", *absmax) + bytes(64 * 4 * 3)
        os.write(self.fd, dev)
        fcntl.ioctl(self.fd, UI_DEV_CREATE)
        self.lock = threading.Lock()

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
    def __init__(self, name):
        self.dev = UInputDevice(name, keys=sorted(set(ANDROID_TO_LINUX.values())))
        self.wtype = shutil.which("wtype")

    def key(self, android_code, flags, unicode_char):
        if flags == 4:  # soft keyboard sent a unicode character
            ch = chr(unicode_char) if 0 < unicode_char < 0x110000 else ""
            if ch and self.wtype:
                subprocess.Popen([self.wtype, "--", ch])
            return
        code = ANDROID_TO_LINUX.get(android_code)
        if code is None:
            log.debug("unmapped android keycode %d", android_code)
            return
        if flags == 0:
            self.dev.emit([(EV_KEY, code, 1)])
        elif flags == 2:
            self.dev.emit([(EV_KEY, code, 0)])
        else:  # 0x8000 / 0x10000: complete key stroke
            self.dev.emit([(EV_KEY, code, 1)])
            self.dev.emit([(EV_KEY, code, 0)])

    def close(self):
        self.dev.close()


# --------------------------------------------------------------------------
# Hyprland virtual monitor
# --------------------------------------------------------------------------

def hypr(*args, check=True):
    r = subprocess.run(["hyprctl", *args], capture_output=True, text=True)
    out = (r.stdout + r.stderr).strip()
    if check and (r.returncode != 0 or out not in ("ok", "")):
        raise RuntimeError(f"hyprctl {' '.join(args)}: {out}")
    return out


def lua_str(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


PLACES_FILE = os.path.join(
    os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"),
    "hypr-sidedisplay", "places.json")


def monitor_rect(m):
    """Logical x, y, w, h of one `hyprctl monitors -j` entry."""
    w, h = m["width"], m["height"]
    if m["transform"] % 2:
        w, h = h, w
    return m["x"], m["y"], round(w / m["scale"]), round(h / m["scale"])


def active_monitors():
    try:
        return [m for m in json.loads(hypr("monitors", "-j", check=False)) if not m.get("disabled")]
    except ValueError:
        return []


def gap(a, b):
    """Distance between two rectangles, 0 when they touch."""
    return (max(b[0] - a[0] - a[2], a[0] - b[0] - b[2], 0)
            + max(b[1] - a[1] - a[3], a[1] - b[1] - b[3], 0))


def overlap(a, b):
    return (a[0] < b[0] + b[2] and b[0] < a[0] + a[2]
            and a[1] < b[1] + b[3] and b[1] < a[1] + a[3])


class PlaceMemory:
    """Remembers where the user put a viewer's monitor, across reconnects.

    The place is kept relative to the nearest real monitor, one per viewer and set of
    connected monitors, since names and absolute coordinates change between sessions.
    """

    lock = threading.Lock()

    def __init__(self, viewer, path=None):
        self.viewer, self.path = viewer or "default", path or PLACES_FILE

    def load(self):
        try:
            with open(self.path) as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def key(self, others):
        return self.viewer + "|" + ",".join(sorted(m["name"] for m in others))

    @staticmethod
    def others(monitors):
        return [m for m in monitors if not m["name"].startswith("SIDEDISPLAY-")]

    def record(self, name, monitors):
        others = self.others(monitors)
        own = next((m for m in monitors if m["name"] == name), None)
        if own is None or not others:
            return
        rect = monitor_rect(own)
        if any(overlap(rect, monitor_rect(m)) for m in others):
            return
        anchor = min(others, key=lambda m: (gap(rect, monitor_rect(m)), m["name"]))
        ax, ay = monitor_rect(anchor)[:2]
        place = {"anchor": anchor["name"], "dx": rect[0] - ax, "dy": rect[1] - ay,
                 "w": rect[2], "h": rect[3]}
        with self.lock:
            data = self.load()
            if data.get(self.key(others)) == place:
                return
            data[self.key(others)] = place
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f, indent=1)
            os.replace(tmp, self.path)
        log.info("remembered place of %s: %+d%+d from %s", name, place["dx"], place["dy"],
                 place["anchor"])

    def position(self, name, w, h, monitors):
        """Hyprland position for a w x h (logical) monitor, or None if unknown or taken."""
        others = self.others(monitors)
        try:
            place = self.load()[self.key(others)]
            anchor = next(m for m in others if m["name"] == place["anchor"])
            dx, dy = place["dx"], place["dy"]
            # Left of or above the anchor: keep the facing edge when the size changed (rotation).
            if dx + place["w"] <= 0:
                dx += place["w"] - w
            if dy + place["h"] <= 0:
                dy += place["h"] - h
        except (KeyError, TypeError, StopIteration):
            return None
        ax, ay = monitor_rect(anchor)[:2]
        rect = (ax + dx, ay + dy, w, h)
        if any(overlap(rect, monitor_rect(m)) for m in monitors if m["name"] != name):
            return None
        return f"{rect[0]}x{rect[1]}"


class VirtualMonitor:
    def __init__(self, name, width, height, fps, position, scale, places=None):
        self.name, self.width, self.height = name, width, height
        self.fps, self.position, self.scale = fps, position, scale
        self.places = places
        self.transform = 0
        hypr("output", "create", "headless", name)
        self.apply()

    def wanted_position(self):
        if self.places:
            w, h = round(self.width / self.scale), round(self.height / self.scale)
            if self.transform % 2:
                w, h = h, w
            return self.places.position(self.name, w, h, active_monitors()) or self.position
        return self.position

    def remember_place(self):
        """Store the current place, unless a config reload has just reset the output."""
        if not self.places:
            return
        monitors = active_monitors()
        own = next((m for m in monitors if m["name"] == self.name), None)
        if own and (own["width"], own["height"], own["transform"]) == (
                self.width, self.height, self.transform):
            self.places.record(self.name, monitors)

    def apply(self):
        hypr("eval", "hl.monitor({ output = %s, mode = %s, position = %s, scale = %s, transform = %d })"
             % (lua_str(self.name), lua_str(f"{self.width}x{self.height}@{self.fps}"),
                lua_str(self.wanted_position()), self.scale, self.transform))

    def set_transform(self, transform):
        if transform != self.transform:
            self.transform = transform
            self.apply()

    def bind_device(self, device_name):
        hypr("eval", "hl.device({ name = %s, output = %s })"
             % (lua_str(device_name), lua_str(self.name)))

    def remove(self):
        hypr("output", "remove", self.name, check=False)


# --------------------------------------------------------------------------
# Capture helper
# --------------------------------------------------------------------------

class Capturer:
    def __init__(self, output, quality, subsampling, codec):
        self.codec = codec
        self.proc = subprocess.Popen([SDCAP, output, str(quality), str(subsampling), codec],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def grab(self, full):
        """Return a list of (data, out_w, out_h, x, y, w, h) parts.

        A capture failure returns one part with empty data.
        full: JPEG encodes the whole output, H.264 emits an IDR frame.
        """
        self.proc.stdin.write(b"F" if full else b"D")
        self.proc.stdin.flush()
        parts = []
        while True:
            hdr = self.proc.stdout.read(32)
            if len(hdr) != 32:
                raise EOFError("sdcap exited")
            magic, length, ow, oh, x, y, w, h = struct.unpack("<4s7I", hdr)
            if magic not in (b"SDCP", b"SDCF") or (not length and (parts or magic != b"SDCF")):
                raise EOFError("sdcap protocol error")
            data = self.proc.stdout.read(length)
            if len(data) != length:
                raise EOFError("sdcap exited during frame")
            parts.append((data, ow, oh, x, y, w, h))
            if magic == b"SDCF":
                return parts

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
    def __init__(self, sock, addr):
        self.sock = sock
        self.peer = f"{addr[0]}:{addr[1]}"
        self.closed = False
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def send(self, header, payload=b""):
        self.sock.sendall(bytes(header) + payload)

    def recv_exact(self, n):
        return recv_exact(self.sock, n)

    def shutdown(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def close(self):
        self.closed = True
        self.sock.close()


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
    def __init__(self, transport, args):
        self.transport, self.args = transport, args
        self.send_lock = threading.Lock()
        self.stop = threading.Event()
        self.flow = threading.Condition()
        self.closed = False
        self.sent_times = collections.deque()  # send time of every unacknowledged frame
        self.rtts = []
        self.playing = threading.Event()
        self.playing.set()
        self.need_full = threading.Event()
        self.need_full.set()
        self.monitor = None
        self.mode_retries = 0
        self.mode_retry_at = 0.0
        self.capturer = None
        self.touch = None
        self.keyboard = None
        self.touch_mode = None
        n = free_monitor_index()
        self.monitor_name = f"SIDEDISPLAY-{n}"
        self.touch_name = f"sidedisplay-touch-{n}"
        self.keyboard_name = f"sidedisplay-keyboard-{n}"
        self.stream_params = None
        self.instance = ""

    # ---- sending ----
    def send(self, header, payload=b""):
        with self.send_lock:
            self.transport.send(header, payload)

    def send_visibility(self, visible):
        h = header(T_VISIBILITY)
        struct.pack_into("<i", h, 8, 1 if visible else 0)
        self.send(h)

    def send_ping(self):
        h = header(T_PING)
        struct.pack_into("<I", h, 12, PING_ECHO_REQUEST)
        self.send(h)

    def send_disconnect(self, reason=0):
        h = header(T_DISCONNECT)
        struct.pack_into("<I", h, 8, reason)
        try:
            self.send(h)
        except OSError:
            pass

    def send_frame(self, data, ow, oh, x, y, w, h, compression, quality, subsampling):
        hd = header(T_FRAMEBUFFER, len(data))
        struct.pack_into("<iii", hd, 8, ow, oh, ow * 4)              # width, height, pitch
        struct.pack_into("<iiii", hd, 24, x, y, x + w, y + h)        # update rectangle
        struct.pack_into("<iii", hd, 40, compression, subsampling, quality)
        struct.pack_into("<i", hd, 64, 0)                            # last fragment
        self.send(hd, data)

    # ---- main loop ----
    def run(self):
        log.info("viewer connected from %s", self.transport.peer)
        try:
            while not self.stop.is_set():
                hdr = self.transport.recv_exact(HEADER_SIZE)
                htype, length = struct.unpack_from("<iI", hdr, 0)
                if length > 64 * 1024 * 1024:
                    raise ConnectionError(f"implausible payload length {length}")
                payload = self.transport.recv_exact(length) if length else b""
                self.handle(htype, hdr, payload)
        except (ConnectionError, OSError) as e:
            if not self.stop.is_set():
                log.info("viewer %s disconnected (%s)", self.transport.peer, e)
        finally:
            self.close()

    def handle(self, htype, hdr, payload):
        if htype == T_IDENTIFICATION:
            self.on_identification(hdr, payload)
        elif htype == T_FRAMEBUFFER_ACK:
            with self.flow:
                if self.sent_times:
                    self.rtts.append(time.monotonic() - self.sent_times.popleft())
                self.flow.notify_all()
        elif htype == T_INPUT_TOUCH:
            self.on_touch(hdr)
        elif htype == T_INPUT_PEN:
            self.on_pen(hdr)
        elif htype == T_INPUT_KEYBOARD:
            code, uchar, flags = struct.unpack_from("<iii", hdr, 8)
            log.debug("key code %d unicode %d flags %#x", code, uchar, flags)
            if self.keyboard:
                self.keyboard.key(code, flags, uchar)
        elif htype == T_EVT_DISPLAY_SETTINGS:
            state = struct.unpack_from("<i", hdr, 8)[0]
            log.info("viewer stream state: %s", {1: "pause", 2: "play"}.get(state, state))
            if state == STREAM_PAUSE:
                self.playing.clear()
            elif state == STREAM_PLAY:
                self.need_full.set()
                self.playing.set()
        elif htype == T_ROTATION:
            rotation = struct.unpack_from("<i", hdr, 8)[0]
            log.info("viewer rotation: %d", rotation)
            if self.monitor and 1 <= rotation <= 4:
                self.monitor.set_transform(rotation - 1)
                self.need_full.set()
        elif htype == T_DISCONNECT:
            reason = struct.unpack_from("<i", hdr, 8)[0]
            log.info("viewer requested disconnect (reason %d)", reason)
            if reason in (DISCONNECT_H264_INIT_FAILED, DISCONNECT_H264_FAILED) and self.instance:
                log.warning("viewer could not decode H.264; using MJPEG for it from now on")
                _h264_failed.add(self.instance)
            self.stop.set()
            raise ConnectionError("viewer disconnect")
        elif htype == T_PING:
            pass  # echo reply to our keep-alive
        elif htype == T_INPUT_MOUSE:
            log.debug("mouse packet ignored: %s", hdr[8:28].hex())
        else:
            log.debug("unhandled header type %d", htype)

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
        self.instance = instance
        log.info("identification: protocol %d.%d, client type %d, os %d, device '%s' %s, "
                 "%dx%d (%d modes), quality %d, subsampling %d, fps %d, preferred compression %d",
                 ver_major, ver_minor, client_type, os_type, model, instance, width, height,
                 count, quality, subsampling, fps, preferred_comp)
        if client_type != 0:
            log.warning("client type %d (audio?) is not supported", client_type)
            return
        if not (0 < width <= 8192 and 0 < height <= 8192):
            raise ConnectionError(f"invalid resolution {width}x{height}")

        a = self.args
        quality = a.quality or (quality if 1 <= quality <= 100 else 70)
        subsampling = a.subsampling if a.subsampling is not None else (
            subsampling if 0 <= subsampling <= 5 else 2)
        fps = a.fps or (fps if 1 <= fps <= 240 else 60)
        codec = a.codec
        if codec == "auto":
            wants_h264 = preferred_comp in (4, 5)  # H.264 or "choose best"
            codec = "h264" if wants_h264 and instance not in _h264_failed else "mjpeg"
        params = (width, height, quality, subsampling, fps, codec)

        if self.monitor is None:
            self.monitor = VirtualMonitor(self.monitor_name, width, height, a.refresh or fps,
                                          a.position, a.scale,
                                          PlaceMemory(instance) if a.position == "auto-right" else None)
            self.touch = TouchScreen(self.touch_name)
            self.keyboard = Keyboard(self.keyboard_name)
            time.sleep(0.3)  # let Hyprland pick up the new input device
            self.monitor.bind_device(self.touch_name)
        elif params != self.stream_params:
            self.monitor.width, self.monitor.height = width, height
            self.monitor.fps = a.refresh or fps
            self.monitor.apply()

        if params != self.stream_params:
            self.stream_params = params
            if self.capturer:
                self.capturer.close()
            self.capturer = Capturer(self.monitor_name, quality, subsampling,
                                     "h264" if codec == "h264" else "jpeg")
            self.need_full.set()
            with self.flow:
                self.sent_times.clear()
                self.flow.notify_all()
            if not getattr(self, "_threads_started", False):
                self._threads_started = True
                threading.Thread(target=self.stream_loop, daemon=True).start()
                threading.Thread(target=self.ping_loop, daemon=True).start()
        self.send_visibility(True)
        log.info("streaming %s %dx%d @%dfps, %s quality %d", self.monitor_name, width, height,
                 fps, "H.264" if codec == "h264" else "MJPEG", quality)

    def retune(self, codec, quality, subsampling):
        """Swap codec/quality on a live session (SIGUSR1 + tune file)."""
        if not self.stream_params:
            return
        w, h, _q, _ss, fps, _c = self.stream_params
        self.stream_params = (w, h, quality, subsampling, fps, codec)
        new = Capturer(self.monitor_name, quality, subsampling,
                       "h264" if codec == "h264" else "jpeg")
        with self.flow:
            if self.closed:
                new.close()
                return
            old, self.capturer = self.capturer, new
        if old:
            old.close()
        self.need_full.set()
        log.info("retuned %s: %s quality %d subsampling %d", self.monitor_name, codec, quality,
                 subsampling)

    # ---- streaming ----
    def mode_lost(self, ow, oh):
        """True while the output is not in the viewer's mode; restores the mode.

        A Hyprland config reload drops rules set at runtime, so the output falls back
        to 1920x1080. H.264 viewers fail when the frame size changes mid-stream.
        """
        w, h = self.stream_params[:2]
        if (ow & ~1, oh & ~1) in ((w & ~1, h & ~1), (h & ~1, w & ~1)):
            self.mode_retries = 0
            return False
        now = time.monotonic()
        if now < self.mode_retry_at:
            return True
        if self.mode_retries >= 5:
            return False  # Hyprland refuses the mode: stream what there is
        self.mode_retries += 1
        self.mode_retry_at = now + 0.5
        log.warning("%s is %dx%d instead of %dx%d (config reload?), restoring",
                    self.monitor_name, ow, oh, w, h)
        self.monitor.apply()
        self.monitor.bind_device(self.touch_name)
        return True

    def stream_loop(self):
        n_frames = n_bytes = n_timeouts = 0
        last_part_count = 1
        t_stat = time.monotonic()
        try:
            while not self.stop.is_set():
                self.playing.wait()
                # The viewer acknowledges each part. Scale the window by the last frame's
                # part count so capture can overlap network and decoding.
                with self.flow:
                    if not self.flow.wait_for(
                            lambda: (len(self.sent_times) < self.args.window * max(1, last_part_count)
                                     or self.stop.is_set()),
                            timeout=1.0):
                        n_timeouts += 1
                        log.debug("no frame ack within 1s, resetting flow control")
                        self.sent_times.clear()
                if self.stop.is_set():
                    break
                cap = self.capturer
                _, _, quality, subsampling, fps, _ = self.stream_params
                h264 = cap.codec == "h264"
                full = self.need_full.is_set() or (self.args.full_frames and not h264)
                self.need_full.clear()
                t0 = time.monotonic()
                try:
                    parts = cap.grab(full)
                except (EOFError, ValueError, OSError):
                    if cap is not self.capturer or self.stop.is_set():
                        continue  # capturer replaced or session closing
                    if h264:
                        log.warning("H.264 encoder unavailable, falling back to MJPEG")
                        self.capturer = Capturer(self.monitor_name, quality, subsampling, "jpeg")
                        cap.close()
                        self.need_full.set()
                        continue
                    raise
                if cap is not self.capturer:
                    self.need_full.set()
                    continue
                if not parts[0][0]:
                    time.sleep(0.05)
                    self.need_full.set()
                    continue
                if self.mode_lost(parts[0][1], parts[0][2]):
                    self.need_full.set()
                    time.sleep(0.05)
                    continue
                last_part_count = len(parts)
                compression = COMPRESSION_H264 if h264 else COMPRESSION_MJPEG
                for data, ow, oh, x, y, w, h in parts:
                    with self.flow:
                        self.sent_times.append(time.monotonic())
                    self.send_frame(data, ow, oh, x, y, w, h, compression, quality, subsampling)
                    n_bytes += len(data)
                n_frames += 1
                now = time.monotonic()
                if now - t_stat >= 5:
                    with self.flow:
                        rtts, self.rtts = self.rtts, []
                    rtt = sum(rtts) / len(rtts) * 1000 if rtts else 0
                    log.info("stream: %.1f fps, %.0f KB/frame, %.1f Mbit/s, ack rtt %.0f ms, "
                             "%d ack timeouts", n_frames / (now - t_stat),
                             n_bytes / max(n_frames, 1) / 1024,
                             n_bytes * 8 / (now - t_stat) / 1e6, rtt, n_timeouts)
                    n_frames = n_bytes = n_timeouts = 0
                    t_stat = now
                delay = 1.0 / fps - (time.monotonic() - t0)
                if delay > 0:
                    time.sleep(delay)
        except Exception as e:  # noqa: BLE001
            if not self.stop.is_set():
                log.error("stream error: %s", e)
                self.shutdown_socket()

    def ping_loop(self):
        for tick in itertools.count(1):
            if self.stop.wait(2.0):
                break
            try:
                self.send_ping()
            except OSError:
                break
            if tick % 2 == 0:
                try:
                    self.monitor.remember_place()
                except Exception as e:  # noqa: BLE001
                    log.debug("remember place: %s", e)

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
        if ttype in (5, 4):
            self.touch.update({})
            return
        contacts = {pid: norm(x, y)}
        for i in range(max(0, min(extra, 6))):
            ex, ey, _et, eid = struct.unpack_from("<iihh", hdr, 36 + i * 12)
            contacts[eid] = norm(ex, ey)
        self.touch.update(contacts)

    def on_pen(self, hdr):
        if not self.touch:
            return
        px, py = struct.unpack_from("<ff", hdr, 16)
        vw, vh = struct.unpack_from("<ii", hdr, 8)
        in_contact = hdr[36]
        log.debug("pen %.0f,%.0f of %dx%d contact %d", px, py, vw, vh, in_contact)
        if vw <= 0 or vh <= 0:
            return
        if in_contact:
            self.touch.update({0: (max(0, min(ABS_MAX, int(px * ABS_MAX / vw))),
                                   max(0, min(ABS_MAX, int(py * ABS_MAX / vh))))})
        else:
            self.touch.update({})

    # ---- teardown ----
    def shutdown_socket(self):
        self.transport.shutdown()

    def close(self):
        with self.flow:
            if self.closed:
                return
            self.closed = True
        self.stop.set()
        self.playing.set()
        with self.flow:
            self.flow.notify_all()
        for obj in (self.capturer, self.touch, self.keyboard):
            if obj:
                try:
                    obj.close()
                except Exception as e:  # noqa: BLE001
                    log.debug("cleanup: %s", e)
        if self.monitor:
            self.monitor.remove()
        with self.send_lock:
            self.transport.close()
        log.info("session %s closed", self.monitor_name)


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
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.bind(("", PORT))  # viewers always probe the default port
    s.settimeout(1.0)
    seen = {}
    while not stop.is_set():
        try:
            data, addr = s.recvfrom(1024)
        except socket.timeout:
            continue
        if data.startswith(DISCOVERY_REQUEST):
            s.sendto(reply, addr)
            if time.monotonic() - seen.get(addr[0], 0) > 30:
                log.info("discovery request from %s", addr[0])
            seen[addr[0]] = time.monotonic()


def main():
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
    p.add_argument("--refresh", type=int,
                   help="refresh rate of the virtual monitor (default: the frame rate); a higher "
                        "rate than --fps gives the capture a fresh frame at every send")
    p.add_argument("--window", type=int, default=3,
                   help="frames sent ahead of the viewer's acknowledgements (default 3)")
    p.add_argument("--codec", choices=["auto", "mjpeg", "h264"], default="auto",
                   help="auto follows the viewer's compression setting (default)")
    p.add_argument("--no-usb", action="store_true", help="do not accept viewers over USB")
    p.add_argument("--no-ios-usb", action="store_true",
                   help="do not connect to iPad/iPhone viewers over USB (usbmuxd)")
    p.add_argument("--full-frames", action="store_true",
                   help="always send whole frames instead of damaged rectangles")
    p.add_argument("--no-discovery", action="store_true", help="do not answer UDP discovery")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()
    if args.refresh is not None and not 1 <= args.refresh <= 360:
        p.error("--refresh must be between 1 and 360")

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")

    if not os.path.exists(SDCAP):
        sys.exit(f"{SDCAP} not found - run 'make' first")
    if not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        sys.exit("HYPRLAND_INSTANCE_SIGNATURE is not set - run this inside a Hyprland session")
    if not os.access("/dev/uinput", os.W_OK):
        sys.exit("/dev/uinput is not writable (add yourself to the 'input' group or a udev rule)")

    stop = threading.Event()
    if not args.no_discovery:
        threading.Thread(target=discovery_loop, args=(args.name, args.port, stop), daemon=True).start()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((args.bind, args.port))
    srv.listen(4)
    log.info("hypr-sidedisplay '%s' listening on %s:%d", args.name, args.bind, args.port)

    sessions = []
    sessions_lock = threading.Lock()

    def start_session(transport):
        sess = Session(transport, args)
        with sessions_lock:
            sessions[:] = [s for s in sessions if not s.closed]
            sessions.append(sess)
        threading.Thread(target=sess.run, daemon=True).start()

    if not args.no_usb:
        try:
            import usb_aoa
            usb_aoa.UsbWatcher(start_session, stop).start()
        except OSError as e:
            log.warning("USB support disabled: %s", e)

    if not args.no_ios_usb:
        import ios_usb
        ios_usb.IosUsbWatcher(start_session, stop).start()

    retune_requested = threading.Event()

    def apply_retune():
        path = os.path.expanduser("~/.cache/hypr-sidedisplay/tune.json")
        try:
            with open(path) as f:
                t = json.load(f)
            if "window" in t:
                args.window = max(1, int(t["window"]))
                log.info("flow-control window set to %d", args.window)
            if t.get("window_only"):
                return
            with sessions_lock:
                live = [s for s in sessions if not s.closed]
            for s in live:
                s.retune(t.get("codec", "mjpeg"), int(t.get("quality", 90)),
                         int(t.get("subsampling", 0)))
        except (OSError, ValueError) as e:
            log.warning("retune failed: %s", e)

    # The handler only sets a flag: running retune here could deadlock on
    # sessions_lock if the signal arrives while the main thread holds it.
    signal.signal(signal.SIGUSR1, lambda *_: retune_requested.set())

    def terminate(*_):
        stop.set()
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, terminate)
    try:
        while True:
            if retune_requested.is_set():
                retune_requested.clear()
                apply_retune()
            r, _, _ = select.select([srv], [], [], 1.0)
            if not r:
                continue
            conn, addr = srv.accept()
            start_session(TcpTransport(conn, addr))
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        for s in sessions:
            if not s.stop.is_set():
                s.send_disconnect()
                s.shutdown_socket()
        time.sleep(0.3)
        for s in sessions:
            s.close()
        srv.close()


if __name__ == "__main__":
    main()
