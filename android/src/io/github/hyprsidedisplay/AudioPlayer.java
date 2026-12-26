package io.github.hyprsidedisplay;

import android.media.AudioAttributes;
import android.media.AudioFormat;
import android.media.AudioTimestamp;
import android.media.AudioTrack;
import android.os.Process;
import android.util.Log;

/** Plays the PCM of AUDIO messages on its own thread, from creation until {@link #stop}. */
final class AudioPlayer {
    private static final String TAG = "sidedisplay";
    private static final int RATE = 48000;
    /** Room for the queue to grow into. */
    private static final int CAPACITY_FRAMES = RATE / 10;
    private static final int LOG_FRAMES = 5 * RATE;
    /** Jitter buffer floors: the normal mixer takes 20 ms at a time. */
    private static final int FAST_JITTER_MS = 20;
    private static final int NORMAL_JITTER_MS = 30;
    /** A new output is opened when one dies, for example on a change of the audio route. */
    private static final int ATTEMPTS = 3;

    private final int burst;
    private final Runnable failed;
    private volatile AudioBuffer buffer;
    private volatile boolean stopped;
    private String usage; // of the open output; player thread only

    /**
     * @param burst frames the device's fast output takes at a time, 0 if unknown
     * @param failed runs on the player thread if this device cannot play
     */
    AudioPlayer(int burst, Runnable failed) {
        this.burst = burst;
        this.failed = failed;
        new Thread(this::run, "sidedisplay-audio").start();
    }

    /** Never blocks. */
    void offer(byte[] pcm) {
        AudioBuffer b = buffer;
        if (b != null) {
            b.offer(pcm, System.nanoTime() / 1_000_000); // the arrival shows stalls
        }
    }

    void stop() {
        stopped = true;
    }

    private void run() {
        Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_AUDIO);
        for (int attempt = 0; attempt < ATTEMPTS && !stopped; attempt++) {
            try {
                play();
            } catch (RuntimeException e) {
                Log.w(TAG, "audio output failed", e);
            }
        }
        if (!stopped) {
            failed.run();
        }
    }

    private static AudioTrack open(int usage) {
        AudioFormat format = new AudioFormat.Builder()
                .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                .setSampleRate(RATE)
                .setChannelMask(AudioFormat.CHANNEL_OUT_STEREO)
                .build();
        int least = AudioTrack.getMinBufferSize(RATE, AudioFormat.CHANNEL_OUT_STEREO,
                AudioFormat.ENCODING_PCM_16BIT);
        return new AudioTrack.Builder()
                .setAudioAttributes(new AudioAttributes.Builder()
                        .setUsage(usage)
                        .setContentType(AudioAttributes.CONTENT_TYPE_MUSIC)
                        .build())
                .setAudioFormat(format)
                .setBufferSizeInBytes(Math.max(least, CAPACITY_FRAMES * AudioBuffer.FRAME))
                .setPerformanceMode(AudioTrack.PERFORMANCE_MODE_LOW_LATENCY)
                .setTransferMode(AudioTrack.MODE_STREAM)
                .build();
    }

    private static boolean fast(AudioTrack track) {
        return track.getPerformanceMode() == AudioTrack.PERFORMANCE_MODE_LOW_LATENCY;
    }

    /** A media output, or a game output if only that one gets the fast path. */
    private AudioTrack openBest() {
        usage = "MEDIA";
        AudioTrack media = open(AudioAttributes.USAGE_MEDIA);
        if (fast(media)) {
            return media;
        }
        AudioTrack game = null;
        try {
            game = open(AudioAttributes.USAGE_GAME);
            if (fast(game)) {
                media.release();
                usage = "GAME";
                return game;
            }
        } catch (RuntimeException e) {
            Log.w(TAG, "no game audio output", e);
        }
        if (game != null) {
            game.release();
        }
        return media;
    }

    /** Returns when stopped or when the output broke. */
    private void play() {
        AudioTrack track = openBest();
        try {
            boolean fast = fast(track);
            AudioTuner.TrackQueue queue = new AudioTuner.TrackQueue(fast, burst,
                    track.getBufferCapacityInFrames());
            track.setBufferSizeInFrames(queue.frames());
            AudioBuffer b = new AudioBuffer(
                    new AudioTuner.Jitter(fast ? FAST_JITTER_MS : NORMAL_JITTER_MS));
            buffer = b;
            track.play();
            byte[] chunk = new byte[queue.chunk() * AudioBuffer.FRAME];
            AudioTimestamp timestamp = new AudioTimestamp();
            long written = 0;
            long nextLog = LOG_FRAMES;
            long logged = 0; // bytes of data played at the last line
            log(track, b, timestamp, written);
            while (!stopped) {
                b.read(chunk);
                int n = track.write(chunk, 0, chunk.length); // paces this loop
                if (n != chunk.length) {
                    Log.w(TAG, "audio write returned " + n);
                    return;
                }
                written += queue.chunk();
                if (queue.update(track.getUnderrunCount(), queue.chunk())) {
                    track.setBufferSizeInFrames(queue.frames());
                }
                if (written >= nextLog) {
                    nextLog += LOG_FRAMES;
                    if (b.played() != logged) { // only while there is sound
                        logged = b.played();
                        log(track, b, timestamp, written);
                    }
                }
            }
            track.pause();
            track.flush();
        } finally {
            buffer = null;
            track.release();
        }
    }

    private void log(AudioTrack track, AudioBuffer b, AudioTimestamp timestamp, long written) {
        int held = b.size() / AudioBuffer.BYTES_PER_MS;
        String line = "audio: " + usage + " fast=" + (fast(track) ? "yes" : "no")
                + " queue=" + track.getBufferSizeInFrames() + "/"
                + track.getBufferCapacityInFrames() + " frames"
                + " underruns=" + track.getUnderrunCount()
                + " buffer=" + held + " ms (target " + b.start() / AudioBuffer.BYTES_PER_MS
                + ", ran dry " + b.dries() + ")";
        if (written > 0 && track.getTimestamp(timestamp)) {
            int output = AudioTuner.outputMs(written, timestamp.framePosition,
                    timestamp.nanoTime, System.nanoTime());
            line += " output~" + output + " ms total~" + (held + output) + " ms";
        }
        Log.i(TAG, line);
    }
}
