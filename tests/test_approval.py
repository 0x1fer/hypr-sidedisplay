"""Nothing is shown to or accepted from a network viewer before it is approved."""

import fcntl
import json
import os
import signal
import socket
import stat
import struct
import subprocess
import sys
import termios
import threading
import unittest
from unittest import mock

from helpers import (KEY_A, KEY_B, LINUX_B, Case, FakeCapturer, FakeNotify, FakeTransport,
                     FakeUInput, identification, key, message, rotation, sd, stream_state, touch,
                     wait_until)

REAL_POPEN = subprocess.Popen


def wait_delivered(sock):
    """Wait until the peer's kernel has acknowledged everything sent on sock."""
    def unacknowledged():
        return struct.unpack("i", fcntl.ioctl(sock.fileno(), termios.TIOCOUTQ, bytes(4)))[0]
    wait_until(lambda: unacknowledged() == 0, what="delivery")


class Gate(Case):
    def test_nothing_before_approval(self):
        v = self.viewer()
        v.send(identification())
        prompt = self.prompt()
        self.assertEqual([v.read() for _ in range(3)], [sd.T_PING] * 3)
        self.assert_nothing_created()
        argv = prompt.argv
        self.assertEqual(argv[0], "notify-send")
        for option in ("--urgency=critical", "--app-name=hypr-sidedisplay", "allow=Allow",
                       "deny=Deny"):
            self.assertIn(option, argv)
        self.assertEqual(argv.index("--"), len(argv) - 3)
        self.assertIn("192.0.2.1", argv[-1])
        self.assertNotIn("shell", prompt.kwargs)
        prompt.answer()
        missing = {sd.T_VISIBILITY, sd.T_FRAMEBUFFER}   # sent in either order
        while missing:
            htype = v.read()
            self.assertIsNotNone(htype)
            missing.discard(htype)
        self.assertEqual(self.hypr.count("output", "create"), 1)
        self.assertEqual(len(FakeUInput.instances), 3)

    def test_input_before_approval_is_never_applied(self):
        v = self.viewer()
        v.send(identification())
        v.send(key(KEY_A) + touch() + message_pen())
        v.consumed()
        self.approve(v)
        self.assertEqual(self.key_events(), [])
        v.send(key(KEY_B))
        wait_until(lambda: self.key_events(), what="key")
        self.assertEqual(self.key_events(), [(LINUX_B, 1)])

    def test_input_still_queued_at_approval_is_dropped(self):
        self.hypr.gate = threading.Event()
        v = self.viewer()
        v.send(identification())
        self.prompt().answer()
        self.assertTrue(self.hypr.in_eval.wait(3))      # activation is in progress
        v.send(identification())                        # the receive loop waits on this one
        v.send(key(KEY_A))                              # ... so this stays queued
        wait_until(lambda: v.transport.arrived() >= v.sent_bytes, what="arrival")
        self.hypr.gate.set()
        wait_until(lambda: v.session.approved, what="approval")
        v.send(key(KEY_B))
        wait_until(lambda: self.key_events(), what="key")
        self.assertEqual(self.key_events(), [(LINUX_B, 1)])

    def approve_with_urgent_data_queued(self, before, urgent):
        """Queue before + urgent (sent as TCP out-of-band data) + a key, then approve."""
        self.hypr.gate = threading.Event()
        v = self.viewer()
        v.send(identification())
        self.prompt().answer()
        self.assertTrue(self.hypr.in_eval.wait(3))
        v.send(identification())                        # the receive loop waits on this one
        v.send(before)
        v.client.sendall(urgent, socket.MSG_OOB)        # marks the last byte as urgent
        v.sent_bytes += len(urgent)
        v.send(key(KEY_A))
        wait_delivered(v.client)
        self.hypr.gate.set()
        wait_until(lambda: v.session.approved, what="approval")
        return v

    def test_urgent_byte_does_not_hide_queued_input(self):
        v = self.approve_with_urgent_data_queued(key(KEY_A), b"!")
        # The extra byte is now part of the stream, which shifts every later message. That may
        # only get the connection closed, here by an impossible payload length.
        v.send(b"\xff" * sd.HEADER_SIZE * 2)
        v.read_to_end()
        v.thread.join(3)
        self.assertTrue(v.session.closed)
        self.assertEqual(self.key_events(), [])

    def test_urgent_byte_inside_a_message_keeps_the_stream_aligned(self):
        v = self.approve_with_urgent_data_queued(b"", key(KEY_A))
        v.send(key(KEY_B))
        wait_until(lambda: self.key_events(), what="key")
        self.assertEqual(self.key_events(), [(LINUX_B, 1)])

    def assert_refused(self, v):
        seen = v.read_to_end()
        self.assertEqual([t for t in seen if t != sd.T_PING], [sd.T_DISCONNECT])
        v.thread.join(3)
        self.assertTrue(v.session.closed)
        self.assert_nothing_created()

    def test_refusals(self):
        answers = {"deny": (b"deny\n", 0), "dismissed": (b"", 0), "other word": (b"Allow\n", 0),
                   "extra text": (b"allow\nallow\n", 0), "padded": (b" allow\n", 0),
                   "failed": (b"allow\n", 1)}
        for n, (name, answer) in enumerate(answers.items()):
            with self.subTest(name):
                v = self.viewer(ip=f"192.0.2.{n + 1}")
                v.send(identification())
                self.prompt(n).answer(*answer)
                self.assert_refused(v)
                self.assertIn(v.transport.ip, self.gate.denied)

    def test_timeout(self):
        self.patch("APPROVAL_TIMEOUT", 0.2)
        v = self.viewer()
        v.send(identification())
        self.assert_refused(v)
        self.assertEqual(self.prompt().signals, [signal.SIGINT])
        self.assertTrue(self.prompt().reaped)
        self.assertIn("192.0.2.1", self.gate.denied)

    def test_notify_send_missing(self):
        def missing(*args, **kwargs):
            raise FileNotFoundError("notify-send")
        self.patch_popen(missing)
        v = self.viewer()
        with self.assertLogs("sidedisplay", "WARNING") as logs:
            v.send(identification())
            self.assert_refused(v)
        self.assertIn("cannot run notify-send", "\n".join(logs.output))

    def test_identity_change_while_waiting(self):
        for n, changed in enumerate((identification(model="Other"),
                                     identification(instance="guid-2"))):
            with self.subTest(n):
                v = self.viewer(ip=f"192.0.2.{n + 1}")
                v.send(identification())
                prompt = self.prompt(n)
                v.send(changed)
                self.assert_refused(v)
                self.assertEqual(prompt.signals, [signal.SIGINT])

    def test_identity_change_after_approval(self):
        v = self.viewer()
        v.send(identification())
        self.approve(v)
        v.send(identification(instance="guid-2"))
        v.read_to_end()
        v.thread.join(3)
        self.assertTrue(v.session.closed)
        self.assertEqual(self.hypr.count("output", "remove"), 1)
        self.assertTrue(all(d.closed for d in FakeUInput.instances))

    def test_settings_change_does_not_ask_again(self):
        v = self.viewer()
        v.send(identification())
        self.approve(v)
        v.send(identification(quality=33))
        wait_until(lambda: any(c.quality == 33 for c in FakeCapturer.instances),
                   what="new settings")     # capturers are created by the stream thread
        self.assertEqual(len(FakeNotify.instances), 1)

    def test_disconnect_while_waiting(self):
        v = self.viewer()
        v.send(identification())
        prompt = self.prompt()
        v.client.close()
        v.thread.join(3)
        self.assertTrue(v.session.closed)
        self.assertEqual(prompt.signals, [signal.SIGINT])
        self.assertTrue(prompt.reaped)
        self.assertFalse(v.session.approval_thread.is_alive())
        self.assert_nothing_created()
        self.assertEqual((dict(self.gate.prompts), self.gate.denied), ({}, {}))

    def test_allow_that_loses_the_race_with_close(self):
        answered = threading.Event()
        end_prompt = self.gate.end_prompt

        def spy(*args, **kwargs):
            end_prompt(*args, **kwargs)
            answered.set()

        self.gate.end_prompt = spy
        v = self.viewer()
        v.send(identification())
        prompt = self.prompt()
        with v.session.state_lock:
            prompt.answer()
            self.assertTrue(answered.wait(3))           # "allow" was read
            closer = threading.Thread(target=v.session.close)
            closer.start()
            wait_until(lambda: v.session.closed, what="close")
        closer.join(3)
        v.session.approval_thread.join(3)
        self.assertFalse(v.session.approved)
        self.assert_nothing_created()

    def test_close_during_activation_removes_everything(self):
        self.hypr.gate = threading.Event()
        v = self.viewer()
        v.send(identification())
        self.prompt().answer()
        self.assertTrue(self.hypr.in_eval.wait(3))
        v.client.close()
        wait_until(lambda: v.session.closed, what="close")
        self.hypr.gate.set()
        v.thread.join(3)
        self.assertEqual(self.hypr.count("output", "remove"), 1)
        self.assertTrue(all(d.closed for d in FakeUInput.instances))
        self.assertTrue(all(c.closed for c in FakeCapturer.instances))


class ViewerState(Case):
    """Rotation and pause/play are not input: the latest value is applied once, on approval."""

    def waiting(self):
        v = self.viewer()
        v.send(identification())
        self.prompt()
        return v

    def transforms(self):
        return [c[1].split("transform = ")[1].split()[0] for c in self.hypr.calls
                if c[0] == "eval" and "transform = " in c[1]]

    def test_latest_values_are_applied_on_approval(self):
        v = self.waiting()
        v.send(rotation(2) + stream_state(sd.STREAM_PLAY) + rotation(3) + rotation(9)
               + stream_state(sd.STREAM_PAUSE) + stream_state(7) + rotation(0))
        v.consumed()
        self.assert_nothing_created()
        self.assertTrue(v.session.playing.is_set())
        self.approve(v)
        self.assertEqual(v.session.monitor.transform, 2)
        self.assertEqual(self.transforms(), ["2"])  # turned from the first monitor rule on
        self.assertFalse(v.session.playing.is_set())

    def test_play_after_pause_before_approval(self):
        v = self.waiting()
        v.send(stream_state(sd.STREAM_PAUSE) + stream_state(sd.STREAM_PLAY))
        v.consumed()
        self.approve(v)
        self.assertTrue(v.session.playing.is_set())

    def test_messages_queued_at_approval_are_applied(self):
        self.hypr.gate = threading.Event()
        v = self.waiting()
        v.send(rotation(2))
        v.consumed()
        self.prompt().answer()
        self.assertTrue(self.hypr.in_eval.wait(3))
        v.send(identification())                        # the receive loop waits on this one
        v.send(rotation(4) + stream_state(sd.STREAM_PAUSE))
        wait_delivered(v.client)
        self.hypr.gate.set()
        wait_until(lambda: not v.session.playing.is_set(), what="pause")
        self.assertEqual(v.session.monitor.transform, 3)

    def test_message_read_during_activation_is_not_lost(self):
        self.hypr.gate = threading.Event()
        v = self.waiting()
        self.prompt().answer()
        self.assertTrue(self.hypr.in_eval.wait(3))
        v.send(rotation(4))
        v.consumed()
        self.hypr.gate.set()
        wait_until(lambda: v.session.monitor and v.session.monitor.transform == 3,
                   what="rotation")


class InterposingLock:
    """A lock that runs a callback once, right after it is first released."""

    def __init__(self, after_release):
        self.lock = threading.Lock()
        self.after_release = after_release

    def __enter__(self):
        self.lock.acquire()

    def __exit__(self, *exc):
        self.lock.release()
        callback, self.after_release = self.after_release, None
        if callback:
            callback()


class Flood(Case):
    def ask(self, ip):
        v = self.viewer(ip=ip)
        v.send(identification())
        return v

    def assert_refused_silently(self, v, prompts):
        self.assertEqual([t for t in v.read_to_end() if t != sd.T_PING], [sd.T_DISCONNECT])
        self.assertEqual(len(FakeNotify.instances), prompts)

    def test_one_prompt_per_address(self):
        self.ask("192.0.2.1")
        self.prompt()
        self.assert_refused_silently(self.ask("192.0.2.1"), 1)
        self.assertEqual(self.gate.denied, {})

    def test_three_prompts_in_total(self):
        for n in range(3):
            self.ask(f"192.0.2.{n + 1}")
            self.prompt(n)
        self.assert_refused_silently(self.ask("192.0.2.9"), 3)

    def test_cool_down(self):
        v = self.ask("192.0.2.1")
        self.prompt().answer(b"deny\n")
        v.read_to_end()
        self.assert_refused_silently(self.ask("192.0.2.1"), 1)
        self.gate.denied["192.0.2.1"] = 0               # the cool-down has passed
        self.ask("192.0.2.1")
        self.prompt(1)

    def abandon(self, ip, index):
        v = self.ask(ip)
        self.prompt(index)
        v.client.close()
        v.thread.join(3)
        self.assertTrue(v.session.closed)

    def test_one_abandoned_prompt_is_free(self):
        self.abandon("192.0.2.1", 0)
        self.ask("192.0.2.1")
        self.prompt(1)

    def test_two_abandoned_prompts_start_a_cool_down(self):
        self.abandon("192.0.2.1", 0)
        self.abandon("192.0.2.1", 1)
        self.assert_refused_silently(self.ask("192.0.2.1"), 2)
        self.assertIn("192.0.2.1", self.gate.denied)
        self.ask("192.0.2.2")                           # other addresses are not affected
        self.prompt(2)

    def settle(self, allowed, ip="a"):
        self.assertIsNone(self.gate.begin_prompt(ip))
        self.gate.end_prompt(ip, allowed)

    def test_old_abandoned_prompt_is_forgotten(self):
        self.settle(None)
        self.gate.abandoned["a"] -= sd.ABANDON_WINDOW + 1
        self.settle(None)
        self.assertNotIn("a", self.gate.denied)

    def test_approval_resets_the_abandoned_count(self):
        for allowed in (None, True, None):
            self.settle(allowed)
        self.assertNotIn("a", self.gate.denied)

    def test_abandoned_records_are_bounded(self):
        self.patch("MAX_DENIED_RECORDS", 5)
        for n in range(30):
            self.settle(None, f"ip{n}")
        self.assertEqual(list(self.gate.abandoned), [f"ip{n}" for n in range(25, 30)])

    def begin_during_end_prompt(self, allowed):
        """What begin_prompt says the first time end_prompt lets go of the lock."""
        results = []
        self.assertIsNone(self.gate.begin_prompt("a"))
        self.gate.lock = InterposingLock(lambda: results.append(self.gate.begin_prompt("a")))
        self.gate.end_prompt("a", allowed)
        self.assertEqual(len(results), 1)
        return results[0]

    def test_no_prompt_between_refusal_and_cool_down(self):
        self.assertEqual(self.begin_during_end_prompt(False), "rejected recently")

    def test_no_prompt_between_second_abandonment_and_cool_down(self):
        self.settle(None)
        self.assertEqual(self.begin_during_end_prompt(None), "rejected recently")

    def test_prompt_thread_that_cannot_start(self):
        transport = FakeTransport()
        session = self.session(transport)
        data = identification()
        with mock.patch.object(sd.threading.Thread, "start",
                               side_effect=RuntimeError("can't start new thread")), \
                self.assertLogs("sidedisplay", "WARNING"):
            session.on_identification(data[:sd.HEADER_SIZE], data[sd.HEADER_SIZE:])
        self.assertTrue(transport.was_shut_down.is_set())
        self.assertIn(sd.T_DISCONNECT, transport.sent)
        self.assertIsNone(session.approval_thread)
        self.assertEqual((dict(self.gate.prompts), self.gate.denied), ({}, {}))
        self.assert_nothing_created()

    def test_records_are_bounded(self):
        self.patch("MAX_DENIED_RECORDS", 5)
        for n in range(30):
            self.assertIsNone(self.gate.begin_prompt(f"ip{n}"))
            self.gate.end_prompt(f"ip{n}", False)
        self.assertEqual(list(self.gate.denied), [f"ip{n}" for n in range(25, 30)])
        self.assertEqual(len(self.gate.prompts), 0)
        self.patch("DENY_COOLDOWN", -1)
        self.gate.denied = {ip: 0 for ip in self.gate.denied}
        self.gate.begin_prompt("new")
        self.assertEqual(self.gate.denied, {})


class Text(Case):
    HOSTILE = "<b>Evil</b> & \u202egnp\u2066\n\x1b[2J\\074i\u200b" + "x" * 100

    def test_clean_text(self):
        self.assertEqual(sd.clean_text("a\u202eb\x00c\nd\u2028e\\n \u200f f"), "abc d en f")
        self.assertEqual(sd.clean_text("x" * 50, 10), "x" * 10 + "...")

    def test_prompt_escapes_the_device_model(self):
        v = self.viewer()
        v.send(identification(model=self.HOSTILE))
        body = self.prompt().argv[-1]
        self.assertIn("&lt;b&gt;Evil&lt;/b&gt; &amp; gnp", body)
        lines = body.split("\n")  # the server's sentence and the name; the model adds none
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[1].startswith("Calls itself: “&lt;b&gt;"), lines[1])
        for bad in ("<", ">", "\u202e", "\u2066", "\r", "\u2028", "\x1b", "\u200b", "\\",
                    "x" * 41):
            self.assertNotIn(bad, body)


class Remember(Case):
    def setUp(self):
        super().setUp()
        self.addCleanup(os.umask, os.umask(0o022))  # fixtures must not be group-writable

    def path(self):
        return os.path.join(self.tmp.name, "hypr-sidedisplay", "trusted.json")

    def connect(self, instance="guid-1", ip="192.0.2.1", approval="remember", **args):
        v = self.viewer(ip=ip, approval=approval, **args)
        v.send(identification(instance=instance))
        return v

    def stored(self):
        with open(self.path()) as f:
            return json.load(f)

    def record(self, with_input=True, guid="guid-1"):
        return {"trusted": [{"id": guid, "input": with_input}]}

    def test_view_only_permission_does_not_cover_input(self):
        self.approve(self.connect(view_only=True))
        self.assertEqual(self.stored(), self.record(False))
        again = self.connect(ip="192.0.2.2", view_only=True)
        wait_until(lambda: again.session.approved, what="remembered approval")
        self.assertEqual(len(FakeNotify.instances), 1)
        full = self.connect(ip="192.0.2.3")
        self.assertIn("keyboard", self.prompt(1).argv[-1])
        self.assertFalse(full.session.approved)
        self.approve(full, 1)
        self.assertEqual(self.stored(), self.record(True))

    def test_full_permission_covers_view_only(self):
        self.approve(self.connect())
        v = self.connect(ip="192.0.2.2", view_only=True)
        wait_until(lambda: v.session.approved, what="remembered approval")
        self.assertEqual(len(FakeNotify.instances), 1)
        self.assertEqual(self.stored(), self.record(True))

    def test_view_only_approval_keeps_full_permission(self):
        self.gate.remember("guid-1", True)
        self.gate.remember("guid-1", False)
        self.assertEqual(self.stored(), self.record(True))

    def test_approved_device_is_not_asked_again(self):
        v = self.connect()
        self.approve(v)
        self.assertEqual(self.stored(), self.record())
        self.assertEqual(stat.S_IMODE(os.stat(self.path()).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(self.path())).st_mode), 0o700)
        self.assertEqual(os.listdir(os.path.dirname(self.path())), ["trusted.json"])
        again = self.connect(ip="192.0.2.2")
        wait_until(lambda: again.session.approved, what="remembered approval")
        self.assertEqual(len(FakeNotify.instances), 1)
        self.connect(instance="guid-2", ip="192.0.2.3")
        self.prompt(1)

    def test_ask_mode_ignores_and_does_not_write_the_file(self):
        v = self.connect(approval="ask")
        self.approve(v)
        self.assertFalse(os.path.exists(self.path()))
        self.gate.remember("guid-1", True)
        self.connect(ip="192.0.2.2", approval="ask")
        self.prompt(1)

    def test_corrupt_file_means_asking(self):
        os.makedirs(os.path.dirname(self.path()))
        contents = (b"{", b"[1]", b'{"trusted": "guid-1"}', b'{"trusted": [1]}', b"\xff\xfe\x00",
                    b"[" * 50000, b" " * 70000, b'{"trusted": ["guid-1"]}',
                    b'{"trusted": [{"id": "guid-1"}]}',
                    b'{"trusted": [{"id": "guid-1", "input": 1}]}',
                    b'{"trusted": [{"id": 1, "input": true}]}')
        for content in contents:
            with self.subTest(content[:20]):
                with open(self.path(), "wb") as f:
                    f.write(content)
                self.assertFalse(self.gate.is_trusted("guid-1", False))
        v = self.connect()
        self.approve(v)
        self.assertTrue(self.gate.is_trusted("guid-1", True))

    def test_empty_guid_is_never_remembered(self):
        v = self.connect(instance="")
        self.approve(v)
        self.assertFalse(os.path.exists(self.path()))
        os.makedirs(os.path.dirname(self.path()))
        with open(self.path(), "w") as f:
            json.dump(self.record(guid=""), f)
        self.assertFalse(self.gate.is_trusted("", False))

    def write_record(self, path):
        with open(path, "w") as f:
            json.dump(self.record(), f)

    def assert_ignored(self):
        with self.assertLogs("sidedisplay", "WARNING"):
            self.assertFalse(self.gate.is_trusted("guid-1", False))

    def test_symlinked_file_is_ignored_and_not_followed(self):
        os.makedirs(os.path.dirname(self.path()))
        target = os.path.join(self.tmp.name, "elsewhere")
        self.write_record(target)
        os.symlink(target, self.path())
        self.assert_ignored()
        with self.assertLogs("sidedisplay", "WARNING"):
            self.gate.remember("guid-2", True)
        self.assertFalse(os.path.islink(self.path()))
        with open(target) as f:
            self.assertEqual(json.load(f), self.record())

    def test_fifo_is_ignored(self):
        os.makedirs(os.path.dirname(self.path()))
        os.mkfifo(self.path())
        self.assert_ignored()

    def test_file_of_another_user_is_ignored(self):
        os.makedirs(os.path.dirname(self.path()))
        self.write_record(self.path())
        real_fstat = os.fstat

        def foreign(fd):
            values = list(real_fstat(fd))
            values[stat.ST_UID] += 1
            return os.stat_result(values)

        with mock.patch.object(sd.os, "fstat", foreign):
            self.assert_ignored()

    def assert_directory_left_alone(self, directory):
        before = self.stored()
        self.assert_ignored()
        with self.assertLogs("sidedisplay", "WARNING"):
            self.gate.remember("guid-2", True)
        self.assertEqual(self.stored(), before)
        self.assertEqual(stat.S_IMODE(os.stat(directory).st_mode), 0o755)
        self.assertEqual(os.listdir(directory), ["trusted.json"])

    def test_symlinked_directory_is_left_alone(self):
        target = os.path.join(self.tmp.name, "elsewhere")
        os.mkdir(target)
        os.chmod(target, 0o755)
        os.symlink(target, os.path.dirname(self.path()))
        self.write_record(self.path())
        self.assert_directory_left_alone(target)

    def test_directory_of_another_user_is_left_alone(self):
        directory = os.path.dirname(self.path())
        os.mkdir(directory)
        os.chmod(directory, 0o755)
        self.write_record(self.path())
        with mock.patch.object(sd.os, "getuid", return_value=os.getuid() + 1):
            self.assert_directory_left_alone(directory)

    def test_writable_by_others_is_ignored(self):
        directory = os.path.dirname(self.path())
        os.makedirs(directory)
        self.write_record(self.path())
        cases = ((self.path(), 0o620), (self.path(), 0o602), (directory, 0o720),
                 (directory, 0o702))
        for target, mode in cases:
            with self.subTest(target=os.path.basename(target), mode=oct(mode)):
                os.chmod(directory, 0o700)
                os.chmod(self.path(), 0o600)
                self.assertTrue(self.gate.is_trusted("guid-1", True))
                os.chmod(target, mode)
                self.assert_ignored()

    def test_writing_does_not_keep_what_others_could_change(self):
        directory = os.path.dirname(self.path())
        os.makedirs(directory)
        self.write_record(self.path())
        os.chmod(self.path(), 0o666)
        os.chmod(directory, 0o777)
        with self.assertLogs("sidedisplay", "WARNING"):
            self.gate.remember("guid-2", True)
        self.assertEqual(self.stored(), self.record(guid="guid-2"))
        self.assertEqual(stat.S_IMODE(os.stat(self.path()).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(directory).st_mode), 0o700)

    def test_relative_state_home_is_ignored(self):
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": "relative", "HOME": self.tmp.name}):
            self.assertEqual(sd.default_trusted_file(), os.path.join(
                self.tmp.name, ".local", "state", "hypr-sidedisplay", "trusted.json"))


class Modes(Case):
    def test_off(self):
        v = self.viewer(approval="off")
        v.send(identification())
        v.read_until(sd.T_FRAMEBUFFER)
        v.send(key(KEY_B))
        wait_until(lambda: self.key_events(), what="key")
        self.assertEqual(FakeNotify.instances, [])

    def test_view_only(self):
        v = self.viewer(view_only=True)
        v.send(identification())
        self.assertNotIn("keyboard", self.prompt().argv[-1])
        self.approve(v)
        v.send(key(KEY_A) + touch() + message_pen() + key(KEY_B, 4))
        v.send(stream_state(sd.STREAM_PAUSE))
        wait_until(lambda: not v.session.playing.is_set(), what="pause")
        self.assertEqual(FakeUInput.instances, [])
        self.assertEqual(self.hypr.count("output", "create"), 1)

    def test_view_only_does_not_need_uinput(self):
        with mock.patch.object(sd.os.path, "exists", return_value=True), \
                mock.patch.dict(os.environ, {"HYPRLAND_INSTANCE_SIGNATURE": "x"}), \
                mock.patch.object(sd.os, "access", return_value=False):
            sd.check_environment(sd.parse_args(["--view-only"]))
            with self.assertRaises(SystemExit):
                sd.check_environment(sd.parse_args([]))

    def test_default_is_to_ask(self):
        args = sd.parse_args([])
        self.assertEqual((args.approval, args.view_only), ("ask", False))

    def test_usb_needs_no_approval(self):
        v = self.viewer(trusted=True)
        v.send(identification())
        v.read_until(sd.T_FRAMEBUFFER)
        self.assertEqual(FakeNotify.instances, [])
        self.assertIsNone(v.session.ident_timer)
        self.assertEqual(sum(self.gate.unapproved.values()), 0)

    def test_transports_are_untrusted_unless_marked(self):
        import usb_aoa
        self.assertIs(usb_aoa.AccessoryTransport.trusted, True)
        self.assertIs(sd.TcpTransport.trusted, False)
        for mark in (None, "yes", 1):
            with self.subTest(mark):
                self.assertFalse(self.session(FakeTransport(trusted=mark)).trusted)


def message_pen():
    return message(sd.T_INPUT_PEN, fields=[(8, "<ii", 800, 600), (16, "<ff", 1.0, 1.0),
                                           (36, "<B", 1)])


class RealProcess(Case):
    """A Python child stands in for notify-send to check signalling and reaping."""

    def child(self, code):
        proc = REAL_POPEN([sys.executable, "-I", "-c", code], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        self.addCleanup(proc.stdout.close)
        self.assertEqual(proc.stdout.readline(), b"ready\n")
        return proc

    # A shell starts background jobs with SIGINT ignored, and children inherit that.
    INTERRUPTIBLE = ("import signal, time; signal.signal(signal.SIGINT, signal.SIG_DFL); "
                     "print('ready', flush=True); time.sleep(30)")

    def test_interrupted_and_reaped(self):
        proc = self.child(self.INTERRUPTIBLE)
        sd.stop_process(proc)
        self.assertEqual(proc.returncode, -signal.SIGINT)

    def test_interrupted_when_the_tests_ignore_the_interrupt(self):
        self.addCleanup(signal.signal, signal.SIGINT,
                        signal.signal(signal.SIGINT, signal.SIG_IGN))
        proc = self.child(self.INTERRUPTIBLE)
        sd.stop_process(proc)
        self.assertEqual(proc.returncode, -signal.SIGINT)

    def test_killed_if_it_ignores_the_interrupt(self):
        proc = self.child("import signal, time; signal.signal(signal.SIGINT, signal.SIG_IGN); "
                          "print('ready', flush=True); time.sleep(30)")
        sd.stop_process(proc)
        self.assertEqual(proc.returncode, -signal.SIGKILL)


if __name__ == "__main__":
    unittest.main()
