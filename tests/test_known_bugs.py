"""Deterministic reproductions of bugs that have been fixed."""

import socket
import threading
import unittest
from unittest import mock

from helpers import (Case, FakeCapturer, FakeTransport, identification, sd, tcp_pair,
                     wait_until)


def parts(data):
    return data[:sd.HEADER_SIZE], data[sd.HEADER_SIZE:]


class KnownBugs(Case):
    def usb_session(self, **ident):
        transport = FakeTransport(trusted=True)
        session = self.session(transport)
        session.on_identification(*parts(identification(**ident)))
        return session, transport

    def capturer(self, index):
        wait_until(lambda: len(FakeCapturer.instances) > index, what="capturer")
        return FakeCapturer.instances[index]

    def test_s1_settings_change_looks_like_a_capture_failure(self):
        """The old capturer's EOF must not be taken for a failing encoder, even when the
        stream thread sees it before the new settings are in place."""
        for preferred, codec in ((3, "jpeg"), (4, "h264")):
            with self.subTest(codec):
                FakeCapturer.instances = []
                eof, reacted = threading.Event(), threading.Event()
                armed, seen_before_change = [], []

                class Ordered(FakeCapturer):
                    def __init__(self, *args):
                        super().__init__(*args)
                        if FakeCapturer.instances[0] is not self:
                            reacted.set()

                    def grab(self, full):
                        try:
                            return super().grab(full)
                        except EOFError:
                            eof.set()
                            raise

                    def end_first(self):
                        """Hold whoever ends the grab until the stream thread had the EOF
                        and time to act on it."""
                        if armed:
                            old = armed.pop()
                            eof.wait(3)
                            reacted.wait(0.3)   # it may rightly wait for the change instead
                            seen_before_change.append(eof.is_set()
                                                      and session.stream_params == old)

                    def interrupt(self):
                        super().interrupt()
                        self.end_first()

                    def close(self):
                        super().close()
                        self.end_first()

                self.patch("Capturer", Ordered)
                session, transport = self.usb_session(preferred=preferred)
                self.assertTrue(self.capturer(0).waiting_for_damage.wait(3))
                with self.assertNoLogs("sidedisplay", "WARNING"):
                    armed.append(session.stream_params)
                    session.on_identification(*parts(identification(preferred=preferred,
                                                                    quality=30)))
                    self.assertTrue(self.capturer(1).waiting_for_damage.wait(3))
                self.assertEqual(seen_before_change, [True])
                self.assertFalse(transport.was_shut_down.is_set())
                session.close()
                self.assertEqual([(c.codec, c.quality, c.closed)
                                  for c in FakeCapturer.instances],
                                 [(codec, 70, True), (codec, 30, True)])

    def test_s2_disconnect_deadlocks_behind_a_stalled_send(self):
        client, server, addr = tcp_pair()
        client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        session = self.session(sd.TcpTransport(server, addr))

        def stalled():
            try:
                session.send(sd.header(sd.T_FRAMEBUFFER), bytes(32 * 1024 * 1024))
            except OSError:
                pass

        sender = threading.Thread(target=stalled, daemon=True)
        closer = threading.Thread(target=session.send_disconnect, daemon=True)

        def unblock():
            client.close()                              # the stalled send fails
            for t in (sender, closer):
                if t.ident:
                    t.join(3)

        self.addCleanup(unblock)
        sender.start()
        wait_until(session.send_lock.locked, what="send")
        closer.start()
        closer.join(1.5)
        self.assertFalse(closer.is_alive(), "send_disconnect() is stuck")

    def test_s4_discovery_dies_when_sendto_fails(self):
        stop = threading.Event()
        requests = [(sd.DISCOVERY_REQUEST, ("192.0.2.1", 1)),
                    (sd.DISCOVERY_REQUEST, ("192.0.2.2", 2))]
        sock = mock.Mock()

        def recvfrom(_):
            if requests:
                return requests.pop(0)
            stop.set()
            raise socket.timeout

        sock.recvfrom.side_effect = recvfrom
        sock.sendto.side_effect = [OSError("network unreachable"), 308]
        with mock.patch.object(sd.socket, "socket", return_value=sock):
            try:
                sd.discovery_loop("host", sd.PORT, stop)
            except OSError as e:
                self.fail(f"the discovery thread would die: {e}")
        self.assertEqual(sock.sendto.call_count, 2)

    def test_s5_no_full_frame_after_play(self):
        session, transport = self.usb_session()
        self.assertTrue(self.capturer(0).waiting_for_damage.wait(3))  # blocked in grab(False)
        frames = transport.sent.count(sd.T_FRAMEBUFFER)
        self.assertEqual(frames, 1)
        for state in (sd.STREAM_PAUSE, sd.STREAM_PLAY):
            hdr = sd.header(sd.T_EVT_DISPLAY_SETTINGS)
            hdr[8] = state
            session.handle(sd.T_EVT_DISPLAY_SETTINGS, hdr, b"")
        wait_until(lambda: transport.sent.count(sd.T_FRAMEBUFFER) > frames, timeout=0.5,
                   what="a full frame after play")

    def test_s7_output_left_behind_when_configuring_it_fails(self):
        self.hypr.fail_eval = True
        session = self.session(FakeTransport(trusted=True))
        with self.assertRaises(RuntimeError):
            session.on_identification(*parts(identification()))
        session.close()
        self.assertEqual(self.hypr.count("output", "create"), 1)
        self.assertEqual(self.hypr.count("output", "remove"), 1)

    def test_s11_pen_with_non_finite_coordinates(self):
        session = self.session(FakeTransport(trusted=True))
        session.touch = mock.Mock()
        for value in (float("nan"), float("inf")):
            hdr = sd.header(sd.T_INPUT_PEN)
            sd.struct.pack_into("<ii", hdr, 8, 800, 600)
            sd.struct.pack_into("<ff", hdr, 16, value, value)
            hdr[36] = 1
            try:
                session.on_pen(hdr)
            except (ValueError, OverflowError) as e:
                self.fail(f"on_pen raised {e!r}")
        session.touch.update.assert_not_called()


if __name__ == "__main__":
    unittest.main()
