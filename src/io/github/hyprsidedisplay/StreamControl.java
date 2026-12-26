package io.github.hyprsidedisplay;

/**
 * The only place that pauses and resumes the stream. Deciding and sending happen under one lock,
 * so a keyframe request can never put PLAY behind the PAUSE of a closing surface. Thread safe.
 */
final class StreamControl {
    interface Sink {
        /** Must not block. */
        void send(boolean play);
    }

    private final Sink sink;
    private Object viewer; // whoever shows the stream now
    private boolean paused;
    private boolean showing; // false while waiting for approval or while the display is hidden

    StreamControl(Sink sink) {
        this.sink = sink;
    }

    synchronized void play(Object newViewer) {
        viewer = newViewer;
        if (paused) {
            paused = false;
            sink.send(true);
        }
    }

    synchronized void pause() {
        viewer = null;
        paused = true;
        sink.send(false);
    }

    /** The computer sent a picture, or VISIBILITY. */
    synchronized void showing(boolean visible) {
        showing = visible;
    }

    /**
     * PAUSE and PLAY make the computer send a keyframe. Ignored from a former viewer. True if an
     * answer can be expected: the request was sent and the computer is showing the display.
     */
    synchronized boolean requestKeyframe(Object from) {
        if (from != viewer) {
            return false;
        }
        sink.send(false);
        sink.send(true);
        return showing;
    }
}
