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
    static final int HOVER_EXIT = 10;
    static final int BUTTON_PRESS = 11;
    static final int BUTTON_RELEASE = 12;

    private static final int KEY_TOUCH_MOVE = 0x100;
    /** The pen's flags are added, so that moves with different flags are not merged. */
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
        /** Degrees, see {@link PenData#tiltX}. */
        final float[] tiltX;
        final float[] tiltY;

        Sample(long timeMs, float[] x, float[] y, float[] pressure) {
            this(timeMs, x, y, pressure, new float[x.length], new float[x.length]);
        }

        Sample(long timeMs, float[] x, float[] y, float[] pressure, float[] tiltX,
                float[] tiltY) {
            this.timeMs = timeMs;
            this.x = x;
            this.y = y;
            this.pressure = pressure;
            this.tiltX = tiltX;
            this.tiltY = tiltY;
        }
    }

    static final class Event {
        final int action;
        final int actionIndex;
        final int[] ids;
        final boolean[] pen;
        /** Eraser and buttons of the pen, see {@link PenData#flags}. */
        final int penFlags;
        /** Oldest first; the last one is the current sample. */
        final Sample[] samples;

        Event(int action, int actionIndex, int[] ids, boolean[] pen, Sample... samples) {
            this(action, actionIndex, ids, pen, 0, samples);
        }

        Event(int action, int actionIndex, int[] ids, boolean[] pen, int penFlags,
                Sample... samples) {
            this.action = action;
            this.actionIndex = actionIndex;
            this.ids = ids;
            this.pen = pen;
            this.penFlags = penFlags;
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
    private boolean penHovering;
    /** A hover ended; unless the pen touches or hovers again it has left. */
    private boolean leavePending;
    /** Whether the last handled event started that wait. */
    private boolean leaveStarted;
    private int penId;
    private int penX;
    private int penY;
    private float penTiltX;
    private float penTiltY;
    private int penFlags;
    private float penPressure;
    /** The eraser chosen by a double tap, and whether the messages carry it already. */
    private boolean eraserWanted;
    private boolean eraser;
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
        leaveStarted = false;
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
        if (e.action != HOVER_EXIT && hasPen(e)) {
            leavePending = false;
        }
        switch (e.action) {
            case DOWN:
                liftAll(); // anything still held here was never lifted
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
                liftAll();
                break;
            case CANCEL:
                penFlags &= PenData.ERASER;
                liftAll();
                break;
            case HOVER_ENTER:
            case HOVER_MOVE:
                for (Sample s : e.samples) {
                    hover(e, s);
                }
                break;
            case HOVER_EXIT:
                // Android also ends the hover just before a touch: see penLeft.
                leavePending = penHovering && hasPen(e);
                leaveStarted = leavePending;
                break;
            case BUTTON_PRESS:
            case BUTTON_RELEASE:
                buttons(e, now);
                break;
            default:
                break;
        }
    }

    /**
     * Whether the last event asks for {@link #penLeft} shortly. Events that do not leave a
     * running timer alone, so that moving fingers cannot put it off.
     */
    boolean startsLeaveTimer() {
        return leaveStarted;
    }

    /** Whether a hover has ended and nothing of the pen has followed. */
    boolean leavePending() {
        return leavePending;
    }

    /** Reports that the pen left, if nothing followed the end of its hover. */
    void penLeft() {
        if (leavePending) {
            leave();
        }
    }

    /** Lifts every finger and the pen, releases its buttons and takes it out of range. */
    void releaseAll() {
        penFlags &= PenData.ERASER;
        liftAll();
        if (penHovering) {
            leave();
        }
    }

    /**
     * Switches all pen messages between pen and eraser. While the pen touches, the switch waits
     * until it is lifted.
     *
     * @return whether the eraser is chosen now
     */
    boolean toggleEraser() {
        eraserWanted = !eraserWanted;
        if (!penDown) {
            eraser = eraserWanted;
        }
        return eraserWanted;
    }

    /**
     * Presses and releases the button that right clicks, at the pen's last position.
     *
     * @return false if the pen is not in range
     */
    boolean rightClick() {
        if (!penDown && !penHovering) {
            return false;
        }
        int flags = penFlags;
        float pressure = penDown ? penPressure : 0;
        penFlags = flags | PenData.BUTTON_SECONDARY;
        sendPen(pressure, penDown, !penDown, SendQueue.CRITICAL);
        penFlags = flags;
        sendPen(pressure, penDown, !penDown, SendQueue.CRITICAL);
        return true;
    }

    private void liftAll() {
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
            takePen(e, s, i);
            sendPen(0, false, true, SendQueue.CRITICAL);
            sendPen(pressure(s.pressure[i]), true, false, SendQueue.CRITICAL);
            penDown = true;
            penHovering = false;
            penId = e.ids[i];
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
                takePen(e, s, i);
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
                takePen(e, s, i);
                sendPen(pressure(s.pressure[i]), true, false, KEY_PEN_CONTACT | flags());
            }
        }
    }

    private void hover(Event e, Sample s) {
        for (int i = 0; i < e.ids.length; i++) {
            if (e.pen[i] && inside(s.x[i], s.y[i])) {
                liftPen();
                takePen(e, s, i);
                penHovering = true;
                sendPen(0, false, true, KEY_PEN_HOVER | flags());
            }
        }
    }

    /** A button changed while the pen did not necessarily move. */
    private void buttons(Event e, Sample s) {
        for (int i = 0; i < e.ids.length; i++) {
            if (!e.pen[i]) {
                continue;
            }
            if (penDown && e.ids[i] == penId) {
                takePen(e, s, i);
                sendPen(pressure(s.pressure[i]), true, false, SendQueue.CRITICAL);
            } else if (!penDown && penHovering && inside(s.x[i], s.y[i])) {
                takePen(e, s, i);
                sendPen(0, false, true, SendQueue.CRITICAL);
            }
        }
    }

    private void takePen(Event e, Sample s, int i) {
        penX = localX(s.x[i]);
        penY = localY(s.y[i]);
        penTiltX = s.tiltX[i];
        penTiltY = s.tiltY[i];
        penPressure = pressure(s.pressure[i]);
        penFlags = e.penFlags;
    }

    private void liftPen() {
        if (penDown) {
            penDown = false;
            sendPen(0, false, false, SendQueue.CRITICAL);
            eraser = eraserWanted;
        }
    }

    private void leave() {
        leavePending = false;
        penHovering = false;
        penFlags = (penFlags & PenData.ERASER) | PenData.LEFT_RANGE;
        sendPen(0, false, false, SendQueue.CRITICAL);
    }

    private void sendPen(float pressure, boolean contact, boolean hover, int key) {
        sink.send(Protocol.pen(width, height, penX, penY, pressure, contact, hover,
                penTiltX, penTiltY, flags()), key);
    }

    /** As reported by Android, plus the chosen eraser. */
    private int flags() {
        return penFlags | (eraser ? PenData.ERASER : 0);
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

    private static boolean hasPen(Event e) {
        for (boolean pen : e.pen) {
            if (pen) {
                return true;
            }
        }
        return false;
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
