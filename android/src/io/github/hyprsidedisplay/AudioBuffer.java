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

    private final byte[] ring;
    private final int fixedStart;
    private final AudioTuner.Jitter jitter; // null: the levels are fixed
    private int head;
    private int size;
    private boolean playing;
    private boolean jumped;
    private int waited;       // bytes of silence returned while some data waited
    private int gap = -1;     // bytes of silence since running dry, -1 once data came
    private int dries;
    private long played;
    private int lastLeft;     // the last frame returned
    private int lastRight;

    /**
     * Fixed levels.
     *
     * @param start bytes to collect before playing, and to keep after dropping
     * @param max bytes held at most
     */
    AudioBuffer(int start, int max) {
        this.ring = new byte[max];
        this.fixedStart = start;
        this.jitter = null;
    }

    /** Levels that follow the link, see {@link AudioTuner.Jitter}. */
    AudioBuffer(AudioTuner.Jitter jitter) {
        this.ring = new byte[(AudioTuner.Jitter.MAX_MS + AudioTuner.Jitter.HEADROOM_MS)
                * BYTES_PER_MS];
        this.fixedStart = 0;
        this.jitter = jitter;
    }

    /** Bytes collected before playing. */
    synchronized int start() {
        return jitter != null ? jitter.target() : fixedStart;
    }

    private int limit() {
        return jitter != null
                ? jitter.target() + AudioTuner.Jitter.HEADROOM_MS * BYTES_PER_MS : ring.length;
    }

    synchronized int size() {
        return size;
    }

    /** Bytes of data returned so far. */
    synchronized long played() {
        return played;
    }

    /** How often it ran dry. */
    synchronized int dries() {
        return dries;
    }

    /**
     * Appends the whole frames of {@code pcm}; old data is dropped if it does not fit.
     *
     * @param now when it arrived, in milliseconds that never go back
     */
    synchronized void offer(byte[] pcm, long now) {
        int length = pcm.length / FRAME * FRAME;
        int from = 0;
        if (length > 0 && jitter != null) {
            if (gap >= 0) {
                jitter.resumed(gap, now);
                gap = -1;
            } else {
                jitter.arrived(length, now);
            }
        }
        int limit = limit();
        if (size + length > limit) {
            int keep = Math.min(limit, Math.max(start(), length));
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
        int start = start();
        if (!playing && size > 0) {
            // A sound shorter than the start level waits no longer than that level lasts.
            if (size >= start || waited >= start) {
                playing = true;
                jumped = true;
                waited = 0;
            } else {
                waited += out.length;
            }
        }
        int n = 0;
        if (playing) {
            int skip = jitter != null ? jitter.read(size, out.length) : 0;
            if (skip > 0) {
                head = (head + skip) % ring.length;
                size -= skip;
                jumped = true;
            }
            n = Math.min(size, out.length);
            int first = Math.min(n, ring.length - head);
            System.arraycopy(ring, head, out, 0, first);
            System.arraycopy(ring, 0, out, first, n - first);
            head = (head + n) % ring.length;
            size -= n;
            played += n;
            playing = n == out.length;
            if (!playing) {
                dries++;
                if (jitter != null) {
                    jitter.interrupted();
                    gap = out.length - n;
                }
            }
        } else if (gap >= 0 && gap <= AudioTuner.Jitter.LATE_MS * BYTES_PER_MS) {
            gap += out.length;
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
