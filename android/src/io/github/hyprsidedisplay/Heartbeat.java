package io.github.hyprsidedisplay;

/**
 * Notices that another thread has stopped answering. Only an unanswered question counts, so a
 * supervisor that is itself late raises no false alarm. Thread safe.
 */
final class Heartbeat {
    private final long timeoutNanos;
    private long askedAt;
    private boolean waiting;

    Heartbeat(long timeoutNanos) {
        this.timeoutNanos = timeoutNanos;
    }

    /** True if a new question is to be sent: the previous one has been answered. */
    synchronized boolean ask(long nowNanos) {
        if (waiting) {
            return false;
        }
        waiting = true;
        askedAt = nowNanos;
        return true;
    }

    synchronized void answer() {
        waiting = false;
    }

    synchronized boolean overdue(long nowNanos) {
        return waiting && nowNanos - askedAt >= timeoutNanos;
    }
}
