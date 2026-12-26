# hypr-sidedisplay

Use an Android tablet or phone as an extra monitor for a **Hyprland** desktop, over Wi-Fi
or USB, with the free **spacedesk** viewer app from Google Play. Nothing has to be changed or
installed on the Android side besides that app.

> **Not affiliated with datronicsoft.** spacedesk is a product of datronicsoft. This is an
> independent, from-scratch Linux server that interoperates with their Android viewer. It
> contains no code from spacedesk.

The [`android`](android/README.md) folder holds our own small Android client. It is an alternative
to the spacedesk app that connects straight to an address, also over Tailscale, and adds sound
over USB, an on-screen keyboard, and the pen's tilt, eraser and buttons. Build it from source.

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
* **Slow links:** over Wi-Fi or Tailscale, H.264 frames get smaller while the link is
  congested, so motion stays fluid, and a picture that stops moving sharpens again
  (`--bitrate off` keeps the quality constant). USB connections are never limited.
* **USB:** plug the device in, allow it in the notification on the computer (the first time)
  and confirm the "open with spacedesk" prompt on the device.
* Multi-touch is mapped to the virtual output, the device's keyboard works (Unicode text
  goes through `wtype`), and rotating the device rotates the output.
* A pen acts as a graphics tablet, with pressure and a cursor that follows it while it hovers.
* Over Wi-Fi or Tailscale the device can also play the computer's [audio](#audio).
* A client with the [hypr-sidedisplay extension](PROTOCOL.md#7-hypr-sidedisplay-extension)
  also gets pen tilt, eraser and side buttons, and audio over USB.

The wire format is described in [PROTOCOL.md](PROTOCOL.md).

## Requirements

* Hyprland 0.56 or newer (Lua configuration, `hyprctl eval`)
* `wayland`, `libjpeg-turbo`, `ffmpeg` (libavcodec, libswscale), `libusb`, `python3`
* `libnotify` (`notify-send`) and a notification daemon that supports action buttons, for
  the approval prompts
* optional: `wtype` for Unicode text input, an NVIDIA GPU for NVENC
* optional, for audio: PipeWire with `pw-record`, and `pactl` (`libpulse`) with
  `pipewire-pulse` unless you use `--audio mirror`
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

### Arch package

[contrib/aur/PKGBUILD](contrib/aur/PKGBUILD) builds `hypr-sidedisplay-git` from the GitHub
repository (not from your local changes):

```bash
cd contrib/aur
makepkg -si
```

It installs the udev rule, the user service and the `hypr-sidedisplay` command, which
replaces `./sidedisplay.py` in the examples below. Skip the manual udev steps; unplug and
replug the device and log in again instead.

### From the clone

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
--config PATH           configuration file (see below)
--position auto-right   position of the virtual output (auto-left, 4480x0, ...)
--scale 1.5             scale of the virtual output, for high-DPI devices
--no-remember-layout    do not restore a device's last position and scale
--quality 80            JPEG/H.264 quality (default: the app's setting)
--fps 30                frame rate limit
--subsampling 0         JPEG chroma subsampling: 0 = 4:4:4 (sharp text), 2 = 4:2:0
--codec auto            auto | mjpeg | h264 (auto follows the app's setting)
--bitrate auto          auto | off: smaller H.264 frames on a congested network link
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
--tailscale ask         ask | off: recognise Tailscale devices (see below)
--view-only             show the screen only; ignore touch, pen and keyboard
--audio sink            sink | mirror | off: what a device that asks for audio gets (see
                        Audio)
--pen tablet            tablet | touch: the pen draws with pressure and hover, or acts
                        as a finger
--port 28252            TCP port (the app expects 28252; useful for testing)
-v                      verbose log, with fps / size / latency statistics every 5 s
```

`SDCAP_DEBUG=1` prints capture and encode times for every frame; `SDCAP_ENCODER=libx264`
forces a specific H.264 encoder.

### Configuration file

`~/.config/hypr-sidedisplay/config.toml` (or under `$XDG_CONFIG_HOME`; `--config PATH` picks
another file) holds the same settings under the long option names, and
`[device."MODEL"]` sections for single tablet models. See
[contrib/config.toml.example](contrib/config.toml.example). The command line wins over a
device section, which wins over the top level. A device section may set only `position`,
`scale`, `quality`, `subsampling`, `fps`, `window`, `codec`, `bitrate`, `jpeg-parts`,
`full-frames`, `pen`, `audio` and `view-only` (which it can turn on, not off). A `[tailscale]` section has
[its own settings](#settings-for-the-remote-link). The file is read once at startup;
an unknown key or a bad value stops the server with a message. Needs Python 3.11 or newer.

### Connect from another network with Tailscale

[Tailscale](https://tailscale.com) connects your devices over WireGuard, so the tablet can
reach the computer from anywhere. The server needs the `tailscale` command and the
`tailscale0` interface (the default setup, not userspace networking).

1. Turn Tailscale on, on the computer and on the Android device, in the same tailnet.
2. In the spacedesk app, add the computer's Tailscale address (`100.x.y.z`, shown by
   `tailscale ip -4`) with "+". Discovery does not work over Tailscale: type the address.
3. **Connect for the first time while you are at the computer**, check the device and account
   name in the notification and choose **Always allow**. Later connections of that device
   get in without a question; a notification on the computer tells you about each one.

Screen, input, keystrokes and audio are encrypted by WireGuard between the two
devices. The computer must be switched on, awake and logged in to Hyprland.

A connection counts as Tailscale only if its address is in `100.64.0.0/10`, it arrived on
`tailscale0` and `tailscale whois` confirms the node. Otherwise it is treated like any other
network connection. "Always allow" is stored under the node's stable ID in `tailscale.json`,
next to `trusted.json`; if given with view-only, it is not enough for input. A plain "Allow"
is for one connection, also with `--approval remember`. For any address in `100.64.0.0/10`,
verified or not, the ID the app sends lets nobody in and is not saved as a permission: such a
connection that is not let in as a saved node is asked about every time. (The ID still keys the
[remembered position](#remembered-position) in `layouts.json` and pairs audio with its screen.)
The notification's title says whether the device is verified; the name under "Calls itself" is
whatever the app claims. `--tailscale off` (or `tailscale = "off"` at the top of the
configuration file, instead of a `[tailscale]` section) turns verification off and ignores the
saved permissions; the rule about the app's ID in that range stays.

```bash
./sidedisplay.py status                   # also lists the saved Tailscale devices
./sidedisplay.py forget-tailscale pixel   # a name or stable ID, or: all
```

`forget-tailscale` removes the permission and disconnects the device. Connections still being
verified are ended too (`all`: at once; a name or ID: if they turn out to be that device). An
"Always allow" answered to a notification that was opened before is not saved. Without the
control socket, only the file is changed, and the command says whether a running server's
sessions stayed open.

#### Settings for the remote link

A `[tailscale]` section may set `codec`, `bitrate`, `fps`, `quality`, `subsampling`,
`window`, `scale`, `jpeg-parts`, `full-frames`, `audio` and `view-only` (on, not off). It
applies to verified Tailscale connections; `view-only` also to unverified ones from `100.64.0.0/10`. The command line wins
over `[tailscale]`, which wins over a device section, which wins over the top level. If no
`codec` is set anywhere, a verified Tailscale connection uses H.264 whatever the app asks
for, because MJPEG can take up to 170 Mbit/s (unless the device cannot decode H.264).

```toml
[tailscale]
fps = 30
quality = 70
window = 6
```

### Audio

Tap the audio button in the spacedesk app while the display is connected, and tap it again
to stop. This works over Wi-Fi and Tailscale only: the spacedesk app has no audio over USB.
A client with the hypr-sidedisplay extension asks on the display connection instead, which
works over USB too. The settings below apply to both.

* `--audio sink` (default): a virtual speaker named after the device appears and becomes the
  default output, so the computer's sound plays on the tablet. When it goes away, the default
  goes back to the speaker of another device that is still playing, else to the previous
  output, unless you have chosen another one meanwhile.
* `--audio mirror`: the tablet gets a copy of what the default output plays. Nothing is
  changed; the computer's speakers keep playing.
* `--audio off`: a device that asks for audio gets nothing.

Audio goes only to a device whose display is connected and allowed; it never raises a prompt
of its own. The spacedesk app's audio connection must come from the same address as the
display; if one of the two comes over Tailscale, both have to be verified as the same node.
Audio ends with the display session. The stream is
uncompressed (about 1.5 Mbit/s); if the network cannot keep up, old sound is dropped instead
of building up a delay.

### Remembered position

When a session ends, the position and scale of its monitor are saved per device in
`layouts.json`, next to `trusted.json` (32 devices at most). So you can move the monitor
with `hyprctl` or a monitor tool and find it there next time. A saved position is used only
if the monitor would overlap no other one and touch at least one; otherwise `--position`
applies. The same happens during a session when a rotation or a new resolution makes a
restored position unfit; a monitor you have moved by hand stays where it is. When two devices
connect at once, their monitors are placed one after the other, and one that would wait too
long gets `--position`. A `position` or `scale` set on the command line or in the file always
wins. Such a `scale` is not saved either, unless you change it during the session.
`--no-remember-layout` turns this off.

### Status and disconnect

```bash
./sidedisplay.py status            # or: status --json
./sidedisplay.py disconnect 2      # the ID from status, or: all
```

`status` also shows whether a viewer is getting audio (`sink`, `mirror` or `off`), and
`disconnect` ends the audio too.

They talk to the running server through `$XDG_RUNTIME_DIR/hypr-sidedisplay.sock`. Once
`disconnect` has answered, no further input of that viewer is applied and a pending approval
prompt no longer lets it in; the session itself may take a few seconds more to close. If a
key is still stuck being written, the answer says "closing" instead of "disconnected".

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
* `--approval remember` asks once per device (except from `100.64.0.0/10`, Tailscale's range,
  where it asks every time) and stores its ID in
  `$XDG_STATE_HOME/hypr-sidedisplay/trusted.json` (default `~/.local/state`). A device allowed
  with `--view-only` is asked again before it may send input. The ID is sent **unencrypted**
  and can be copied and faked by anyone who can observe your network. Delete the file to
  forget all devices. The file and its directory are ignored unless they belong to you and
  are not symbolic links.
* `--approval off` lets anyone who can reach the port connect. Use it only on networks you
  fully trust.

Approval does not encrypt anything: screen contents, audio and input, including passwords you
type on the device, cross the network in clear text, unless the connection runs over
[Tailscale](#connect-from-another-network-with-tailscale). `--view-only` rules out input from
viewers.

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
* Audio only from the computer to the device. With the spacedesk app it works over Wi-Fi and
  Tailscale only: no audio over USB.
* With the spacedesk app the pen has pressure and hover, but no tilt, buttons or eraser: the
  app does not send them.
* Being a tablet pen, it no longer scrolls when dragged. Hyprland passes its contact only to
  applications with tablet support; in others (e.g. foot) the pen only moves the cursor, so
  click with a finger. `--pen touch` makes the pen a finger again.
* Hyprland only: outputs are created with `hyprctl` and captured with wlr-screencopy.

## License

MIT, see [LICENSE](LICENSE). `protocols/wlr-screencopy-unstable-v1.xml` is from
[wlr-protocols](https://gitlab.freedesktop.org/wlroots/wlr-protocols) under its own MIT
license.
