package io.github.hyprsidedisplay;

import java.io.DataInputStream;
import java.io.EOFException;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.SocketTimeoutException;
import java.net.UnknownHostException;
import java.util.concurrent.atomic.AtomicBoolean;

/** One session with a reader thread and a writer thread. All methods are thread safe. */
final class Connection {
    private static final int FLUSH_TIMEOUT_MS = 500;

    /** All callbacks run on the reader thread. */
    interface Listener {
        void onConnected();

        void onVisibility(boolean visible);

        void onFrame(Protocol.Frame frame, byte[] payload, int wireBytes, long receivedNanos);

        /** PCM of an AUDIO message. Must not block. */
        default void onAudio(byte[] pcm) {
        }

        default void onAudioRefused() {
        }

        /** Called exactly once. {@code error} is null after a local {@link #close}. */
        void onClosed(String error);
    }

    private final Transport transport;
    private final Listener listener;
    private final SendQueue queue = new SendQueue();
    private final AtomicBoolean closing = new AtomicBoolean();
    private volatile Thread writer;
    private volatile String error;

    /** A session over TCP. */
    Connection(String host, int port, byte[] identification, Listener listener) {
        this(new TcpTransport(host, port), identification, listener);
    }

    Connection(Transport transport, byte[] identification, Listener listener) {
        this.transport = transport;
        this.listener = listener;
        for (byte[] message : transport.greeting(identification)) {
            queue.offer(message, SendQueue.CRITICAL);
        }
    }

    void start() {
        new Thread(this::read, "sidedisplay-read").start();
    }

    /** Never blocks on the link. */
    void send(byte[] message, int key) {
        if (!queue.offer(message, key)) {
            fail("The computer stopped reading data");
        }
    }

    void sendAck() {
        send(Protocol.frameAck(), SendQueue.CRITICAL);
    }

    void sendStreamState(boolean play) {
        send(Protocol.streamState(play), SendQueue.CRITICAL);
    }

    /** Sends DISCONNECT on a best effort basis and closes. */
    void close(int reason) {
        if (!closing.compareAndSet(false, true)) {
            return;
        }
        queue.close(Protocol.disconnect(reason));
        closeLater(writer);
    }

    private void fail(String message) {
        if (!closing.compareAndSet(false, true)) {
            return;
        }
        error = message;
        queue.close(null);
        closeLater(null);
    }

    /** Closing stays off the caller, which may be the UI thread. */
    private void closeLater(Thread flush) {
        Thread closer = new Thread(() -> {
            try {
                if (flush != null) {
                    flush.join(FLUSH_TIMEOUT_MS);
                }
            } catch (InterruptedException ignored) {
                // close immediately
            }
            transport.close();
        }, "sidedisplay-close");
        closer.start();
    }

    private void read() {
        boolean connected = false;
        try {
            transport.open();
            connected = true;
            InputStream in = transport.input();
            OutputStream out = transport.output();
            Thread w = new Thread(() -> write(out), "sidedisplay-write");
            writer = w;
            w.start();
            listener.onConnected();
            receive(new DataInputStream(in));
        } catch (SocketTimeoutException e) {
            fail(connected ? "No data from the computer for 20 seconds" : "Connection timed out");
        } catch (EOFException e) {
            fail("The computer closed the connection");
        } catch (UnknownHostException e) {
            fail("Unknown host: " + e.getMessage());
        } catch (Protocol.ProtocolException e) {
            fail("Bad data from the computer: " + e.getMessage());
        } catch (IOException e) {
            fail((connected ? "Connection lost: " : "Cannot connect: ") + e.getMessage());
        } catch (RuntimeException | OutOfMemoryError e) {
            fail("Internal error: " + e);
        } finally {
            queue.close(null);
            listener.onClosed(error);
        }
    }

    private void receive(DataInputStream in) throws IOException {
        byte[] data = new byte[Protocol.HEADER_SIZE];
        while (!closing.get()) {
            in.readFully(data);
            Protocol.Header header = Protocol.parseHeader(data);
            switch (header.type) {
                case Protocol.PING:
                    if (header.arg12 == 1) {
                        send(Protocol.pingReply(), SendQueue.CRITICAL);
                    }
                    break;
                case Protocol.VISIBILITY:
                    listener.onVisibility(header.arg8 != 0);
                    break;
                case Protocol.FRAMEBUFFER:
                    Protocol.Frame frame = Protocol.parseFrame(data);
                    byte[] payload = new byte[header.payloadLength];
                    in.readFully(payload);
                    listener.onFrame(frame, payload, Protocol.HEADER_SIZE + payload.length,
                            System.nanoTime());
                    break;
                case Protocol.AUDIO:
                    if (header.payloadLength > 0) {
                        byte[] pcm = new byte[header.payloadLength];
                        in.readFully(pcm);
                        listener.onAudio(pcm);
                    } else if (header.arg8 == 1) {
                        listener.onAudioRefused();
                    }
                    break;
                case Protocol.DISCONNECT:
                    fail("The computer ended the session (reason " + header.arg8 + ")");
                    return;
                default:
                    break;
            }
        }
    }

    private void write(OutputStream out) {
        try {
            byte[] message;
            while ((message = queue.take()) != null) {
                out.write(message);
                out.flush();
            }
        } catch (IOException e) {
            fail("Send failed: " + e.getMessage());
        } catch (InterruptedException e) {
            fail("Send interrupted");
        }
    }
}
