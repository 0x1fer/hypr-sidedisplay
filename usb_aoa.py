"""USB transport for the spacedesk viewer: Android Open Accessory (AOA) over libusb.

The viewer's USB mode opens an Android accessory with manufacturer "datronicsoft" and
model "spacedesk" and then speaks the same 128-byte-header SMPL protocol as over TCP.
This module

  * finds Android devices via sysfs,
  * switches them into accessory mode with the identification the viewer expects,
  * opens the re-enumerated accessory (18d1:2d00..2d05) and exposes its bulk endpoints
    with the same send()/recv_exact() interface as the TCP transport.

libusb-1.0 is used through ctypes; device nodes are opened directly and wrapped with
libusb_wrap_sys_device, so access is governed by the udev rule in udev/.
"""

import ctypes
import ctypes.util
import logging
import os
import threading
import time

log = logging.getLogger("sidedisplay.usb")

GOOGLE_VID = 0x18D1
ACCESSORY_PIDS = range(0x2D00, 0x2D06)

AOA_GET_PROTOCOL = 51
AOA_SEND_STRING = 52
AOA_START = 53
# AOA identification: manufacturer, model, description, version, URI, serial.
# The viewer's accessory filter matches manufacturer and model.
ACCESSORY_STRINGS = (
    "datronicsoft",
    "spacedesk",
    "USB (spacedesk)",
    "1.0",
    "https://play.google.com/store/apps/details?id=ph.spacedesk.beta",
    "1234",
)

# Interfaces that mark a USB device as an Android phone/tablet worth probing:
# MTP/PTP (06/01/01), MTP vendor class (ff/ff/00), ADB (ff/42/01).
ANDROID_INTERFACES = {(0x06, 0x01, 0x01), (0xFF, 0xFF, 0x00), (0xFF, 0x42, 0x01)}

LIBUSB_ERROR_TIMEOUT = -7
LIBUSB_ERROR_NO_DEVICE = -4
READ_CHUNK = 16384
SYSFS = "/sys/bus/usb/devices"


class LibUsb:
    def __init__(self):
        name = ctypes.util.find_library("usb-1.0") or "libusb-1.0.so.0"
        lib = ctypes.CDLL(name)
        vp, i, u8, u16, ui = (ctypes.c_void_p, ctypes.c_int, ctypes.c_uint8, ctypes.c_uint16,
                              ctypes.c_uint)
        lib.libusb_init.argtypes = [ctypes.POINTER(vp)]
        lib.libusb_set_option.argtypes = [vp, i]
        lib.libusb_wrap_sys_device.argtypes = [vp, ctypes.c_ssize_t, ctypes.POINTER(vp)]
        lib.libusb_close.argtypes = [vp]
        lib.libusb_close.restype = None
        lib.libusb_control_transfer.argtypes = [vp, u8, u8, u16, u16, ctypes.c_char_p, u16, ui]
        lib.libusb_claim_interface.argtypes = [vp, i]
        lib.libusb_release_interface.argtypes = [vp, i]
        lib.libusb_bulk_transfer.argtypes = [vp, ctypes.c_ubyte, ctypes.c_char_p, i,
                                             ctypes.POINTER(i), ui]
        lib.libusb_error_name.argtypes = [i]
        lib.libusb_error_name.restype = ctypes.c_char_p
        self.lib = lib
        self.ctx = vp()
        # Never enumerate devices ourselves: we only wrap nodes we opened.
        LIBUSB_OPTION_NO_DEVICE_DISCOVERY = 2
        lib.libusb_set_option(None, LIBUSB_OPTION_NO_DEVICE_DISCOVERY)
        if lib.libusb_init(ctypes.byref(self.ctx)) != 0:
            raise OSError("libusb_init failed")

    def err(self, code):
        return self.lib.libusb_error_name(code).decode()

    def open(self, devnode):
        """Open /dev/bus/usb/BBB/DDD; returns (fd, handle)."""
        fd = os.open(devnode, os.O_RDWR)
        handle = ctypes.c_void_p()
        rc = self.lib.libusb_wrap_sys_device(self.ctx, fd, ctypes.byref(handle))
        if rc != 0:
            os.close(fd)
            raise OSError(f"libusb_wrap_sys_device: {self.err(rc)}")
        return fd, handle

    def close(self, fd, handle):
        self.lib.libusb_close(handle)
        os.close(fd)


def _read(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def scan_devices():
    """Yields dicts describing USB devices from sysfs."""
    try:
        names = os.listdir(SYSFS)
    except OSError:
        return
    for name in names:
        path = os.path.join(SYSFS, name)
        if ":" in name or not os.path.exists(os.path.join(path, "devnum")):
            continue
        try:
            vid = int(_read(os.path.join(path, "idVendor"), "0"), 16)
            pid = int(_read(os.path.join(path, "idProduct"), "0"), 16)
            bus = int(_read(os.path.join(path, "busnum"), "0"))
            dev = int(_read(os.path.join(path, "devnum"), "0"))
        except ValueError:
            continue
        interfaces = []
        for sub in os.listdir(path):
            ipath = os.path.join(path, sub)
            if not sub.startswith(name + ":"):
                continue
            try:
                cls = int(_read(os.path.join(ipath, "bInterfaceClass"), "0"), 16)
                scls = int(_read(os.path.join(ipath, "bInterfaceSubClass"), "0"), 16)
                proto = int(_read(os.path.join(ipath, "bInterfaceProtocol"), "0"), 16)
                num = int(_read(os.path.join(ipath, "bInterfaceNumber"), "0"), 16)
            except ValueError:
                continue
            interfaces.append({"path": ipath, "num": num, "class": (cls, scls, proto)})
        yield {
            "name": name, "path": path, "vid": vid, "pid": pid, "bus": bus, "dev": dev,
            "devnode": f"/dev/bus/usb/{bus:03d}/{dev:03d}",
            "product": _read(os.path.join(path, "product")),
            "manufacturer": _read(os.path.join(path, "manufacturer")),
            "serial": _read(os.path.join(path, "serial")),
            "interfaces": interfaces,
        }


def is_accessory(d):
    return d["vid"] == GOOGLE_VID and d["pid"] in ACCESSORY_PIDS


def looks_android(d):
    return any(i["class"] in ANDROID_INTERFACES for i in d["interfaces"])


def switch_to_accessory(usb, d):
    """Ask an Android device to re-enumerate as a spacedesk accessory."""
    fd, h = usb.open(d["devnode"])
    try:
        buf = ctypes.create_string_buffer(2)
        rc = usb.lib.libusb_control_transfer(h, 0xC0, AOA_GET_PROTOCOL, 0, 0, buf, 2, 1000)
        if rc != 2:
            raise OSError(f"AOA protocol query failed ({usb.err(rc) if rc < 0 else rc})")
        version = int.from_bytes(buf.raw, "little")
        if version < 1:
            raise OSError("device does not support Android Open Accessory")
        for index, text in enumerate(ACCESSORY_STRINGS):
            data = text.encode() + b"\0"
            rc = usb.lib.libusb_control_transfer(h, 0x40, AOA_SEND_STRING, 0, index, data,
                                                 len(data), 1000)
            if rc < 0:
                raise OSError(f"AOA string {index} failed: {usb.err(rc)}")
        rc = usb.lib.libusb_control_transfer(h, 0x40, AOA_START, 0, 0, None, 0, 1000)
        if rc < 0:
            raise OSError(f"AOA start failed: {usb.err(rc)}")
        return version
    finally:
        usb.close(fd, h)


class AccessoryTransport:
    """SMPL transport over the accessory's bulk endpoints."""

    def __init__(self, usb, d):
        self.usb, self.lib = usb, usb.lib
        self.peer = f"USB {d['manufacturer']} {d['product']}".strip() + f" ({d['name']})"
        iface = next((i for i in d["interfaces"] if i["num"] == 0), None)
        if iface is None:
            raise OSError("accessory has no interface 0")
        self.ep_in = self.ep_out = None
        for ep in os.listdir(iface["path"]):
            if not ep.startswith("ep_"):
                continue
            epath = os.path.join(iface["path"], ep)
            if _read(os.path.join(epath, "type")) != "Bulk":
                continue
            addr = int(ep[3:], 16)
            if _read(os.path.join(epath, "direction")) == "in":
                self.ep_in = addr
            else:
                self.ep_out = addr
        if self.ep_in is None or self.ep_out is None:
            raise OSError("accessory bulk endpoints not found")
        self.fd, self.handle = usb.open(d["devnode"])
        rc = self.lib.libusb_claim_interface(self.handle, 0)
        if rc != 0:
            usb.close(self.fd, self.handle)
            raise OSError(f"claim interface: {usb.err(rc)}")
        self.closed = False
        self.send_lock = threading.Lock()
        self.rbuf = bytearray()
        self.chunk = ctypes.create_string_buffer(READ_CHUNK)

    def _bulk_out(self, data):
        done = 0
        view = memoryview(data)
        while done < len(data):
            n = ctypes.c_int(0)
            part = bytes(view[done:])
            rc = self.lib.libusb_bulk_transfer(self.handle, self.ep_out, part, len(part),
                                               ctypes.byref(n), 5000)
            done += n.value
            if rc != 0 and not (rc == LIBUSB_ERROR_TIMEOUT and n.value):
                raise ConnectionError(f"USB write: {self.usb.err(rc)}")

    def send(self, header, payload=b""):
        # The viewer reads the 128-byte header with its own read() call; Android's
        # accessory driver may drop bytes that arrive in the same transfer, so header
        # and payload always go out as separate transfers.
        with self.send_lock:
            if self.closed:
                raise ConnectionError("USB transport closed")
            self._bulk_out(bytes(header))
            if payload:
                self._bulk_out(payload)

    def recv_exact(self, n):
        while len(self.rbuf) < n:
            if self.closed:
                raise ConnectionError("USB transport closed")
            got = ctypes.c_int(0)
            rc = self.lib.libusb_bulk_transfer(self.handle, self.ep_in | 0x80, self.chunk,
                                               READ_CHUNK, ctypes.byref(got), 500)
            if got.value:
                self.rbuf += self.chunk.raw[:got.value]
            if rc == LIBUSB_ERROR_TIMEOUT:
                continue
            if rc != 0:
                raise ConnectionError(f"USB read: {self.usb.err(rc)}")
        data = bytes(self.rbuf[:n])
        del self.rbuf[:n]
        return data

    def shutdown(self):
        self.closed = True

    def close(self):
        self.closed = True
        with self.send_lock:
            if self.handle:
                self.lib.libusb_release_interface(self.handle, 0)
                self.usb.close(self.fd, self.handle)
                self.handle = None


class UsbWatcher(threading.Thread):
    """Polls for Android devices, switches them to accessory mode and starts sessions."""

    def __init__(self, on_transport, stop, interval=1.0):
        super().__init__(daemon=True)
        self.usb = LibUsb()
        self.on_transport = on_transport
        self.stop = stop
        self.interval = interval
        self.active = {}      # sysfs name -> transport
        self.attempted = {}   # sysfs name of a non-accessory device -> devnum when tried

    def run(self):
        log.info("watching USB for Android devices")
        while not self.stop.wait(self.interval):
            try:
                self.poll()
            except Exception as e:  # noqa: BLE001
                log.error("USB poll failed: %s", e)

    def poll(self):
        present = set()
        for d in scan_devices():
            present.add(d["name"])
            if is_accessory(d):
                t = self.active.get(d["name"])
                if t is not None and not t.closed:
                    continue
                try:
                    t = AccessoryTransport(self.usb, d)
                except OSError as e:
                    log.warning("cannot open accessory %s: %s", d["name"], e)
                    continue
                log.info("spacedesk accessory ready on %s", d["name"])
                self.active[d["name"]] = t
                self.on_transport(t)
            elif looks_android(d) and self.attempted.get(d["name"]) != d["dev"]:
                self.attempted[d["name"]] = d["dev"]
                label = f"{d['manufacturer']} {d['product']}".strip() or d["name"]
                try:
                    version = switch_to_accessory(self.usb, d)
                    log.info("switched %s (%04x:%04x) to accessory mode (AOA v%d); "
                             "confirm the spacedesk prompt on the device",
                             label, d["vid"], d["pid"], version)
                except PermissionError:
                    log.warning("no permission for %s (%s) - install udev/70-hypr-sidedisplay.rules",
                                label, d["devnode"])
                except OSError as e:
                    log.info("%s: %s", label, e)
        for name in list(self.attempted):
            if name not in present:
                del self.attempted[name]
        for name in list(self.active):
            if name not in present:
                self.active.pop(name).shutdown()
