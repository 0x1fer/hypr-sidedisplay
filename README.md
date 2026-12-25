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
                ── touch / pen / keys ───▶   └─ uinput: virtual touchscreen, pen + keyboard
```

* When the viewer connects, a headless Hyprland output with the device's resolution is
  created; it is removed again when the viewer disconnects.
* **Compression:** H.264 (NVENC, falling back to libx264) when the app is set to H.264 or
  "best", otherwise MJPEG with only the changed rectangles. While the screen is static no
  frames are sent, only keep-alive pings; if the device stops acknowledging frames, full
  frames are sent to probe it. If the device cannot decode H.264 the server switches it to
  MJPEG.
* **USB:** plug the device in, allow it in the notification on the computer (the first time)
  and confirm the "open with spacedesk" prompt on the device.
* Multi-touch is mapped to the virtual output, the device's keyboard works (Unicode text
  goes through `wtype`), and rotating the device rotates the output.
* A pen acts as a graphics tablet, with pressure and a cursor that follows it while it hovers.

The wire format is described in [PROTOCOL.md](PROTOCOL.md).

## Requirements

* Hyprland 0.56 or newer (Lua configuration, `hyprctl eval`)
* `wayland`, `libjpeg-turbo`, `ffmpeg` (libavcodec, libswscale), `libusb`, `python3`
* `libnotify` (`notify-send`) and a notification daemon that supports action buttons, for
  the approval prompts
* optional: `wtype` for Unicode text input, an NVIDIA GPU for NVENC
* write access to `/dev/uinput` (the udev rule below gives it to the logged-in user)

On Arch Linux:

```bash
sudo pacman -S --needed base-devel wayland libjpeg-turbo ffmpeg libusb libnotify python wtype
```

## Install

```bash
git clone https://github.com/0x1fer/hypr-sidedisplay.git
cd hypr-sidedisplay
make
```

Install the udev rule. It gives the logged-in user access to `/dev/uinput` (touch and
pen and keyboard input), to Android devices and to the accessory they turn into:

```bash
sudo install -m644 udev/70-hypr-sidedisplay.rules /etc/udev/rules.d/
sudo modprobe uinput
sudo udevadm control --reload
sudo udevadm trigger --subsystem-match=usb --action=change
sudo udevadm trigger --subsystem-match=misc --sysname-match=uinput --action=change
```

If `/dev/uinput` is still not writable, reboot once. Note that write access to it lets any
program of the logged-in user create input devices.

If a firewall is active, allow UDP and TCP port 28252 (for example `sudo ufw allow 28252`).

## Usage

```bash
./sidedisplay.py
```

Open the spacedesk app on the device: the computer shows up in its server list. If it does
not, add the computer's IP address with "+". For USB, plug the device in and choose "Use as
display" in the notification.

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
--jpeg-parts 4          1 or 4: split large MJPEG frames into 4 parts, which
                        the device decodes in parallel; 1 disables
--no-usb                do not accept devices over USB
--usb-devices ask       ask | all: confirm new USB devices, or switch every Android device
                        (see Security)
--no-discovery          do not answer discovery broadcasts
--approval ask          ask | remember | off: confirm network devices (see Security)
--view-only             show the screen only; ignore touch, pen and keyboard
--pen tablet            tablet | touch: the pen draws with pressure and hover, or acts
                        as a finger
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

### Or as a systemd user service

[contrib/hypr-sidedisplay.service](contrib/hypr-sidedisplay.service) starts the server with
`graphical-session.target` and restarts it if it fails. Use it **instead of** the autostart
line above, not in addition: two copies would compete for the port and the USB devices.

```bash
mkdir -p ~/.config/systemd/user
cp contrib/hypr-sidedisplay.service ~/.config/systemd/user/
# edit ExecStart in the copy: replace /path/to/hypr-sidedisplay with your clone
systemctl --user daemon-reload
systemctl --user enable --now hypr-sidedisplay.service
journalctl --user -u hypr-sidedisplay -f
```

It needs a session that reaches `graphical-session.target` and passes
`HYPRLAND_INSTANCE_SIGNATURE` and `WAYLAND_DISPLAY` to systemd, as a uwsm session does.

## Security

A connected viewer sees the screen and can type on your computer, so a device connecting over
the network has to be allowed in a desktop notification first (needs `notify-send` from
`libnotify` and a running notification daemon). Without an explicit "Allow" within 30 s the
connection is refused, and that address is not asked about again for 60 s. The same pause
applies to an address that twice within 60 s disconnects while its notification is open.

The `--approval` options apply to network devices:

* `--approval ask` (default) asks for every connection.
* `--approval remember` asks once per device and stores its ID in
  `$XDG_STATE_HOME/hypr-sidedisplay/trusted.json` (default `~/.local/state`). A device allowed
  with `--view-only` is asked again before it may send input. The ID is sent **unencrypted**
  and can be copied and faked by anyone who can observe your network. Delete the file to
  forget all devices. The file and its directory are ignored unless they belong to you and
  are not symbolic links.
* `--approval off` lets anyone who can reach the port connect. Use it only on networks you
  fully trust.

Approval does not encrypt anything: screen contents and input, including passwords you type on
the device, cross the network in clear text. `--view-only` rules out input from viewers.

### USB devices

Switching a phone into accessory mode interrupts its file transfer or ADB connection, and
the device then gets the screen and may send input (unless `--view-only`). So a newly
plugged in Android device is asked about first, and the server sends it no USB request
before you answer.

* "Use as display" and "Never for this device" are stored in `usb.json`, next to
  `trusted.json`, under the vendor ID, product ID and serial number. Delete the file to
  forget them. A phone may change its product ID with its USB mode and is then asked about
  again.
* Dismissing the notification, or not answering within 30 s, means "not now": you are asked
  again after unplugging and plugging the device in.
* A device without a serial number is never stored; the answer holds until it is unplugged.
* A device that already is in accessory mode is used without asking.
* These IDs identify, they do not authenticate: hardware built for it can imitate them.
* `--usb-devices all` switches every Android-looking device without asking and ignores the
  stored answers.

### No notification appears?

* Check that a notification daemon is running and that "do not disturb" is off:
  `notify-send -A ok=OK test` should show a notification.
* Approval cannot be given through a notification service that shows no buttons: the
  connection is refused.
* Look at the log (run by hand with `-v`, or see the `journalctl` commands above).
* Then reconnect the app, or unplug the device and plug it in again. A network address that
  was refused is ignored for 60 s.

## Tests

```bash
python3 -m unittest discover -s tests
```

The tests need only Python. hyprctl, notify-send, uinput, the capture helper, libusb and
sysfs are replaced by fakes, and network tests use the loopback interface, so they say nothing
about behaviour with a real compositor or device.

## Limitations

* The app's encrypted (password) mode is not supported; the server announces itself as
  unencrypted.
* No audio.
* The pen has pressure and hover, but no tilt, buttons or eraser: the app does not send them.
* Being a tablet pen, it no longer scrolls when dragged. Hyprland passes its contact only to
  applications with tablet support; in others (e.g. foot) the pen only moves the cursor, so
  click with a finger. `--pen touch` makes the pen a finger again.
* Hyprland only: outputs are created with `hyprctl` and captured with wlr-screencopy.

## License

MIT, see [LICENSE](LICENSE). `protocols/wlr-screencopy-unstable-v1.xml` is from
[wlr-protocols](https://gitlab.freedesktop.org/wlroots/wlr-protocols) under its own MIT
license.
