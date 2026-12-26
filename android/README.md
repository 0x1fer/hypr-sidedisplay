# hypr-sidedisplay for Android

A small Android client for the `hypr-sidedisplay` server: it shows the extra display streamed
by the computer (H.264) and sends multi-touch and pen input back. The wire format is described
in [docs/PROTOCOL.md](docs/PROTOCOL.md).

Android 10 (API 29) or newer. No third-party libraries.

## Build

Needs JDK 17 or newer, `zip`, and an Android SDK with `platforms;android-36` and
`build-tools;36.0.0` in `$ANDROID_HOME` (default `~/Android/Sdk`).

```sh
./build.sh        # build/hypr-sidedisplay.apk, signed with the debug key
./build.sh test   # plain Java tests, no Android SDK needed
```

## Use

Start the server, enter the computer's address (`host` or `host:port`, default port 28252),
press Connect and approve the device on the computer. Press back twice to disconnect.
Leaving the app ends the session. The corner line starts with "Network" or "USB".

The first press of back shows a small bar for a few seconds: **Keyboard**, **Sound**,
**Statistics** (shows or hides the corner line) and **Disconnect**. A second press while it is
shown disconnects. Touching the picture closes it.

## Keyboard, sound and pen

Keys of a physical keyboard go to the computer as they are pressed and released, so its layout
applies and shortcuts such as Ctrl+C work. Android keeps some combinations for itself (Alt+Tab
on many devices, for example). Back, volume and system keys stay on the tablet.

**Keyboard** in the bar opens the on-screen keyboard over the picture; close it with back or its
own button. What it writes is typed on the computer as characters, which needs `wtype` there.
Long text is typed gradually, at most 320 keys a second, so that the computer does not drop any;
more than 10000 waiting keys are refused with a message.

**Sound** plays the computer's audio on the tablet. It is off at the start of every session,
because switching it on changes the computer's audio output. The computer may refuse.

A pen's tilt, eraser end and side buttons are sent, as far as the pen and the tablet report
them.

On Huawei tablets a double tap on the M-Pencil does what "Pen double tap" on the start screen
says:

- **Eraser** (default): switches between pen and eraser; while the pen touches, the switch
  happens when it is lifted. Every session starts with the pen.
- **Right click**: presses and releases the second side button where the pen is, if it is within
  range of the screen.
- **Undo**: Ctrl+Z. Nothing while Shift, Alt or Meta is held.
- **Off**.

It does nothing until the picture has arrived. Any app on the tablet could fake the double tap,
so a tap within 0.4 seconds of the last one is ignored.

To keep the delay of the sound low, the app asks for the fast audio output, keeps little queued
and takes more after network stalls. While sound plays, `adb logcat -s sidedisplay` shows a line every
5 seconds: usage, whether the output is fast, queue, underruns, buffer and estimated delay.

Sound, tilt, eraser and buttons need a server that knows the
[protocol extension](docs/PROTOCOL.md#7-extension-of-this-client); older ones ignore them.

## USB

Start the server and plug the tablet into the computer. The server switches it to Android Open
Accessory mode (it may ask on the computer first; it needs its udev rule). Android then offers
to open the app, which connects at once with the saved frame rate and quality. You can also
press "Connect over USB", shown while the computer's accessory is attached. The server asks for
no approval of a USB session.

The server presents itself the way the spacedesk viewer expects. If that app is installed too,
Android asks which of the two to open. Picking "always" settles it; to undo, clear the defaults
in the chosen app's system settings.

Plugging the cable in does not interrupt a running network session. Unplugging it ends a USB
session with a message. The app keeps the accessory open until the cable is unplugged or the
app's process ends; to hand it to another app, replug or force stop this one.

## Security

**The connection is not encrypted or authenticated by this app.** Screen content and input are
readable and modifiable by anyone on the network path. Use a trusted network, or connect through
Tailscale (or another VPN), which encrypts the traffic.

## Not yet there

Server discovery, MJPEG video and automatic reconnect.
