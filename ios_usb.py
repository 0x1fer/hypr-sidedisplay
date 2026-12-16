"""iPad / iPhone viewers over USB, through usbmuxd.

The spacedesk iOS viewer, in USB mode, listens on a TCP port on the device
(2345) and sends IDENTIFICATION as soon as the host connects; after that the
stream is the same as over the network. usbmuxd tunnels the connection.
"""

import logging
import plistlib
import shutil
import socket
import struct
import subprocess
import threading

log = logging.getLogger("sidedisplay")

MUXD_SOCKET = "/var/run/usbmuxd"
VIEWER_PORT = 2345
_BASE = {"ClientVersionString": "hypr-sidedisplay", "ProgName": "hypr-sidedisplay"}


def _recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("usbmuxd closed the connection")
        buf += chunk
    return buf


def _request(sock, msg):
    body = plistlib.dumps({**_BASE, **msg})
    sock.sendall(struct.pack("<IIII", 16 + len(body), 1, 8, 1) + body)
    length = struct.unpack("<I", _recv_exact(sock, 16)[:4])[0]
    return plistlib.loads(_recv_exact(sock, length - 16))


def usb_devices():
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(3)
        s.connect(MUXD_SOCKET)
        devices = _request(s, {"MessageType": "ListDevices"}).get("DeviceList", [])
    return [(d["DeviceID"], d["Properties"].get("SerialNumber", "?")) for d in devices
            if d["Properties"].get("ConnectionType") == "USB"]


def connect(device_id, port):
    s = socket.socket(socket.AF_UNIX)
    try:
        s.settimeout(3)
        s.connect(MUXD_SOCKET)
        r = _request(s, {"MessageType": "Connect", "DeviceID": device_id,
                         "PortNumber": socket.htons(port)})
        if r.get("Number") != 0:
            s.close()
            return None
        s.settimeout(None)
        return s
    except (OSError, ConnectionError):
        s.close()
        return None


class MuxTransport:
    def __init__(self, sock, serial):
        self.sock = sock
        self.peer = f"usb:{serial[:12]}"
        self.closed = False

    def send(self, header, payload=b""):
        self.sock.sendall(bytes(header) + payload)

    def recv_exact(self, n):
        buf = bytearray(n)
        view = memoryview(buf)
        got = 0
        while got < n:
            r = self.sock.recv_into(view[got:], n - got)
            if r == 0:
                raise ConnectionError("peer closed connection")
            got += r
        return bytes(buf)

    def shutdown(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def close(self):
        self.closed = True
        self.sock.close()


def notify(text):
    if shutil.which("notify-send"):
        subprocess.Popen(["notify-send", "-a", "iPad", "-i", "tablet", "-t", "3000",
                          "iPad", text], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class IosUsbWatcher(threading.Thread):
    """Polls usbmuxd and opens a session for every attached viewer."""

    def __init__(self, start_session, stop, port=VIEWER_PORT, interval=1.0):
        super().__init__(daemon=True)
        self.start_session, self.stop = start_session, stop
        self.port, self.interval = port, interval
        self.active = {}  # device id -> transport
        self.warned = False

    def run(self):
        log.info("iOS USB: waiting for viewers via usbmuxd (port %d)", self.port)
        while not self.stop.wait(self.interval):
            try:
                devices = usb_devices()
                self.warned = False
            except (OSError, ConnectionError) as e:
                if not self.warned:
                    log.info("iOS USB: usbmuxd not running (%s); no iPad attached?", e)
                    self.warned = True
                devices = []
            for dev_id, serial in devices:
                t = self.active.get(dev_id)
                if t and not t.closed:
                    continue
                if t:
                    del self.active[dev_id]
                    notify("Display disconnected")
                sock = connect(dev_id, self.port)
                if sock is None:
                    continue
                t = MuxTransport(sock, serial)
                self.active[dev_id] = t
                self.start_session(t)
                notify("Connected as a display")
            present = {d for d, _ in devices}
            for dev_id in [d for d in self.active if d not in present]:
                del self.active[dev_id]
                notify("Display disconnected")
