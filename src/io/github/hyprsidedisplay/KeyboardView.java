package io.github.hyprsidedisplay;

import android.content.Context;
import android.text.InputType;
import android.text.Selection;
import android.text.SpannableStringBuilder;
import android.view.KeyEvent;
import android.view.View;
import android.view.inputmethod.BaseInputConnection;
import android.view.inputmethod.EditorInfo;
import android.view.inputmethod.InputConnection;
import android.view.inputmethod.InputMethodManager;

import java.util.function.Predicate;

/**
 * An invisible text field for the soft keyboard. What the input method does to its buffer is
 * typed on the computer.
 */
final class KeyboardView extends View {
    /** The buffer is emptied beyond this length. */
    private static final int MAX_BUFFER = 500;

    private final KeyState keys;
    private final Predicate<KeyEvent> hardwareKey;
    private Typing typing;

    /** @param hardwareKey forwards a key of a physical keyboard; false if it is not one to send */
    KeyboardView(Context context, KeyState keys, Predicate<KeyEvent> hardwareKey) {
        super(context);
        this.keys = keys;
        this.hardwareKey = hardwareKey;
    }

    void show() {
        setFocusable(true);
        setFocusableInTouchMode(true);
        requestFocus();
        post(() -> inputMethods().showSoftInput(this, 0));
    }

    void hide() {
        inputMethods().hideSoftInputFromWindow(getWindowToken(), 0);
    }

    /** The computer's cursor may have moved: what was typed so far is not to be edited. */
    void forget() {
        if (typing != null && typing.text.length() > 0) {
            typing.text.clear();
            typing.mirror.adopt("");
            inputMethods().restartInput(this);
        }
    }

    private InputMethodManager inputMethods() {
        return getContext().getSystemService(InputMethodManager.class);
    }

    /** Takes physical keys before the input method can turn them into text. */
    @Override
    public boolean onKeyPreIme(int keyCode, KeyEvent event) {
        return hardwareKey.test(event) || super.onKeyPreIme(keyCode, event);
    }

    @Override
    public boolean onCheckIsTextEditor() {
        return isFocusable();
    }

    @Override
    public InputConnection onCreateInputConnection(EditorInfo info) {
        // The password variation is what reliably turns suggestions and correction off.
        info.inputType = InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
                | InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD;
        info.imeOptions = EditorInfo.IME_ACTION_NONE | EditorInfo.IME_FLAG_NO_ENTER_ACTION
                | EditorInfo.IME_FLAG_NO_EXTRACT_UI | EditorInfo.IME_FLAG_NO_FULLSCREEN
                | EditorInfo.IME_FLAG_NO_PERSONALIZED_LEARNING;
        info.initialSelStart = 0;
        info.initialSelEnd = 0;
        typing = new Typing();
        return typing;
    }

    private final class Typing extends BaseInputConnection {
        final SpannableStringBuilder text = new SpannableStringBuilder();
        final TextMirror mirror = new TextMirror(keys);

        Typing() {
            super(KeyboardView.this, true);
            Selection.setSelection(text, 0);
        }

        @Override
        public android.text.Editable getEditable() {
            return text;
        }

        private void sync() {
            boolean typed = mirror.update(text.toString());
            if (!typed || (text.length() > MAX_BUFFER && getComposingSpanStart(text) < 0)) {
                KeyboardView.this.post(KeyboardView.this::forget);
            }
        }

        @Override
        public boolean commitText(CharSequence value, int newCursorPosition) {
            boolean result = super.commitText(value, newCursorPosition);
            sync();
            return result;
        }

        @Override
        public boolean setComposingText(CharSequence value, int newCursorPosition) {
            boolean result = super.setComposingText(value, newCursorPosition);
            sync();
            return result;
        }

        /** Catches edits made through other methods. */
        @Override
        public boolean endBatchEdit() {
            sync();
            return super.endBatchEdit();
        }

        @Override
        public boolean deleteSurroundingText(int before, int after) {
            int cursor = Math.max(0, Selection.getSelectionStart(text));
            int end = Math.max(cursor, Selection.getSelectionEnd(text));
            int missingBefore = before - cursor;
            int missingAfter = after - (text.length() - end);
            boolean composing = getComposingSpanStart(text) >= 0;
            boolean result = super.deleteSurroundingText(before, after);
            sync();
            if (!composing) {
                deleteBeyondBuffer(missingBefore, missingAfter);
            }
            return result;
        }

        @Override
        public boolean deleteSurroundingTextInCodePoints(int before, int after) {
            int cursor = Math.max(0, Selection.getSelectionStart(text));
            int end = Math.max(cursor, Selection.getSelectionEnd(text));
            int missingBefore = before - Character.codePointCount(text, 0, cursor);
            int missingAfter = after - Character.codePointCount(text, end, text.length());
            boolean composing = getComposingSpanStart(text) >= 0;
            boolean result = super.deleteSurroundingTextInCodePoints(before, after);
            sync();
            if (!composing) {
                deleteBeyondBuffer(missingBefore, missingAfter);
            }
            return result;
        }

        /** Deleting text the buffer never had, for example what was there before. */
        private void deleteBeyondBuffer(int before, int after) {
            for (int i = 0; i < Math.min(before, MAX_BUFFER); i++) {
                keys.stroke(KeyState.DEL);
            }
            for (int i = 0; i < Math.min(after, MAX_BUFFER); i++) {
                keys.stroke(KeyState.FORWARD_DEL);
            }
        }

        /** Keys of the soft keyboard. They are not passed on to the view hierarchy. */
        @Override
        public boolean sendKeyEvent(KeyEvent event) {
            int code = event.getKeyCode();
            int unicode = event.getUnicodeChar();
            boolean shortcut = event.isCtrlPressed() || event.isAltPressed()
                    || event.isMetaPressed();
            if (KeyState.printable(unicode) && !shortcut) {
                // As a character: the computer's layout may differ from the key's.
                if (event.getAction() == KeyEvent.ACTION_DOWN) {
                    finishComposingText(); // the key adds to the text, it does not replace it
                    commitText(new String(Character.toChars(unicode)), 1);
                }
            } else if (KeyState.forwardable(code)) {
                if (event.getAction() == KeyEvent.ACTION_DOWN) {
                    keys.down(code, unicode, 0);
                    int cursor = Selection.getSelectionStart(text);
                    if (code == KeyState.DEL && cursor > 0) {
                        String head = text.subSequence(0, cursor).toString();
                        text.delete(TextMirror.lastClusterStart(head), cursor);
                        mirror.adopt(text.toString());
                    }
                } else if (event.getAction() == KeyEvent.ACTION_UP) {
                    keys.up(code);
                }
            }
            return true;
        }

        @Override
        public boolean performEditorAction(int action) {
            keys.stroke(KeyState.ENTER);
            return true;
        }
    }
}
