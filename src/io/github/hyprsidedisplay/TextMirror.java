package io.github.hyprsidedisplay;

/**
 * Keeps the computer's text in step with the soft keyboard's edit buffer: after every change
 * only the difference is sent, as Backspaces and characters. So composing text is never typed
 * twice, whatever the input method does with it. Not thread safe (UI thread).
 */
final class TextMirror {
    private static final int ZERO_WIDTH_JOINER = 0x200d;

    private final KeyState keys;
    private String sent = "";

    TextMirror(KeyState keys) {
        this.keys = keys;
    }

    /**
     * The buffer now reads {@code now}. False if the new text was too long to be sent: the
     * buffer then no longer says what the computer has and must be forgotten.
     */
    boolean update(String now) {
        int common = 0;
        while (common < sent.length() && common < now.length()
                && sent.codePointAt(common) == now.codePointAt(common)) {
            common += Character.charCount(sent.codePointAt(common));
        }
        // One Backspace removes a whole cluster: keep only those that did not change.
        int keep = 0;
        int removed = 0;
        for (int at = 0; at < sent.length(); ) {
            at = clusterEnd(sent, at);
            if (at <= common) {
                keep = at;
            } else {
                removed++;
            }
        }
        for (int i = 0; i < removed; i++) {
            keys.stroke(KeyState.DEL);
        }
        boolean typed = keys.type(now.substring(keep));
        sent = now; // also if refused: it is not offered again
        return typed;
    }

    /** The buffer changed in a way the computer already knows about. */
    void adopt(String now) {
        sent = now;
    }

    /** Where the last cluster of {@code text} starts. */
    static int lastClusterStart(String text) {
        int start = 0;
        for (int at = 0; at < text.length(); at = clusterEnd(text, at)) {
            start = at;
        }
        return start;
    }

    /**
     * The end of what one Backspace removes: a code point with its combining marks and emoji
     * modifiers, an emoji joined sequence or a flag.
     */
    private static int clusterEnd(String s, int at) {
        int first = s.codePointAt(at);
        int i = at + Character.charCount(first);
        if (regionalIndicator(first) && i < s.length() && regionalIndicator(s.codePointAt(i))) {
            i += 2;
        }
        while (i < s.length()) {
            int c = s.codePointAt(i);
            if (c == ZERO_WIDTH_JOINER) {
                i++;
                if (i < s.length()) {
                    i += Character.charCount(s.codePointAt(i));
                }
            } else if (extending(c)) {
                i += Character.charCount(c);
            } else {
                break;
            }
        }
        return i;
    }

    private static boolean regionalIndicator(int c) {
        return c >= 0x1f1e6 && c <= 0x1f1ff;
    }

    private static boolean extending(int c) {
        int type = Character.getType(c);
        return type == Character.NON_SPACING_MARK || type == Character.ENCLOSING_MARK
                || type == Character.COMBINING_SPACING_MARK
                || (c >= 0x1f3fb && c <= 0x1f3ff)    // skin tones
                || (c >= 0xe0020 && c <= 0xe007f);   // tags
    }
}
