"""USB transport for the spacedesk viewer: Android Open Accessory (AOA) over libusb.

The viewer's USB mode opens an Android accessory with manufacturer "datronicsoft" and
model "spacedesk" and then speaks the same 128-byte-header SMPL protocol as over TCP.
This module

  * finds Android devices via sysfs,
  * asks before it touches a device it has not been allowed to use (unless told not to),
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
PTP_INTERFACE = (0x06, 0x01, 0x01)
VENDOR_INTERFACE = (0xFF, 0xFF, 0x00)
ADB_INTERFACE = (0xFF, 0x42, 0x01)
ANDROID_INTERFACES = {PTP_INTERFACE, VENDOR_INTERFACE, ADB_INTERFACE}

LIBUSB_ERROR_TIMEOUT = -7
LIBUSB_ERROR_NO_DEVICE = -4
READ_CHUNK = 16384
SYSFS = "/sys/bus/usb/devices"

WRITE_SLICE_MS = 500      # a write notices a shutdown between slices
WRITE_STALL_MS = 5000     # a write that makes no progress for this long fails
FAREWELL_TIMEOUT = 0.5    # seconds for the last message to a device

# Times are in seconds.
RETRY_DELAY = 1.0         # first retry after a failure, doubled every time
MAX_RETRY_DELAY = 30.0
PROMPT_STOP_TIMEOUT = 3.0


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
        with open(path, errors="replace") as f:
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
            interfaces.append({"path": ipath, "num": num, "class": (cls, scls, proto),
                               "name": _read(os.path.join(ipath, "interface"))})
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


def is_candidate(d):
    """Narrower than looks_android: worth asking the user about. Many other devices have a
    vendor class interface, so that one counts only if it calls itself MTP."""
    return any(i["class"] in (PTP_INTERFACE, ADB_INTERFACE)
               or (i["class"] == VENDOR_INTERFACE and i["name"] == "MTP")
               for i in d["interfaces"])


def device_label(d):
    return f"{d['manufacturer']} {d['product']}".strip()


def device_id(d):
    """What a decision about the device is stored under; None without a serial number."""
    return f"{d['vid']:04x}:{d['pid']:04x}:{d['serial']}" if d["serial"] else None


def switch_to_accessory(usb, d, stop):
    """Ask an Android device to re-enumerate as a spacedesk accessory.

    Returns the AOA version, or None if stop was set before the switch."""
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
        if stop.is_set():
            return None
        rc = usb.lib.libusb_control_transfer(h, 0x40, AOA_START, 0, 0, None, 0, 1000)
        if rc < 0:
            raise OSError(f"AOA start failed: {usb.err(rc)}")
        return version
    finally:
        usb.close(fd, h)


class AccessoryTransport:
    """SMPL transport over the accessory's bulk endpoints."""

    trusted = True  # the user let this device be switched (see UsbWatcher): no second prompt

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
        # The handle is only used under one of these two; close() takes both.
        self.send_lock = threading.Lock()
        self.recv_lock = threading.Lock()
        self.rbuf = bytearray()
        self.chunk = ctypes.create_string_buffer(READ_CHUNK)

    def _bulk_out(self, data):
        done = stalled = 0
        view = memoryview(data)
        while done < len(data):
            n = ctypes.c_int(0)
            part = bytes(view[done:])
            rc = self.lib.libusb_bulk_transfer(self.handle, self.ep_out, part, len(part),
                                               ctypes.byref(n), WRITE_SLICE_MS)
            done += n.value
            if rc == 0 or n.value:
                stalled = 0
            else:
                stalled += WRITE_SLICE_MS
            if rc == 0:
                continue
            # After shutdown() a device that does not read is not waited for any longer.
            if rc == LIBUSB_ERROR_TIMEOUT and (done == len(data) or (
                    not self.closed and stalled < WRITE_STALL_MS)):
                continue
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

    def send_last(self, header):
        """Send a farewell, waiting at most FAREWELL_TIMEOUT for a device that does not read."""
        deadline = time.monotonic() + FAREWELL_TIMEOUT
        if not self.send_lock.acquire(timeout=FAREWELL_TIMEOUT):
            raise ConnectionError("USB write busy")
        try:
            if self.closed:
                raise ConnectionError("USB transport closed")
            data = bytes(header)
            left = max(1, int((deadline - time.monotonic()) * 1000))  # 0 would mean no limit
            n = ctypes.c_int(0)
            rc = self.lib.libusb_bulk_transfer(self.handle, self.ep_out, data, len(data),
                                               ctypes.byref(n), left)
            if rc != 0:
                raise ConnectionError(f"USB write: {self.usb.err(rc)}")
        finally:
            self.send_lock.release()

    def recv_exact(self, n):
        while len(self.rbuf) < n:
            got = ctypes.c_int(0)
            with self.recv_lock:
                if self.closed:
                    raise ConnectionError("USB transport closed")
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
        self.closed = True  # transfers in progress end within one timeout
        with self.send_lock, self.recv_lock:
            if self.handle:
                self.lib.libusb_release_interface(self.handle, 0)
                self.usb.close(self.fd, self.handle)
                self.handle = None


class DevicePrompt(threading.Thread):
    """One question about one device, asked beside the scan loop."""

    def __init__(self, ask, device):
        super().__init__(daemon=True)
        self.ask, self.device = ask, device
        self.cancel = threading.Event()
        self.answer = None  # True: use it, False: never, None: not now

    def run(self):
        try:
            self.answer = self.ask(device_label(self.device), self.cancel)
        except Exception as e:  # noqa: BLE001
            log.warning("USB prompt failed: %s", e)


class UsbWatcher(threading.Thread):
    """Polls for Android devices, switches them to accessory mode and starts sessions.

    approval decides which devices may be switched: usb_decision(id) returns True, False or
    None (not decided), ask_usb(label, cancel) asks the user and returns the same, and
    remember_usb(id, allow) stores an answer. With approval=None every Android device is
    switched without asking. A device that already is an accessory is always opened."""

    clock = staticmethod(time.monotonic)

    def __init__(self, on_transport, stop, approval, interval=1.0):
        super().__init__(daemon=True)
        self.usb = LibUsb()
        self.on_transport = on_transport
        self.stop = stop
        self.approval = approval
        self.interval = interval
        self.prompt = None    # the DevicePrompt in progress
        self.active = {}      # sysfs name -> transport
        # The following are keyed by sysfs name and hold the devnum they apply to, which
        # changes whenever a device is plugged in again.
        self.attempted = {}   # non-accessory devices that are done with
        self.allowed = {}     # devices that may be switched during this plug-in
        self.failures = {}    # name -> (devnum, message, delay, time of the next attempt)

    def run(self):
        log.info("watching USB for Android devices")
        try:
            while not self.stop.wait(self.interval):
                try:
                    self.poll()
                except Exception as e:  # noqa: BLE001
                    log.error("USB poll failed: %s", e)
        finally:
            self.close()

    def close(self):
        """Cancel an open prompt and wait until it is gone."""
        if self.prompt:
            self.prompt.cancel.set()
            self.prompt.join(PROMPT_STOP_TIMEOUT)

    def poll(self):
        devices = {d["name"]: d for d in scan_devices()}
        self.finish_prompt(devices)
        for d in devices.values():
            if self.stop.is_set():
                return  # shutting down: nothing new is switched, opened or asked
            if is_accessory(d):
                self.open_accessory(d)
            else:
                self.consider(d)
        for records in (self.attempted, self.allowed, self.failures):
            for name in list(records):
                if name not in devices:
                    del records[name]
        for name in list(self.active):
            if name not in devices:
                self.active.pop(name).shutdown()

    def backing_off(self, d):
        failure = self.failures.get(d["name"])
        return failure is not None and failure[0] == d["dev"] and self.clock() < failure[3]

    def failed(self, d, message):
        """Schedule a retry; log the failure unless it is the same as last time."""
        last = self.failures.get(d["name"])
        said, delay = None, RETRY_DELAY
        if last and last[0] == d["dev"]:
            said, delay = last[1], min(last[2] * 2, MAX_RETRY_DELAY)
        if message != said:
            log.warning("%s", message)
        self.failures[d["name"]] = (d["dev"], message, delay, self.clock() + delay)

    def open_accessory(self, d):
        t = self.active.get(d["name"])
        if (t is not None and not t.closed) or self.backing_off(d):
            return
        try:
            t = AccessoryTransport(self.usb, d)
        except PermissionError:
            self.failed(d, f"no permission for accessory {d['name']} ({d['devnode']}) - "
                           "install udev/70-hypr-sidedisplay.rules")
            return
        except OSError as e:
            self.failed(d, f"cannot open accessory {d['name']}: {e}")
            return
        if self.stop.is_set():
            t.close()
            return
        self.failures.pop(d["name"], None)
        log.info("spacedesk accessory ready on %s", d["name"])
        self.active[d["name"]] = t
        self.on_transport(t)

    def consider(self, d):
        """A device that is not an accessory: leave it, ask about it or switch it."""
        name, dev = d["name"], d["dev"]
        if self.attempted.get(name) == dev or self.backing_off(d):
            return
        if not (looks_android(d) if self.approval is None else is_candidate(d)):
            return
        if self.approval is not None and self.allowed.get(name) != dev:
            if self.prompt and self.prompt.device["name"] == name:
                return
            key = device_id(d)
            decision = self.approval.usb_decision(key) if key else None
            if decision is False:
                self.attempted[name] = dev
                log.info("%s: set to never be used as a display", device_label(d) or name)
                return
            if decision is not True:
                if self.prompt is None:
                    self.start_prompt(d)
                return
        self.switch(d)

    def start_prompt(self, d):
        prompt = DevicePrompt(self.approval.ask_usb, d)
        try:
            prompt.start()
        except (RuntimeError, OSError, MemoryError) as e:
            self.attempted[d["name"]] = d["dev"]
            log.warning("cannot ask about %s: %s", device_label(d) or d["name"], e)
            return
        self.prompt = prompt

    def finish_prompt(self, devices):
        """Cancel the prompt of a device that is gone; act on an answer."""
        prompt = self.prompt
        if prompt is None:
            return
        name, dev = prompt.device["name"], prompt.device["dev"]
        if name not in devices or devices[name]["dev"] != dev:
            prompt.cancel.set()
        if prompt.is_alive():
            return  # one prompt at a time, until this one has cleaned up
        self.prompt = None
        key = device_id(prompt.device)
        if prompt.answer is not None and key:
            self.approval.remember_usb(key, prompt.answer)
        if prompt.cancel.is_set():
            return
        if prompt.answer is True:
            self.allowed[name] = dev
        else:
            self.attempted[name] = dev

    def switch(self, d):
        label = device_label(d) or d["name"]
        if self.stop.is_set():
            return
        try:
            version = switch_to_accessory(self.usb, d, self.stop)
        except PermissionError:
            self.failed(d, f"no permission for {label} ({d['devnode']}) - "
                           "install udev/70-hypr-sidedisplay.rules")
            return
        except OSError as e:
            log.info("%s: %s", label, e)
        else:
            if version is None:
                return
            log.info("switched %s (%04x:%04x) to accessory mode (AOA v%d); "
                     "confirm the spacedesk prompt on the device",
                     label, d["vid"], d["pid"], version)
        self.attempted[d["name"]] = d["dev"]
        self.failures.pop(d["name"], None)
