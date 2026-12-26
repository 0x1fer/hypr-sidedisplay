package io.github.hyprsidedisplay;

import android.media.AudioAttributes;
import android.media.AudioFormat;
import android.media.AudioTrack;
import android.os.Process;
import android.util.Log;

/** Plays the PCM of AUDIO messages on its own thread, from creation until {@link #stop}. */
final class AudioPlayer {
    private static final String TAG = "sidedisplay";
    private static final int RATE = 48000;
    private static final int CHUNK = 10 * AudioBuffer.BYTES_PER_MS;
    /** A new output is opened when one dies, for example on a change of the audio route. */
    private static final int ATTEMPTS = 3;

    private final Runnable failed;
    private volatile AudioBuffer buffer;
    private volatile boolean stopped;

    /** @param failed runs on the player thread if this device cannot play */
    AudioPlayer(Runnable failed) {
        this.failed = failed;
        new Thread(this::run, "sidedisplay-audio").start();
    }

    /** Never blocks. */
    void offer(byte[] pcm) {
        AudioBuffer b = buffer;
        if (b != null) {
            b.offer(pcm);
        }
    }

    void stop() {
        stopped = true;
    }

    private void run() {
        Process.setThreadPriority(Process.THREAD_PRIORITY_AUDIO);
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

    /** Returns when stopped or when the output broke. */
    private void play() {
        AudioFormat format = new AudioFormat.Builder()
                .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                .setSampleRate(RATE)
                .setChannelMask(AudioFormat.CHANNEL_OUT_STEREO)
                .build();
        int least = AudioTrack.getMinBufferSize(RATE, AudioFormat.CHANNEL_OUT_STEREO,
                AudioFormat.ENCODING_PCM_16BIT);
        AudioTrack track = new AudioTrack.Builder()
                .setAudioAttributes(new AudioAttributes.Builder()
                        .setUsage(AudioAttributes.USAGE_MEDIA)
                        .setContentType(AudioAttributes.CONTENT_TYPE_MUSIC)
                        .build())
                .setAudioFormat(format)
                .setBufferSizeInBytes(Math.max(least, 2 * CHUNK))
                .setPerformanceMode(AudioTrack.PERFORMANCE_MODE_LOW_LATENCY)
                .setTransferMode(AudioTrack.MODE_STREAM)
                .build();
        try {
            AudioBuffer b = AudioBuffer.forOutput(
                    track.getBufferSizeInFrames() * AudioBuffer.FRAME);
            buffer = b;
            track.play();
            byte[] chunk = new byte[CHUNK];
            while (!stopped) {
                b.read(chunk);
                int written = track.write(chunk, 0, chunk.length); // paces this loop
                if (written != chunk.length) {
                    Log.w(TAG, "audio write returned " + written);
                    return;
                }
            }
            track.pause();
            track.flush();
        } finally {
            buffer = null;
            track.release();
        }
    }
}
