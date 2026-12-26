package io.github.hyprsidedisplay;

/**
 * Turns motion events into TOUCH and PEN messages. A contact that was reported as down is always
 * reported as up, whatever happens to the event stream. Not thread safe (UI thread).
 */
final class InputMapper {
    /** The values of android.view.MotionEvent. */
    static final int DOWN = 0;
    static final int UP = 1;
    static final int MOVE = 2;
    static final int CANCEL = 3;
    static final int POINTER_DOWN = 5;
    static final int POINTER_UP = 6;
    static final int HOVER_MOVE = 7;
    static final int HOVER_ENTER = 9;

    private static final int KEY_TOUCH_MOVE = 0x100;
    private static final int KEY_PEN_CONTACT = 0x200;
    private static final int KEY_PEN_HOVER = 0x300;
    private static final float MIN_PRESSURE = 1f / 1024;

    interface Sink {
        void send(byte[] message, int coalesceKey);
    }

    /** One sample of all pointers: index [pointer]. */
    static final class Sample {
        final long timeMs;
        final float[] x;
        final float[] y;
        final float[] pressure;

        Sample(long timeMs, float[] x, float[] y, float[] pressure) {
            this.timeMs = timeMs;
            this.x = x;
            this.y = y;
            this.pressure = pressure;
        }
    }

    static final class Event {
        final int action;
        final int actionIndex;
        final int[] ids;
        final boolean[] pen;
        /** Oldest first; the last one is the current sample. */
        final Sample[] samples;

        Event(int action, int actionIndex, int[] ids, boolean[] pen, Sample... samples) {
            this.action = action;
            this.actionIndex = actionIndex;
            this.ids = ids;
            this.pen = pen;
            this.samples = samples;
        }
    }

    private final Sink sink;
    private int left;
    private int top;
    private int width;
    private int height;

    /** Finger slots; the slot number is the pointer id on the wire. */
    private final boolean[] held = new boolean[Protocol.MAX_POINTERS];
    private final int[] pointerId = new int[Protocol.MAX_POINTERS];
    private final int[] slotX = new int[Protocol.MAX_POINTERS];
    private final int[] slotY = new int[Protocol.MAX_POINTERS];

    private boolean penDown;
    private int penId;
    private int penX;
    private int penY;
    private long lastTime;

    InputMapper(Sink sink) {
        this.sink = sink;
    }

    /** The area showing the picture, in the coordinates of the events. */
    void setViewport(int left, int top, int width, int height) {
        if (left == this.left && top == this.top && width == this.width && height == this.height) {
            return;
        }
        releaseAll();
        this.left = left;
        this.top = top;
        this.width = width;
        this.height = height;
    }

    /** Largest rectangle {left, top, width, height} with the picture's aspect ratio. */
    static int[] fit(int containerWidth, int containerHeight, int pictureWidth, int pictureHeight) {
        int w = containerWidth;
        int h = containerHeight;
        if ((long) containerWidth * pictureHeight > (long) containerHeight * pictureWidth) {
            w = (int) ((long) containerHeight * pictureWidth / pictureHeight);
        } else {
            h = (int) ((long) containerWidth * pictureHeight / pictureWidth);
        }
        return new int[] {(containerWidth - w) / 2, (containerHeight - h) / 2, w, h};
    }

    void handle(Event e) {
        if (e.samples.length == 0) {
            return;
        }
        Sample now = e.samples[e.samples.length - 1];
        lastTime = now.timeMs;
        // Any event may carry new positions for the other fingers. DOWN starts a new gesture and
        // MOVE goes through its samples one by one.
        if (e.action != DOWN && e.action != MOVE) {
            track(e, now);
        }
        switch (e.action) {
            case DOWN:
                releaseAll(); // anything still held here was never lifted
                down(e, now);
                break;
            case POINTER_DOWN:
                down(e, now);
                break;
            case MOVE:
                for (Sample s : e.samples) {
                    moveFingers(e, s);
                    movePen(e, s);
                }
                break;
            case POINTER_UP:
                up(e, now);
                break;
            case UP:
                up(e, now);
                releaseAll();
                break;
            case CANCEL:
                releaseAll();
                break;
            case HOVER_ENTER:
            case HOVER_MOVE:
                for (Sample s : e.samples) {
                    hover(e, s);
                }
                break;
            default:
                // HOVER_EXIT is not announced by the protocol.
                break;
        }
    }

    /** Lifts every finger and the pen. */
    void releaseAll() {
        sendTouch(-1, Protocol.TOUCH_UP, Protocol.TOUCH_UP, SendQueue.CRITICAL, lastTime);
        for (int i = 0; i < held.length; i++) {
            held[i] = false;
        }
        liftPen();
    }

    private void down(Event e, Sample s) {
        int i = e.actionIndex;
        if (!inside(s.x[i], s.y[i])) {
            return;
        }
        int x = localX(s.x[i]);
        int y = localY(s.y[i]);
        if (e.pen[i]) {
            liftPen();
            sendPen(x, y, 0, false, true, SendQueue.CRITICAL);
            sendPen(x, y, pressure(s.pressure[i]), true, false, SendQueue.CRITICAL);
            penDown = true;
            penId = e.ids[i];
            penX = x;
            penY = y;
            return;
        }
        int slot = slotOf(e.ids[i]);
        for (int n = 0; slot < 0 && n < held.length; n++) {
            if (!held[n]) {
                slot = n;
            }
        }
        if (slot < 0) {
            return; // more fingers than the protocol carries
        }
        held[slot] = true;
        pointerId[slot] = e.ids[i];
        slotX[slot] = x;
        slotY[slot] = y;
        sendTouch(slot, Protocol.TOUCH_DOWN, Protocol.TOUCH_MOVE, SendQueue.CRITICAL, s.timeMs);
    }

    private void up(Event e, Sample s) {
        int i = e.actionIndex;
        if (e.pen[i]) {
            if (penDown && e.ids[i] == penId) {
                penX = localX(s.x[i]);
                penY = localY(s.y[i]);
                liftPen();
            }
            return;
        }
        int slot = slotOf(e.ids[i]);
        if (slot < 0) {
            return;
        }
        sendTouch(slot, Protocol.TOUCH_UP, Protocol.TOUCH_MOVE, SendQueue.CRITICAL, s.timeMs);
        held[slot] = false;
    }

    /** Takes the position of every held finger from the sample. False if it has none of them. */
    private boolean track(Event e, Sample s) {
        boolean any = false;
        for (int i = 0; i < e.ids.length; i++) {
            int slot = e.pen[i] ? -1 : slotOf(e.ids[i]);
            if (slot >= 0) {
                slotX[slot] = localX(s.x[i]);
                slotY[slot] = localY(s.y[i]);
                any = true;
            }
        }
        return any;
    }

    private void moveFingers(Event e, Sample s) {
        if (track(e, s)) {
            int all = 0;
            for (int n = 0; n < held.length; n++) {
                all |= held[n] ? 1 << n : 0;
            }
            sendTouch(-1, Protocol.TOUCH_MOVE, Protocol.TOUCH_MOVE, KEY_TOUCH_MOVE | all, s.timeMs);
        }
    }

    private void movePen(Event e, Sample s) {
        for (int i = 0; i < e.ids.length; i++) {
            if (e.pen[i] && penDown && e.ids[i] == penId) {
                penX = localX(s.x[i]);
                penY = localY(s.y[i]);
                sendPen(penX, penY, pressure(s.pressure[i]), true, false, KEY_PEN_CONTACT);
            }
        }
    }

    private void hover(Event e, Sample s) {
        for (int i = 0; i < e.ids.length; i++) {
            if (e.pen[i] && inside(s.x[i], s.y[i])) {
                liftPen();
                sendPen(localX(s.x[i]), localY(s.y[i]), 0, false, true, KEY_PEN_HOVER);
            }
        }
    }

    private void liftPen() {
        if (penDown) {
            penDown = false;
            sendPen(penX, penY, 0, false, false, SendQueue.CRITICAL);
        }
    }

    private void sendPen(int x, int y, float pressure, boolean contact, boolean hover, int key) {
        sink.send(Protocol.pen(width, height, x, y, pressure, contact, hover), key);
    }

    /** Sends all held fingers, the slot {@code primary} (if not -1) first. */
    private void sendTouch(int primary, int primaryAction, int otherAction, int key, long time) {
        int[] x = new int[Protocol.MAX_POINTERS];
        int[] y = new int[Protocol.MAX_POINTERS];
        int[] action = new int[Protocol.MAX_POINTERS];
        int[] id = new int[Protocol.MAX_POINTERS];
        int count = 0;
        for (int n = -1; n < held.length; n++) {
            int slot = n < 0 ? primary : n;
            if (slot < 0 || (n >= 0 && (n == primary || !held[n]))) {
                continue;
            }
            x[count] = slotX[slot];
            y[count] = slotY[slot];
            action[count] = n < 0 ? primaryAction : otherAction;
            id[count] = slot;
            count++;
        }
        if (count > 0) {
            sink.send(Protocol.touch(width, height, (int) time, count, x, y, action, id), key);
        }
    }

    private int slotOf(int id) {
        for (int n = 0; n < held.length; n++) {
            if (held[n] && pointerId[n] == id) {
                return n;
            }
        }
        return -1;
    }

    private boolean inside(float x, float y) {
        return x >= left && x < left + width && y >= top && y < top + height;
    }

    private int localX(float x) {
        return Math.max(0, Math.min(width - 1, Math.round(x - left)));
    }

    private int localY(float y) {
        return Math.max(0, Math.min(height - 1, Math.round(y - top)));
    }

    private static float pressure(float p) {
        return Math.max(MIN_PRESSURE, Math.min(1f, p));
    }
}
