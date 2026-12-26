package io.github.hyprsidedisplay;

import android.app.Activity;
import android.app.PendingIntent;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.SharedPreferences;
import android.graphics.Insets;
import android.hardware.usb.UsbAccessory;
import android.hardware.usb.UsbManager;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.text.InputType;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowInsets;
import android.view.inputmethod.EditorInfo;
import android.widget.AdapterView;
import android.widget.ArrayAdapter;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.SeekBar;
import android.widget.Spinner;
import android.widget.TextView;

import java.util.List;
import java.util.function.IntUnaryOperator;

/** Server address, stream settings and the way in over USB. */
public final class ConnectActivity extends Activity {
    private static final Integer[] FPS_CHOICES = {60, 90, 120};
    private static final String ACTION_USB_PERMISSION =
            "io.github.hyprsidedisplay.USB_PERMISSION";
    private static final long USB_POLL_MS = 1000;

    private SharedPreferences prefs;
    private EditText address;
    private Spinner fps;
    private SeekBar quality;
    private Spinner penTap;
    private LinearLayout recent;
    private Button usbButton;
    private final Handler ui = new Handler(Looper.getMainLooper());

    /** Android tells running apps nothing when an accessory appears, so the list is polled. */
    private final Runnable usbPoll = new Runnable() {
        @Override
        public void run() {
            boolean attached =
                    UsbAccessories.find(UsbAccessories.manager(ConnectActivity.this)) != null;
            usbButton.setVisibility(attached ? View.VISIBLE : View.GONE);
            if (!attached) {
                UsbAccessories.unplugged();
            }
            ui.postDelayed(this, USB_POLL_MS);
        }
    };

    private final BroadcastReceiver permission = new BroadcastReceiver() {
        @Override
        public void onReceive(Context context, Intent intent) {
            UsbManager manager = UsbAccessories.manager(context);
            UsbAccessory accessory = UsbAccessories.find(manager);
            if (accessory != null && manager.hasPermission(accessory)) {
                startUsb();
            }
        }
    };

    /** A USB session with the saved settings. */
    static Intent usbSession(Context context) {
        SharedPreferences saved = context.getSharedPreferences("settings", MODE_PRIVATE);
        return new Intent(context, DisplayActivity.class)
                .putExtra(DisplayActivity.EXTRA_USB, true)
                .putExtra(DisplayActivity.EXTRA_FPS, saved.getInt("fps", 60))
                .putExtra(DisplayActivity.EXTRA_QUALITY, saved.getInt("quality", 70));
    }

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

        usbButton = new Button(this);
        usbButton.setText("Connect over USB");
        usbButton.setVisibility(View.GONE);
        usbButton.setOnClickListener(v -> connectUsb());
        column.addView(usbButton);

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
        fps.setOnItemSelectedListener(saveChoice("fps", position -> FPS_CHOICES[position]));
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
                if (fromUser) {
                    prefs.edit().putInt("quality", value).apply();
                }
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

        column.addView(label("Pen double tap"));
        penTap = new Spinner(this);
        ArrayAdapter<String> actions = new ArrayAdapter<>(this,
                android.R.layout.simple_spinner_item, PenTap.names());
        actions.setDropDownViewResource(android.R.layout.simple_spinner_dropdown_item);
        penTap.setAdapter(actions);
        penTap.setSelection(PenTap.valid(prefs.getInt("penTap", PenTap.ERASER)));
        penTap.setOnItemSelectedListener(saveChoice("penTap", PenTap::valid));
        column.addView(penTap);

        column.addView(label("Recent"));
        recent = new LinearLayout(this);
        recent.setOrientation(LinearLayout.VERTICAL);
        column.addView(recent);

        ScrollView scroll = new ScrollView(this);
        scroll.addView(column, new ViewGroup.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT));
        scroll.setOnApplyWindowInsetsListener(ConnectActivity::pad);
        setContentView(scroll);

        IntentFilter filter = new IntentFilter(ACTION_USB_PERMISSION);
        if (Build.VERSION.SDK_INT >= 33) {
            registerReceiver(permission, filter, Context.RECEIVER_NOT_EXPORTED);
        } else {
            registerReceiver(permission, filter);
        }
    }

    @Override
    protected void onDestroy() {
        unregisterReceiver(permission);
        super.onDestroy();
    }

    @Override
    protected void onPause() {
        ui.removeCallbacks(usbPoll);
        super.onPause();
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

    /** Saves a choice at once: an automatic USB connection reads it without this form. */
    private AdapterView.OnItemSelectedListener saveChoice(String key, IntUnaryOperator value) {
        return new AdapterView.OnItemSelectedListener() {
            @Override
            public void onItemSelected(AdapterView<?> parent, View view, int position, long id) {
                prefs.edit().putInt(key, value.applyAsInt(position)).apply();
            }

            @Override
            public void onNothingSelected(AdapterView<?> parent) {
            }
        };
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
        usbPoll.run();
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
        int rate = saveSettings();
        prefs.edit()
                .putString("recent", Address.remember(prefs.getString("recent", ""), text))
                .apply();
        startActivity(new Intent(this, DisplayActivity.class)
                .putExtra(DisplayActivity.EXTRA_HOST, parsed.host)
                .putExtra(DisplayActivity.EXTRA_PORT, parsed.port)
                .putExtra(DisplayActivity.EXTRA_FPS, rate)
                .putExtra(DisplayActivity.EXTRA_QUALITY, quality.getProgress()));
    }

    /** Stores what the form says and returns the frame rate. */
    private int saveSettings() {
        int rate = FPS_CHOICES[Math.max(0, fps.getSelectedItemPosition())];
        prefs.edit().putInt("fps", rate).putInt("quality", quality.getProgress())
                .putInt("penTap", PenTap.valid(penTap.getSelectedItemPosition())).apply();
        return rate;
    }

    private void connectUsb() {
        UsbManager manager = UsbAccessories.manager(this);
        UsbAccessory accessory = UsbAccessories.find(manager);
        if (accessory == null) {
            return;
        }
        if (manager.hasPermission(accessory)) {
            startUsb();
            return;
        }
        // Mutable: the system adds the answer to the intent, which names this app.
        PendingIntent answer = PendingIntent.getBroadcast(this, 0,
                new Intent(ACTION_USB_PERMISSION).setPackage(getPackageName()),
                Build.VERSION.SDK_INT >= 31 ? PendingIntent.FLAG_MUTABLE : 0);
        manager.requestPermission(accessory, answer);
    }

    private void startUsb() {
        if (!DisplayActivity.sessionRunning()) {
            saveSettings();
            startActivity(usbSession(this));
        }
    }
}
