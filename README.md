# hypr-sidedisplay

Use an Android tablet or phone, or an iPad or iPhone, as an extra monitor for a **Hyprland**
desktop, over Wi-Fi or USB, with the free **spacedesk** viewer app from Google Play or the App
Store. Nothing has to be changed or installed on the device besides that app.

> **Not affiliated with datronicsoft.** spacedesk is a product of datronicsoft. This is an
> independent, from-scratch Linux server that interoperates with their viewer apps. It
> contains no code from spacedesk.

## How it works

```
Android viewer  ── UDP 28252 discovery ──▶  sidedisplay.py
                ── TCP 28252 ────────────▶   ├─ hyprctl: headless output SIDEDISPLAY-n
                ══ USB (AOA) ════════════▶   ├─ sdcap: wlr-screencopy → JPEG / H.264
                ◀─ MJPEG / H.264 frames ──   ├─ usb_aoa.py: Android Open Accessory (libusb)
                ── touch / keyboard ─────▶   └─ uinput: virtual touchscreen + keyboard
iOS viewer      ◀═ USB (usbmuxd) ════════    ios_usb.py: connects to the viewer, port 2345
```

* When the viewer connects, a headless Hyprland output with the device's resolution is
  created; it is removed again when the viewer disconnects.
* **Compression:** H.264 (NVENC, falling back to libx264) when the app is set to H.264 or
  "best", otherwise MJPEG with only the changed rectangles. Nothing is sent while the screen
  is static. If the device cannot decode H.264 the server switches it to MJPEG.
* **USB:** plug the device in and confirm the "open with spacedesk" prompt on it. iPads and
  iPhones are reached through `usbmuxd` (see [iPad and iPhone over USB](#ipad-and-iphone-over-usb)).
* **Capture:** a capture thread copies each frame into a GPU buffer (linux-dmabuf) and reads
  it back with EGL/GLES while the next frame is already requested, falling back to shared
  memory when dmabuf is not available. Encoding runs in parallel with capture.
* Multi-touch is mapped to the virtual output, the device's keyboard works (Unicode text
  goes through `wtype`), and rotating the device rotates the output.

The wire format is described in [PROTOCOL.md](PROTOCOL.md).

## Requirements

* Hyprland 0.56 or newer (Lua configuration, `hyprctl eval`)
* `wayland`, `libjpeg-turbo`, `ffmpeg` (libavcodec, libswscale), `libusb`, `mesa`/`libglvnd`
  (EGL, GLESv2, GBM), `libdrm`, `python3`
* optional: `wtype` for Unicode text input, an NVIDIA GPU for NVENC, `usbmuxd` for iPads and
  iPhones
* write access to `/dev/uinput`

On Arch Linux:

```bash
sudo pacman -S --needed base-devel wayland wayland-protocols libjpeg-turbo ffmpeg libusb \
    libglvnd mesa libdrm python wtype usbmuxd
```

## Install

```bash
git clone https://github.com/0x1fer/hypr-sidedisplay.git
cd hypr-sidedisplay
make
```

For USB connections, install the udev rule (it gives the logged-in user access to Android
devices and to the accessory they turn into):

```bash
sudo install -m644 udev/70-hypr-sidedisplay.rules /etc/udev/rules.d/
sudo udevadm control --reload && sudo udevadm trigger --subsystem-match=usb --action=change
```

If a firewall is active, allow UDP and TCP port 28252 (for example `sudo ufw allow 28252`).

## Usage

```bash
./sidedisplay.py
```

Open the spacedesk app on the device: the computer shows up in its server list. If it does
not, add the computer's IP address with "+". For USB, just plug the device in.

Options:

```
--position auto-right   position of the virtual output (auto-left, 4480x0, ...)
--scale 1.5             scale of the virtual output, for high-DPI devices
--quality 80            JPEG/H.264 quality (default: the app's setting)
--fps 30                frame rate limit
--subsampling 0         JPEG chroma subsampling: 0 = 4:4:4 (sharp text), 2 = 4:2:0
--codec auto            auto | mjpeg | h264 (auto follows the app's setting)
--window 3              frames sent ahead of the device's acknowledgements
                        (try 4-5 on high-latency Wi-Fi)
--full-frames           always send whole frames (MJPEG)
--refresh 120           refresh rate of the virtual output (default: the frame rate);
                        a higher rate than --fps gives the capture a fresh frame at
                        every send, which smooths the stream (see below)
--no-usb                do not accept Android devices over USB
--no-ios-usb            do not connect to iPads/iPhones over USB
--no-discovery          do not answer discovery broadcasts
--port 28252            TCP port (the app expects 28252; useful for testing)
-v                      verbose log, with fps / size / latency statistics every 5 s
```

`SDCAP_DEBUG=1` prints capture and encode times for every frame; `SDCAP_ENCODER=libx264`
forces a specific H.264 encoder. Further environment variables of the capture helper:

```
SDCAP_QP=12           H.264 quantizer (default: derived from the quality, 15-40)
SDCAP_MAXRATE=40      H.264 bitrate cap in Mbit/s: constant quality up to that rate,
                      so heavy motion lowers quality instead of the frame rate
SDCAP_PRESET=p1       NVENC preset (default p1, lowest latency)
SDCAP_THREADS=4       JPEG encoder threads; each thread sends its own band of the frame
SDCAP_DMABUF=0        capture through shared memory only
SDCAP_DRM_NODE=/dev/dri/renderD128   render node for dmabuf capture (default: the
                      compositor's main device)
```

Codec and quality can be changed on a running server without a reconnect: write
`{"codec": "h264", "quality": 100, "subsampling": 2}` (or `{"window": 2, "window_only": true}`)
to `~/.cache/hypr-sidedisplay/tune.json` and send `SIGUSR1` to `sidedisplay.py`.

### iPad and iPhone over USB

The spacedesk iOS viewer has a USB mode: it listens on port 2345 of the device, and the
server connects to it through `usbmuxd`. After that, the stream is the same as over the
network.

```bash
sudo pacman -S --needed usbmuxd     # started by udev when an Apple device is plugged in
```

Plug the device in, unlock it and accept "Trust this computer". Open spacedesk on it and
choose USB. The server polls `usbmuxd` every second and connects on its own. No firewall
rule is needed, and for a USB-only setup the network side can stay closed:

```bash
SDCAP_QP=12 SDCAP_MAXRATE=40 SDCAP_THREADS=1 ./sidedisplay.py --bind 127.0.0.1 \
    --no-discovery --no-usb --scale 2 --fps 60 --refresh 120 --window 2 --codec h264 --quality 100
```

Settings measured on an iPad Air (M3) over a USB 2.0 cable, with an RTX 4060 laptop:

* **Use H.264.** The iOS viewer handles about 40 MJPEG frames/s for a whole frame and drops to
  about 8 frames/s when a frame is split into several JPEG parts (`SDCAP_THREADS` > 1). With
  H.264 it decodes 60 frames/s with an acknowledgement round trip of about 12 ms.
* **`SDCAP_QP=12 SDCAP_MAXRATE=40`:** the link through `usbmuxd` tops out around 118 Mbit/s, and
  larger frames raise the viewer's latency; QP 12 with a 40 Mbit/s cap kept 60 fps.
* **`--refresh 120`:** Hyprland renders headless outputs with timer jitter (12-28 ms between
  frames at 60 Hz). At 120 Hz every send finds a fresh frame: 59.5 fps with steady frame
  intervals, compared with about 53 fps at 60 Hz.
* **dmabuf capture** reads a 2360x1640 frame in about 3 ms. Through shared memory Hyprland
  spends about 12 ms per frame, which limited the stream to about 50 frames/s.

The iOS viewer stops listening when the server closes the connection (for example after a
restart): tap connect in the app again.

### Run as a systemd user service

```ini
# ~/.config/systemd/user/hypr-sidedisplay.service
[Unit]
Description=hypr-sidedisplay
After=graphical-session.target
PartOf=graphical-session.target

[Service]
Environment=SDCAP_QP=12 SDCAP_MAXRATE=40 SDCAP_THREADS=1
ExecStart=/usr/bin/python3 /path/to/hypr-sidedisplay/sidedisplay.py --bind 127.0.0.1 --no-discovery --no-usb --scale 2 --fps 60 --refresh 120 --window 2 --codec h264 --quality 100
Restart=on-failure
RestartSec=3

[Install]
WantedBy=graphical-session.target
```

```bash
systemctl --user daemon-reload && systemctl --user enable --now hypr-sidedisplay
```

### Start with Hyprland

In `~/.config/hypr/autostart.lua` (replace the path with your clone):

```lua
o.exec_on_start("uwsm-app -t service -- /path/to/hypr-sidedisplay/sidedisplay.py")
```

Logs: `journalctl --user -t sidedisplay.py -f`. To stop it, for example to run it by hand
with `-v`:

```bash
systemctl --user stop 'app-Hyprland-sidedisplay.py@*'
```

## Limitations

* The app's encrypted (password) mode is not supported; the server announces itself as
  unencrypted.
* No audio, and no pen pressure or hover (the pen acts as a finger).
* Hyprland only: outputs are created with `hyprctl` and captured with wlr-screencopy.
* The iOS viewer has been tested over USB only. The dmabuf capture path has been tested on
  NVIDIA only; other drivers fall back to shared memory if anything in it fails.

## License

MIT, see [LICENSE](LICENSE). `protocols/wlr-screencopy-unstable-v1.xml` is from
[wlr-protocols](https://gitlab.freedesktop.org/wlroots/wlr-protocols) under its own MIT
license.
