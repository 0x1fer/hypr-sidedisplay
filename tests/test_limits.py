"""Limits on connections that are not (yet) approved."""

import struct
import threading
import unittest
from unittest import mock

from helpers import (KEY_B, Case, FakeNotify, FakeTransport, identification, key, make_args,
                     message, sd, wait_until)
import usb_aoa


class Deadline(Case):
    def test_trickled_bytes_do_not_extend_it(self):
        self.patch("IDENT_TIMEOUT", 0.3)
        v = self.viewer()
        data = identification()
        for i in range(60):
            try:
                v.client.sendall(data[i:i + 1])
            except OSError:
                break
            v.thread.join(0.05)
            if not v.thread.is_alive():
                break
        self.assertFalse(v.thread.is_alive())
        self.assertLess(i, 30)
        self.assert_nothing_created()

    def test_identification_without_full_payload_does_not_count(self):
        self.patch("IDENT_TIMEOUT", 0.2)
        for n, payload in enumerate((b"", bytes(80))):
            with self.subTest(len(payload)):
                v = self.viewer(ip=f"192.0.2.{n + 1}")
                v.send(identification(payload=payload))
                self.assertEqual(v.read_to_end(), [])
        self.assertEqual(FakeNotify.instances, [])

    def test_identification_stops_it(self):
        self.patch("IDENT_TIMEOUT", 0.2)
        v = self.viewer()
        v.send(identification())
        self.approve(v)
        v.thread.join(0.4)
        self.assertTrue(v.thread.is_alive())

    def test_no_socket_timeout_is_set(self):
        v = self.viewer()
        self.assertIsNone(v.transport.sock.gettimeout())

    def test_other_client_types_do_not_stop_it(self):
        self.patch("IDENT_TIMEOUT", 0.2)
        v = self.viewer()
        v.send(identification(client_type=1))  # web display; 3 is audio, see test_audio.py
        v.consumed()
        self.assertEqual(v.read_to_end(), [])
        v.thread.join(3)
        self.assertTrue(v.session.closed)
        self.assertEqual(FakeNotify.instances, [])
        self.assert_nothing_created()
        self.assertEqual(sum(self.gate.unapproved.values()), 0)


class Counters(Case):
    def open(self, ip):
        transport = FakeTransport(ip)
        session = sd.open_session(transport, mock.Mock(approval="ask"), self.gate)
        if session is None:
            self.assertTrue(transport.closed)
        else:
            self.addCleanup(session.close)
        return session

    def test_per_address_and_total(self):
        first = [self.open("a") for _ in range(4)]
        self.assertNotIn(None, first)
        self.assertIsNone(self.open("a"))
        for ip in "bcd":
            self.assertNotIn(None, [self.open(ip) for _ in range(4)])
        self.assertIsNone(self.open("e"))
        first[0].close()
        first[0].close()                                # counted once only
        self.assertIsNotNone(self.open("e"))
        self.assertIsNone(self.open("e"))

    def test_refused_connection_is_closed(self):
        viewers = [self.viewer() for _ in range(4)]
        extra = self.viewer()
        self.assertIsNone(extra.session)
        self.assertIsNone(extra.read())
        viewers[0].client.close()
        viewers[0].thread.join(3)
        self.assertIsNotNone(self.viewer().session)

    def test_approval_frees_the_slot(self):
        v = self.viewer()
        v.send(identification())
        self.assertEqual(sum(self.gate.unapproved.values()), 1)
        self.approve(v)
        self.assertEqual(sum(self.gate.unapproved.values()), 0)
        v.finish()
        self.assertEqual(sum(self.gate.unapproved.values()), 0)


class Payload(Case):
    @staticmethod
    def announce(length):
        h = sd.header(99, length)
        return bytes(h)

    def test_small_before_approval(self):
        v = self.viewer()
        v.send(self.announce(4097))
        self.assertEqual(v.read_to_end(), [])
        v.thread.join(3)
        self.assertTrue(v.session.closed)

    def test_4096_is_accepted_before_approval(self):
        v = self.viewer()
        v.send(message(99, bytes(4096)))
        v.consumed()
        self.assertTrue(v.thread.is_alive())

    def test_one_mebibyte_after_approval(self):
        v = self.viewer()
        v.send(identification())
        self.approve(v)
        v.send(message(99, bytes(sd.MAX_PAYLOAD)) + key(KEY_B))
        wait_until(lambda: self.key_events(), what="key after a large message")
        v.send(self.announce(sd.MAX_PAYLOAD + 1))
        v.read_to_end()
        v.thread.join(3)
        self.assertTrue(v.session.closed)


class ThreadsThatCannotStart(Case):
    FAILURE = RuntimeError("can't start new thread")

    def test_identification_timer(self):
        transport = FakeTransport()
        session = sd.open_session(transport, make_args(), self.gate)
        with mock.patch.object(sd.threading.Timer, "start", side_effect=self.FAILURE), \
                self.assertLogs("sidedisplay", "ERROR"):
            session.run()
        self.assertTrue(session.closed)
        self.assertTrue(transport.closed)
        self.assertEqual(sum(self.gate.unapproved.values()), 0)

    def test_session_thread(self):
        transport = FakeTransport()
        after_start = []
        gate, failure = self.gate, self.FAILURE

        class Watcher:
            """Hands main()'s start_session one connection."""

            def __init__(self, start_session, stop, approval):
                self.start_session = start_session

            def join(self, timeout=None):
                pass

            def start(self):
                with mock.patch.object(sd.threading.Thread, "start", side_effect=failure):
                    self.start_session(transport)
                after_start.append((transport.closed, sum(gate.unapproved.values())))

        args = sd.parse_args(["--no-discovery"])
        with mock.patch.object(usb_aoa, "UsbWatcher", Watcher), \
                mock.patch.object(sd, "parse_args", return_value=args), \
                mock.patch.object(sd, "check_environment"), \
                mock.patch.object(sd, "Gatekeeper", return_value=gate), \
                mock.patch.object(sd.logging, "basicConfig"), \
                mock.patch.object(sd.signal, "signal"), \
                mock.patch.object(sd.socket, "socket"), \
                mock.patch.object(sd.select, "select", side_effect=KeyboardInterrupt), \
                self.assertLogs("sidedisplay", "ERROR"):
            sd.main()
        self.assertEqual(after_start, [(True, 0)])


class Errors(Case):
    def run_and_collect(self, v):
        v.thread.join(3)
        self.assertTrue(v.session.closed)

    def test_unexpected_errors_close_the_session(self):
        unhandled = []
        with mock.patch.object(threading, "excepthook", unhandled.append):
            for n, error in enumerate((struct.error, ValueError, RuntimeError)):
                with self.subTest(error.__name__):
                    v = self.viewer(ip=f"192.0.2.{n + 1}")
                    v.session.handle = mock.Mock(side_effect=error("boom"))
                    with self.assertLogs("sidedisplay", "ERROR"):
                        v.send(message(sd.T_PING))
                        self.run_and_collect(v)
        self.assertEqual(unhandled, [])

    def test_failure_to_start_after_approval(self):
        self.hypr.fail_eval = True
        v = self.viewer()
        v.send(identification())
        with self.assertLogs("sidedisplay", "ERROR"):
            self.prompt().answer()
            v.read_to_end()
            self.run_and_collect(v)
        self.assertFalse(v.session.approved)


if __name__ == "__main__":
    unittest.main()
