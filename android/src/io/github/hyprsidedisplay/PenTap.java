package io.github.hyprsidedisplay;

/**
 * What a double tap on the pen does. The broadcast behind it can come from any app, so it is
 * limited in rate and does nothing without a running session.
 */
final class PenTap {
    static final int ERASER = 0;
    static final int RIGHT_CLICK = 1;
    static final int UNDO = 2;
    static final int OFF = 3;
    /** In the order of the values above. */
    private static final String[] NAMES = {"Eraser", "Right click", "Undo", "Off"};

    static final long MIN_GAP_MS = 400;

    private final int choice;
    private long last = -MIN_GAP_MS;

    /** @param choice one of the values above; anything else counts as the default */
    PenTap(int choice) {
        this.choice = valid(choice);
    }

    static String[] names() {
        return NAMES.clone();
    }

    static int valid(int choice) {
        return choice >= ERASER && choice <= OFF ? choice : ERASER;
    }

    /**
     * @param now milliseconds that never go back
     * @param active whether the computer takes input from this session
     * @return what to do, {@link #OFF} for nothing
     */
    int tap(long now, boolean active) {
        if (choice == OFF || !active || now - last < MIN_GAP_MS) {
            return OFF;
        }
        last = now;
        return choice;
    }
}
