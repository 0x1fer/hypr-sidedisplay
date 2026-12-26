package io.github.hyprsidedisplay;

import android.app.Activity;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.Insets;
import android.os.Build;
import android.os.Bundle;
import android.text.InputType;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowInsets;
import android.view.inputmethod.EditorInfo;
import android.widget.ArrayAdapter;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.SeekBar;
import android.widget.Spinner;
import android.widget.TextView;

import java.util.List;

/** Server address and stream settings. */
public final class ConnectActivity extends Activity {
    private static final Integer[] FPS_CHOICES = {60, 90, 120};

    private SharedPreferences prefs;
    private EditText address;
    private Spinner fps;
    private SeekBar quality;
    private LinearLayout recent;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        prefs = getSharedPreferences("settings", MODE_PRIVATE);

        LinearLayout column = new LinearLayout(this);
        column.setOrientation(LinearLayout.VERTICAL);
        int padding = Math.round(24 * getResources().getDisplayMetrics().density);
        column.setPadding(padding, padding, padding, padding);

        address = new EditText(this);
        address.setHint("Address, e.g. 192.168.1.10 or host:28252");
        address.setSingleLine(true);
        address.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        address.setImeOptions(EditorInfo.IME_ACTION_GO);
        address.setOnEditorActionListener((v, action, event) -> {
            if (action != EditorInfo.IME_ACTION_GO) {
                return false;
            }
            connect();
            return true;
        });
        column.addView(address);

        Button button = new Button(this);
        button.setText("Connect");
        button.setOnClickListener(v -> connect());
        column.addView(button);

        column.addView(label("Frame rate"));
        fps = new Spinner(this);
        ArrayAdapter<Integer> choices = new ArrayAdapter<>(this,
                android.R.layout.simple_spinner_item, FPS_CHOICES);
        choices.setDropDownViewResource(android.R.layout.simple_spinner_dropdown_item);
        fps.setAdapter(choices);
        int savedFps = prefs.getInt("fps", 60);
        for (int i = 0; i < FPS_CHOICES.length; i++) {
            if (FPS_CHOICES[i] == savedFps) {
                fps.setSelection(i);
            }
        }
        column.addView(fps);

        TextView qualityLabel = label("");
        column.addView(qualityLabel);
        quality = new SeekBar(this);
        quality.setMin(1);
        quality.setMax(100);
        quality.setOnSeekBarChangeListener(new SeekBar.OnSeekBarChangeListener() {
            @Override
            public void onProgressChanged(SeekBar bar, int value, boolean fromUser) {
                qualityLabel.setText("Quality: " + value);
            }

            @Override
            public void onStartTrackingTouch(SeekBar bar) {
            }

            @Override
            public void onStopTrackingTouch(SeekBar bar) {
            }
        });
        int savedQuality = prefs.getInt("quality", 70);
        qualityLabel.setText("Quality: " + savedQuality);
        quality.setProgress(savedQuality);
        column.addView(quality);

        column.addView(label("Recent"));
        recent = new LinearLayout(this);
        recent.setOrientation(LinearLayout.VERTICAL);
        column.addView(recent);

        ScrollView scroll = new ScrollView(this);
        scroll.addView(column, new ViewGroup.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT));
        scroll.setOnApplyWindowInsetsListener(ConnectActivity::pad);
        setContentView(scroll);
    }

    /** Keeps the form clear of the system bars, the cutout and the keyboard. */
    @SuppressWarnings("deprecation")
    private static WindowInsets pad(View view, WindowInsets insets) {
        if (Build.VERSION.SDK_INT >= 30) {
            Insets i = insets.getInsets(WindowInsets.Type.systemBars()
                    | WindowInsets.Type.displayCutout() | WindowInsets.Type.ime());
            view.setPadding(i.left, i.top, i.right, i.bottom);
        } else {
            view.setPadding(insets.getSystemWindowInsetLeft(), insets.getSystemWindowInsetTop(),
                    insets.getSystemWindowInsetRight(), insets.getSystemWindowInsetBottom());
        }
        return insets;
    }

    private TextView label(String text) {
        TextView view = new TextView(this);
        view.setText(text);
        view.setPadding(0, 32, 0, 8);
        return view;
    }

    @Override
    protected void onResume() {
        super.onResume();
        List<String> entries = Address.recent(prefs.getString("recent", ""));
        if (address.getText().length() == 0 && !entries.isEmpty()) {
            address.setText(entries.get(0));
        }
        recent.removeAllViews();
        for (String entry : entries) {
            Button button = new Button(this);
            button.setAllCaps(false);
            button.setText(entry);
            button.setOnClickListener(v -> {
                address.setText(entry);
                connect();
            });
            recent.addView(button);
        }
    }

    private void connect() {
        String text = address.getText().toString().trim();
        Address parsed = Address.parse(text);
        if (parsed == null) {
            address.setError("Enter a host name or IP address, optionally with :port");
            return;
        }
        int rate = FPS_CHOICES[Math.max(0, fps.getSelectedItemPosition())];
        prefs.edit()
                .putString("recent", Address.remember(prefs.getString("recent", ""), text))
                .putInt("fps", rate)
                .putInt("quality", quality.getProgress())
                .apply();
        startActivity(new Intent(this, DisplayActivity.class)
                .putExtra(DisplayActivity.EXTRA_HOST, parsed.host)
                .putExtra(DisplayActivity.EXTRA_PORT, parsed.port)
                .putExtra(DisplayActivity.EXTRA_FPS, rate)
                .putExtra(DisplayActivity.EXTRA_QUALITY, quality.getProgress()));
    }
}
