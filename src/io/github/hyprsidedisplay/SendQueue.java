package io.github.hyprsidedisplay;

import java.util.ArrayDeque;

/**
 * Bounded FIFO between the producers (UI, reader, decoder) and the writer thread.
 *
 * <p>Order is never changed. Under backlog, a move replaces the newest queued message if that
 * message is a move with the same key. Everything else is {@link #CRITICAL} and never dropped.
 */
final class SendQueue {
    static final int CRITICAL = -1;

    private static final class Item {
        final byte[] data;
        final int key;

        Item(byte[] data, int key) {
            this.data = data;
            this.key = key;
        }
    }

    private final ArrayDeque<Item> items = new ArrayDeque<>();
    private final int capacity;
    private final int coalesceFrom;
    private boolean closed;

    /**
     * @param coalesceFrom moves are merged only once this many messages wait, so that a batch of
     *     historical pen samples is not collapsed while the writer is merely waking up
     */
    SendQueue(int capacity, int coalesceFrom) {
        this.capacity = capacity;
        this.coalesceFrom = coalesceFrom;
    }

    SendQueue() {
        this(4096, 32);
    }

    /** Never blocks. Returns false if a critical message does not fit: the link is stuck. */
    synchronized boolean offer(byte[] data, int key) {
        if (closed) {
            return true;
        }
        if (key != CRITICAL && items.size() >= coalesceFrom && !items.isEmpty()
                && items.peekLast().key == key) {
            items.pollLast();
        }
        if (items.size() >= capacity) {
            return key != CRITICAL;
        }
        items.addLast(new Item(data, key));
        notifyAll();
        return true;
    }

    /** Stops accepting messages. {@code last}, if not null, is sent after those already queued. */
    synchronized void close(byte[] last) {
        if (closed) {
            return;
        }
        if (last != null) {
            items.addLast(new Item(last, CRITICAL));
        }
        closed = true;
        notifyAll();
    }

    /** Blocks for the next message. Returns null once closed and drained. */
    synchronized byte[] take() throws InterruptedException {
        while (items.isEmpty() && !closed) {
            wait();
        }
        Item item = items.pollFirst();
        return item == null ? null : item.data;
    }

    synchronized int size() {
        return items.size();
    }
}
