package io.github.hyprsidedisplay;

/**
 * Whether the decoder still has the references of the next frame and, if not, when to ask for a
 * keyframe: at most once a second until one arrives. Not thread safe.
 */
final class ReferenceChain {
    private static final long RETRY_NANOS = 1_000_000_000L;

    private boolean broken = true;
    private boolean lost; // pictures are missing, so a keyframe has to be asked for
    private long askedAt;

    /** Starting the stream is itself a request for a keyframe, made at {@code nowNanos}. */
    ReferenceChain(long nowNanos) {
        askedAt = nowNanos;
    }

    /** A picture was lost. */
    void cut() {
        broken = true;
        lost = true;
    }

    /** Whether decoding has to start over with a keyframe. */
    boolean broken() {
        return broken;
    }

    /** Whether this frame can be decoded. */
    boolean accepts(boolean idr) {
        if (idr) {
            broken = false;
            lost = false;
        } else if (broken) {
            lost = true;
        }
        return !broken;
    }

    /** Whether to ask for a keyframe now. A true result counts as asked. */
    boolean requestDue(long nowNanos) {
        if (!lost || nowNanos - askedAt < RETRY_NANOS) {
            return false;
        }
        askedAt = nowNanos;
        return true;
    }
}
