package io.github.hyprsidedisplay;

/**
 * Jitter buffer for 48 kHz stereo 16 bit little-endian PCM between the reader and the player
 * thread. {@link #read} always fills its array, with silence if need be, so the audio output
 * never runs dry. Every jump in the signal (start, gap, dropped data) is ramped over 5 ms.
 * Thread safe; neither side waits for the other.
 */
final class AudioBuffer {
    static final int FRAME = 4;
    static final int BYTES_PER_MS = 48 * FRAME;
    static final int RAMP_FRAMES = 240;

    private static final int TARGET_MS = 60;
    private static final int LIMIT_MS = 150;
    private static final int MIN_START_MS = 20;
    private static final int MIN_HEADROOM_MS = 40;

    private final byte[] ring;
    private final int start;
    private int head;
    private int size;
    private boolean playing;
    private boolean jumped;
    private int waited;       // bytes of silence returned while some data waited
    private int lastLeft;     // the last frame returned
    private int lastRight;

    /**
     * @param start bytes to collect before playing, and to keep after dropping
     * @param max bytes held at most
     */
    AudioBuffer(int start, int max) {
        this.ring = new byte[max];
        this.start = start;
    }

    /** For an output that itself buffers {@code outputBytes}: that counts towards the delay. */
    static AudioBuffer forOutput(int outputBytes) {
        int start = Math.max(MIN_START_MS * BYTES_PER_MS,
                TARGET_MS * BYTES_PER_MS - outputBytes);
        int max = Math.max(start + MIN_HEADROOM_MS * BYTES_PER_MS,
                LIMIT_MS * BYTES_PER_MS - outputBytes);
        return new AudioBuffer(start / FRAME * FRAME, max / FRAME * FRAME);
    }

    int start() {
        return start;
    }

    synchronized int size() {
        return size;
    }

    /** Appends the whole frames of {@code pcm}; old data is dropped if it does not fit. */
    synchronized void offer(byte[] pcm) {
        int length = pcm.length / FRAME * FRAME;
        int from = 0;
        if (size + length > ring.length) {
            int keep = Math.min(ring.length, Math.max(start, length));
            if (length > keep) {
                from = length - keep;
                length = keep;
            }
            int drop = Math.min(size, size + length - keep);
            head = (head + drop) % ring.length;
            size -= drop;
            jumped = true;
        }
        int tail = (head + size) % ring.length;
        int first = Math.min(length, ring.length - tail);
        System.arraycopy(pcm, from, ring, tail, first);
        System.arraycopy(pcm, from + first, ring, 0, length - first);
        size += length;
    }

    /** Fills {@code out}, a whole number of frames. */
    synchronized void read(byte[] out) {
        if (!playing && size > 0) {
            // A sound shorter than the start level plays after a while anyway.
            if (size >= start || waited >= 2 * start) {
                playing = true;
                jumped = true;
                waited = 0;
            } else {
                waited += out.length;
            }
        }
        int n = 0;
        if (playing) {
            n = Math.min(size, out.length);
            int first = Math.min(n, ring.length - head);
            System.arraycopy(ring, head, out, 0, first);
            System.arraycopy(ring, 0, out, first, n - first);
            head = (head + n) % ring.length;
            size -= n;
            playing = n == out.length;
        }
        for (int i = n; i < out.length; i++) {
            out[i] = 0;
        }
        if (jumped || (n == 0 && (lastLeft | lastRight) != 0)) {
            ramp(out, 0, lastLeft, lastRight);
            jumped = false;
        }
        if (n > 0 && n < out.length) {
            ramp(out, n, sample(out, n - FRAME), sample(out, n - FRAME + 2));
        }
        if (out.length >= FRAME) {
            lastLeft = sample(out, out.length - FRAME);
            lastRight = sample(out, out.length - FRAME + 2);
        }
    }

    /** Fades from the frame {left, right} into what {@code out} holds from {@code at} on. */
    private static void ramp(byte[] out, int at, int left, int right) {
        for (int k = 0; k < RAMP_FRAMES && at + FRAME <= out.length; k++, at += FRAME) {
            mix(out, at, left, k + 1);
            mix(out, at + 2, right, k + 1);
        }
    }

    private static void mix(byte[] out, int at, int from, int step) {
        int value = from + (sample(out, at) - from) * step / RAMP_FRAMES;
        out[at] = (byte) value;
        out[at + 1] = (byte) (value >> 8);
    }

    private static int sample(byte[] data, int at) {
        return (short) ((data[at] & 0xff) | (data[at + 1] << 8));
    }
}
