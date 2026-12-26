package io.github.hyprsidedisplay;

import java.io.DataInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.lang.ref.WeakReference;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.List;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.TimeUnit;
import java.util.function.IntUnaryOperator;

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
        run("pen tilt and flags", Tests::penData);
        run("pen extension", Tests::penExtension);
        run("pen leaving", Tests::penLeaving);
        run("keys", Tests::keys);
        run("text to keys", Tests::textKeys);
        run("paced keys", Tests::pacedKeys);
        run("soft keyboard buffer", Tests::textMirror);
        run("audio buffer", Tests::audioBuffer);
        run("audio jitter buffer", Tests::adaptiveAudio);
        run("audio pauses and stalls", Tests::audioPauses);
        run("audio track queue", Tests::trackQueue);
        run("pen double tap", Tests::penTap);
        run("pen eraser by tap", Tests::tapEraser);
        run("pen right click and undo", Tests::tapClickUndo);
        run("audio switch", Tests::soundSwitch);
        run("audio messages", Tests::audioMessages);
        run("connection", Tests::connection);
        run("usb greeting and close", Tests::usbSession);
        run("usb read boundaries", Tests::usbBoundaries);
        run("usb short reads", Tests::usbShortReads);
        run("usb next session", Tests::usbNextSession);
        run("usb leftovers", Tests::usbLeftovers);
        run("usb before visibility", Tests::usbBeforeVisibility);
        run("usb refused", Tests::usbRefused);
        run("usb header of the old session", Tests::usbOldHeader);
        run("usb stuck writer", Tests::usbStuckWriter);
        run("usb watchdog", Tests::usbWatchdog);
        run("usb blocked write", Tests::usbBlockedWrite);
        run("usb unplugged", Tests::usbUnplugged);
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
        eq("HSD1", new String(m, 120, 4, StandardCharsets.US_ASCII));
        eq(3, b.getInt(124));
        ByteBuffer bare = le(Protocol.headerOnly(m));
        eq(0, bare.getInt(4));
        eq(0, bare.getInt(120));
        eq(0, bare.getInt(124));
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

        ByteBuffer p = le(Protocol.pen(100, 50, 10, 20, 0.5f, true, false,
                -30f, 45f, 5));
        eq(13, p.getInt(0));
        eq(100, p.getInt(8));
        eq(50, p.getInt(12));
        eq(10f, p.getFloat(16));
        eq(20f, p.getFloat(20));
        eq(0.5f, p.getFloat(32));
        eq((byte) 1, p.get(36));
        eq((byte) 0, p.get(39));
        eq(-30f, p.getFloat(40));
        eq(45f, p.getFloat(44));
        eq(5, p.getInt(48));

        ByteBuffer k = le(Protocol.key(29, 0x131, 2));
        eq(11, k.getInt(0));
        eq(0, k.getInt(4));
        eq(29, k.getInt(8));
        eq(0x131, k.getInt(12));
        eq(2, k.getInt(16));
        eq(14, le(Protocol.audio(true)).getInt(0));
        eq(1, le(Protocol.audio(true)).getInt(8));
        eq(0, le(Protocol.audio(false)).getInt(8));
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
            } else if (b.getInt(0) == Protocol.INPUT_KEYBOARD) {
                int flags = b.getInt(16);
                if (flags == Protocol.KEY_CHARACTER) {
                    s.append("C ").append(Character.toChars(b.getInt(12)));
                } else {
                    s.append(flags == Protocol.KEY_DOWN ? "D " : flags == Protocol.KEY_UP ? "U "
                            : "K ").append(b.getInt(8));
                }
            } else {
                s.append("P ").append((int) b.getFloat(16)).append(',')
                        .append((int) b.getFloat(20)).append(' ').append(b.getFloat(32))
                        .append(b.get(36) == 1 ? " contact" : "")
                        .append(b.get(39) == 1 ? " hover" : "");
                if (b.getFloat(40) != 0 || b.getFloat(44) != 0) {
                    s.append(" tilt ").append(Math.round(b.getFloat(40))).append(',')
                            .append(Math.round(b.getFloat(44)));
                }
                if (b.getInt(48) != 0) {
                    s.append(" flags ").append(b.getInt(48));
                }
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

    private static int degrees(float value) {
        return Math.round(value);
    }

    private static void penData() {
        float t = (float) Math.toRadians(30);
        float quarter = (float) (Math.PI / 2);
        // The orientation is where the tip points; the pen leans the other way.
        eq(30, degrees(PenData.tiltX(t, -quarter)));      // tip left: leans right
        eq(0, degrees(PenData.tiltY(t, -quarter)));
        eq(-30, degrees(PenData.tiltX(t, quarter)));
        eq(0, degrees(PenData.tiltX(t, 0)));              // tip up: leans to the bottom
        eq(30, degrees(PenData.tiltY(t, 0)));
        eq(-30, degrees(PenData.tiltY(t, (float) Math.PI)));
        eq(true, PenData.tiltX(t, -quarter / 2) > 0 && PenData.tiltY(t, -quarter / 2) > 0);
        eq(90, degrees(PenData.tiltY(quarter, 0)));
        eq(0f, PenData.tiltX(0, 1));
        eq(0f, PenData.tiltY(Float.NaN, 0));
        eq(0f, PenData.tiltY(t, Float.NaN));
        eq(0f, PenData.tiltX(t, Float.POSITIVE_INFINITY));
        eq(0, PenData.flags(false, 1));                   // the primary mouse button
        eq(1, PenData.flags(true, 0));
        eq(2, PenData.flags(false, PenData.STYLUS_PRIMARY));
        eq(7, PenData.flags(true, PenData.STYLUS_PRIMARY | PenData.STYLUS_SECONDARY));
    }

    private static InputMapper.Event penEvent(int action, int flags, int x, int y) {
        return new InputMapper.Event(action, 0, new int[] {0}, new boolean[] {true}, flags,
                new InputMapper.Sample(7, new float[] {x}, new float[] {y}, new float[] {0.5f},
                        new float[] {10}, new float[] {-20}));
    }

    private static void penExtension() {
        Log log = new Log();
        InputMapper m = mapper(log);
        m.handle(penEvent(InputMapper.DOWN, PenData.ERASER, 1, 2));
        eq(List.of("P 1,2 0.0 hover tilt 10,-20 flags 1", "P 1,2 0.5 contact tilt 10,-20 flags 1"),
                log.take());
        m.handle(penEvent(InputMapper.MOVE, 3, 3, 4));
        eq(0x203, log.keys.get(0)); // not merged with moves of other flags
        log.take();
        m.handle(penEvent(InputMapper.BUTTON_RELEASE, 1, 3, 4));
        eq(SendQueue.CRITICAL, log.keys.get(0));
        eq(List.of("P 3,4 0.5 contact tilt 10,-20 flags 1"), log.take());
        m.handle(penEvent(InputMapper.MOVE, 3, 3, 4));
        log.take();
        m.releaseAll(); // the buttons are released with the lift
        eq(List.of("P 3,4 0.0 tilt 10,-20 flags 1"), log.take());

        m.handle(penEvent(InputMapper.HOVER_MOVE, 0, 5, 5));
        log.take();
        m.handle(penEvent(InputMapper.BUTTON_PRESS, 4, 5, 5));
        eq(List.of("P 5,5 0.0 hover tilt 10,-20 flags 4"), log.take());
    }

    private static void penLeaving() {
        Log log = new Log();
        InputMapper m = mapper(log);
        // Android ends the hover right before a touch: that is no departure.
        m.handle(penEvent(InputMapper.HOVER_ENTER, 0, 1, 1));
        m.handle(penEvent(InputMapper.HOVER_EXIT, 0, 1, 1));
        eq(true, m.leavePending());
        m.handle(penEvent(InputMapper.DOWN, 0, 1, 1));
        eq(false, m.leavePending());
        log.take();
        m.penLeft();
        eq(List.of(), log.take());

        m.handle(penEvent(InputMapper.UP, 0, 1, 1));
        m.handle(penEvent(InputMapper.HOVER_ENTER, 2, 1, 1));
        log.take();
        m.handle(penEvent(InputMapper.HOVER_EXIT, 2, 1, 1));
        eq(List.of(), log.take());
        eq(true, m.startsLeaveTimer());
        // A finger does not put the timer off.
        m.handle(event(InputMapper.DOWN, 0, new int[] {1, 0, 5, 5}));
        eq(false, m.startsLeaveTimer());
        m.handle(event(InputMapper.MOVE, 0, new int[] {1, 0, 6, 6}));
        eq(false, m.startsLeaveTimer());
        eq(true, m.leavePending());
        m.handle(event(InputMapper.UP, 0, new int[] {1, 0, 6, 6}));
        log.take();
        m.penLeft();
        eq(SendQueue.CRITICAL, log.keys.get(0));
        eq(List.of("P 1,1 0.0 tilt 10,-20 flags 8"), log.take());
        m.penLeft();
        m.releaseAll();
        eq(List.of(), log.take());

        m.handle(penEvent(InputMapper.HOVER_ENTER, PenData.ERASER, 2, 2));
        log.take();
        m.releaseAll();
        eq(List.of("P 2,2 0.0 tilt 10,-20 flags 9"), log.take());
    }

    /** No pacing: every message is sent at once. */
    private static KeyState unpaced(Log log) {
        return new KeyState(log, (task, millis) -> { }, () -> { }, Integer.MAX_VALUE);
    }

    private static void keys() {
        Log log = new Log();
        KeyState k = unpaced(log);
        k.down(113, 0, 0);
        k.down(31, 'c', 0);
        k.down(31, 'c', 1);
        eq(SendQueue.CRITICAL, log.keys.get(0));
        eq(List.of("D 113", "D 31", "D 31"), log.take());
        k.up(31);
        k.up(31);
        k.up(32); // never pressed
        eq(List.of("U 31"), log.take());
        k.down(32, 'd', 0);
        log.take();
        k.releaseAll(); // the modifier last
        eq(List.of("U 32", "U 113"), log.take());
        k.releaseAll();
        k.down(32, 'd', 3); // still repeating after the release
        k.up(32);
        eq(List.of(), log.take());

        for (int system : new int[] {3, 4, 24, 25, 26, 164, 187}) {
            eq(false, KeyState.forwardable(system));
        }
        for (int key : new int[] {7, 29, 54, 57, 61, 62, 66, 67, 111, 113, 131, 160}) {
            eq(true, KeyState.forwardable(key));
        }
    }

    private static void textKeys() {
        Log log = new Log();
        KeyState k = unpaced(log);
        k.type("\u011f\u0130\ud83d\ude00\n\t\r\u0007");
        eq(List.of("C \u011f", "C \u0130", "C \ud83d\ude00", "K 66", "K 61"), log.take());
        k.type("\ud83d"); // half a surrogate pair
        eq(List.of(), log.take());
        k.type("x".repeat(1500)); // nothing is cut off
        eq(1500, log.take().size());
    }

    private static void pacedKeys() {
        Log log = new Log();
        List<Runnable> timer = new ArrayList<>();
        int[] refused = {0};
        KeyState k = new KeyState(log, (task, millis) -> timer.add(task), () -> refused[0]++);
        String text = "abcdefghij".repeat(150);
        eq(true, k.type(text));
        k.down(113, 0, 0); // pressed meanwhile: after the text
        k.down(113, 0, 1); // a repeat does not pile up
        k.up(113);
        List<String> all = new ArrayList<>();
        while (true) {
            List<String> burst = log.take();
            eq(true, burst.size() <= KeyState.BURST);
            all.addAll(burst);
            if (timer.isEmpty()) {
                break;
            }
            timer.remove(0).run();
        }
        eq(1502, all.size());
        for (int i = 0; i < text.length(); i++) {
            eq("C " + text.charAt(i), all.get(i));
        }
        eq(List.of("D 113", "U 113"), all.subList(1500, 1502));

        // The end of the session: what waits is dropped, what is down is released at once.
        k.down(113, 0, 0);
        k.type(text);
        log.take();
        k.cancel();
        eq(List.of("U 113"), log.take());
        while (!timer.isEmpty()) {
            timer.remove(0).run();
        }
        eq(List.of(), log.take());

        eq(false, k.type("x".repeat(KeyState.MAX_PENDING + 1)));
        eq(1, refused[0]);
        eq(List.of(), log.take());
        TextMirror m = new TextMirror(k);
        eq(false, m.update("x".repeat(KeyState.MAX_PENDING + 1)));
        eq(true, m.update("x".repeat(KeyState.MAX_PENDING + 1))); // not offered again
        eq(2, refused[0]);
    }

    private static void textMirror() {
        Log log = new Log();
        TextMirror m = new TextMirror(unpaced(log));
        m.update("g");
        m.update("ge");
        m.update("ge"); // committing the composed text
        eq(List.of("C g", "C e"), log.take());
        m.update("g\u00f6");
        eq(List.of("K 67", "C \u00f6"), log.take());
        m.update("g\u00f6 ");
        m.update("g\u00f6");
        eq(List.of("C  ", "K 67"), log.take());
        m.update("");
        eq(List.of("K 67", "K 67"), log.take());

        // One Backspace for a joined emoji, a skin tone and a flag.
        String family = "\ud83d\udc68\u200d\ud83d\udc69\u200d\ud83d\udc67";
        String thumb = "\ud83d\udc4d\ud83c\udffd";
        String flag = "\ud83c\uddf9\ud83c\uddf7";
        m.update(family + thumb + flag);
        log.take();
        m.update(family + thumb);
        m.update(family);
        m.update("");
        eq(List.of("K 67", "K 67", "K 67"), log.take());
        // A change inside a cluster retypes the whole of it.
        m.update("a" + thumb);
        log.take();
        m.update("a\ud83d\udc4d");
        eq(List.of("K 67", "C \ud83d\udc4d"), log.take());
        eq(1, TextMirror.lastClusterStart("a" + family));
        eq(0, TextMirror.lastClusterStart(""));

        m.adopt("abc");
        m.update("abcd");
        eq(List.of("C d"), log.take());
    }

    private static byte[] level(int frames, int value) {
        byte[] data = new byte[frames * 4];
        ByteBuffer b = le(data);
        for (int i = 0; i < frames * 2; i++) {
            b.putShort((short) value);
        }
        return data;
    }

    private static int at(byte[] data, int frame) {
        return le(data).getShort(frame * 4);
    }

    private static void audioBuffer() {
        int chunk = 480 * 4;
        AudioBuffer a = new AudioBuffer(2 * chunk, 6 * chunk);
        byte[] out = new byte[chunk];
        a.offer(level(480, 1000), clock);
        a.read(out); // still collecting
        eq(0, at(out, 479));
        a.offer(level(480, 1000), clock);
        a.read(out);
        eq(true, at(out, 0) > 0 && at(out, 0) < 20); // faded in
        eq(1000, at(out, 479));
        a.read(out);
        eq(1000, at(out, 0));
        a.read(out); // empty: faded out, not cut off
        eq(true, at(out, 0) > 980);
        eq(0, at(out, 479));

        // Too much: the oldest goes, down to the start level.
        for (int i = 1; i <= 7; i++) {
            a.offer(level(480, i * 100), clock);
        }
        eq(2 * chunk, a.size());
        a.read(out);
        eq(600, at(out, 479));
        a.read(out);
        eq(700, at(out, 479));

        // One message larger than the whole buffer.
        a.offer(level(480 * 20, 5), clock);
        eq(6 * chunk, a.size());

        // A short sound plays after a while, and its end is faded.
        a = new AudioBuffer(2 * chunk, 6 * chunk);
        a.offer(level(400, 1000), clock);
        for (int i = 0; i < 2; i++) {
            a.read(out);
            eq(0, at(out, 479));
        }
        a.read(out);
        eq(1000, at(out, 399));
        eq(true, at(out, 400) > 980 && at(out, 400) < 1000);
        eq(0, a.size());

        // Empty and odd sized data; the ring wraps around.
        a = new AudioBuffer(4, 16);
        a.offer(new byte[0], clock);
        a.offer(new byte[3], clock);
        eq(0, a.size());
        a.offer(new byte[7], clock);
        eq(4, a.size());
        byte[] small = new byte[8];
        for (int i = 0; i < 20; i++) {
            a.offer(level(3, -7), clock);
            a.read(small);
        }
        eq(true, a.size() <= 16);
    }

    /** The arrival time of audio packets in the tests, in ms. */
    private static long clock;

    /** 10 ms packets and reads in turn for the given time. */
    private static void stream(AudioBuffer a, int millis) {
        byte[] out = new byte[480 * 4];
        for (int i = 0; i < millis / 10; i++) {
            clock += 10;
            a.offer(level(480, 100), clock);
            a.read(out);
        }
    }

    private static void adaptiveAudio() {
        int ms = AudioBuffer.BYTES_PER_MS;
        byte[] out = new byte[480 * 4];
        AudioBuffer a = new AudioBuffer(new AudioTuner.Jitter(20));
        eq(20 * ms, a.start());
        a.offer(level(480, 100), clock);
        stream(a, 3000);
        eq(20 * ms, a.start());
        eq(0, a.dries());

        // A stall: the delayed packets come at once, and the target grows by the 35 ms of
        // silence that were heard.
        for (int i = 0; i < 4; i++) {
            a.read(out);
        }
        eq(1, a.dries());
        clock += 50;
        for (int i = 0; i < 5; i++) {
            a.offer(level(480, 100), clock);
        }
        eq(55 * ms, a.start());

        // The end of a sound is not a late packet.
        for (int i = 0; i < 100; i++) {
            a.read(out);
        }
        clock += 1000;
        a.offer(level(480, 100), clock);
        eq(55 * ms, a.start());

        // Calm: down step by step to the floor, and what is held follows.
        a.offer(level(480 * 5, 100), clock);
        stream(a, 9000);
        eq(55 * ms, a.start());
        stream(a, 2000);
        eq(50 * ms, a.start());
        stream(a, 80000);
        eq(20 * ms, a.start());
        eq(true, a.size() <= 20 * ms);
        eq(true, a.size() >= 5 * ms);
        eq(2, a.dries()); // nothing but the two pauses above

        // What piles up (clock drift, a burst) goes bit by bit.
        a.offer(level(480 * 3, 100), clock);
        int before = a.size();
        stream(a, 1000);
        eq(before - 5 * ms, a.size());
        stream(a, 10000);
        eq(true, a.size() <= 20 * ms);

        // Far too much goes at once, down to the target.
        for (int i = 0; i < 8; i++) {
            a.offer(level(480, 100), clock);
        }
        eq(20 * ms, a.size());

        // Shrinking too early makes the next wait longer.
        AudioTuner.Jitter j = new AudioTuner.Jitter(20);
        stalled(j, 10, 2);
        eq(30 * ms, j.target());
        calm(j, 10);
        eq(25 * ms, j.target());
        stalled(j, 10, 2);
        eq(35 * ms, j.target());
        calm(j, 19);
        eq(35 * ms, j.target());
        calm(j, 1);
        eq(30 * ms, j.target());
        for (int i = 0; i < 20; i++) {
            stalled(j, 40, 11);
        }
        eq(AudioTuner.Jitter.MAX_MS * ms, j.target());

        // Data that follows too late to belong to the pile says nothing.
        j = new AudioTuner.Jitter(20);
        j.resumed(40 * ms, 1000);
        for (int i = 0; i < 20; i++) {
            j.arrived(10 * ms, 1001 + AudioTuner.Jitter.WATCH_MS);
        }
        eq(20 * ms, j.target());
    }

    /** A dry time of {@code gap} ms, then {@code more} 10 ms packets right after the first. */
    private static void stalled(AudioTuner.Jitter j, int gap, int more) {
        clock += 1000;
        j.resumed(gap * AudioBuffer.BYTES_PER_MS, clock);
        for (int i = 0; i < more; i++) {
            j.arrived(10 * AudioBuffer.BYTES_PER_MS, clock);
        }
    }

    /**
     * Plays for {@code millis} with a read every 10 ms. {@code arrivals} says how many 10 ms
     * packets arrive at a millisecond.
     */
    private static void play(AudioBuffer a, int millis, IntUnaryOperator arrivals) {
        byte[] out = new byte[480 * 4];
        for (int t = 0; t < millis; t++) {
            clock++;
            for (int i = arrivals.applyAsInt(t); i > 0; i--) {
                a.offer(level(480, 100), clock);
            }
            if (t % 10 == 5) {
                a.read(out);
            }
        }
    }

    private static void audioPauses() {
        int ms = AudioBuffer.BYTES_PER_MS;

        // 200 ms of sound and 200 ms of silence, which is not sent, in turn.
        AudioBuffer a = new AudioBuffer(new AudioTuner.Jitter(20));
        play(a, 20000, t -> t % 400 < 200 && t % 10 == 0 ? 1 : 0);
        eq(true, a.dries() >= 40);
        eq(20 * ms, a.start());

        // The same with two packets at a time, as a capture in larger steps sends them.
        a = new AudioBuffer(new AudioTuner.Jitter(20));
        play(a, 20000, t -> t % 400 < 200 && t % 20 == 0 ? 2 : 0);
        eq(20 * ms, a.start());

        // Packets that are up to 9 ms late, without and with pauses.
        int[] late = {9, 0, 6, 2, 8, 1, 7, 0, 3, 5};
        a = new AudioBuffer(new AudioTuner.Jitter(20));
        play(a, 20000, t -> t % 10 == late[t / 10 % late.length] ? 1 : 0);
        eq(20 * ms, a.start());
        play(a, 20000, t -> t % 400 < 200 && t % 10 == late[t / 10 % late.length] ? 1 : 0);
        eq(20 * ms, a.start());

        // A real stall: nothing for 100 ms, then all of it at once.
        a = new AudioBuffer(new AudioTuner.Jitter(20));
        play(a, 1000, t -> t % 10 != 0 ? 0 : t < 500 || t > 600 ? 1 : t == 600 ? 11 : 0);
        eq(60 * ms, a.start());

        // Four packets at a time, between pauses: no more than such a step needs.
        a = new AudioBuffer(new AudioTuner.Jitter(20));
        play(a, 20000, t -> t % 400 < 200 && t % 40 == 0 ? 4 : 0);
        eq(true, a.start() > 20 * ms);
        eq(true, a.start() <= 50 * ms);

        // With the largest target, a short sound waits that long, not twice as long.
        AudioTuner.Jitter j = new AudioTuner.Jitter(20);
        for (int i = 0; i < 20; i++) {
            stalled(j, 40, 11);
        }
        a = new AudioBuffer(j);
        for (int i = 0; i < 3; i++) {
            clock += 10;
            a.offer(level(480, 100), clock);
        }
        byte[] out = new byte[480 * 4];
        int silent = 0;
        a.read(out);
        while (at(out, 479) == 0 && silent < 100) {
            silent++;
            a.read(out);
        }
        eq(AudioTuner.Jitter.MAX_MS / 10, silent);
    }

    private static void calm(AudioTuner.Jitter j, int seconds) {
        for (int i = 0; i < seconds * 100; i++) {
            j.read(j.target(), 480 * 4);
        }
    }

    /** Feeds the queue for the given time without new underruns; the number of changes. */
    private static int quiet(AudioTuner.TrackQueue q, int underruns, int millis) {
        int changes = 0;
        for (int i = 0; i < millis / 5; i++) {
            changes += q.update(underruns, 240) ? 1 : 0;
        }
        return changes;
    }

    private static void trackQueue() {
        AudioTuner.TrackQueue q = new AudioTuner.TrackQueue(true, 240, 5772);
        eq(240, q.chunk());
        eq(480, q.frames());
        eq(false, q.update(1, 240)); // warming up
        eq(0, quiet(q, 1, 1000));
        eq(true, q.update(2, 240));
        eq(720, q.frames());
        eq(false, q.update(3, 240)); // the same hiccup
        quiet(q, 3, 500);
        eq(true, q.update(4, 240));
        eq(960, q.frames());
        eq(0, quiet(q, 4, 29000));
        eq(1, quiet(q, 4, 2000));
        eq(720, q.frames());
        eq(true, q.update(5, 240)); // too early: twice the wait from now on
        eq(0, quiet(q, 5, 59000));
        eq(1, quiet(q, 5, 2000));
        quiet(q, 5, 600000);
        eq(480, q.frames()); // not below the start
        for (int i = 6; i < 60; i++) {
            q.update(i, 9600);
        }
        eq(4800, q.frames());

        q = new AudioTuner.TrackQueue(false, 240, 12493);
        eq(480, q.chunk());
        eq(1920, q.frames());
        quiet(q, 0, 1000);
        q.update(1, 480);
        eq(2880, q.frames());

        q = new AudioTuner.TrackQueue(true, 192, 4800);
        eq(384, q.chunk());
        eq(576, q.frames());
        eq(480, new AudioTuner.TrackQueue(true, 0, 4800).frames());
        eq(1000, new AudioTuner.TrackQueue(false, 240, 1000).frames());

        eq(20, AudioTuner.outputMs(48000, 47040, 5_000_000, 5_000_000));
        eq(10, AudioTuner.outputMs(48000, 47040, 5_000_000, 15_000_000));
        eq(0, AudioTuner.outputMs(48000, 48000, 0, 1_000_000_000));
    }

    private static void penTap() {
        PenTap tap = new PenTap(PenTap.UNDO);
        eq(PenTap.OFF, tap.tap(0, false));
        eq(PenTap.UNDO, tap.tap(0, true));
        eq(PenTap.OFF, tap.tap(399, true));
        eq(PenTap.UNDO, tap.tap(400, true));
        // A flood gets through a few times a second at most.
        int done = 0;
        for (int t = 1000; t < 2000; t += 10) {
            done += tap.tap(t, true) != PenTap.OFF ? 1 : 0;
        }
        eq(3, done);
        eq(PenTap.OFF, new PenTap(PenTap.OFF).tap(5000, true));
        eq(PenTap.ERASER, new PenTap(99).tap(5000, true));
        eq(4, PenTap.names().length);
    }

    private static void tapEraser() {
        Log log = new Log();
        InputMapper m = mapper(log);
        eq(true, m.toggleEraser());
        eq(List.of(), log.take());
        m.handle(penEvent(InputMapper.HOVER_MOVE, 0, 5, 5));
        eq(0x301, log.keys.get(0));
        eq(List.of("P 5,5 0.0 hover tilt 10,-20 flags 1"), log.take());
        m.handle(penEvent(InputMapper.DOWN, 2, 5, 5));
        log.take();
        // While touching, the switch waits for the lift.
        eq(false, m.toggleEraser());
        m.handle(penEvent(InputMapper.MOVE, 2, 6, 6));
        m.handle(penEvent(InputMapper.UP, 0, 6, 6));
        eq(List.of("P 6,6 0.5 contact tilt 10,-20 flags 3", "P 6,6 0.0 tilt 10,-20 flags 1"),
                log.take());
        m.handle(penEvent(InputMapper.HOVER_MOVE, 0, 6, 6));
        eq(List.of("P 6,6 0.0 hover tilt 10,-20"), log.take());
        // The eraser end stays an eraser.
        m.handle(penEvent(InputMapper.HOVER_MOVE, PenData.ERASER, 6, 6));
        eq(List.of("P 6,6 0.0 hover tilt 10,-20 flags 1"), log.take());
        // A new session starts with the pen.
        InputMapper fresh = mapper(log);
        fresh.handle(penEvent(InputMapper.HOVER_MOVE, 0, 5, 5));
        eq(List.of("P 5,5 0.0 hover tilt 10,-20"), log.take());
    }

    private static void tapClickUndo() {
        Log log = new Log();
        InputMapper m = mapper(log);
        eq(false, m.rightClick());
        eq(List.of(), log.take());
        m.handle(penEvent(InputMapper.HOVER_MOVE, 0, 5, 5));
        log.take();
        eq(true, m.rightClick());
        eq(SendQueue.CRITICAL, log.keys.get(0));
        eq(SendQueue.CRITICAL, log.keys.get(1));
        eq(List.of("P 5,5 0.0 hover tilt 10,-20 flags 4", "P 5,5 0.0 hover tilt 10,-20"),
                log.take());
        m.handle(penEvent(InputMapper.DOWN, 0, 5, 5));
        log.take();
        m.rightClick();
        eq(List.of("P 5,5 0.5 contact tilt 10,-20 flags 4",
                "P 5,5 0.5 contact tilt 10,-20"), log.take());
        m.releaseAll();
        log.take();
        eq(false, m.rightClick());

        KeyState k = unpaced(log);
        k.undo();
        eq(List.of("D 113", "K 54", "U 113"), log.take());
        k.down(114, 0, 0);
        log.take();
        k.undo();
        eq(List.of("K 54"), log.take()); // the held Ctrl stays down
        k.up(114);
        k.down(54, 'z', 0);
        log.take();
        k.undo();
        eq(List.of(), log.take());
        k.releaseAll();
        eq(List.of("U 54"), log.take());

        // Shift, Alt and Meta would make it something else, with or without Ctrl.
        for (int code : new int[] {59, 60, 57, 58, 117, 118}) {
            k.down(code, 0, 0);
            log.take();
            k.undo();
            eq(List.of(), log.take());
            k.down(113, 0, 0);
            log.take();
            k.undo();
            eq(List.of(), log.take());
            k.releaseAll();
            log.take();
        }
        k.undo();
        eq(List.of("D 113", "K 54", "U 113"), log.take());
    }

    private static void soundSwitch() {
        List<String> calls = new ArrayList<>();
        SoundSwitch s = new SoundSwitch(new SoundSwitch.Output() {
            @Override
            public void start() {
                calls.add("start");
            }

            @Override
            public void stop(boolean tellComputer) {
                calls.add("stop " + tellComputer);
            }
        });
        s.foreground(true);
        s.foreground(false);
        s.foreground(true);
        eq(List.of(), calls); // off to begin with
        s.set(true);
        s.foreground(false);
        s.foreground(true);
        s.set(false);
        eq(List.of("start", "stop true", "start", "stop true"), calls);
        calls.clear();
        s.foreground(false);
        s.foreground(true);
        eq(List.of(), calls);
        s.set(true);
        eq(true, s.refused());
        eq(false, s.wanted());
        eq(false, s.refused());
        s.foreground(false);
        s.foreground(true);
        eq(List.of("start", "stop false"), calls);
    }

    private static void audioMessages() throws Exception {
        eq(false, rejects(() -> Protocol.parseHeader(header(14, 1921))));
        eq(true, rejects(() -> Protocol.parseHeader(header(14, Protocol.MAX_AUDIO_PAYLOAD + 1))));

        Driver driver = new Driver();
        Host host = new Host();
        Viewer viewer = new Viewer(new UsbLink(driver, host, () -> { }));
        expectGreeting(host);
        driver.send(visibility());
        eq("visible true", viewer.next());
        for (int length : new int[] {1920, 3}) {
            byte[] h = header(14, length);
            driver.send(h);
            driver.send(pattern(length));
            eq("audio " + length, viewer.next());
        }
        driver.send(header(14, 0)); // empty, not a refusal
        byte[] refusal = header(14, 0);
        le(refusal).putInt(8, 1);
        driver.send(refusal);
        eq("refused", viewer.next());
        driver.sendFrame(pattern(10));
        eq("frame 10", viewer.next());
        viewer.connection.close(0);
        eq("8/0", host.next()); // nothing was acknowledged
    }

    /**
     * The accessory driver: a read takes whole 512 byte packets of the current transfer and
     * drops what does not fit into the caller's buffer.
     */
    private static final class Driver extends InputStream {
        private final LinkedBlockingQueue<Object> transfers = new LinkedBlockingQueue<>();
        final List<Integer> requests = Collections.synchronizedList(new ArrayList<>());
        /** Cuts reads short without losing anything. */
        volatile int maxPerRead = Integer.MAX_VALUE;
        private byte[] current;
        private int at;

        void send(byte[] transfer) {
            transfers.add(transfer);
        }

        /** Header and payload as separate transfers, like the server. */
        void sendFrame(byte[] payload) {
            byte[] h = frame(2, 2);
            le(h).putInt(4, payload.length);
            send(h);
            send(payload);
        }

        void unplug() {
            transfers.add(new IOException("ENODEV"));
        }

        @Override
        public int read() throws IOException {
            throw new IOException("single bytes are never asked for");
        }

        @Override
        public int read(byte[] data, int offset, int length) throws IOException {
            requests.add(length);
            if (current == null) {
                try {
                    Object next = transfers.take();
                    if (next instanceof IOException) {
                        throw (IOException) next;
                    }
                    current = (byte[]) next;
                    at = 0;
                } catch (InterruptedException e) {
                    throw new IOException(e);
                }
            }
            int received = Math.min(current.length - at, (length + 511) / 512 * 512);
            int n = Math.min(received, length);
            if (n > maxPerRead) {
                n = maxPerRead;
                received = n;
            }
            System.arraycopy(current, at, data, offset, n);
            at += received;
            if (at == current.length) {
                current = null;
            }
            return n;
        }
    }

    /** Records every write call. */
    private static final class Host extends OutputStream {
        private final LinkedBlockingQueue<byte[]> writes = new LinkedBlockingQueue<>();
        /** While set and not counted down, writes block. */
        volatile CountDownLatch stall;
        final CountDownLatch writing = new CountDownLatch(1);
        final Set<Thread> threads = ConcurrentHashMap.newKeySet();

        @Override
        public void write(int b) throws IOException {
            throw new IOException("single bytes are never written");
        }

        @Override
        public void write(byte[] data, int offset, int length) throws IOException {
            threads.add(Thread.currentThread());
            writing.countDown();
            CountDownLatch wait = stall;
            if (wait != null) {
                try {
                    wait.await();
                } catch (InterruptedException e) {
                    throw new IOException(e);
                }
            }
            writes.add(Arrays.copyOfRange(data, offset, offset + length));
        }

        /** The next write: "type/payload length" of a header, else "bytes n". */
        String next() throws InterruptedException {
            byte[] w = writes.poll(5, TimeUnit.SECONDS);
            if (w == null) {
                return "nothing";
            }
            return w.length == 128 ? le(w).getInt(0) + "/" + le(w).getInt(4) : "bytes " + w.length;
        }
    }

    /** A USB session that records what it receives. */
    private static final class Viewer implements Connection.Listener {
        private final LinkedBlockingQueue<String> events = new LinkedBlockingQueue<>();
        final LinkedBlockingQueue<byte[]> payloads = new LinkedBlockingQueue<>();
        private final CountDownLatch connected = new CountDownLatch(1);
        final Connection connection;

        Viewer(UsbLink link, int idleMillis) throws InterruptedException {
            this(new UsbTransport(() -> link, idleMillis));
        }

        Viewer(UsbLink link, int idleMillis, int graceMillis) throws InterruptedException {
            this(new UsbTransport(() -> link, idleMillis, graceMillis));
        }

        private Viewer(UsbTransport transport) throws InterruptedException {
            connection = new Connection(transport,
                    Protocol.identification(2, 2, 60, 70, "g", "m"), this);
            connection.start();
            eq(true, connected.await(5, TimeUnit.SECONDS));
        }

        Viewer(UsbLink link) throws InterruptedException {
            this(link, 5000);
        }

        @Override
        public void onConnected() {
            connected.countDown();
        }

        @Override
        public void onVisibility(boolean visible) {
            events.add("visible " + visible);
        }

        @Override
        public void onFrame(Protocol.Frame f, byte[] payload, int bytes, long at) {
            payloads.add(payload);
            events.add("frame " + payload.length);
        }

        @Override
        public void onAudio(byte[] pcm) {
            events.add("audio " + pcm.length);
        }

        @Override
        public void onAudioRefused() {
            events.add("refused");
        }

        @Override
        public void onClosed(String error) {
            events.add("closed " + error);
        }

        String next() throws InterruptedException {
            String event = events.poll(5, TimeUnit.SECONDS);
            return event == null ? "nothing" : event;
        }
    }

    private static byte[] visibility() {
        byte[] h = header(3, 0);
        le(h).putInt(8, 1);
        return h;
    }

    private static byte[] pattern(int size) {
        byte[] data = new byte[size];
        for (int i = 0; i < size; i++) {
            data[i] = (byte) (i * 31 + i / 251);
        }
        return data;
    }

    private static void expectGreeting(Host host) throws InterruptedException {
        eq("0/0", host.next());
        eq("0/334", host.next());
        eq("bytes 334", host.next());
    }

    private static void usbSession() throws Exception {
        Driver driver = new Driver();
        Host host = new Host();
        UsbLink link = new UsbLink(driver, host, () -> { });
        Viewer viewer = new Viewer(link);
        expectGreeting(host);
        byte[] ping = header(1, 0);
        le(ping).putInt(12, 1);
        driver.send(ping);
        eq("1/0", host.next());
        driver.send(visibility());
        eq("visible true", viewer.next());
        viewer.connection.close(0);
        eq("8/0", host.next());
        eq("closed null", viewer.next()); // although the driver is still being read
        eq(false, link.isDead());
    }

    private static void usbBoundaries() throws Exception {
        Driver driver = new Driver();
        UsbLink link = new UsbLink(driver, new Host(), () -> { });
        Viewer viewer = new Viewer(link);
        driver.send(visibility());
        eq("visible true", viewer.next());
        List<Integer> expected = new ArrayList<>();
        expected.add(128);
        for (int size : new int[] {1, 511, 512, 513, 1024, 16383, 16384, 16385, 32768, 49152,
                100000}) {
            driver.sendFrame(pattern(size));
            eq("frame " + size, viewer.next());
            eq(true, Arrays.equals(pattern(size), viewer.payloads.take()));
            expected.add(128);
            for (int left = size; left > 0; left -= 16384) {
                expected.add(Math.min(left, 16384));
            }
        }
        expected.add(128); // waiting for the next header
        for (int i = 0; i < 500 && driver.requests.size() < expected.size(); i++) {
            Thread.sleep(10);
        }
        eq(expected, new ArrayList<>(driver.requests));
        viewer.connection.close(0);
    }

    private static void usbShortReads() throws Exception {
        Driver driver = new Driver();
        driver.maxPerRead = 50;
        UsbLink link = new UsbLink(driver, new Host(), () -> { });
        Viewer viewer = new Viewer(link);
        driver.send(visibility());
        driver.sendFrame(pattern(1000));
        driver.sendFrame(pattern(7));
        eq("visible true", viewer.next());
        eq("frame 1000", viewer.next());
        eq(true, Arrays.equals(pattern(1000), viewer.payloads.take()));
        eq("frame 7", viewer.next());
        viewer.connection.close(0);
    }

    private static void usbNextSession() throws Exception {
        Driver driver = new Driver();
        Host host = new Host();
        UsbLink link = new UsbLink(driver, host, () -> { });
        Viewer first = new Viewer(link);
        expectGreeting(host);
        first.connection.close(0);
        eq("8/0", host.next());
        eq("closed null", first.next());

        Viewer second = new Viewer(link);
        expectGreeting(host);
        driver.send(visibility());
        driver.sendFrame(pattern(20000));
        eq("visible true", second.next());
        eq("frame 20000", second.next());
        eq("nothing left", first.events.isEmpty() ? "nothing left" : first.next());
        second.connection.close(0);
    }

    /** A message cut off in one session must not swallow the next one's. */
    private static void usbLeftovers() throws Exception {
        Driver driver = new Driver();
        UsbLink link = new UsbLink(driver, new Host(), () -> { });
        Viewer first = new Viewer(link);
        driver.send(visibility());
        eq("visible true", first.next());
        byte[] cut = frame(2, 2);
        le(cut).putInt(4, 100000);
        driver.send(cut);
        driver.send(pattern(16384));
        // Until the link waits inside the payload, in its fourth read.
        for (int i = 0; i < 500 && driver.requests.size() < 4; i++) {
            Thread.sleep(10);
        }
        first.connection.close(0);
        eq("closed null", first.next());

        Viewer second = new Viewer(link);
        driver.send(pattern(300));  // ends the transfer: the old message is given up
        driver.send(pattern(4096)); // not a message
        driver.sendFrame(pattern(700)); // valid, but the first session's
        driver.send(header(8, 0));      // and so is this DISCONNECT
        driver.send(visibility());
        driver.sendFrame(pattern(600));
        eq("visible true", second.next());
        eq("frame 600", second.next());

        // Once a session is under way, bad data is an error.
        driver.send(header(1, 4));
        eq("closed Bad data from the computer: Unexpected payload on message type 1",
                second.next());
    }

    private static void awaitRequests(Driver driver, int count) throws InterruptedException {
        for (int i = 0; i < 500 && driver.requests.size() < count; i++) {
            Thread.sleep(10);
        }
        eq(true, driver.requests.size() >= count);
    }

    private static void usbBeforeVisibility() throws Exception {
        Driver driver = new Driver();
        Host host = new Host();
        UsbLink link = new UsbLink(driver, host, () -> { });
        Viewer viewer = new Viewer(link, 600);
        expectGreeting(host);
        byte[] ping = header(1, 0);
        le(ping).putInt(12, 1);
        for (int i = 0; i < 6; i++) { // longer than the silence limit
            Thread.sleep(200);
            driver.send(ping);
            eq("1/0", host.next());
        }
        driver.sendFrame(pattern(10)); // still not accepted
        driver.send(visibility());
        eq("visible true", viewer.next());
        viewer.connection.close(0);
        eq("closed null", viewer.next());

        // Old data is no sign of life.
        Viewer deaf = new Viewer(link, 500);
        for (int i = 0; i < 15 && deaf.events.isEmpty(); i++) {
            driver.sendFrame(pattern(10));
            Thread.sleep(100);
        }
        eq(false, deaf.events.isEmpty());
        eq("closed No data from the computer for 20 seconds", deaf.next());

        // A cut off message and VISIBILITY right behind it.
        Viewer next = new Viewer(link);
        byte[] cut = frame(2, 2);
        le(cut).putInt(4, 100000);
        driver.send(cut);
        driver.send(pattern(16384));
        driver.send(visibility());
        eq("visible true", next.next());
        next.connection.close(0);
    }

    private static void usbRefused() throws Exception {
        Driver driver = new Driver();
        UsbLink link = new UsbLink(driver, new Host(), () -> { });
        Viewer refused = new Viewer(link, 5000, 300);
        driver.send(header(8, 0));
        eq("closed The computer ended the session (reason 0)", refused.next());

        Viewer kept = new Viewer(link, 5000, 300);
        driver.send(header(8, 0));
        driver.send(visibility());
        eq("visible true", kept.next());
        Thread.sleep(600);
        driver.sendFrame(pattern(9));
        eq("frame 9", kept.next());
        kept.connection.close(0);
    }

    private static void usbOldHeader() throws Exception {
        Driver driver = new Driver();
        UsbLink link = new UsbLink(driver, new Host(), () -> { });
        Viewer first = new Viewer(link);
        driver.send(visibility());
        eq("visible true", first.next());
        byte[] old = frame(2, 2);
        le(old).putInt(4, 1000);
        driver.send(old);
        awaitRequests(driver, 3); // the header is read, the payload is awaited
        first.connection.close(0);
        eq("closed null", first.next());
        Viewer second = new Viewer(link);
        driver.send(pattern(1000));
        driver.send(visibility());
        driver.sendFrame(pattern(600));
        eq("visible true", second.next());
        eq("frame 600", second.next());
        second.connection.close(0);
    }

    private static int liveThreads(String name) {
        int count = 0;
        for (Thread t : Thread.getAllStackTraces().keySet()) {
            if (t.isAlive() && t.getName().equals(name)) {
                count++;
            }
        }
        return count;
    }

    /** A session on a link whose writer is stuck; only a weak reference is kept. */
    private static WeakReference<Viewer> stuckSession(UsbLink link) throws InterruptedException {
        Viewer viewer = new Viewer(link);
        eq("closed Send failed: The computer is not reading from USB."
                + " Unplug the cable and plug it in again", viewer.next());
        return new WeakReference<>(viewer);
    }

    private static void usbStuckWriter() throws Exception {
        Host host = new Host();
        CountDownLatch stall = new CountDownLatch(1);
        host.stall = stall;
        UsbLink link = new UsbLink(new Driver(), host, () -> { }, 200);
        Thread.sleep(700); // threads of earlier tests end
        int before = liveThreads("sidedisplay-write");
        List<WeakReference<Viewer>> sessions = new ArrayList<>();
        for (int i = 0; i < 3; i++) {
            sessions.add(stuckSession(link));
        }
        for (int i = 0; i < 500 && liveThreads("sidedisplay-write") > before; i++) {
            Thread.sleep(10);
        }
        eq(true, liveThreads("sidedisplay-write") <= before);
        eq(1, host.threads.size());
        for (int i = 0; i < 100 && sessions.stream().anyMatch(r -> r.get() != null); i++) {
            System.gc();
            Thread.sleep(10);
        }
        eq(true, sessions.stream().allMatch(r -> r.get() == null));
        stall.countDown();
        eq("0/0", host.next()); // the message the driver had
        Viewer after = new Viewer(link);
        expectGreeting(host); // nothing of the closed sessions comes first
        after.connection.close(0);
        eq("8/0", host.next());
    }

    private static void usbWatchdog() throws Exception {
        UsbLink link = new UsbLink(new Driver(), new Host(), () -> { });
        Viewer viewer = new Viewer(link, 200);
        eq("closed No data from the computer for 20 seconds", viewer.next());
        eq(false, link.isDead());
    }

    private static void usbBlockedWrite() throws Exception {
        Host host = new Host();
        CountDownLatch stall = new CountDownLatch(1);
        host.stall = stall;
        UsbLink link = new UsbLink(new Driver(), host, () -> { });
        Viewer first = new Viewer(link);
        eq(true, host.writing.await(5, TimeUnit.SECONDS));
        long before = System.nanoTime();
        first.connection.sendAck();
        first.connection.close(0);
        eq(true, System.nanoTime() - before < 200_000_000L);
        eq("closed null", first.next());

        // The old writer is still stuck. What it had queued must not follow the new session.
        Viewer second = new Viewer(link);
        stall.countDown();
        eq("0/0", host.next()); // the write that was stuck
        expectGreeting(host);
        second.connection.close(0);
        eq("8/0", host.next());
    }

    private static void usbUnplugged() throws Exception {
        Driver driver = new Driver();
        CountDownLatch released = new CountDownLatch(1);
        UsbLink link = new UsbLink(driver, new Host(), released::countDown);
        Viewer viewer = new Viewer(link);
        driver.unplug();
        eq("closed Connection lost: USB failed, was the cable unplugged? (ENODEV)",
                viewer.next());
        eq(true, released.await(5, TimeUnit.SECONDS));
        eq(true, link.isDead());
        Viewer late = new Viewer(new UsbLink(new Driver(), new Host(), () -> { }));
        late.connection.close(0);
        eq("closed null", late.next());
        eq(true, rejectsAttach(link));
    }

    private static boolean rejectsAttach(UsbLink link) {
        try {
            link.attach(new UsbTransport(() -> link));
            return false;
        } catch (IOException e) {
            return true;
        }
    }
}
