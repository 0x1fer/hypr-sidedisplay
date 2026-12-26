package io.github.hyprsidedisplay;

import java.io.Closeable;
import java.io.EOFException;
import java.io.IOException;
import java.io.InputStream;
import java.io.InterruptedIOException;
import java.io.OutputStream;
import java.util.Arrays;

/**
 * The open accessory file, kept for as long as the cable is in. Sessions ({@link UsbTransport})
 * come and go on top of it.
 *
 * <p>The accessory driver has no read timeout, closing the file need not wake a pending read and
 * the file cannot be opened twice. So there is exactly one reading thread per open file: it
 * outlives the sessions, hands every message to the newest one and discards what nobody wants.
 *
 * <p>A write can block for as long as the computer does not read. So there is also exactly one
 * writing thread per open file. It is given bare messages, never a session.
 *
 * <p>The driver may drop the bytes of a transfer that do not fit into the read request. A header
 * is therefore asked for as a whole and a payload in pieces of what is left of it.
 */
final class UsbLink {
    /** The largest request the driver serves. A multiple of every bulk packet size. */
    static final int MAX_READ = 16384;
    /**
     * A message that is not written after this long means the computer is not reading. The
     * server does not read while it sets up its monitor, so this is generous.
     */
    static final int WRITE_STALL_MS = 10000;

    private final InputStream in;
    private final OutputStream out;
    private final Closeable handle;
    private final long stallNanos;
    private final Object writeLock = new Object(); // never held while the driver is called
    private byte[] pending;          // guarded by writeLock: what the writer takes next
    private long submitted;          // guarded by writeLock: number of the last message handed in
    private long finished;           // guarded by writeLock: number of the last one written
    private IOException writeError;  // guarded by writeLock: of the message "finished"
    private volatile UsbTransport current; // the newest session, null once it is closed
    private volatile boolean dead;

    /** Neither stream may buffer. */
    UsbLink(InputStream in, OutputStream out, Closeable handle) {
        this(in, out, handle, WRITE_STALL_MS);
    }

    UsbLink(InputStream in, OutputStream out, Closeable handle, int stallMillis) {
        this.in = in;
        this.out = out;
        this.handle = handle;
        this.stallNanos = stallMillis * 1_000_000L;
        Thread pump = new Thread(this::pump, "sidedisplay-usb");
        pump.setDaemon(true);
        pump.start();
        Thread writer = new Thread(this::drain, "sidedisplay-usb-write");
        writer.setDaemon(true);
        writer.start();
    }

    boolean isDead() {
        return dead;
    }

    /** Makes {@code session} the receiver of everything read from now on. */
    void attach(UsbTransport session) throws IOException {
        UsbTransport old;
        synchronized (this) {
            if (dead) {
                throw new IOException("The USB link is closed");
            }
            old = current;
            current = session;
        }
        if (old != null) {
            old.close();
        }
        if (session.isClosed()) {
            released(session);
        }
    }

    /** {@code session} is closed: it is let go of, and so is what it waits to write. */
    void released(UsbTransport session) {
        synchronized (this) {
            if (current == session) {
                current = null;
            }
        }
        wakeWriters();
    }

    /**
     * Returns once the message is written, or without it once the session is closed or replaced.
     * A message the driver already has is finished all the same.
     */
    void write(UsbTransport from, byte[] message) throws IOException {
        long deadline = System.nanoTime() + stallNanos;
        synchronized (writeLock) {
            while (pending != null) {
                if (!wanted(from)) {
                    return;
                }
                awaitWriter(deadline);
            }
            if (!wanted(from)) {
                return;
            }
            pending = message;
            long number = ++submitted;
            writeLock.notifyAll();
            try {
                while (finished < number) {
                    if (!wanted(from)) {
                        return;
                    }
                    awaitWriter(deadline);
                }
                if (finished == number && writeError != null) {
                    throw new IOException(writeError.getMessage());
                }
            } finally {
                if (pending == message) {
                    pending = null; // not taken yet and not wanted any more
                    writeLock.notifyAll();
                }
            }
        }
    }

    /** A dead link has failed its session already, which reports it. */
    private boolean wanted(UsbTransport from) {
        return !dead && from == current && !from.isClosed();
    }

    /** The caller holds writeLock. */
    private void awaitWriter(long deadline) throws IOException {
        long left = deadline - System.nanoTime();
        if (left <= 0) {
            throw new IOException("The computer is not reading from USB."
                    + " Unplug the cable and plug it in again");
        }
        try {
            writeLock.wait(left / 1_000_000L + 1);
        } catch (InterruptedException e) {
            throw new InterruptedIOException();
        }
    }

    private void wakeWriters() {
        synchronized (writeLock) {
            writeLock.notifyAll();
        }
    }

    /** The writing thread. Header and payload go out separately. */
    private void drain() {
        try {
            while (true) {
                byte[] message;
                long number;
                synchronized (writeLock) {
                    while (pending == null && !dead) {
                        writeLock.wait();
                    }
                    if (dead) {
                        return;
                    }
                    message = pending;
                    number = submitted;
                    pending = null;
                    writeLock.notifyAll();
                }
                IOException error = null;
                try {
                    out.write(message, 0, Protocol.HEADER_SIZE);
                    if (message.length > Protocol.HEADER_SIZE) {
                        out.write(message, Protocol.HEADER_SIZE,
                                message.length - Protocol.HEADER_SIZE);
                    }
                    out.flush();
                } catch (IOException e) {
                    error = e;
                }
                synchronized (writeLock) {
                    finished = number;
                    writeError = error;
                    writeLock.notifyAll();
                }
            }
        } catch (InterruptedException e) {
            die("USB writing was interrupted");
        } catch (RuntimeException | OutOfMemoryError e) {
            die("Internal error: " + e);
        }
    }

    /** Gives the file up, when the cable is gone. Never waits for the driver. */
    void close() {
        die("The USB cable was unplugged");
    }

    private void die(String message) {
        UsbTransport session;
        synchronized (this) {
            if (dead) {
                return;
            }
            dead = true;
            session = current;
        }
        if (session != null) {
            session.fail(new IOException(message));
        }
        wakeWriters();
        try {
            handle.close();
        } catch (IOException ignored) {
            // nothing left to do
        }
    }

    private void pump() {
        try {
            byte[] header = new byte[Protocol.HEADER_SIZE];
            boolean haveHeader = false;
            while (!dead) {
                if (!haveHeader) {
                    for (int done = 0; done < header.length; ) {
                        done += read(header, done, header.length - done);
                    }
                }
                haveHeader = forward(header);
            }
        } catch (IOException e) {
            die("USB failed, was the cable unplugged? (" + e.getMessage() + ")");
        } catch (RuntimeException | OutOfMemoryError e) {
            die("Internal error: " + e);
        }
    }

    private int read(byte[] data, int offset, int length) throws IOException {
        int n = in.read(data, offset, length);
        if (n < 0) {
            throw new EOFException("end of file");
        }
        UsbTransport session = current;
        // Before VISIBILITY only particular messages count as a sign of life.
        if (session != null && session.synced) {
            session.heard();
        }
        return n;
    }

    /**
     * Reads the rest of the message that begins with {@code data} and passes it on to the
     * session that was the newest when its header arrived. True if {@code data} holds the next
     * header already.
     */
    private boolean forward(byte[] data) throws IOException {
        UsbTransport session = current;
        Protocol.Header header;
        try {
            header = Protocol.parseHeader(data);
        } catch (Protocol.ProtocolException e) {
            // Before a session's first message this is what an earlier one left behind.
            if (session != null && session.synced) {
                session.deliver(data.clone(), new byte[0]); // the connection reports it
            }
            return false;
        }
        byte[] payload = new byte[header.payloadLength];
        for (int done = 0; done < payload.length; ) {
            int want = Math.min(MAX_READ, payload.length - done);
            int n = read(payload, done, want);
            done += n;
            // A short read ends a transfer. If nobody is waiting for this message, its sender
            // may have given up half way: do not eat what the next session is waiting for.
            if (n < want && done < payload.length && (session == null || session != current
                    || session.isClosed() || !session.synced)) {
                if (n == Protocol.HEADER_SIZE && startsSession(payload, done - n)) {
                    System.arraycopy(payload, done - n, data, 0, n);
                    return true;
                }
                return false;
            }
        }
        if (session != null) {
            session.accept(header.type, data.clone(), payload);
        }
        return false;
    }

    private static boolean startsSession(byte[] data, int offset) {
        try {
            return Protocol.parseHeader(Arrays.copyOfRange(data, offset,
                    offset + Protocol.HEADER_SIZE)).type == Protocol.VISIBILITY;
        } catch (Protocol.ProtocolException e) {
            return false;
        }
    }
}
