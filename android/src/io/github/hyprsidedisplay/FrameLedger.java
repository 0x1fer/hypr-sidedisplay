package io.github.hyprsidedisplay;

import java.util.ArrayDeque;
import java.util.Iterator;

/**
 * Makes sure every frame is acknowledged exactly once. Frames are numbered in decode order and
 * the stream has no reordering, so output of frame n also settles all frames before it.
 * Not thread safe.
 */
final class FrameLedger {
    private static final class Entry {
        final long sequence;
        final long receivedNanos;
        boolean acked;

        Entry(long sequence, long receivedNanos) {
            this.sequence = sequence;
            this.receivedNanos = receivedNanos;
        }
    }

    private final ArrayDeque<Entry> entries = new ArrayDeque<>();

    void add(long sequence, long receivedNanos) {
        entries.addLast(new Entry(sequence, receivedNanos));
    }

    /** When frame {@code sequence} was received, or -1 if it is not tracked. */
    long receivedAt(long sequence) {
        for (Entry e : entries) {
            if (e.sequence == sequence) {
                return e.receivedNanos;
            }
        }
        return -1;
    }

    /** Whether output of frame {@code sequence} passes over older frames that never had one. */
    boolean skips(long sequence) {
        Entry oldest = entries.peekFirst();
        return oldest != null && oldest.sequence < sequence;
    }

    /**
     * Whether the decoder swallows its input: more than {@code limit} frames were acknowledged
     * early and still have no output, and the oldest has waited for {@code minAgeNanos}.
     */
    boolean stalled(long nowNanos, int limit, long minAgeNanos) {
        Entry oldest = entries.peekFirst();
        if (oldest == null || nowNanos - oldest.receivedNanos < minAgeNanos) {
            return false;
        }
        int early = 0;
        for (Entry e : entries) {
            if (e.acked) {
                early++;
            }
        }
        return early > limit;
    }

    /** Frame {@code sequence} left the decoder. Returns the number of ACKs now due. */
    int complete(long sequence) {
        int due = 0;
        for (Iterator<Entry> it = entries.iterator(); it.hasNext(); ) {
            Entry e = it.next();
            if (e.sequence > sequence) {
                break;
            }
            if (!e.acked) {
                due++;
            }
            it.remove();
        }
        return due;
    }

    /**
     * Acknowledges frames the decoder has held for too long, so that the server's window cannot
     * stall. The entries stay, so later output does not acknowledge them again.
     */
    int expire(long nowNanos, long maxAgeNanos) {
        int due = 0;
        for (Entry e : entries) {
            if (!e.acked && nowNanos - e.receivedNanos >= maxAgeNanos) {
                e.acked = true;
                due++;
            }
        }
        return due;
    }

    /** The decoder is gone. Returns the number of ACKs still owed. */
    int drain() {
        return complete(Long.MAX_VALUE);
    }
}
