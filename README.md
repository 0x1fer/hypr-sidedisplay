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
Leaving the app ends the session.

## Security

**The connection is not encrypted or authenticated by this app.** Screen content and input are
readable and modifiable by anyone on the network path. Use a trusted network, or connect through
Tailscale (or another VPN), which encrypts the traffic.

## Not in this first version

USB, audio, keyboard input, pen tilt, buttons and eraser, server discovery, MJPEG video and
automatic reconnect.
