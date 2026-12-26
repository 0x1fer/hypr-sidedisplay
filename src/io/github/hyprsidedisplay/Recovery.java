package io.github.hyprsidedisplay;

/**
 * Decides when the decoder has failed silently and when to stop trying: too many decoder restarts,
 * or too many keyframe requests without an answer. Not thread safe.
 */
final class Recovery {
    private static final long OUTPUT_NANOS = 3_000_000_000L;
    private static final long CALM_NANOS = 60_000_000_000L;
    private static final int MAX_RESTARTS = 3;
    private static final int HEALTHY_FRAMES = 120;
    private static final int MAX_UNANSWERED = 10;

    private long awaited = -1; // the keyframe that has to produce a picture, or -1
    private long awaitedSince;
    private int restarts;
    private int healthy;
    private long failedAt;
    private int unanswered;

    /** Decoding starts over with the keyframe numbered {@code sequence}. */
    void chainRestarted(long sequence, long nowNanos) {
        // An earlier wait goes on: further keyframes must not postpone it forever.
        if (awaited < 0) {
            awaited = sequence;
            awaitedSince = nowNanos;
        }
    }

    /** Frame {@code sequence} left the decoder. */
    void output(long sequence) {
        if (sequence >= awaited) {
            awaited = -1;
        }
        if (restarts > 0 && ++healthy >= HEALTHY_FRAMES) {
            restarts = 0;
        }
    }

    /** Whether the decoder has returned nothing for too long since the chain restarted. */
    boolean outputOverdue(long nowNanos) {
        return awaited >= 0 && nowNanos - awaitedSince >= OUTPUT_NANOS;
    }

    /** Nothing more can be expected from the codec. */
    void codecClosed() {
        awaited = -1;
    }

    /** Counts a decoder failure. False if there have been too many to try again. */
    boolean failed(long nowNanos) {
        if (nowNanos - failedAt >= CALM_NANOS) {
            restarts = 0;
        }
        failedAt = nowNanos;
        healthy = 0;
        return ++restarts <= MAX_RESTARTS;
    }

    /** A keyframe request that the computer should answer was sent. */
    void keyframeRequested() {
        unanswered++;
    }

    void keyframeArrived() {
        unanswered = 0;
    }

    /** Asked when the next request is due: whether to give up instead. */
    boolean keyframeGivenUp() {
        return unanswered >= MAX_UNANSWERED;
    }
}
