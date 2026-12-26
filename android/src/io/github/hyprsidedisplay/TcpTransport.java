package io.github.hyprsidedisplay;

import java.io.BufferedInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.SocketTimeoutException;
import java.net.UnknownHostException;

final class TcpTransport implements Transport {
    private static final int CONNECT_TIMEOUT_MS = 8000;

    private final String host;
    private final int port;
    private volatile Socket socket;
    private volatile boolean closed;

    TcpTransport(String host, int port) {
        this.host = host;
        this.port = port;
    }

    /** Tries every address of the host within one overall timeout. */
    @Override
    public void open() throws IOException {
        InetAddress[] addresses;
        try {
            addresses = InetAddress.getAllByName(host);
        } catch (UnknownHostException e) {
            throw new UnknownHostException(host);
        }
        long deadline = System.nanoTime() + CONNECT_TIMEOUT_MS * 1_000_000L;
        IOException last = new SocketTimeoutException();
        for (int i = 0; i < addresses.length; i++) {
            int left = (int) ((deadline - System.nanoTime()) / 1_000_000L);
            if (left <= 0) {
                break;
            }
            Socket s = new Socket();
            socket = s;
            if (closed) {
                closeQuietly(s);
                throw new IOException("Closed");
            }
            try {
                s.connect(new InetSocketAddress(addresses[i], port), left / (addresses.length - i) + 1);
            } catch (IOException e) {
                closeQuietly(s);
                last = e;
                continue;
            }
            s.setTcpNoDelay(true);
            s.setSoTimeout(IDLE_TIMEOUT_MS);
            return;
        }
        throw last;
    }

    @Override
    public InputStream input() throws IOException {
        return new BufferedInputStream(socket.getInputStream(), 1 << 16);
    }

    @Override
    public OutputStream output() throws IOException {
        return socket.getOutputStream();
    }

    @Override
    public void close() {
        closed = true;
        Socket s = socket;
        if (s != null) {
            try {
                s.shutdownOutput();
            } catch (IOException ignored) {
                // not connected or already broken
            }
            closeQuietly(s);
        }
    }

    private static void closeQuietly(Socket s) {
        try {
            s.close();
        } catch (IOException ignored) {
            // nothing left to do
        }
    }
}
