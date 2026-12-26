package io.github.hyprsidedisplay;

/**
 * The decisions that keep the delay of the sound low. Time is mostly counted in the audio that
 * passed; only {@link Jitter} is told when data arrives. Not thread safe.
 */
final class AudioTuner {
    private AudioTuner() {
    }

    /**
     * How much {@link AudioBuffer} holds against late packets. It grows when data comes too late,
     * shrinks slowly after a calm time, and has what piles up beyond it dropped bit by bit (the
     * clocks of the computer and the tablet differ).
     *
     * <p>The server sends nothing during silence, so a dry buffer alone does not mean that data is
     * late. The link loses nothing and keeps the order: after a stall the delayed data comes all
     * at once, faster than it plays, while after silence it comes at its normal pace.
     */
    static final class Jitter {
        static final int MAX_MS = 120;
        /** Held beyond the target at most; more is dropped at once. */
        static final int HEADROOM_MS = 60;
        /** A longer silence is the end of a sound, not a late packet. */
        static final int LATE_MS = 250;
        /** How long after a dry buffer a pile of delayed data is looked for. */
        static final int WATCH_MS = 60;
        /** Audio ahead of real time that shows a stall; two packets at once are normal. */
        static final int BURST_MS = 15;
        private static final int MS = AudioBuffer.BYTES_PER_MS;
        private static final int WINDOW = 1000 * MS;
        /** Calm windows before the target shrinks; doubled each time that was too early. */
        private static final int PATIENCE = 10;
        private static final int MAX_PATIENCE = 80;

        private final int floor;
        private int target;
        private int elapsed;
        private int low = Integer.MAX_VALUE;
        private int calm;
        private int patience = PATIENCE;
        private int sinceShrink = Integer.MAX_VALUE;
        private int gap;      // bytes the buffer was dry, 0 when nothing is watched
        private int base;     // the target before the watched data came
        private long since;   // when it came, in ms
        private int followed; // bytes that arrived after it

        /** @param floorMs the target to begin with, and the lowest one */
        Jitter(int floorMs) {
            floor = floorMs * MS;
            target = floor;
        }

        /** Bytes to hold before playing. */
        int target() {
            return target;
        }

        /**
         * The first data after the buffer had been dry for {@code dry} bytes arrived.
         *
         * @param now milliseconds that never go back
         */
        void resumed(int dry, long now) {
            gap = dry <= LATE_MS * MS ? dry : 0;
            base = target;
            since = now;
            followed = 0;
        }

        /** Any later data of {@code length} bytes arrived. */
        void arrived(int length, long now) {
            if (gap == 0) {
                return;
            }
            if (now - since > WATCH_MS) {
                gap = 0;
                return;
            }
            followed += length;
            int ahead = followed - (int) (now - since) * MS;
            if (ahead >= BURST_MS * MS) {
                late(ahead);
            }
        }

        /** The data was delayed, and {@code ahead} bytes more than real time allows came. */
        private void late(int ahead) {
            int step = Math.max(10 * MS, Math.min(40 * MS, Math.min(gap, ahead)));
            // Never more than this pile justifies, however long the silence before it was.
            int wanted = Math.min(MAX_MS * MS, Math.min(base + step, ahead + floor));
            target = Math.max(target, wanted);
            if (sinceShrink < patience) {
                patience = Math.min(MAX_PATIENCE, 2 * patience);
                sinceShrink = Integer.MAX_VALUE;
            }
            calm = 0;
        }

        /** The buffer ran dry: what was measured so far says nothing. */
        void interrupted() {
            elapsed = 0;
            low = Integer.MAX_VALUE;
        }

        /**
         * Called before {@code length} bytes are played from the {@code held} ones.
         *
         * @return bytes to skip first, a whole number of frames
         */
        int read(int held, int length) {
            low = Math.min(low, held);
            elapsed += length;
            if (elapsed < WINDOW) {
                return 0;
            }
            // The lowest level of the window is wanted just under the target.
            int excess = low - (target - 5 * MS);
            int drop = excess >= 2 * MS ? Math.min(excess, 5 * MS) : 0;
            if (sinceShrink < Integer.MAX_VALUE) {
                sinceShrink++;
            }
            if (++calm >= patience && target > floor) {
                target = Math.max(floor, target - 5 * MS);
                calm = 0;
                sinceShrink = 0;
            }
            interrupted(); // a new window
            return drop / AudioBuffer.FRAME * AudioBuffer.FRAME;
        }
    }

    /**
     * How many frames the AudioTrack may queue: few to begin with, more after underruns, and
     * slowly fewer again after a long time without.
     */
    static final class TrackQueue {
        /** The period of the normal mixer: 20 ms. */
        static final int NORMAL_PERIOD = 960;
        private static final int RATE = 48000;
        private static final int MAX = RATE / 10;
        /** Underruns while the output starts say nothing. */
        private static final int WARMUP = RATE / 2;
        /** One growth for underruns that come together. */
        private static final int HOLD = RATE / 5;
        private static final long PATIENCE = 30L * RATE;
        private static final long MAX_PATIENCE = 240L * RATE;

        private final int chunk;
        private final int step;
        private final int least;
        private final int most;
        private int frames;
        private int seen;
        private long total;
        private long calm;
        private long held;
        private long patience = PATIENCE;
        private long sinceShrink = Long.MAX_VALUE / 2;

        /**
         * @param fast whether the output is on the fast path
         * @param burst frames the fast output takes at a time
         * @param capacity frames the track can hold at most
         */
        TrackQueue(boolean fast, int burst, int capacity) {
            if (fast) {
                step = burst >= 48 && burst <= NORMAL_PERIOD ? burst : 240;
                // No shorter than a ramp of AudioBuffer.
                chunk = up(AudioBuffer.RAMP_FRAMES, step);
                least = up(Math.max(2 * AudioBuffer.RAMP_FRAMES, chunk + step), step);
            } else {
                step = NORMAL_PERIOD;
                chunk = NORMAL_PERIOD / 2;
                least = 2 * NORMAL_PERIOD;
            }
            most = Math.min(capacity, Math.max(least, MAX / step * step));
            frames = Math.min(least, most);
        }

        private static int up(int value, int unit) {
            return (value + unit - 1) / unit * unit;
        }

        /** Frames to write at a time. */
        int chunk() {
            return chunk;
        }

        int frames() {
            return frames;
        }

        /**
         * @param underruns the underrun count of the track
         * @param written frames written since the last call
         * @return whether {@link #frames} changed
         */
        boolean update(int underruns, int written) {
            total += written;
            boolean more = underruns > seen;
            seen = underruns;
            if (total <= WARMUP) {
                return false;
            }
            calm += written;
            sinceShrink += written;
            held -= written;
            if (more) {
                calm = 0;
                if (sinceShrink < patience) {
                    patience = Math.min(MAX_PATIENCE, 2 * patience);
                    sinceShrink = Long.MAX_VALUE / 2;
                }
                if (held > 0 || frames >= most) {
                    return false;
                }
                held = HOLD;
                frames = Math.min(most, frames + step);
                return true;
            }
            if (calm < patience || frames - step < least) {
                return false;
            }
            calm = 0;
            sinceShrink = 0;
            frames -= step;
            return true;
        }
    }

    /**
     * Milliseconds until a frame written now is heard, from an AudioTimestamp.
     *
     * @param written frames written to the track
     */
    static int outputMs(long written, long framePosition, long timestampNanos, long nowNanos) {
        long played = framePosition + (nowNanos - timestampNanos) * 48 / 1_000_000;
        return (int) Math.max(0, (written - played) / 48);
    }
}
