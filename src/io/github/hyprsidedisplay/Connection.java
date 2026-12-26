package io.github.hyprsidedisplay;

import java.io.BufferedInputStream;
import java.io.DataInputStream;
import java.io.EOFException;
import java.io.IOException;
import java.io.OutputStream;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.SocketTimeoutException;
import java.net.UnknownHostException;
import java.util.concurrent.atomic.AtomicBoolean;

/** One TCP connection with a reader thread and a writer thread. All methods are thread safe. */
final class Connection {
    private static final int CONNECT_TIMEOUT_MS = 8000;
    private static final int IDLE_TIMEOUT_MS = 20000;
    private static final int FLUSH_TIMEOUT_MS = 500;

    /** All callbacks run on the reader thread. */
    interface Listener {
        void onConnected();

        void onVisibility(boolean visible);

        void onFrame(Protocol.Frame frame, byte[] payload, int wireBytes, long receivedNanos);

        /** Called exactly once. {@code error} is null after a local {@link #close}. */
        void onClosed(String error);
    }

    private final String host;
    private final int port;
    private final Listener listener;
    private final SendQueue queue = new SendQueue();
    private final AtomicBoolean closing = new AtomicBoolean();
    private volatile Socket socket;
    private volatile Thread writer;
    private volatile String error;

    Connection(String host, int port, byte[] identification, Listener listener) {
        this.host = host;
        this.port = port;
        this.listener = listener;
        queue.offer(identification, SendQueue.CRITICAL);
    }

    void start() {
        new Thread(this::read, "sidedisplay-read").start();
    }

    /** Never blocks on the network. */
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
        closeSocketLater(writer);
    }

    private void fail(String message) {
        if (!closing.compareAndSet(false, true)) {
            return;
        }
        error = message;
        queue.close(null);
        closeSocketLater(null);
    }

    /** Socket calls stay off the caller, which may be the UI thread. */
    private void closeSocketLater(Thread flush) {
        Thread closer = new Thread(() -> {
            try {
                if (flush != null) {
                    flush.join(FLUSH_TIMEOUT_MS);
                }
            } catch (InterruptedException ignored) {
                // close immediately
            }
            Socket s = socket;
            if (s != null) {
                try {
                    s.shutdownOutput();
                } catch (IOException ignored) {
                    // not connected or already broken
                }
                closeQuietly(s);
            }
        }, "sidedisplay-close");
        closer.start();
    }

    private static void closeQuietly(Socket s) {
        try {
            s.close();
        } catch (IOException ignored) {
            // nothing left to do
        }
    }

    private void read() {
        boolean connected = false;
        try {
            Socket s = connect();
            connected = true;
            s.setTcpNoDelay(true);
            s.setSoTimeout(IDLE_TIMEOUT_MS);
            OutputStream out = s.getOutputStream();
            Thread w = new Thread(() -> write(out), "sidedisplay-write");
            writer = w;
            w.start();
            listener.onConnected();
            receive(new DataInputStream(new BufferedInputStream(s.getInputStream(), 1 << 16)));
        } catch (SocketTimeoutException e) {
            fail(connected ? "No data from the computer for 20 seconds" : "Connection timed out");
        } catch (EOFException e) {
            fail("The computer closed the connection");
        } catch (UnknownHostException e) {
            fail("Unknown host: " + host);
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

    /** Tries every address of the host within one overall timeout. */
    private Socket connect() throws IOException {
        InetAddress[] addresses = InetAddress.getAllByName(host);
        long deadline = System.nanoTime() + CONNECT_TIMEOUT_MS * 1_000_000L;
        IOException last = new SocketTimeoutException();
        for (int i = 0; i < addresses.length; i++) {
            int left = (int) ((deadline - System.nanoTime()) / 1_000_000L);
            if (left <= 0) {
                break;
            }
            Socket s = new Socket();
            socket = s;
            if (closing.get()) {
                closeQuietly(s);
                throw new IOException("Closed");
            }
            try {
                s.connect(new InetSocketAddress(addresses[i], port), left / (addresses.length - i) + 1);
                return s;
            } catch (IOException e) {
                closeQuietly(s);
                last = e;
            }
        }
        throw last;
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
