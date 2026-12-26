package io.github.hyprsidedisplay;

import android.app.Activity;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.hardware.usb.UsbManager;
import android.media.AudioManager;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.util.Log;
import android.view.Display;
import android.view.Gravity;
import android.view.InputDevice;
import android.view.KeyCharacterMap;
import android.view.KeyEvent;
import android.view.MotionEvent;
import android.view.SurfaceHolder;
import android.view.SurfaceView;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowInsets;
import android.view.WindowInsetsController;
import android.view.WindowManager;
import android.widget.FrameLayout;
import android.widget.TextView;
import android.widget.Toast;

import java.util.UUID;

/** The full screen remote display. */
public final class DisplayActivity extends Activity implements SurfaceHolder.Callback {
    static final String EXTRA_HOST = "host";
    static final String EXTRA_PORT = "port";
    static final String EXTRA_FPS = "fps";
    static final String EXTRA_QUALITY = "quality";
    /** Boolean: over the USB accessory; host and port are not used then. */
    static final String EXTRA_USB = "usb";

    private static final String TAG = "sidedisplay";
    private static final long BAR_MS = 4000;
    /** A hover that is not followed by anything for this long has left the range. */
    private static final long PEN_LEAVE_MS = 50;
    /** Sent by Huawei tablets for a double tap on the M-Pencil. */
    private static final String ACTION_PEN_DOUBLE_TAP =
            "com.huawei.stylus.action.BUTTON_DOUBLE_PRESSED";

    private static DisplayActivity latest; // UI thread only

    private final Handler ui = new Handler(Looper.getMainLooper());
    private final Stats stats = new Stats();
    private final Object decoderLock = new Object();
    private VideoDecoder decoder;           // guarded by decoderLock
    private volatile Connection connection;
    private volatile boolean connectionClosed;
    private volatile String fatalError;
    private volatile int pictureWidth;
    private volatile int pictureHeight;
    private volatile boolean statusVisible = true;
    private final StreamControl stream = new StreamControl(play -> {
        Connection c = connection;
        if (c != null) {
            c.sendStreamState(play);
        }
    });

    private PictureLayout layout;
    private SurfaceView surfaceView;
    private TextView status;
    private TextView statsView;
    private InputMapper input;
    private KeyState keys;
    private KeyboardView keyboard;
    private QuickBar bar;
    private SoundSwitch sound;
    private volatile AudioPlayer player;
    private int reportedWidth;
    private int reportedHeight;
    private float refreshRate;
    private long lastReport;
    private boolean unbufferedRequested;
    private boolean usb;
    private BroadcastReceiver unplugged;
    private PenTap penTap;
    private Toast penToast;
    private volatile boolean frameSeen;   // the computer approved the session
    private volatile boolean hidden;      // the computer hid the display

    private final BroadcastReceiver doubleTap = new BroadcastReceiver() {
        @Override
        public void onReceive(Context context, Intent intent) {
            penDoubleTapped();
        }
    };

    /** Whether a display is up whose connection has not ended. */
    static boolean sessionRunning() {
        return latest != null && !latest.isFinishing() && !latest.connectionClosed;
    }

    /** Keeps the surface at the picture's aspect ratio. */
    private final class PictureLayout extends FrameLayout {
        PictureLayout(Context context) {
            super(context);
        }

        @Override
        protected void onLayout(boolean changed, int l, int t, int r, int b) {
            super.onLayout(changed, l, t, r, b);
            int[] rect = InputMapper.fit(r - l, b - t, pictureWidth, pictureHeight);
            surfaceView.measure(MeasureSpec.makeMeasureSpec(rect[2], MeasureSpec.EXACTLY),
                    MeasureSpec.makeMeasureSpec(rect[3], MeasureSpec.EXACTLY));
            surfaceView.layout(rect[0], rect[1], rect[0] + rect[2], rect[1] + rect[3]);
            input.setViewport(rect[0], rect[1], rect[2], rect[3]);
        }
    }

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        latest = this;
        usb = getIntent().getBooleanExtra(EXTRA_USB, false);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        chooseDisplayMode();
        pictureWidth = reportedWidth;
        pictureHeight = reportedHeight;

        input = new InputMapper(this::send);
        keys = new KeyState(this::send, (task, millis) -> ui.postDelayed(task, millis),
                () -> Toast.makeText(this, "Text too long, it was not sent",
                        Toast.LENGTH_LONG).show());
        sound = new SoundSwitch(soundOutput());
        penTap = new PenTap(getSharedPreferences("settings", MODE_PRIVATE)
                .getInt("penTap", PenTap.ERASER));

        layout = new PictureLayout(this);
        layout.setBackgroundColor(Color.BLACK);
        surfaceView = new SurfaceView(this);
        surfaceView.getHolder().addCallback(this);
        layout.addView(surfaceView);
        keyboard = new KeyboardView(this, keys, this::forwardKey);
        layout.addView(keyboard, new FrameLayout.LayoutParams(1, 1));

        status = new TextView(this);
        status.setTextColor(Color.WHITE);
        status.setTextSize(18);
        status.setGravity(Gravity.CENTER);
        status.setText("Connecting\u2026");
        layout.addView(status, new FrameLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.CENTER));

        statsView = new TextView(this);
        statsView.setTextColor(Color.WHITE);
        statsView.setBackgroundColor(0x80000000);
        statsView.setTextSize(11);
        statsView.setPadding(12, 6, 12, 6);
        statsView.setText(linkName() + "  \u2715");
        statsView.setOnClickListener(v -> v.setVisibility(View.GONE));
        FrameLayout.LayoutParams corner = new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT,
                Gravity.TOP | Gravity.CENTER_HORIZONTAL);
        layout.addView(statsView, corner);
        addBar();

        layout.setOnTouchListener((v, event) -> {
            if (event.getActionMasked() == MotionEvent.ACTION_DOWN) {
                hideBar();
                keyboard.forget(); // the computer's cursor may move
            }
            onMotion(v, event);
            return true;
        });
        layout.setOnHoverListener((v, event) -> {
            onMotion(v, event);
            return true;
        });
        // Pen buttons pressed without a movement arrive here.
        layout.setOnGenericMotionListener((v, event) -> {
            int action = event.getActionMasked();
            if (action != MotionEvent.ACTION_BUTTON_PRESS
                    && action != MotionEvent.ACTION_BUTTON_RELEASE) {
                return false;
            }
            onMotion(v, event);
            return true;
        });
        setContentView(layout);
        hideSystemBars();
        if (usb) {
            watchCable();
        }
    }

    private void send(byte[] message, int key) {
        Connection c = connection;
        if (c != null) {
            c.send(message, key);
        }
    }

    private void addBar() {
        bar = new QuickBar(this, () -> {
            hideBar();
            if (!connectionClosed) {
                keyboard.show();
            }
        }, () -> {
            if (!connectionClosed) {
                sound.set(!sound.wanted());
                bar.setSound(sound.wanted());
                showBar();
            }
        }, () -> {
            statsView.setVisibility(statsView.getVisibility() == View.VISIBLE
                    ? View.GONE : View.VISIBLE);
            showBar();
        }, this::finish);
        bar.setVisibility(View.GONE);
        FrameLayout.LayoutParams top = new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT,
                Gravity.TOP | Gravity.CENTER_HORIZONTAL);
        top.topMargin = Math.round(32 * getResources().getDisplayMetrics().density);
        layout.addView(bar, top);
    }

    private final Runnable hideBar = this::hideBar;

    private void showBar() {
        ui.removeCallbacks(hideBar);
        bar.setVisibility(View.VISIBLE);
        ui.postDelayed(hideBar, BAR_MS);
    }

    private void hideBar() {
        ui.removeCallbacks(hideBar);
        bar.setVisibility(View.GONE);
    }

    private SoundSwitch.Output soundOutput() {
        return new SoundSwitch.Output() {
            @Override
            public void start() {
                player = new AudioPlayer(audioBurst(), () -> ui.post(() -> {
                    if (sound.wanted()) {
                        soundOff("This device cannot play the sound");
                    }
                }));
                DisplayActivity.this.send(Protocol.audio(true), SendQueue.CRITICAL);
            }

            @Override
            public void stop(boolean tellComputer) {
                player.stop();
                player = null;
                if (tellComputer) {
                    DisplayActivity.this.send(Protocol.audio(false), SendQueue.CRITICAL);
                }
            }
        };
    }

    /** Frames the fast audio output takes at a time, 0 if unknown. */
    private int audioBurst() {
        String frames = getSystemService(AudioManager.class)
                .getProperty(AudioManager.PROPERTY_OUTPUT_FRAMES_PER_BUFFER);
        try {
            return frames == null ? 0 : Integer.parseInt(frames);
        } catch (NumberFormatException e) {
            return 0;
        }
    }

    private void soundOff(String message) {
        sound.set(false);
        bar.setSound(false);
        Toast.makeText(this, message, Toast.LENGTH_SHORT).show();
    }

    /** Releases everything held on the computer. */
    private void releaseInput() {
        input.releaseAll();
        keys.releaseAll();
    }

    /** A key of a physical keyboard. False for keys that are Android's. */
    @SuppressWarnings("deprecation")
    private boolean forwardKey(KeyEvent event) {
        if (connectionClosed) {
            return false;
        }
        int code = event.getKeyCode();
        int action = event.getAction();
        if (action == KeyEvent.ACTION_MULTIPLE) {
            String characters = event.getCharacters();
            if (code != KeyEvent.KEYCODE_UNKNOWN || characters == null) {
                return false;
            }
            keys.type(characters);
            return true;
        }
        int unicode = event.getUnicodeChar() & KeyCharacterMap.COMBINING_ACCENT_MASK;
        if (KeyState.forwardable(code)) {
            if (action == KeyEvent.ACTION_DOWN) {
                keyboard.forget();
                keys.down(code, unicode, event.getRepeatCount());
            } else {
                keys.up(code);
            }
            return true;
        }
        // A key the computer has no code for, but which stands for a character.
        if (!event.isSystem() && KeyState.printable(unicode)) {
            if (action == KeyEvent.ACTION_DOWN) {
                keys.type(new String(Character.toChars(unicode)));
            }
            return true;
        }
        return false;
    }

    @Override
    public boolean dispatchKeyEvent(KeyEvent event) {
        return forwardKey(event) || super.dispatchKeyEvent(event);
    }

    private String linkName() {
        return usb ? "USB" : "Network";
    }

    private void watchCable() {
        unplugged = new BroadcastReceiver() {
            @Override
            public void onReceive(Context context, Intent intent) {
                String message = "The USB cable was unplugged";
                abort(message, Protocol.REASON_NORMAL);
                UsbAccessories.unplugged();
                keys.cancel();
                releaseInput();
                status.setText(message + "\n\nPress back to return.");
                status.setVisibility(View.VISIBLE);
            }
        };
        // A broadcast of the system only: no export flag is needed.
        registerReceiver(unplugged, new IntentFilter(UsbManager.ACTION_USB_ACCESSORY_DETACHED));
    }

    /** Reports the physical resolution and asks for the fastest mode at that resolution. */
    @SuppressWarnings("deprecation")
    private void chooseDisplayMode() {
        Display display = getWindowManager().getDefaultDisplay();
        Display.Mode current = display.getMode();
        Display.Mode best = current;
        for (Display.Mode mode : display.getSupportedModes()) {
            if (mode.getPhysicalWidth() == current.getPhysicalWidth()
                    && mode.getPhysicalHeight() == current.getPhysicalHeight()
                    && mode.getRefreshRate() > best.getRefreshRate()) {
                best = mode;
            }
        }
        refreshRate = best.getRefreshRate();
        int w = Math.max(current.getPhysicalWidth(), current.getPhysicalHeight());
        int h = Math.min(current.getPhysicalWidth(), current.getPhysicalHeight());
        reportedWidth = Math.min(w, Protocol.MAX_SIZE) & ~1;
        reportedHeight = Math.min(h, Protocol.MAX_SIZE) & ~1;

        WindowManager.LayoutParams params = getWindow().getAttributes();
        params.preferredDisplayModeId = best.getModeId();
        params.layoutInDisplayCutoutMode = Build.VERSION.SDK_INT >= 30
                ? WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_ALWAYS
                : WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES;
        getWindow().setAttributes(params);
    }

    @SuppressWarnings("deprecation")
    private void hideSystemBars() {
        if (Build.VERSION.SDK_INT >= 30) {
            getWindow().setDecorFitsSystemWindows(false);
            WindowInsetsController controller = getWindow().getInsetsController();
            if (controller != null) {
                controller.setSystemBarsBehavior(
                        WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE);
                controller.hide(WindowInsets.Type.systemBars());
            }
        } else {
            getWindow().getDecorView().setSystemUiVisibility(View.SYSTEM_UI_FLAG_FULLSCREEN
                    | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                    | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                    | View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                    | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                    | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION);
        }
    }

    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (hasFocus) {
            hideSystemBars();
        } else {
            releaseInput();
        }
    }

    private void onMotion(View view, MotionEvent event) {
        boolean stylus = false;
        int penFlags = 0;
        int count = event.getPointerCount();
        int[] ids = new int[count];
        boolean[] pen = new boolean[count];
        for (int i = 0; i < count; i++) {
            ids[i] = event.getPointerId(i);
            int tool = event.getToolType(i);
            pen[i] = tool == MotionEvent.TOOL_TYPE_STYLUS || tool == MotionEvent.TOOL_TYPE_ERASER;
            stylus |= pen[i];
            if (pen[i]) {
                penFlags = PenData.flags(tool == MotionEvent.TOOL_TYPE_ERASER,
                        event.getButtonState());
            }
        }
        if (Build.VERSION.SDK_INT >= 30) {
            if (!unbufferedRequested) {
                unbufferedRequested = true;
                view.requestUnbufferedDispatch(InputDevice.SOURCE_CLASS_POINTER);
            }
        } else if (stylus && event.getActionMasked() == MotionEvent.ACTION_DOWN) {
            view.requestUnbufferedDispatch(event);
        }

        int history = event.getHistorySize();
        InputMapper.Sample[] samples = new InputMapper.Sample[history + 1];
        for (int h = 0; h <= history; h++) {
            boolean current = h == history;
            float[] x = new float[count];
            float[] y = new float[count];
            float[] p = new float[count];
            float[] tiltX = new float[count];
            float[] tiltY = new float[count];
            for (int i = 0; i < count; i++) {
                x[i] = current ? event.getX(i) : event.getHistoricalX(i, h);
                y[i] = current ? event.getY(i) : event.getHistoricalY(i, h);
                p[i] = current ? event.getPressure(i) : event.getHistoricalPressure(i, h);
                if (pen[i]) {
                    float tilt = current ? event.getAxisValue(MotionEvent.AXIS_TILT, i)
                            : event.getHistoricalAxisValue(MotionEvent.AXIS_TILT, i, h);
                    float orientation = current
                            ? event.getAxisValue(MotionEvent.AXIS_ORIENTATION, i)
                            : event.getHistoricalAxisValue(MotionEvent.AXIS_ORIENTATION, i, h);
                    tiltX[i] = PenData.tiltX(tilt, orientation);
                    tiltY[i] = PenData.tiltY(tilt, orientation);
                }
            }
            long time = current ? event.getEventTime() : event.getHistoricalEventTime(h);
            samples[h] = new InputMapper.Sample(time, x, y, p, tiltX, tiltY);
        }
        input.handle(new InputMapper.Event(event.getActionMasked(), event.getActionIndex(),
                ids, pen, penFlags, samples));
        if (input.startsLeaveTimer()) {
            ui.removeCallbacks(penLeft);
            ui.postDelayed(penLeft, PEN_LEAVE_MS);
        }
    }

    private final Runnable penLeft = () -> input.penLeft();

    private void penDoubleTapped() {
        boolean active = connection != null && !connectionClosed && frameSeen && !hidden
                && hasWindowFocus();
        switch (penTap.tap(SystemClock.uptimeMillis(), active)) {
            case PenTap.ERASER:
                showPenTool(input.toggleEraser() ? "Eraser" : "Pen");
                break;
            case PenTap.RIGHT_CLICK:
                if (input.rightClick()) {
                    keyboard.forget(); // the computer's cursor may move
                }
                break;
            case PenTap.UNDO:
                keys.undo();
                keyboard.forget(); // the text changes on the computer
                break;
            default:
                break;
        }
    }

    private void showPenTool(String name) {
        if (penToast != null) {
            penToast.cancel();
        }
        penToast = Toast.makeText(this, name, Toast.LENGTH_SHORT);
        penToast.show();
    }

    @Override
    public void surfaceCreated(SurfaceHolder holder) {
        boolean first = connection == null;
        synchronized (decoderLock) {
            if (connectionClosed) {
                return;
            }
            DecoderCallbacks callbacks = new DecoderCallbacks();
            stream.play(callbacks);
            decoder = new VideoDecoder(holder.getSurface(), refreshRate, callbacks);
        }
        if (first) {
            connect();
        }
    }

    @Override
    public void surfaceChanged(SurfaceHolder holder, int format, int width, int height) {
        // The decoder output scales with the surface.
    }

    @Override
    public void surfaceDestroyed(SurfaceHolder holder) {
        releaseInput();
        stream.pause();
        releaseDecoder();
    }

    private void releaseDecoder() {
        VideoDecoder old;
        synchronized (decoderLock) {
            old = decoder;
            decoder = null;
        }
        if (old != null && !old.release()) {
            // The old codec may still hold the surface: no second decoder next to it.
            abort("The video decoder did not stop", Protocol.REASON_DECODING);
        }
    }

    /** Ends the session with an error. No new decoder is created afterwards. */
    private void abort(String message, int disconnectReason) {
        if (fatalError == null) {
            fatalError = message;
        }
        synchronized (decoderLock) {
            connectionClosed = true;
        }
        Connection c = connection;
        if (c != null) {
            c.close(disconnectReason);
        }
    }

    private final class DecoderCallbacks implements VideoDecoder.Callbacks {
        @Override
        public void ack() {
            connection.sendAck();
        }

        @Override
        public void rendered(long latencyNanos) {
            stats.rendered(latencyNanos);
            if (statusVisible) {
                statusVisible = false;
                ui.post(() -> {
                    if (!connectionClosed) {
                        status.setVisibility(View.GONE);
                    }
                });
            }
        }

        @Override
        public boolean requestKeyframe() {
            return stream.requestKeyframe(this);
        }

        @Override
        public void failed(String message, int disconnectReason) {
            abort(message, disconnectReason);
        }
    }

    private void connect() {
        String host = getIntent().getStringExtra(EXTRA_HOST);
        int port = getIntent().getIntExtra(EXTRA_PORT, Protocol.DEFAULT_PORT);
        int fps = getIntent().getIntExtra(EXTRA_FPS, 60);
        int quality = getIntent().getIntExtra(EXTRA_QUALITY, 70);
        if (host == null && !usb) {
            finish();
            return;
        }
        byte[] identification = Protocol.identification(reportedWidth, reportedHeight, fps,
                quality, instanceId(), Build.MODEL);
        Context app = getApplicationContext(); // the link must not hold on to the activity
        Transport transport = usb ? new UsbTransport(() -> UsbAccessories.open(app))
                : new TcpTransport(host, port);
        connection = new Connection(transport, identification, new Connection.Listener() {
            @Override
            public void onConnected() {
                showStatus(usb ? "Waiting for the computer over USB"
                        : "Waiting for approval on the computer");
            }

            @Override
            public void onVisibility(boolean visible) {
                hidden = !visible;
                stream.showing(visible);
                if (visible) {
                    statusVisible = false;
                    ui.post(() -> {
                        if (!connectionClosed) {
                            status.setVisibility(View.GONE);
                        }
                    });
                } else {
                    showStatus("The computer hid the display");
                }
            }

            @Override
            public void onFrame(Protocol.Frame frame, byte[] payload, int wireBytes,
                    long receivedNanos) {
                frameSeen = true;
                hidden = false;
                stats.received(wireBytes);
                stream.showing(true);
                if (frame.compression != Protocol.COMPRESSION_H264) {
                    fatalError = "The computer sent MJPEG video, which this version cannot show."
                            + " Set the server to H.264.";
                    connection.close(Protocol.REASON_DECODING);
                    return;
                }
                if (frame.width != pictureWidth || frame.height != pictureHeight) {
                    pictureWidth = frame.width;
                    pictureHeight = frame.height;
                    ui.post(layout::requestLayout);
                }
                synchronized (decoderLock) {
                    if (decoder != null) {
                        decoder.submit(payload, frame.width, frame.height, receivedNanos);
                    } else {
                        connection.sendAck();
                    }
                }
            }

            @Override
            public void onAudio(byte[] pcm) {
                AudioPlayer p = player;
                if (p != null) {
                    p.offer(pcm);
                }
            }

            @Override
            public void onAudioRefused() {
                ui.post(() -> {
                    if (sound.refused()) {
                        soundOff("The computer cannot send sound");
                    }
                });
            }

            @Override
            public void onClosed(String error) {
                synchronized (decoderLock) {
                    connectionClosed = true;
                    if (decoder != null) {
                        // Must not wait: the UI thread releases it fully with the surface.
                        decoder.shutdown();
                    }
                }
                String reason = fatalError != null ? fatalError : error;
                Log.i(TAG, "closed: " + reason);
                ui.post(() -> {
                    keys.cancel();
                    releaseInput();
                    sound.set(false);
                    bar.setSound(false);
                    hideBar();
                    keyboard.hide();
                });
                if (reason != null) {
                    ui.post(() -> {
                        status.setText(reason + "\n\nPress back to return.");
                        status.setVisibility(View.VISIBLE);
                    });
                }
            }
        });
        connection.start();
    }

    private void showStatus(String text) {
        statusVisible = true;
        ui.post(() -> {
            if (!connectionClosed) {
                status.setText(text);
                status.setVisibility(View.VISIBLE);
            }
        });
    }

    private String instanceId() {
        SharedPreferences prefs = getSharedPreferences("identity", MODE_PRIVATE);
        String id = prefs.getString("guid", null);
        if (id == null) {
            id = "{" + UUID.randomUUID() + "}";
            prefs.edit().putString("guid", id).apply();
        }
        return id;
    }

    private final Runnable report = new Runnable() {
        @Override
        @SuppressWarnings("deprecation")
        public void run() {
            long now = System.nanoTime();
            String text = stats.report(now - lastReport,
                    getWindowManager().getDefaultDisplay().getRefreshRate());
            lastReport = now;
            if (!connectionClosed) {
                Log.i(TAG, text);
                statsView.setText(linkName() + " \u00b7 " + text + "  \u2715");
            }
            ui.postDelayed(this, 1000);
        }
    };

    @Override
    protected void onStart() {
        super.onStart();
        lastReport = System.nanoTime();
        ui.postDelayed(report, 1000);
    }

    @Override
    protected void onResume() {
        super.onResume();
        sound.foreground(true);
        IntentFilter taps = new IntentFilter(ACTION_PEN_DOUBLE_TAP);
        if (Build.VERSION.SDK_INT >= 33) {
            // Any app may send it: see PenTap for the limits.
            registerReceiver(doubleTap, taps, Context.RECEIVER_EXPORTED);
        } else {
            registerReceiver(doubleTap, taps);
        }
    }

    @Override
    protected void onPause() {
        unregisterReceiver(doubleTap);
        releaseInput();
        sound.foreground(false);
        super.onPause();
    }

    @Override
    protected void onStop() {
        ui.removeCallbacks(report);
        ui.removeCallbacks(hideBar);
        ui.removeCallbacks(penLeft);
        keys.cancel();
        releaseInput();
        Connection c = connection;
        if (c != null) {
            c.close(Protocol.REASON_NORMAL);
        }
        connectionClosed = true;
        finish(); // the session ends when the display leaves the screen
        super.onStop();
    }

    @Override
    protected void onDestroy() {
        releaseDecoder();
        if (unplugged != null) {
            unregisterReceiver(unplugged);
        }
        if (latest == this) {
            latest = null;
        }
        super.onDestroy();
    }

    @Override
    @SuppressWarnings("deprecation")
    public void onBackPressed() {
        if (connectionClosed || bar.getVisibility() == View.VISIBLE) {
            finish();
            return;
        }
        showBar();
    }
}
