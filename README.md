# hypr-sidedisplay

Use an Android tablet or phone as an extra monitor for a **Hyprland** desktop, over Wi-Fi
or USB, with the free **spacedesk** viewer app from Google Play. Nothing has to be changed or
installed on the Android side besides that app.

> **Not affiliated with datronicsoft.** spacedesk is a product of datronicsoft. This is an
> independent, from-scratch Linux server that interoperates with their Android viewer. It
> contains no code from spacedesk.

## How it works

```
Android viewer  ── UDP 28252 discovery ──▶  sidedisplay.py
                ── TCP 28252 ────────────▶   ├─ hyprctl: headless output SIDEDISPLAY-n
                ══ USB (AOA) ════════════▶   ├─ sdcap: wlr-screencopy → JPEG / H.264
                ◀─ MJPEG / H.264 frames ──   ├─ usb_aoa.py: Android Open Accessory (libusb)
                ── touch / keyboard ─────▶   └─ uinput: virtual touchscreen + keyboard
```

* When the viewer connects, a headless Hyprland output with the device's resolution is
  created; it is removed again when the viewer disconnects.
* **Compression:** H.264 (NVENC, falling back to libx264) when the app is set to H.264 or
  "best", otherwise MJPEG with only the changed rectangles. Nothing is sent while the screen
  is static. If the device cannot decode H.264 the server switches it to MJPEG.
* **USB:** plug the device in and confirm the "open with spacedesk" prompt on it.
* Multi-touch is mapped to the virtual output, the device's keyboard works (Unicode text
  goes through `wtype`), and rotating the device rotates the output.

The wire format is described in [PROTOCOL.md](PROTOCOL.md).

## Requirements

* Hyprland 0.56 or newer (Lua configuration, `hyprctl eval`)
* `wayland`, `libjpeg-turbo`, `ffmpeg` (libavcodec, libswscale), `libusb`, `python3`
* optional: `wtype` for Unicode text input, an NVIDIA GPU for NVENC
* write access to `/dev/uinput`

On Arch Linux:

```bash
sudo pacman -S --needed base-devel wayland libjpeg-turbo ffmpeg libusb python wtype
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
--no-usb                do not accept devices over USB
--no-discovery          do not answer discovery broadcasts
--port 28252            TCP port (the app expects 28252; useful for testing)
-v                      verbose log, with fps / size / latency statistics every 5 s
```

`SDCAP_DEBUG=1` prints capture and encode times for every frame; `SDCAP_ENCODER=libx264`
forces a specific H.264 encoder.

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

## License

MIT, see [LICENSE](LICENSE). `protocols/wlr-screencopy-unstable-v1.xml` is from
[wlr-protocols](https://gitlab.freedesktop.org/wlroots/wlr-protocols) under its own MIT
license.
