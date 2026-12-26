package io.github.hyprsidedisplay;

import android.media.MediaCodec;
import android.media.MediaCodecInfo;
import android.media.MediaFormat;
import android.os.Build;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.Looper;
import android.os.Process;
import android.util.Log;
import android.view.Surface;

import java.io.IOException;
import java.nio.ByteBuffer;
import java.util.ArrayDeque;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;

/**
 * Low latency H.264 decoding straight onto a Surface. Decoding starts on an IDR frame, and waits
 * for the next one after a picture was lost. State is confined to the codec thread; the main
 * thread checks that this thread keeps responding.
 */
final class VideoDecoder {
    private static final String TAG = "sidedisplay";
    private static final int MAX_PENDING = 32;
    private static final int MAX_WITHOUT_OUTPUT = 8;
    private static final long STALL_NANOS = 2_000_000_000L;
    private static final long ACK_DEADLINE_NANOS = 500_000_000L;
    private static final long WATCHDOG_MS = 100;
    private static final long HEARTBEAT_MS = 500;
    private static final long UNRESPONSIVE_NANOS = 3_000_000_000L;

    /**
     * Callbacks run on the codec thread. {@code ack} may also run on the caller of submit, and
     * {@code failed} on the main thread. Only {@code ack} is called once the decoder is released.
     */
    interface Callbacks {
        void ack();

        void rendered(long latencyNanos);

        /** True if the computer can be expected to answer with a keyframe. */
        boolean requestKeyframe();

        void failed(String message, int disconnectReason);
    }

    private static final class Unit {
        final byte[] data;
        final long sequence;

        Unit(byte[] data, long sequence) {
            this.data = data;
            this.sequence = sequence;
        }
    }

    private final Surface surface;
    private final float frameRate;
    private final Callbacks callbacks;
    private final HandlerThread thread;
    private final Handler handler;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final ArrayDeque<Unit> pending = new ArrayDeque<>();
    private final ArrayDeque<Integer> inputs = new ArrayDeque<>();
    private final FrameLedger ledger = new FrameLedger();
    private final ReferenceChain chain = new ReferenceChain(System.nanoTime());
    private final Recovery recovery = new Recovery();
    private final Heartbeat heartbeat = new Heartbeat(UNRESPONSIVE_NANOS);
    private final CountDownLatch done = new CountDownLatch(1);
    private final Runnable watchdog = this::checkDeadlines;
    private final Runnable supervisor = this::supervise;
    private final Runnable beat = heartbeat::answer;

    private MediaCodec codec;
    private int width;
    private int height;
    private long sequence;
    private long lastIdr;
    private boolean dead;
    /** From the moment this is set, the surface is not touched any more. */
    private volatile boolean released;

    VideoDecoder(Surface surface, float frameRate, Callbacks callbacks) {
        this.surface = surface;
        this.frameRate = frameRate;
        this.callbacks = callbacks;
        thread = new HandlerThread("sidedisplay-codec", Process.THREAD_PRIORITY_DISPLAY);
        thread.start();
        handler = new Handler(thread.getLooper());
        handler.postDelayed(watchdog, WATCHDOG_MS);
        main.postDelayed(supervisor, HEARTBEAT_MS);
    }

    synchronized void submit(byte[] accessUnit, int w, int h, long receivedNanos) {
        if (released || !handler.post(() -> accept(accessUnit, w, h, receivedNanos))) {
            callbacks.ack();
        }
    }

    /**
     * Stops using the surface and lets go of the codec, which acknowledges everything
     * outstanding. Does not block.
     */
    synchronized void shutdown() {
        if (released) {
            return;
        }
        released = true;
        main.removeCallbacks(supervisor);
        handler.post(() -> {
            handler.removeCallbacks(watchdog);
            teardown();
            done.countDown();
            thread.quitSafely();
        });
    }

    /** Shuts down and waits for the codec. False if it did not let go of the surface in time. */
    boolean release() {
        shutdown();
        try {
            if (done.await(2, TimeUnit.SECONDS)) {
                return true;
            }
            Log.w(TAG, "decoder release timed out");
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
        return false;
    }

    /** Runs on the main thread, which a blocked codec call cannot stop. */
    private void supervise() {
        if (released) {
            return;
        }
        long now = System.nanoTime();
        if (heartbeat.overdue(now)) {
            Log.e(TAG, "codec thread is not responding");
            callbacks.failed("The video decoder stopped responding", Protocol.REASON_DECODING);
            shutdown();
            return;
        }
        if (heartbeat.ask(now)) {
            handler.post(beat);
        }
        main.postDelayed(supervisor, HEARTBEAT_MS);
    }

    private void accept(byte[] data, int w, int h, long receivedNanos) {
        if (dead || released) {
            callbacks.ack();
            return;
        }
        if (data.length == 0) {
            callbacks.ack();
            chain.cut();
            askForKeyframe();
            return;
        }
        boolean idr = Protocol.hasIdr(data);
        if (idr) {
            recovery.keyframeArrived();
        }
        if (codec != null && (w != width || h != height)) {
            teardown();
        }
        boolean restart = idr && chain.broken();
        if (!chain.accepts(idr)) {
            // Undecodable without its references.
            callbacks.ack();
            askForKeyframe();
            return;
        }
        if (codec == null) {
            try {
                create(w, h);
            } catch (IOException | RuntimeException e) {
                callbacks.ack();
                failure("Cannot start the video decoder", Protocol.REASON_DECODER_INIT, e);
                return;
            }
            if (codec == null) { // released meanwhile
                callbacks.ack();
                return;
            }
        }
        long number = ++sequence;
        if (idr) {
            lastIdr = number;
        }
        if (restart) {
            recovery.chainRestarted(number, System.nanoTime());
        }
        ledger.add(number, receivedNanos);
        pending.add(new Unit(data, number));
        if (pending.size() > MAX_PENDING) {
            failure("The video decoder is stuck", Protocol.REASON_DECODING, null);
            return;
        }
        feed();
    }

    private void create(int w, int h) throws IOException {
        MediaCodec c = MediaCodec.createDecoderByType(MediaFormat.MIMETYPE_VIDEO_AVC);
        boolean started;
        try {
            try {
                started = start(c, format(c, w, h, true));
            } catch (RuntimeException e) {
                // Some decoders reject the latency hints.
                Log.w(TAG, "retrying decoder without latency hints", e);
                c.reset();
                started = start(c, format(c, w, h, false));
            }
        } catch (RuntimeException e) {
            c.release();
            throw e;
        }
        if (!started) {
            c.release();
            return;
        }
        codec = c;
        width = w;
        height = h;
        Log.i(TAG, "decoder " + c.getName() + " " + w + "x" + h);
    }

    private MediaFormat format(MediaCodec c, int w, int h, boolean hints) {
        MediaFormat f = MediaFormat.createVideoFormat(MediaFormat.MIMETYPE_VIDEO_AVC, w, h);
        f.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE,
                (int) Math.min(16L << 20, Math.max(2L << 20, (long) w * h)));
        if (hints) {
            f.setInteger(MediaFormat.KEY_PRIORITY, 0);
            f.setInteger(MediaFormat.KEY_OPERATING_RATE, Short.MAX_VALUE);
            if (Build.VERSION.SDK_INT >= 30 && c.getCodecInfo()
                    .getCapabilitiesForType(MediaFormat.MIMETYPE_VIDEO_AVC)
                    .isFeatureSupported(MediaCodecInfo.CodecCapabilities.FEATURE_LowLatency)) {
                f.setInteger(MediaFormat.KEY_LOW_LATENCY, 1);
            }
        }
        return f;
    }

    /** False, leaving the surface alone, if the decoder has been released. */
    private boolean start(MediaCodec c, MediaFormat format) {
        c.setCallback(new MediaCodec.Callback() {
            @Override
            public void onInputBufferAvailable(MediaCodec mc, int index) {
                if (mc == codec) {
                    inputs.add(index);
                    feed();
                }
            }

            @Override
            public void onOutputBufferAvailable(MediaCodec mc, int index,
                    MediaCodec.BufferInfo info) {
                if (mc == codec) {
                    output(index, info.presentationTimeUs);
                }
            }

            @Override
            public void onError(MediaCodec mc, MediaCodec.CodecException e) {
                if (mc == codec) {
                    failure("Video decoding failed", Protocol.REASON_DECODING, e);
                }
            }

            @Override
            public void onOutputFormatChanged(MediaCodec mc, MediaFormat changed) {
                // The surface scales any size.
            }
        }, handler);
        if (released) {
            return false;
        }
        c.configure(format, surface, null, 0);
        if (released) {
            return false; // configure can take long
        }
        c.start();
        if (Build.VERSION.SDK_INT >= 30 && !released && surface.isValid()) {
            surface.setFrameRate(frameRate, Surface.FRAME_RATE_COMPATIBILITY_DEFAULT);
        }
        return true;
    }

    private void feed() {
        try {
            while (!released && codec != null && !pending.isEmpty() && !inputs.isEmpty()) {
                int index = inputs.poll();
                Unit unit = pending.poll();
                ByteBuffer buffer = codec.getInputBuffer(index);
                buffer.clear();
                buffer.put(unit.data);
                codec.queueInputBuffer(index, 0, unit.data.length, unit.sequence, 0);
            }
        } catch (RuntimeException e) {
            failure("Video decoding failed", Protocol.REASON_DECODING, e);
        }
    }

    private void output(int index, long number) {
        boolean render = !released;
        try {
            codec.releaseOutputBuffer(index, render);
        } catch (RuntimeException e) {
            failure("Video output failed", Protocol.REASON_DECODING, e);
            return;
        }
        if (!render) {
            return; // teardown acknowledges
        }
        long received = ledger.receivedAt(number);
        // A newer keyframe, or this one, makes up for frames that were passed over.
        boolean lost = lastIdr < number && ledger.skips(number);
        acknowledge(ledger.complete(number));
        if (lost) {
            chain.cut();
            askForKeyframe();
        }
        if (received >= 0 && !released) {
            callbacks.rendered(System.nanoTime() - received);
        }
        recovery.output(number);
    }

    private void checkDeadlines() {
        long now = System.nanoTime();
        acknowledge(ledger.expire(now, ACK_DEADLINE_NANOS));
        if (recovery.outputOverdue(now)
                || ledger.stalled(now, MAX_WITHOUT_OUTPUT, STALL_NANOS)) {
            failure("The video decoder returns no pictures", Protocol.REASON_DECODING, null);
        }
        askForKeyframe(); // retries a request that was held back or not answered
        handler.postDelayed(watchdog, WATCHDOG_MS);
    }

    private void askForKeyframe() {
        if (dead || released || !chain.requestDue(System.nanoTime())) {
            return;
        }
        if (recovery.keyframeGivenUp()) {
            dead = true;
            Log.e(TAG, "no answer to keyframe requests");
            callbacks.failed("The computer sent no key frame", Protocol.REASON_DECODING);
        } else if (callbacks.requestKeyframe()) {
            recovery.keyframeRequested();
        }
    }

    private void acknowledge(int count) {
        for (int i = 0; i < count; i++) {
            callbacks.ack();
        }
    }

    private void teardown() {
        MediaCodec old = codec;
        codec = null;
        chain.cut();
        recovery.codecClosed();
        pending.clear();
        inputs.clear();
        if (old != null) {
            try {
                old.stop();
            } catch (RuntimeException e) {
                Log.w(TAG, "decoder stop", e);
            }
            old.release();
        }
        acknowledge(ledger.drain());
    }

    private void failure(String message, int reason, Exception e) {
        Log.e(TAG, message, e);
        teardown();
        if (!recovery.failed(System.nanoTime())) {
            dead = true;
            if (!released) {
                callbacks.failed(message, reason);
            }
        } else {
            askForKeyframe();
        }
    }
}
