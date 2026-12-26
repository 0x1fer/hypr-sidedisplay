package io.github.hyprsidedisplay;

import android.app.Activity;
import android.content.Context;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.util.Log;
import android.view.Display;
import android.view.Gravity;
import android.view.InputDevice;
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

    private static final String TAG = "sidedisplay";
    private static final long BACK_WINDOW_MS = 2000;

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
    private int reportedWidth;
    private int reportedHeight;
    private float refreshRate;
    private long lastReport;
    private long lastBack;
    private boolean unbufferedRequested;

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
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        chooseDisplayMode();
        pictureWidth = reportedWidth;
        pictureHeight = reportedHeight;

        input = new InputMapper((message, key) -> {
            Connection c = connection;
            if (c != null) {
                c.send(message, key);
            }
        });

        layout = new PictureLayout(this);
        layout.setBackgroundColor(Color.BLACK);
        surfaceView = new SurfaceView(this);
        surfaceView.getHolder().addCallback(this);
        layout.addView(surfaceView);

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
        statsView.setText("\u2715");
        statsView.setOnClickListener(v -> v.setVisibility(View.GONE));
        FrameLayout.LayoutParams corner = new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT,
                Gravity.TOP | Gravity.CENTER_HORIZONTAL);
        layout.addView(statsView, corner);

        layout.setOnTouchListener((v, event) -> {
            onMotion(v, event);
            return true;
        });
        layout.setOnHoverListener((v, event) -> {
            onMotion(v, event);
            return true;
        });
        setContentView(layout);
        hideSystemBars();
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
            input.releaseAll();
        }
    }

    private void onMotion(View view, MotionEvent event) {
        boolean stylus = false;
        int count = event.getPointerCount();
        int[] ids = new int[count];
        boolean[] pen = new boolean[count];
        for (int i = 0; i < count; i++) {
            ids[i] = event.getPointerId(i);
            int tool = event.getToolType(i);
            pen[i] = tool == MotionEvent.TOOL_TYPE_STYLUS || tool == MotionEvent.TOOL_TYPE_ERASER;
            stylus |= pen[i];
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
            for (int i = 0; i < count; i++) {
                x[i] = current ? event.getX(i) : event.getHistoricalX(i, h);
                y[i] = current ? event.getY(i) : event.getHistoricalY(i, h);
                p[i] = current ? event.getPressure(i) : event.getHistoricalPressure(i, h);
            }
            long time = current ? event.getEventTime() : event.getHistoricalEventTime(h);
            samples[h] = new InputMapper.Sample(time, x, y, p);
        }
        input.handle(new InputMapper.Event(event.getActionMasked(), event.getActionIndex(),
                ids, pen, samples));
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
        input.releaseAll();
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
        if (host == null) {
            finish();
            return;
        }
        byte[] identification = Protocol.identification(reportedWidth, reportedHeight, fps,
                quality, instanceId(), Build.MODEL);
        connection = new Connection(host, port, identification, new Connection.Listener() {
            @Override
            public void onConnected() {
                showStatus("Waiting for approval on the computer");
            }

            @Override
            public void onVisibility(boolean visible) {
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
                if (reason != null) {
                    ui.post(() -> {
                        input.releaseAll();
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
                statsView.setText(text + "  \u2715");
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
    protected void onPause() {
        input.releaseAll();
        super.onPause();
    }

    @Override
    protected void onStop() {
        ui.removeCallbacks(report);
        input.releaseAll();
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
        super.onDestroy();
    }

    @Override
    @SuppressWarnings("deprecation")
    public void onBackPressed() {
        long now = System.currentTimeMillis();
        if (connectionClosed || now - lastBack < BACK_WINDOW_MS) {
            finish();
            return;
        }
        lastBack = now;
        Toast.makeText(this, "Press back again to disconnect", Toast.LENGTH_SHORT).show();
    }
}
