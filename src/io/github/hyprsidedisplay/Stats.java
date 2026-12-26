package io.github.hyprsidedisplay;

import java.util.Locale;

/** Counters between two reports. Thread safe. */
final class Stats {
    private long bytes;
    private int frames;
    private long latencyNanos;

    synchronized void received(int count) {
        bytes += count;
    }

    synchronized void rendered(long nanos) {
        frames++;
        latencyNanos += nanos;
    }

    /** Formats the interval that just ended and starts the next one. */
    synchronized String report(long elapsedNanos, float displayHz) {
        double seconds = Math.max(1, elapsedNanos) / 1e9;
        String text = String.format(Locale.ROOT, "%.0f fps  %.1f ms decode  %.1f Mbit/s  %.0f Hz",
                frames / seconds,
                frames == 0 ? 0 : latencyNanos / 1e6 / frames,
                bytes * 8 / 1e6 / seconds,
                displayHz);
        bytes = 0;
        frames = 0;
        latencyNanos = 0;
        return text;
    }
}
