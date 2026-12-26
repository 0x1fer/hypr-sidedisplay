# Wire protocol

This is the protocol hypr-sidedisplay speaks with the spacedesk Android viewer app
(tested with viewer 2.1.38). It is documented here only as far as needed to interoperate.

All integers are **little-endian**.

## 1. Discovery (UDP 28252)

The viewer sends the ASCII string `SPACEDESK-NET-CLIENT\0` as broadcast and unicast,
five times every 300 ms.

The server replies to the sender's address and port with 308 bytes:

| offset | size | meaning |
|-------:|-----:|---------|
| 0x000  | 256  | host name, UTF-16LE, NUL terminated |
| 0x100  | 4    | IPv4 address; may be 0, the viewer uses the datagram's source address |
| 0x104  | 2    | TCP port (28252) |
| 0x108  | 4    | server OS type (0 = unknown) |
| 0x110  | 4    | protocol major = 4 |
| 0x114  | 4    | protocol minor = 8 |
| 0x118  | 4    | flags: `0x03` show OS name, `0x08` Windows 10+, `0x20` always set, `0x10` encryption required |

With flag `0x10` the viewer expects an encrypted connection. hypr-sidedisplay never sets it;
manual-IP connections are always unencrypted.

## 2. Framing (TCP 28252)

Every message is a fixed **128-byte header**, optionally followed by a payload:

| offset | meaning |
|-------:|---------|
| 0 | header type (see below) |
| 4 | number of payload bytes following the header |
| 8.. | type specific |

Header types: 0 IDENTIFICATION, 1 PING, 2 FRAMEBUFFER, 3 VISIBILITY, 4 DISPLAY_SETTINGS,
6 EVT_DISPLAY_SETTINGS, 7 FRAMEBUFFER_ACK, 8 DISCONNECT, 9 ROTATION, 10 INPUT_MOUSE,
11 INPUT_KEYBOARD, 12 INPUT_TOUCH, 13 INPUT_PEN, 14 AUDIO.

The viewer accepts a payload from the server only on FRAMEBUFFER (and AUDIO).

## 3. Session flow

1. The viewer connects and sends IDENTIFICATION with a 334-byte payload.
2. The server sends VISIBILITY(1); the viewer starts showing the display.
3. The server sends FRAMEBUFFER messages; the viewer answers every rendered frame (which may
   consist of several messages, see below) with FRAMEBUFFER_ACK.
4. The server sends PING (offset 12 = 1, echo request) periodically; the viewer replies with
   PING (offset 12 = 2). The viewer gives up after about 20 s without VISIBILITY,
   FRAMEBUFFER or PING.
5. Either side may send DISCONNECT (reason at offset 8).

## 4. Messages

### IDENTIFICATION (viewer → server)

| off | type | value |
|---:|---|---|
| 4 | u32 | 334 |
| 8 | i32 | protocol major (4) |
| 12 | i32 | protocol minor (8) |
| 16 | i32 | client type: 0 display, 1 web display, 3 audio |
| 20 | i32 | OS: 3 Android |
| 24 | i32 | 3 (MJPEG) |
| 28 | i32 | JPEG subsampling (0 4:4:4, 1 4:2:2, 2 4:2:0, 3 gray, 4 4:4:0, 5 4:1:1) |
| 32 | i32 | JPEG quality (1–100) |
| 36 | i16 | preferred compression: 3 MJPEG, 4 H.264, 5 best |
| 38 | i16 | 1 |
| 44 | i16 | frame rate |
| 46 | i16 | 4, or 6 on reconnect |
| 48 | i32 | number of resolutions (1) |
| 52 | i32[9] | widths |
| 88 | i32[9] | heights |
| 124 | i32 | license type |

Payload: bytes 0–77 instance GUID, 78–333 device model, both ASCII stored as UTF-16LE.

### FRAMEBUFFER (server → viewer)

| off | value |
|---:|---|
| 4 | payload length |
| 8 | display width |
| 12 | display height |
| 16 | pitch in bytes (must be > 0) |
| 24, 28, 32, 36 | update rectangle left, top, right, bottom |
| 40 | compression: 3 MJPEG, 4 H.264 |
| 44 | subsampling (as in IDENTIFICATION) |
| 48 | quality 1–100 (must be valid for MJPEG and H.264) |
| 64 | fragment flag: 0 = whole frame, 1 = one of the four parts of a split frame |

**Split frames (MJPEG):** a frame is either one FRAMEBUFFER message with flag 0, or exactly
**4** consecutive messages, all four with flag 1. Each part has its own update rectangle and its
own complete JPEG. The viewer decodes the parts in parallel, draws once and sends **one**
FRAMEBUFFER_ACK for the whole frame. hypr-sidedisplay splits large rectangles into horizontal
stripes and sends no other message between the parts.

Observed viewer behaviour: it counts the messages with flag 1, starting at 0 and for as long
as the connection lasts. A message with flag 0 makes it decode everything pending, draw and
acknowledge, without changing the count. A message with flag 1 does the same only if the count
modulo 4 is 3, and then increments the count in either case. So every fourth flagged message
completes a frame, and flag 0 does not reset the count. Any other number of flagged parts per
frame shifts it: the viewer then draws half frames and sends extra ACKs, which upsets flow
control and lets frames queue up on the device.

**MJPEG:** the payload of each message is one baseline JPEG that the viewer draws at (left, top) into a
persistent texture, so partial rectangles work. The viewer uses RGB565 bitmaps and keeps the
default 4-byte row alignment when uploading them: rectangles with an odd width come out
sheared. hypr-sidedisplay snaps rectangles to the 16×16 JPEG block grid and rounds the display
size down to even numbers.

**Flow control:** the viewer queues frames in order without dropping any and acknowledges
each one after rendering, so several frames may be in flight. Waiting for every ACK before
capturing the next frame caps the frame rate at 1 / (capture + round trip + decode).

### Other server → viewer messages

* VISIBILITY: offset 8 = 0 or 1.
* PING: offset 12 = 1 (echo request).
* DISPLAY_SETTINGS: no fields.
* DISCONNECT: offset 8 = reason.

### Viewer → server input

* KEYBOARD: 8 Android keycode, 12 Unicode code point, 16 flags
  (0 down, 2 up, 0x8000 or 0x10000 complete key stroke, 4 = Unicode character at offset 12).
* TOUCH: 8 x, 12 y, 16 view width, 20 view height, 24 i16 action, 26 i16 pointer id,
  28 timestamp, 32 number of extra pointers (≤ 6), then at 36 + 12·i
  {i32 x, i32 y, i16 action, i16 id}. Actions: multi-touch mode 3 down, 1 move, 5 up;
  single-touch mode 2 down, 0 move, 4 up. Coordinates are already rotated into the
  orientation of the server's framebuffer.
* PEN: 8 view width, 12 view height, 16 f32 x, 20 f32 y, 32 f32 pressure,
  36 u8 in contact, 39 u8 hover. x and y arrive rounded to whole numbers; pressure is 0 to 1
  and may slightly exceed 1. The touch-down and every move have in contact = 1 and a pressure,
  the lift has in contact = 0 and hover = 0. A hovering pen sends hover = 1, in contact = 0 and
  pressure 0, also just before it touches down. Entering, moving and leaving hover look the
  same, so the pen moving away is not announced. A cancelled contact may arrive with in
  contact = 1 and no lift after it. Buttons, eraser and tilt are not sent.
* MOUSE: 20 flags (8 or 16).
* ROTATION: offset 8 = 1 normal, 2 90°, 3 180°, 4 270°.
* EVT_DISPLAY_SETTINGS: offset 8 = 1 pause, 2 play.
* FRAMEBUFFER_ACK: no fields.

### Audio

The viewer's audio button opens a **second TCP connection** to the same port while the display
connection is up. It sends IDENTIFICATION with client type 3 and a payload that may be shorter
than 334 bytes; bytes 0–77 are the same GUID as on the display connection. From then on the
server sends only AUDIO messages on it, no PING or VISIBILITY:

| off | value |
|---:|---|
| 0 | 14 |
| 4 | payload length |

The rest of the 128-byte header is zero. The payload is raw PCM: signed 16-bit little-endian,
48000 Hz, stereo, interleaved. hypr-sidedisplay sends 10 ms (1920 bytes) per message and
leaves out messages that would be all zeros; the gap lets the viewer play out what it has
queued. Tapping the button again sends DISCONNECT. The spacedesk viewer has no audio over USB.

## 5. H.264

* Each FRAMEBUFFER payload is one Annex-B access unit; compression = 4, the rectangle covers
  the whole display, and quality and subsampling must still be valid values.
* The viewer takes SPS and PPS from the stream and reconfigures its decoder when they change;
  frames without them reuse the previous ones.
* The viewer decodes **only the first slice NAL unit** (type 1 or 5) of each payload and then
  waits for the decoded picture. Encoders must emit one slice per frame with no reordering
  or delay: no B-frames, no frame threading, no sliced threads.
* After the viewer's surface is recreated (for example when the app returns from the
  background) its decoder restarts; the server should send an IDR frame on stream PLAY.
* The bitrate may change within a stream; this needs no message. hypr-sidedisplay lowers it
  over a congested network link, which adds an IDR frame at each change, and sends further
  frames of a picture that stopped changing to sharpen it.
* If decoding fails the viewer disconnects with reason 1 (decoder init) or 2 (decoding).

## 6. USB (Android Open Accessory)

* The viewer reacts to an accessory with manufacturer `datronicsoft` and model `spacedesk`.
  hypr-sidedisplay sends the AOA strings `datronicsoft`, `spacedesk`, `USB (spacedesk)`,
  `1.0`, `https://play.google.com/store/apps/details?id=ph.spacedesk.beta`, `1234`.
* After the AOA start request the device re-enumerates as 18d1:2d00 (or 2d01 with ADB).
  Interface 0 has one bulk IN and one bulk OUT endpoint that carry the same messages as TCP.
* When it opens the accessory the viewer first sends IDENTIFICATION without payload, then
  IDENTIFICATION with the 334-byte payload.
* The viewer reads the 128-byte header with one read and the payload with further reads.
  Android's accessory driver can drop bytes that arrive beyond a read request, so the host
  sends header and payload as separate bulk transfers.
* Over USB the viewer understands FRAMEBUFFER, AUDIO, PING, DISPLAY_SETTINGS, VISIBILITY and
  DISCONNECT from the server.

## 7. hypr-sidedisplay extension

Not part of the spacedesk protocol: additions for hypr-sidedisplay's own Android client. The
spacedesk viewer announces none of them and is served as described above. Older servers ignore
all of it.

### Capabilities

A client that knows the extension writes into the 128-byte header of its IDENTIFICATION that
carries the payload:

| off | type | value |
|---:|---|---|
| 120 | 4 bytes | ASCII `HSD1` |
| 124 | u32 | capability bits |

Bit 0 (1): its PEN messages carry the extra fields below. Bit 1 (2): it can play AUDIO
messages on the display connection. Without the magic the bits count as 0, and other bits are
ignored. The server takes them from the first IDENTIFICATION with a payload that it accepts;
they hold for the whole connection.

### PEN extra fields

Read only if bit 0 was announced; the fields documented above stay as they are.

| off | type | value |
|---:|---|---|
| 40 | f32 | tilt x in degrees from the vertical, -90..90; positive: leans to the right of the picture |
| 44 | f32 | tilt y, the same; positive: leans towards the bottom of the picture |
| 48 | u32 | flags: 1 eraser end, 2 first side button held, 4 second side button held, 8 pen left the range |

The tilt is already rotated like the coordinates; a value that is not finite counts as 0, one
outside the range as its nearest end. With flag 8 the client sends in contact = 0 and
hover = 0, and the pen leaves the range at once. The eraser end is a tool of its own: the pen
leaves the range before the eraser enters it, and the other way round.

### AUDIO on the display connection

Only if bit 1 was announced. Viewer → server, header only:

| off | type | value |
|---:|---|---|
| 0 | i32 | 14 |
| 4 | u32 | 0 |
| 8 | i32 | 1 start, 0 stop |

The server then sends the AUDIO messages of section 4 (same PCM format, offset 8 = 0) on the
same connection, over USB as well as TCP, until stop or the end of the session. They come
between other messages, never inside one or between the parts of a split frame. Old sound is
dropped if the connection cannot keep up. A few packets may still arrive after a stop.

If sound is not allowed or not possible, the server answers with one AUDIO header with payload
length 0 and offset 8 = 1 (refused): for a start before the connection is approved, with
`--audio off`, and also later if the capture fails. The viewer may send start again. Starts
that arrive faster than the server handles them may get one answer together.

A second connection for audio (client type 3) keeps working for spacedesk. One display session
never has both: a start on the display connection ends its audio connection, and while the
sound is on the display connection a new audio connection is closed.
