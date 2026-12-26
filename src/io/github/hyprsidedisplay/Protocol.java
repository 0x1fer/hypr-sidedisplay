package io.github.hyprsidedisplay;

import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;

/** The wire format of docs/PROTOCOL.md. Every message is a 128 byte little-endian header. */
final class Protocol {
    static final int HEADER_SIZE = 128;
    static final int DEFAULT_PORT = 28252;
    static final int MAX_PAYLOAD = 32 * 1024 * 1024;
    /** One second of sound. */
    static final int MAX_AUDIO_PAYLOAD = 192000;
    static final int MIN_SIZE = 2;
    static final int MAX_SIZE = 8192;

    static final int IDENTIFICATION = 0;
    static final int PING = 1;
    static final int FRAMEBUFFER = 2;
    static final int VISIBILITY = 3;
    static final int EVT_DISPLAY_SETTINGS = 6;
    static final int FRAMEBUFFER_ACK = 7;
    static final int DISCONNECT = 8;
    static final int INPUT_KEYBOARD = 11;
    static final int INPUT_TOUCH = 12;
    static final int INPUT_PEN = 13;
    static final int AUDIO = 14;

    /** The extension: magic "HSD1" at offset 120 of the IDENTIFICATION, capabilities at 124. */
    static final int EXTENSION_MAGIC = 0x31445348;
    static final int CAP_PEN_EXTRA = 1;
    static final int CAP_AUDIO = 2;

    static final int KEY_DOWN = 0;
    static final int KEY_UP = 2;
    static final int KEY_CHARACTER = 4;
    static final int KEY_STROKE = 0x8000;

    static final int COMPRESSION_MJPEG = 3;
    static final int COMPRESSION_H264 = 4;

    static final int REASON_NORMAL = 0;
    static final int REASON_DECODER_INIT = 1;
    static final int REASON_DECODING = 2;

    static final int TOUCH_MOVE = 1;
    static final int TOUCH_DOWN = 3;
    static final int TOUCH_UP = 5;
    static final int MAX_POINTERS = 7;

    static final int IDENTIFICATION_PAYLOAD = 334;
    private static final int GUID_BYTES = 78;

    static final class ProtocolException extends java.io.IOException {
        private static final long serialVersionUID = 1L;

        ProtocolException(String message) {
            super(message);
        }
    }

    static final class Header {
        final int type;
        final int payloadLength;
        /** Offset 8: visibility or disconnect reason. */
        final int arg8;
        /** Offset 12: ping direction. */
        final int arg12;

        private Header(int type, int payloadLength, int arg8, int arg12) {
            this.type = type;
            this.payloadLength = payloadLength;
            this.arg8 = arg8;
            this.arg12 = arg12;
        }
    }

    static final class Frame {
        final int width;
        final int height;
        final int compression;

        Frame(int width, int height, int compression) {
            this.width = width;
            this.height = height;
            this.compression = compression;
        }
    }

    private Protocol() {
    }

    private static ByteBuffer message(int size, int type, int payloadLength) {
        ByteBuffer b = ByteBuffer.allocate(size).order(ByteOrder.LITTLE_ENDIAN);
        b.putInt(0, type);
        b.putInt(4, payloadLength);
        return b;
    }

    /** Header and payload of the IDENTIFICATION message, as one array. */
    static byte[] identification(int width, int height, int fps, int quality,
            String guid, String model) {
        ByteBuffer b = message(HEADER_SIZE + IDENTIFICATION_PAYLOAD, IDENTIFICATION,
                IDENTIFICATION_PAYLOAD);
        b.putInt(8, 4);             // protocol major
        b.putInt(12, 8);            // protocol minor
        b.putInt(16, 0);            // display client
        b.putInt(20, 3);            // Android
        b.putInt(24, COMPRESSION_MJPEG);
        b.putInt(28, 2);            // 4:2:0
        b.putInt(32, quality);
        b.putShort(36, (short) COMPRESSION_H264);
        b.putShort(38, (short) 1);
        b.putShort(44, (short) fps);
        b.putShort(46, (short) 4);  // not a reconnect
        b.putInt(48, 1);
        b.putInt(52, width);
        b.putInt(88, height);
        b.putInt(120, EXTENSION_MAGIC);
        b.putInt(124, CAP_PEN_EXTRA | CAP_AUDIO); // the license type in the original protocol
        putString(b.array(), HEADER_SIZE, GUID_BYTES, guid);
        putString(b.array(), HEADER_SIZE + GUID_BYTES, IDENTIFICATION_PAYLOAD - GUID_BYTES, model);
        return b.array();
    }

    /**
     * The header of an IDENTIFICATION alone, announcing no payload and no extension: that goes
     * with the payload.
     */
    static byte[] headerOnly(byte[] message) {
        byte[] header = Arrays.copyOf(message, HEADER_SIZE);
        ByteBuffer.wrap(header).order(ByteOrder.LITTLE_ENDIAN).putInt(4, 0).putLong(120, 0);
        return header;
    }

    /** ASCII stored as UTF-16LE, truncated so that at least one NUL remains. */
    private static void putString(byte[] out, int offset, int size, String s) {
        StringBuilder ascii = new StringBuilder();
        for (int i = 0; i < s.length() && ascii.length() < size / 2 - 1; i++) {
            char c = s.charAt(i);
            ascii.append(c >= 0x20 && c < 0x7f ? c : '?');
        }
        byte[] bytes = ascii.toString().getBytes(StandardCharsets.UTF_16LE);
        System.arraycopy(bytes, 0, out, offset, bytes.length);
    }

    static byte[] pingReply() {
        ByteBuffer b = message(HEADER_SIZE, PING, 0);
        b.putInt(12, 2);
        return b.array();
    }

    static byte[] frameAck() {
        return message(HEADER_SIZE, FRAMEBUFFER_ACK, 0).array();
    }

    static byte[] disconnect(int reason) {
        ByteBuffer b = message(HEADER_SIZE, DISCONNECT, 0);
        b.putInt(8, reason);
        return b.array();
    }

    static byte[] streamState(boolean play) {
        ByteBuffer b = message(HEADER_SIZE, EVT_DISPLAY_SETTINGS, 0);
        b.putInt(8, play ? 2 : 1);
        return b.array();
    }

    /** Multi-touch message. The first pointer is the primary one, up to six more follow. */
    static byte[] touch(int viewWidth, int viewHeight, int timestamp, int count,
            int[] x, int[] y, int[] action, int[] id) {
        if (count < 1 || count > MAX_POINTERS) {
            throw new IllegalArgumentException("pointer count " + count);
        }
        ByteBuffer b = message(HEADER_SIZE, INPUT_TOUCH, 0);
        b.putInt(8, x[0]);
        b.putInt(12, y[0]);
        b.putInt(16, viewWidth);
        b.putInt(20, viewHeight);
        b.putShort(24, (short) action[0]);
        b.putShort(26, (short) id[0]);
        b.putInt(28, timestamp);
        b.putInt(32, count - 1);
        for (int i = 1; i < count; i++) {
            int at = 36 + 12 * (i - 1);
            b.putInt(at, x[i]);
            b.putInt(at + 4, y[i]);
            b.putShort(at + 8, (short) action[i]);
            b.putShort(at + 10, (short) id[i]);
        }
        return b.array();
    }

    static byte[] key(int keyCode, int unicode, int flags) {
        ByteBuffer b = message(HEADER_SIZE, INPUT_KEYBOARD, 0);
        b.putInt(8, keyCode);
        b.putInt(12, unicode);
        b.putInt(16, flags);
        return b.array();
    }

    /** Asks the server to start or stop sending sound on this connection. */
    static byte[] audio(boolean start) {
        ByteBuffer b = message(HEADER_SIZE, AUDIO, 0);
        b.putInt(8, start ? 1 : 0);
        return b.array();
    }

    /** {@code tiltX}, {@code tiltY} and {@code flags} are the extension, see {@link PenData}. */
    static byte[] pen(int viewWidth, int viewHeight, float x, float y, float pressure,
            boolean contact, boolean hover, float tiltX, float tiltY, int flags) {
        ByteBuffer b = message(HEADER_SIZE, INPUT_PEN, 0);
        b.putInt(8, viewWidth);
        b.putInt(12, viewHeight);
        b.putFloat(16, x);
        b.putFloat(20, y);
        b.putFloat(32, pressure);
        b.put(36, (byte) (contact ? 1 : 0));
        b.put(39, (byte) (hover ? 1 : 0));
        b.putFloat(40, tiltX);
        b.putFloat(44, tiltY);
        b.putInt(48, flags);
        return b.array();
    }

    /** Parses a header from the server and bounds its payload length. */
    static Header parseHeader(byte[] data) throws ProtocolException {
        if (data.length < HEADER_SIZE) {
            throw new ProtocolException("Short header");
        }
        ByteBuffer b = ByteBuffer.wrap(data).order(ByteOrder.LITTLE_ENDIAN);
        int type = b.getInt(0);
        int length = b.getInt(4);
        if (length < 0 || length > MAX_PAYLOAD) {
            throw new ProtocolException("Invalid payload length " + Integer.toUnsignedString(length));
        }
        if (length != 0 && type != FRAMEBUFFER && type != AUDIO) {
            throw new ProtocolException("Unexpected payload on message type " + type);
        }
        if (type == AUDIO && length > MAX_AUDIO_PAYLOAD) {
            throw new ProtocolException("Invalid audio length " + length);
        }
        return new Header(type, length, b.getInt(8), b.getInt(12));
    }

    static Frame parseFrame(byte[] data) throws ProtocolException {
        ByteBuffer b = ByteBuffer.wrap(data).order(ByteOrder.LITTLE_ENDIAN);
        int width = b.getInt(8);
        int height = b.getInt(12);
        if (width < MIN_SIZE || width > MAX_SIZE || height < MIN_SIZE || height > MAX_SIZE) {
            throw new ProtocolException("Invalid display size " + width + "x" + height);
        }
        if (b.getInt(16) <= 0) {
            throw new ProtocolException("Invalid pitch");
        }
        int left = b.getInt(24);
        int top = b.getInt(28);
        int right = b.getInt(32);
        int bottom = b.getInt(36);
        if (left < 0 || top < 0 || right < left || bottom < top
                || right > width || bottom > height) {
            throw new ProtocolException("Invalid update rectangle");
        }
        int compression = b.getInt(40);
        if (compression != COMPRESSION_H264 && compression != COMPRESSION_MJPEG) {
            throw new ProtocolException("Unknown compression " + compression);
        }
        return new Frame(width, height, compression);
    }

    /** Whether an Annex-B access unit contains an IDR slice. */
    static boolean hasIdr(byte[] au) {
        for (int i = 0; i + 3 < au.length; i++) {
            if (au[i] == 0 && au[i + 1] == 0 && au[i + 2] == 1) {
                int type = au[i + 3] & 0x1f;
                if (type == 5) {
                    return true;
                }
                if (type == 1) {
                    return false;
                }
                i += 3;
            }
        }
        return false;
    }
}
