package io.github.hyprsidedisplay;

import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;

/** The byte link under a {@link Connection}. */
interface Transport {
    /** Silence from the computer that ends a session. */
    int IDLE_TIMEOUT_MS = 20000;

    /** Blocks until the link is usable. Called once, before the streams are asked for. */
    void open() throws IOException;

    /** Reads throw {@link java.net.SocketTimeoutException} after too long a silence. */
    InputStream input() throws IOException;

    /** Every write call is given one whole protocol message. */
    OutputStream output() throws IOException;

    /** The messages that introduce the viewer. */
    default byte[][] greeting(byte[] identification) {
        return new byte[][] {identification};
    }

    /** Does not wait for the peer. Ends pending reads. Safe on any thread, more than once. */
    void close();
}
