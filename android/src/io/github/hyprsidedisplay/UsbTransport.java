package io.github.hyprsidedisplay;

import java.io.IOException;
import java.io.InputStream;
import java.io.InterruptedIOException;
import java.io.OutputStream;
import java.net.SocketTimeoutException;
import java.util.ArrayDeque;

/**
 * One session on a {@link UsbLink}. The silence rule is enforced here, by a timed wait, because
 * the thread that reads the accessory can block for ever.
 */
final class UsbTransport implements Transport {
    interface Opener {
        /** The live link, opened if necessary. */
        UsbLink open() throws IOException;
    }

    /** Messages waiting for the connection, before the accessory is no longer read. */
    private static final int BACKLOG = 4;
    /** How long a DISCONNECT ahead of VISIBILITY waits for a sign that it was an old one. */
    private static final int REFUSAL_GRACE_MS = 8000;

    private final Opener opener;
    private final long idleNanos;
    private final long graceNanos;
    private final ArrayDeque<byte[]> chunks = new ArrayDeque<>(); // guarded by this
    private int offset;              // guarded by this: consumed bytes of the first chunk
    private boolean closed;          // guarded by this
    private IOException failure;     // guarded by this
    private long heardAt;            // guarded by this
    private byte[] refusal;          // guarded by this: the DISCONNECT that is waiting
    private long refusedAt;          // guarded by this
    private volatile UsbLink link;
    /**
     * Whether VISIBILITY has arrived, which the server sends before the first frame of every
     * session. What comes before it is left over from an earlier session.
     */
    volatile boolean synced;

    UsbTransport(Opener opener) {
        this(opener, IDLE_TIMEOUT_MS);
    }

    UsbTransport(Opener opener, int idleMillis) {
        this(opener, idleMillis, REFUSAL_GRACE_MS);
    }

    UsbTransport(Opener opener, int idleMillis, int graceMillis) {
        this.opener = opener;
        this.idleNanos = idleMillis * 1_000_000L;
        this.graceNanos = graceMillis * 1_000_000L;
    }

    @Override
    public void open() throws IOException {
        UsbLink opened = opener.open();
        synchronized (this) {
            if (closed) {
                throw new IOException("Closed");
            }
            heardAt = System.nanoTime();
        }
        link = opened;
        opened.attach(this);
    }

    /** The viewer of the accessory introduces itself without the payload first. */
    @Override
    public byte[][] greeting(byte[] identification) {
        return new byte[][] {Protocol.headerOnly(identification), identification};
    }

    @Override
    public InputStream input() {
        return new InputStream() {
            @Override
            public int read(byte[] data, int at, int length) throws IOException {
                return UsbTransport.this.read(data, at, length);
            }

            @Override
            public int read() throws IOException {
                byte[] one = new byte[1];
                return UsbTransport.this.read(one, 0, 1) < 0 ? -1 : one[0] & 0xff;
            }
        };
    }

    @Override
    public OutputStream output() {
        return new OutputStream() {
            @Override
            public void write(byte[] message) throws IOException {
                link.write(UsbTransport.this, message);
            }

            @Override
            public void write(int b) throws IOException {
                throw new IOException("Only whole messages can be written");
            }
        };
    }

    /** Leaves the link open for the next session. */
    @Override
    public void close() {
        synchronized (this) {
            closed = true;
            chunks.clear();
            refusal = null;
            notifyAll();
        }
        UsbLink attached = link;
        if (attached != null) {
            attached.released(this); // not under this lock: the link takes it under its own
        }
    }

    synchronized boolean isClosed() {
        return closed;
    }

    /** Bytes arrived. */
    synchronized void heard() {
        heardAt = System.nanoTime();
    }

    /** The link broke. What arrived before is still read. */
    synchronized void fail(IOException error) {
        failure = error;
        notifyAll();
    }

    /**
     * A message from the accessory. Ahead of VISIBILITY only PING is passed on, so that it is
     * answered and the silence rule sees it. A DISCONNECT there may be an old session's last
     * word or the computer refusing this one: it counts if nothing follows it for a while.
     */
    synchronized void accept(int type, byte[] header, byte[] payload)
            throws InterruptedIOException {
        if (!synced) {
            if (type == Protocol.DISCONNECT) {
                refusal = header;
                refusedAt = System.nanoTime();
                notifyAll();
                return;
            }
            if (type != Protocol.VISIBILITY && type != Protocol.PING) {
                return;
            }
            refusal = null;
            synced = type == Protocol.VISIBILITY;
            heard();
        }
        deliver(header, payload);
    }

    /** Blocks while the connection is behind, so that the computer is held back. */
    synchronized void deliver(byte[] header, byte[] payload) throws InterruptedIOException {
        while (chunks.size() >= 2 * BACKLOG && !closed) {
            pause(0);
        }
        if (closed) {
            return;
        }
        chunks.add(header);
        if (payload.length > 0) {
            chunks.add(payload);
        }
        notifyAll();
    }

    private synchronized int read(byte[] data, int at, int length) throws IOException {
        if (length == 0) {
            return 0;
        }
        while (chunks.isEmpty()) {
            if (closed) {
                return -1;
            }
            if (failure != null) {
                throw new IOException(failure.getMessage());
            }
            long now = System.nanoTime();
            long left = heardAt + idleNanos - now;
            if (refusal != null) {
                long due = refusedAt + graceNanos - now;
                if (due <= 0) {
                    chunks.add(refusal); // the connection reports it
                    refusal = null;
                    break;
                }
                left = Math.min(left, due);
            }
            if (left <= 0) {
                throw new SocketTimeoutException();
            }
            pause(left / 1_000_000L + 1);
        }
        byte[] chunk = chunks.peek();
        int n = Math.min(length, chunk.length - offset);
        System.arraycopy(chunk, offset, data, at, n);
        offset += n;
        if (offset == chunk.length) {
            chunks.poll();
            offset = 0;
            notifyAll();
        }
        return n;
    }

    private synchronized void pause(long millis) throws InterruptedIOException {
        try {
            wait(millis);
        } catch (InterruptedException e) {
            throw new InterruptedIOException();
        }
    }
}
