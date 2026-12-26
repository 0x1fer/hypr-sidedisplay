package io.github.hyprsidedisplay;

import android.content.Context;
import android.widget.Button;
import android.widget.LinearLayout;

/** The small bar of the first back press. Touches and hovering on it stay on the tablet. */
final class QuickBar extends LinearLayout {
    private final Button sound;

    QuickBar(Context context, Runnable keyboard, Runnable toggleSound, Runnable statistics,
            Runnable disconnect) {
        super(context);
        setBackgroundColor(0xc0000000);
        setPadding(8, 8, 8, 8);
        setClickable(true);
        setOnHoverListener((v, event) -> true);
        add("Keyboard", keyboard);
        sound = add("", toggleSound);
        setSound(false);
        add("Statistics", statistics);
        add("Disconnect", disconnect);
    }

    void setSound(boolean on) {
        sound.setText(on ? "Sound: on" : "Sound: off");
    }

    private Button add(String label, Runnable action) {
        Button button = new Button(getContext());
        button.setAllCaps(false);
        button.setText(label);
        button.setOnClickListener(v -> action.run());
        addView(button);
        return button;
    }
}
