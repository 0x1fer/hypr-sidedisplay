package io.github.hyprsidedisplay;

import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * Turns keys and text into KEYBOARD messages and remembers which keys are down on the computer.
 * Not thread safe (UI thread).
 *
 * <p>The server queues 256 keys and drops what does not fit, so only {@link #BURST} messages go
 * out per {@link #INTERVAL_MS}. The others wait here, all kinds in one queue to keep their order.
 */
final class KeyState {
    /** The values of android.view.KeyEvent. */
    static final int TAB = 61;
    static final int ENTER = 66;
    static final int DEL = 67;
    static final int FORWARD_DEL = 112;
    static final int Z = 54;
    static final int ALT_LEFT = 57;
    static final int ALT_RIGHT = 58;
    static final int SHIFT_LEFT = 59;
    static final int SHIFT_RIGHT = 60;
    static final int CTRL_LEFT = 113;
    static final int CTRL_RIGHT = 114;
    static final int META_LEFT = 117;
    static final int META_RIGHT = 118;
    /** With one of these held, Ctrl+Z would mean something else, such as redo. */
    private static final int[] NO_UNDO_WITH =
            {ALT_LEFT, ALT_RIGHT, SHIFT_LEFT, SHIFT_RIGHT, META_LEFT, META_RIGHT};

    static final int BURST = 16;
    static final int INTERVAL_MS = 50;
    /** Text that would make more messages than this wait is refused as a whole. */
    static final int MAX_PENDING = 10000;

    /** Runs a task later, on the thread that uses the KeyState. */
    interface Timer {
        void later(Runnable task, long millis);
    }

    private final InputMapper.Sink sink;
    private final Timer timer;
    private final Runnable refused;
    private final int burst;
    /** Key code to code point, in the order pressed. */
    private final Map<Integer, Integer> held = new LinkedHashMap<>();
    private final ArrayDeque<byte[]> pending = new ArrayDeque<>();
    private int sentInInterval;
    private boolean ticking;

    /** @param refused run when text is too long to be sent */
    KeyState(InputMapper.Sink sink, Timer timer, Runnable refused) {
        this(sink, timer, refused, BURST);
    }

    KeyState(InputMapper.Sink sink, Timer timer, Runnable refused, int burst) {
        this.sink = sink;
        this.timer = timer;
        this.refused = refused;
        this.burst = burst;
    }

    /**
     * Whether the key belongs to a keyboard and the computer knows it. Back, volume and other
     * system keys stay with Android.
     */
    static boolean forwardable(int code) {
        return (code >= 7 && code <= 16)          // digits
                || (code >= 19 && code <= 23)     // d-pad
                || (code >= 29 && code <= 62)     // letters, punctuation, Alt, Shift, Tab, Space
                || (code >= 66 && code <= 76)     // Enter, Backspace, punctuation
                || code == 92 || code == 93       // page up and down
                || (code >= 111 && code <= 118)   // Escape, Delete, Ctrl, locks, Meta
                || (code >= 120 && code <= 124)   // SysRq, Break, Home, End, Insert
                || (code >= 131 && code <= 158)   // F1-F12, number pad
                || code == 160;                   // number pad Enter
    }

    /** Whether the code point can be typed as a character. */
    static boolean printable(int c) {
        return c >= 0x20 && c <= Character.MAX_CODE_POINT && (c < 0x7f || c >= 0xa0)
                && (c < Character.MIN_SURROGATE || c > Character.MAX_SURROGATE);
    }

    /** A press or an automatic repeat. A repeat of a key that was released here is ignored. */
    void down(int code, int unicode, int repeat) {
        // No repeats behind a backlog: they would arrive long after the key was let go.
        if (repeat > 0 && (!held.containsKey(code) || !pending.isEmpty())) {
            return;
        }
        held.put(code, unicode);
        send(code, unicode, Protocol.KEY_DOWN);
    }

    void up(int code) {
        Integer unicode = held.remove(code);
        if (unicode != null) {
            send(code, unicode, Protocol.KEY_UP);
        }
    }

    /** Releases the last pressed first, so that modifiers go after the keys they modify. */
    void releaseAll() {
        List<Integer> codes = new ArrayList<>(held.keySet());
        for (int i = codes.size() - 1; i >= 0; i--) {
            up(codes.get(i));
        }
    }

    /** Drops what is waiting and releases all keys at once: the session is ending. */
    void cancel() {
        pending.clear();
        sentInInterval = 0;
        releaseAll();
    }

    /** Press and release in one message. */
    void stroke(int code) {
        send(code, 0, Protocol.KEY_STROKE);
    }

    /**
     * Ctrl+Z, in line with the other keys. A Ctrl that is held stays down; while Z itself, Shift,
     * Alt or Meta is held nothing is sent.
     */
    void undo() {
        if (held.containsKey(Z)) {
            return;
        }
        for (int code : NO_UNDO_WITH) {
            if (held.containsKey(code)) {
                return;
            }
        }
        boolean control = held.containsKey(CTRL_LEFT) || held.containsKey(CTRL_RIGHT);
        if (!control) {
            down(CTRL_LEFT, 0, 0);
        }
        stroke(Z);
        if (!control) {
            up(CTRL_LEFT);
        }
    }

    /** False if the text was too long: then none of it is sent. */
    boolean type(String text) {
        List<byte[]> messages = new ArrayList<>();
        for (int i = 0; i < text.length(); ) {
            int c = text.codePointAt(i);
            i += Character.charCount(c);
            if (c == '\n') {
                messages.add(Protocol.key(ENTER, 0, Protocol.KEY_STROKE));
            } else if (c == '\t') {
                messages.add(Protocol.key(TAB, 0, Protocol.KEY_STROKE));
            } else if (printable(c)) {
                messages.add(Protocol.key(0, c, Protocol.KEY_CHARACTER));
            }
        }
        if (pending.size() + messages.size() > MAX_PENDING) {
            refused.run();
            return false;
        }
        for (byte[] message : messages) {
            send(message);
        }
        return true;
    }

    private void send(int code, int unicode, int flags) {
        send(Protocol.key(code, unicode, flags));
    }

    private void send(byte[] message) {
        if (!ticking) {
            ticking = true;
            sentInInterval = 0;
            timer.later(this::tick, INTERVAL_MS);
        }
        if (pending.isEmpty() && sentInInterval < burst) {
            sentInInterval++;
            sink.send(message, SendQueue.CRITICAL);
        } else {
            pending.add(message);
        }
    }

    private void tick() {
        sentInInterval = 0;
        while (sentInInterval < burst && !pending.isEmpty()) {
            sentInInterval++;
            sink.send(pending.poll(), SendQueue.CRITICAL);
        }
        ticking = sentInInterval > 0;
        if (ticking) {
            timer.later(this::tick, INTERVAL_MS);
        }
    }
}
