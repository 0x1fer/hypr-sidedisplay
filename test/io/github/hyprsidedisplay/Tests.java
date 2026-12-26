package io.github.hyprsidedisplay;

import java.io.DataInputStream;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;

/** Plain Java tests with their own runner. */
public final class Tests {
    private static int checks;
    private static int failures;

    private interface Test {
        void run() throws Exception;
    }

    public static void main(String[] args) {
        run("identification", Tests::identification);
        run("small messages", Tests::smallMessages);
        run("bad headers", Tests::badHeaders);
        run("frames", Tests::frames);
        run("addresses", Tests::addresses);
        run("queue", Tests::queue);
        run("ledger", Tests::ledger);
        run("ledger skips and stalls", Tests::ledgerLosses);
        run("reference chain", Tests::referenceChain);
        run("heartbeat", Tests::heartbeat);
        run("stream control", Tests::streamControl);
        run("silent keyframe", Tests::silentKeyframe);
        run("decoder restarts", Tests::decoderRestarts);
        run("unanswered requests", Tests::unansweredRequests);
        run("touch positions", Tests::touchPositions);
        run("touch", Tests::touch);
        run("touch cancel", Tests::touchCancel);
        run("pen", Tests::pen);
        run("viewport", Tests::viewport);
        run("connection", Tests::connection);
        System.out.println(checks + " checks, " + failures + " failures");
        System.exit(failures == 0 ? 0 : 1);
    }

    private static void run(String name, Test test) {
        try {
            test.run();
        } catch (Throwable e) {
            failures++;
            System.out.println("FAIL " + name + ": " + e);
            e.printStackTrace(System.out);
        }
    }

    private static void eq(Object expected, Object actual) {
        checks++;
        if (!expected.equals(actual)) {
            failures++;
            StackTraceElement at = new Throwable().getStackTrace()[1];
            System.out.println("FAIL " + at.getMethodName() + ":" + at.getLineNumber()
                    + " expected " + expected + ", got " + actual);
        }
    }

    private static ByteBuffer le(byte[] data) {
        return ByteBuffer.wrap(data).order(ByteOrder.LITTLE_ENDIAN);
    }

    private static void identification() {
        String guid = "{01234567-89ab-cdef-0123-456789abcdef}";
        byte[] m = Protocol.identification(2560, 1600, 120, 70, guid, "Tab");
        ByteBuffer b = le(m);
        eq(128 + 334, m.length);
        eq(0, b.getInt(0));
        eq(334, b.getInt(4));
        eq(4, b.getInt(8));
        eq(8, b.getInt(12));
        eq(0, b.getInt(16));
        eq(3, b.getInt(20));
        eq(3, b.getInt(24));
        eq(2, b.getInt(28));
        eq(70, b.getInt(32));
        eq((short) 4, b.getShort(36));
        eq((short) 1, b.getShort(38));
        eq((short) 120, b.getShort(44));
        eq((short) 4, b.getShort(46));
        eq(1, b.getInt(48));
        eq(2560, b.getInt(52));
        eq(1600, b.getInt(88));
        eq(guid, new String(m, 128, 76, StandardCharsets.UTF_16LE));
        eq((short) 0, b.getShort(128 + 76));
        eq("Tab\0", new String(m, 128 + 78, 8, StandardCharsets.UTF_16LE));
        byte[] big = Protocol.identification(2, 2, 60, 1, guid, "x".repeat(500));
        eq(128 + 334, big.length);
        eq((short) 0, le(big).getShort(128 + 334 - 2));
    }

    private static void smallMessages() {
        eq(128, Protocol.frameAck().length);
        eq(7, le(Protocol.frameAck()).getInt(0));
        eq(1, le(Protocol.pingReply()).getInt(0));
        eq(2, le(Protocol.pingReply()).getInt(12));
        eq(8, le(Protocol.disconnect(2)).getInt(0));
        eq(2, le(Protocol.disconnect(2)).getInt(8));
        eq(6, le(Protocol.streamState(false)).getInt(0));
        eq(1, le(Protocol.streamState(false)).getInt(8));
        eq(2, le(Protocol.streamState(true)).getInt(8));

        ByteBuffer t = le(Protocol.touch(100, 50, 9, 2, new int[] {1, 3}, new int[] {2, 4},
                new int[] {3, 1}, new int[] {0, 5}));
        eq(12, t.getInt(0));
        eq(0, t.getInt(4));
        eq(1, t.getInt(8));
        eq(2, t.getInt(12));
        eq(100, t.getInt(16));
        eq(50, t.getInt(20));
        eq((short) 3, t.getShort(24));
        eq((short) 0, t.getShort(26));
        eq(9, t.getInt(28));
        eq(1, t.getInt(32));
        eq(3, t.getInt(36));
        eq(4, t.getInt(40));
        eq((short) 1, t.getShort(44));
        eq((short) 5, t.getShort(46));

        ByteBuffer p = le(Protocol.pen(100, 50, 10, 20, 0.5f, true, false));
        eq(13, p.getInt(0));
        eq(100, p.getInt(8));
        eq(50, p.getInt(12));
        eq(10f, p.getFloat(16));
        eq(20f, p.getFloat(20));
        eq(0.5f, p.getFloat(32));
        eq((byte) 1, p.get(36));
        eq((byte) 0, p.get(39));
    }

    private static byte[] header(int type, int length) {
        byte[] h = new byte[128];
        le(h).putInt(0, type).putInt(4, length);
        return h;
    }

    private static boolean rejects(Test test) throws Exception {
        try {
            test.run();
            return false;
        } catch (Protocol.ProtocolException e) {
            return true;
        }
    }

    private static void badHeaders() throws Exception {
        eq(true, rejects(() -> Protocol.parseHeader(header(2, -1))));
        eq(true, rejects(() -> Protocol.parseHeader(header(2, Protocol.MAX_PAYLOAD + 1))));
        eq(false, rejects(() -> Protocol.parseHeader(header(2, Protocol.MAX_PAYLOAD))));
        eq(true, rejects(() -> Protocol.parseHeader(header(1, 4))));
        eq(true, rejects(() -> Protocol.parseHeader(new byte[127])));
        eq(99, Protocol.parseHeader(header(99, 0)).type);
    }

    private static byte[] frame(int width, int height) {
        byte[] h = header(2, 0);
        le(h).putInt(8, width).putInt(12, height).putInt(16, 4).putInt(32, width)
                .putInt(36, height).putInt(40, 4).putInt(48, 70);
        return h;
    }

    private static void frames() throws Exception {
        Protocol.Frame f = Protocol.parseFrame(frame(1920, 1080));
        eq(1920, f.width);
        eq(1080, f.height);
        eq(4, f.compression);
        eq(false, rejects(() -> Protocol.parseFrame(frame(2, 8192))));
        eq(true, rejects(() -> Protocol.parseFrame(frame(1, 100))));
        eq(true, rejects(() -> Protocol.parseFrame(frame(100, 8193))));
        eq(true, rejects(() -> Protocol.parseFrame(frame(-5, 100))));
        for (int[] bad : new int[][] {{16, 0}, {24, -1}, {32, 101}, {36, 101}, {40, 7}}) {
            byte[] h = frame(100, 100);
            le(h).putInt(bad[0], bad[1]);
            eq(true, rejects(() -> Protocol.parseFrame(h)));
        }
        eq(true, Protocol.hasIdr(new byte[] {0, 0, 0, 1, 0x67, 9, 0, 0, 1, 0x68, 9, 0, 0, 1, 0x65, 1}));
        eq(false, Protocol.hasIdr(new byte[] {0, 0, 0, 1, 0x41, 1, 2}));
        eq(false, Protocol.hasIdr(new byte[] {0, 0, 1}));
    }

    private static String parsed(String text) {
        Address a = Address.parse(text);
        return a == null ? "invalid" : a.host + " " + a.port;
    }

    private static void addresses() {
        eq("10.0.0.2 28252", parsed(" 10.0.0.2 "));
        eq("10.0.0.2 99", parsed("10.0.0.2:99"));
        eq("desk.tail.ts.net 28252", parsed("desk.tail.ts.net"));
        eq("desk 65535", parsed("desk:65535"));
        eq("fd7a::1 28252", parsed("fd7a::1"));
        eq("fe80::1%wlan0 28252", parsed("fe80::1%wlan0"));
        eq("::1 5", parsed("[::1]:5"));
        eq("::1 28252", parsed("[::1]"));
        for (String bad : new String[] {"", "a b", "http://x", "desk:", "desk:0", "desk:65536",
                "desk:+1", ":5", "[::1", "[::1]5", "[desk]", "1.2.3", "256.1.1.1", "a:b:c"}) {
            eq("invalid", parsed(bad));
        }
        String stored = "";
        for (String s : new String[] {"a", "b", "c", "d", "e", "f", "C"}) {
            stored = Address.remember(stored, s);
        }
        eq(List.of("C", "f", "e", "d", "b"), Address.recent(stored));
        eq(List.of(), Address.recent(""));
    }

    private static List<Integer> drain(SendQueue q) throws InterruptedException {
        q.close(null);
        List<Integer> out = new ArrayList<>();
        byte[] m;
        while ((m = q.take()) != null) {
            out.add((int) m[0]);
        }
        return out;
    }

    private static byte[] tag(int n) {
        return new byte[] {(byte) n};
    }

    private static void queue() throws InterruptedException {
        // Without backlog nothing is merged.
        SendQueue q = new SendQueue(16, 4);
        q.offer(tag(1), 5);
        q.offer(tag(2), 5);
        eq(List.of(1, 2), drain(q));

        // With backlog only the adjacent move of the same key is replaced.
        q = new SendQueue(16, 1);
        q.offer(tag(1), SendQueue.CRITICAL); // down
        q.offer(tag(2), 5);
        q.offer(tag(3), 5);                  // replaces 2
        q.offer(tag(4), 6);                  // other pointers
        q.offer(tag(5), SendQueue.CRITICAL); // ack
        q.offer(tag(6), 6);                  // not merged across the ack
        q.offer(tag(7), SendQueue.CRITICAL); // up
        q.offer(tag(8), SendQueue.CRITICAL);
        eq(List.of(1, 3, 4, 5, 6, 7, 8), drain(q));

        // Full: moves are dropped, critical messages report failure.
        q = new SendQueue(2, 1);
        eq(true, q.offer(tag(1), SendQueue.CRITICAL));
        eq(true, q.offer(tag(2), 5));
        eq(true, q.offer(tag(3), 6));
        eq(true, q.offer(tag(4), 5));
        eq(false, q.offer(tag(5), SendQueue.CRITICAL));
        q.close(tag(9)); // the farewell fits even then
        eq(true, q.offer(tag(10), SendQueue.CRITICAL));
        eq(List.of(1, 4, 9), drain(q)); // 4 took the place of 2
    }

    private static void ledger() {
        FrameLedger l = new FrameLedger();
        l.add(1, 100);
        l.add(2, 200);
        l.add(3, 300);
        eq(200L, l.receivedAt(2));
        eq(2, l.complete(2)); // frame 1 produced no output
        eq(0, l.complete(2));
        eq(0, l.expire(350, 100));
        eq(1, l.expire(400, 100));
        eq(0, l.expire(500, 100));
        eq(300L, l.receivedAt(3));
        eq(0, l.complete(3)); // already acknowledged
        l.add(4, 1);
        l.add(5, 1);
        eq(2, l.drain());
        eq(0, l.drain());
    }

    private static FrameLedger nineFrames() {
        FrameLedger l = new FrameLedger();
        for (int i = 1; i <= 9; i++) {
            l.add(i, 0);
        }
        return l;
    }

    private static void ledgerLosses() {
        FrameLedger l = nineFrames();
        eq(false, l.skips(1));
        eq(true, l.skips(2));
        l.complete(2);
        eq(false, l.skips(3));

        // Only early acknowledged frames count.
        l = nineFrames();
        eq(false, l.stalled(5000, 8, 2000));
        eq(9, l.expire(500, 500));
        eq(false, l.stalled(1999, 8, 2000)); // a slow start is not a stall
        eq(true, l.stalled(2000, 8, 2000));
        l.complete(1);
        eq(false, l.stalled(5000, 8, 2000)); // eight are tolerated
        eq(false, new FrameLedger().stalled(5000, 8, 2000));
    }

    private static void referenceChain() {
        long s = 1_000_000_000L;
        ReferenceChain c = new ReferenceChain(0);
        eq(false, c.requestDue(5 * s)); // nothing missed yet
        eq(false, c.accepts(false));
        eq(false, c.requestDue(s - 1));
        eq(true, c.requestDue(s));
        eq(false, c.accepts(false));
        eq(false, c.requestDue(2 * s - 1));
        eq(true, c.requestDue(2 * s));  // no keyframe yet: ask again
        eq(true, c.accepts(true));
        eq(true, c.accepts(false));
        eq(false, c.requestDue(10 * s));

        c.cut();
        eq(true, c.requestDue(10 * s));
        eq(false, c.accepts(false));
        eq(true, c.accepts(true));
        c.cut();
        eq(false, c.requestDue(11 * s - 1)); // the limit holds across keyframes
        eq(true, c.requestDue(11 * s));
    }

    private static void heartbeat() {
        Heartbeat h = new Heartbeat(3000);
        eq(false, h.overdue(10_000));
        eq(true, h.ask(0));
        eq(false, h.ask(500));
        eq(false, h.overdue(2999));
        eq(true, h.overdue(3000));
        h.answer();
        eq(false, h.overdue(60_000)); // a late supervisor is no alarm
        eq(true, h.ask(60_000));
        eq(false, h.overdue(60_001));
    }

    private static void streamControl() {
        List<Boolean> sent = new ArrayList<>();
        StreamControl stream = new StreamControl(sent::add);
        Object first = new Object();
        Object second = new Object();
        stream.play(first); // the stream starts out playing
        eq(List.of(), sent);
        stream.requestKeyframe(first);
        eq(List.of(false, true), sent);
        sent.clear();
        stream.pause();
        stream.requestKeyframe(first);
        eq(List.of(false), sent);
        sent.clear();
        stream.play(second);
        stream.requestKeyframe(first);
        eq(List.of(true), sent);
    }

    private static void silentKeyframe() {
        long s = 1_000_000_000L;
        Recovery r = new Recovery();
        eq(false, r.outputOverdue(100 * s)); // nothing awaited
        r.chainRestarted(5, 0);
        eq(false, r.outputOverdue(3 * s - 1));
        eq(true, r.outputOverdue(3 * s));
        r.output(4); // from before the keyframe
        eq(true, r.outputOverdue(3 * s));
        r.chainRestarted(7, 2 * s); // does not postpone
        eq(true, r.outputOverdue(3 * s));
        r.output(5); // late, but there
        eq(false, r.outputOverdue(100 * s));
        r.chainRestarted(8, 100 * s);
        r.codecClosed();
        eq(false, r.outputOverdue(200 * s));
    }

    private static void decoderRestarts() {
        long s = 1_000_000_000L;
        Recovery r = new Recovery();
        eq(true, r.failed(0));
        eq(true, r.failed(s));
        eq(true, r.failed(2 * s));
        eq(false, r.failed(62 * s - 1));

        r = new Recovery();
        for (int i = 0; i < 10; i++) {
            eq(true, r.failed(i * 60 * s)); // calm in between
        }

        r = new Recovery();
        r.failed(0);
        r.failed(0);
        r.failed(0);
        for (int i = 0; i < 120; i++) {
            r.output(i);
        }
        eq(true, r.failed(s));
    }

    private static void unansweredRequests() {
        Recovery r = new Recovery();
        StreamControl stream = new StreamControl(play -> { });
        Object viewer = new Object();
        stream.play(viewer);
        for (int i = 0; i < 30; i++) { // waiting for approval
            if (stream.requestKeyframe(viewer)) {
                r.keyframeRequested();
            }
        }
        eq(false, r.keyframeGivenUp());
        stream.showing(true);
        for (int i = 0; i < 10; i++) {
            eq(false, r.keyframeGivenUp());
            eq(true, stream.requestKeyframe(viewer));
            r.keyframeRequested();
        }
        eq(true, r.keyframeGivenUp());
        r.keyframeArrived();
        eq(false, r.keyframeGivenUp());

        stream.showing(false);
        eq(false, stream.requestKeyframe(viewer));
        stream.showing(true);
        stream.pause();
        eq(false, stream.requestKeyframe(viewer));
    }

    private static void touchPositions() {
        Log log = new Log();
        InputMapper m = mapper(log);
        m.handle(event(InputMapper.DOWN, 0, finger(0, 1, 1)));
        log.take();
        m.handle(event(InputMapper.POINTER_DOWN, 1, finger(0, 3, 3), finger(1, 5, 5)));
        eq(List.of("T 1:3@5,5 0:1@3,3"), log.take());
        m.handle(event(InputMapper.POINTER_DOWN, 2,
                finger(0, 4, 4), finger(1, 6, 6), finger(2, 9, 9)));
        eq(List.of("T 2:3@9,9 0:1@4,4 1:1@6,6"), log.take());
        m.handle(event(InputMapper.POINTER_UP, 1,
                finger(0, 7, 7), finger(1, 8, 8), finger(2, 10, 10)));
        eq(List.of("T 1:5@8,8 0:1@7,7 2:1@10,10"), log.take());
        m.handle(event(InputMapper.CANCEL, 0, finger(0, 11, 11), finger(2, 12, 12)));
        eq(List.of("T 0:5@11,11 2:5@12,12"), log.take());
    }

    /** Collects messages as readable strings. */
    private static final class Log implements InputMapper.Sink {
        final List<String> messages = new ArrayList<>();
        final List<Integer> keys = new ArrayList<>();

        @Override
        public void send(byte[] message, int key) {
            ByteBuffer b = le(message);
            StringBuilder s = new StringBuilder();
            if (b.getInt(0) == Protocol.INPUT_TOUCH) {
                s.append("T ").append(b.getShort(26)).append(':').append(b.getShort(24))
                        .append('@').append(b.getInt(8)).append(',').append(b.getInt(12));
                for (int i = 0; i < b.getInt(32); i++) {
                    int at = 36 + 12 * i;
                    s.append(' ').append(b.getShort(at + 10)).append(':').append(b.getShort(at + 8))
                            .append('@').append(b.getInt(at)).append(',').append(b.getInt(at + 4));
                }
            } else {
                s.append("P ").append((int) b.getFloat(16)).append(',')
                        .append((int) b.getFloat(20)).append(' ').append(b.getFloat(32))
                        .append(b.get(36) == 1 ? " contact" : "")
                        .append(b.get(39) == 1 ? " hover" : "");
            }
            messages.add(s.toString());
            keys.add(key);
        }

        List<String> take() {
            List<String> out = new ArrayList<>(messages);
            messages.clear();
            keys.clear();
            return out;
        }
    }

    private static InputMapper mapper(Log log) {
        InputMapper m = new InputMapper(log);
        m.setViewport(0, 0, 1000, 500);
        return m;
    }

    /** Pointers given as {id, isPen, x, y}; pressure is 0.5. */
    private static InputMapper.Event event(int action, int index, int[]... pointers) {
        int n = pointers.length;
        int[] ids = new int[n];
        boolean[] pen = new boolean[n];
        for (int i = 0; i < n; i++) {
            ids[i] = pointers[i][0];
            pen[i] = pointers[i][1] == 1;
        }
        return new InputMapper.Event(action, index, ids, pen, sample(pointers));
    }

    private static InputMapper.Sample sample(int[]... pointers) {
        int n = pointers.length;
        float[] x = new float[n];
        float[] y = new float[n];
        float[] p = new float[n];
        for (int i = 0; i < n; i++) {
            x[i] = pointers[i][2];
            y[i] = pointers[i][3];
            p[i] = 0.5f;
        }
        return new InputMapper.Sample(7, x, y, p);
    }

    private static int[] finger(int id, int x, int y) {
        return new int[] {id, 0, x, y};
    }

    private static int[] stylus(int id, int x, int y) {
        return new int[] {id, 1, x, y};
    }

    private static void touch() {
        Log log = new Log();
        InputMapper m = mapper(log);
        m.handle(event(InputMapper.DOWN, 0, finger(10, 1, 2)));
        eq(List.of("T 0:3@1,2"), log.take());
        m.handle(event(InputMapper.POINTER_DOWN, 1, finger(10, 1, 2), finger(11, 5, 6)));
        eq(List.of("T 1:3@5,6 0:1@1,2"), log.take());
        m.handle(event(InputMapper.MOVE, 0, finger(10, 3, 4), finger(11, 7, 8)));
        eq(0x103, log.keys.get(0));
        eq(List.of("T 0:1@3,4 1:1@7,8"), log.take());
        m.handle(event(InputMapper.POINTER_UP, 0, finger(10, 3, 4), finger(11, 7, 8)));
        eq(SendQueue.CRITICAL, log.keys.get(0));
        eq(List.of("T 0:5@3,4 1:1@7,8"), log.take());
        m.handle(event(InputMapper.UP, 0, finger(11, 9, 9)));
        eq(List.of("T 1:5@9,9"), log.take());
        m.releaseAll();
        eq(List.of(), log.take());

        // Eighth finger is ignored.
        m.handle(event(InputMapper.DOWN, 0, finger(0, 0, 0)));
        for (int i = 1; i < 8; i++) {
            m.handle(event(InputMapper.POINTER_DOWN, 0, finger(i, i, i)));
        }
        eq(7, log.take().size());
        m.handle(event(InputMapper.POINTER_UP, 0, finger(7, 7, 7)));
        eq(List.of(), log.take());
        m.releaseAll();
        eq(1, log.take().size());
    }

    private static void touchCancel() {
        Log log = new Log();
        InputMapper m = mapper(log);
        m.handle(event(InputMapper.DOWN, 0, finger(0, 1, 1)));
        m.handle(event(InputMapper.POINTER_DOWN, 1, finger(0, 1, 1), finger(1, 2, 2)));
        log.take();
        m.handle(event(InputMapper.CANCEL, 0, finger(0, 1, 1), finger(1, 2, 2)));
        eq(List.of("T 0:5@1,1 1:5@2,2"), log.take());
        m.handle(event(InputMapper.MOVE, 0, finger(0, 3, 3)));
        eq(List.of(), log.take());

        // A lost lift is repaired by the next gesture.
        m.handle(event(InputMapper.DOWN, 0, finger(0, 1, 1)));
        m.handle(event(InputMapper.DOWN, 0, finger(0, 4, 4)));
        eq(List.of("T 0:3@1,1", "T 0:5@1,1", "T 0:3@4,4"), log.take());
    }

    private static void pen() {
        Log log = new Log();
        InputMapper m = mapper(log);
        m.handle(event(InputMapper.HOVER_ENTER, 0, stylus(0, 10, 20)));
        eq(List.of("P 10,20 0.0 hover"), log.take());
        m.handle(event(InputMapper.DOWN, 0, stylus(0, 10, 20)));
        eq(List.of("P 10,20 0.0 hover", "P 10,20 0.5 contact"), log.take());
        m.handle(new InputMapper.Event(InputMapper.MOVE, 0, new int[] {0}, new boolean[] {true},
                sample(stylus(0, 11, 20)), sample(stylus(0, 12, 20)), sample(stylus(0, 13, 20))));
        eq(List.of("P 11,20 0.5 contact", "P 12,20 0.5 contact", "P 13,20 0.5 contact"),
                log.take());
        m.handle(event(InputMapper.UP, 0, stylus(0, 14, 20)));
        eq(List.of("P 14,20 0.0"), log.take());

        m.handle(event(InputMapper.DOWN, 0, stylus(0, 1, 1)));
        log.take();
        m.handle(event(InputMapper.CANCEL, 0, stylus(0, 1, 1)));
        eq(List.of("P 1,1 0.0"), log.take());
        m.releaseAll();
        eq(List.of(), log.take());

        // Pen and finger are independent.
        m.handle(event(InputMapper.DOWN, 0, finger(0, 5, 5)));
        m.handle(event(InputMapper.POINTER_DOWN, 1, finger(0, 5, 5), stylus(1, 8, 8)));
        m.handle(event(InputMapper.MOVE, 0, finger(0, 6, 6), stylus(1, 9, 9)));
        m.handle(event(InputMapper.POINTER_UP, 1, finger(0, 6, 6), stylus(1, 9, 9)));
        eq(List.of("T 0:3@5,5", "P 8,8 0.0 hover", "P 8,8 0.5 contact", "T 0:1@6,6",
                "P 9,9 0.5 contact", "P 9,9 0.0"), log.take());
    }

    private static void viewport() {
        eq("[0, 100, 1600, 900]", java.util.Arrays.toString(InputMapper.fit(1600, 1100, 1920, 1080)));
        eq("[200, 0, 1600, 900]", java.util.Arrays.toString(InputMapper.fit(2000, 900, 1920, 1080)));
        Log log = new Log();
        InputMapper m = new InputMapper(log);
        m.setViewport(100, 50, 200, 100);
        m.handle(event(InputMapper.DOWN, 0, finger(0, 10, 10))); // in the black border
        eq(List.of(), log.take());
        m.handle(event(InputMapper.DOWN, 0, finger(0, 110, 60)));
        m.handle(event(InputMapper.MOVE, 0, finger(0, 0, 999)));
        eq(List.of("T 0:3@10,10", "T 0:1@0,99"), log.take());
        m.setViewport(0, 0, 200, 100); // a layout change lifts first
        eq(List.of("T 0:5@0,99"), log.take());
    }

    private static void connection() throws Exception {
        try (ServerSocket server = new ServerSocket(0, 1, InetAddress.getLoopbackAddress())) {
            CountDownLatch frameSeen = new CountDownLatch(1);
            CountDownLatch closed = new CountDownLatch(1);
            List<String> events = new ArrayList<>();
            Connection c = new Connection(server.getInetAddress().getHostAddress(),
                    server.getLocalPort(), Protocol.identification(2, 2, 60, 70, "g", "m"),
                    new Connection.Listener() {
                        @Override
                        public void onConnected() {
                        }

                        @Override
                        public void onVisibility(boolean visible) {
                            events.add("visible " + visible);
                        }

                        @Override
                        public void onFrame(Protocol.Frame f, byte[] payload, int bytes, long at) {
                            events.add("frame " + payload.length);
                            frameSeen.countDown();
                        }

                        @Override
                        public void onClosed(String error) {
                            events.add("closed " + error);
                            closed.countDown();
                        }
                    });
            c.start();
            try (Socket peer = server.accept()) {
                peer.setSoTimeout(5000);
                DataInputStream in = new DataInputStream(peer.getInputStream());
                byte[] hello = new byte[462];
                in.readFully(hello);
                eq(334, le(hello).getInt(4));
                byte[] ping = header(1, 0);
                le(ping).putInt(12, 1);
                peer.getOutputStream().write(ping);
                byte[] reply = new byte[128];
                in.readFully(reply);
                eq(2, le(reply).getInt(12));
                byte[] visible = header(3, 0);
                le(visible).putInt(8, 1);
                peer.getOutputStream().write(visible);
                byte[] picture = frame(2, 2);
                le(picture).putInt(4, 3);
                peer.getOutputStream().write(picture);
                peer.getOutputStream().write(new byte[3]);
                eq(true, frameSeen.await(5, TimeUnit.SECONDS));
                c.sendAck();
                c.close(0);
                c.close(0);
                in.readFully(reply);
                eq(7, le(reply).getInt(0));
                in.readFully(reply);
                eq(8, le(reply).getInt(0));
                eq(-1, in.read());
            }
            eq(true, closed.await(5, TimeUnit.SECONDS));
            eq(List.of("visible true", "frame 3", "closed null"), events);
        }
    }
}
