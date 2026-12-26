"""Audio: who may have it, what is sent, and what happens to the default output.

pw-record and pactl are faked; the only sockets are on the loopback interface."""

import os
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from helpers import (KEY_A, KEY_B, LINUX_B, Case, FakeNotify, FakeUInput, identification, key,
                     message, rotation, sd, stream_state, touch, wait_until)
from test_tailscale import IP, NODE, TAILSCALE0, TailscaleCase, whois_output

GUID = "guid-1"
SPEAKERS = "alsa_output.speakers"
HEADPHONES = "alsa_output.headphones"


def chunk(number):
    """A packet's worth of PCM that can be told apart from the others and from silence."""
    return struct.pack("<H", number) * (sd.AUDIO_CHUNK // 2)


class Record:
    """Stands in for a pw-record process: its stdout is a real pipe fed by the test."""

    def __init__(self, sound, argv, kwargs):
        self.sound, self.argv, self.kwargs = sound, argv, kwargs
        properties = argv[argv.index("-P") + 1]
        self.name = None
        if "Audio/Sink" in properties:
            self.name = properties.split('node.name = "')[1].split('"')[0]
        read_end, self.write_end = os.pipe()
        self.stdout = os.fdopen(read_end, "rb")
        self.returncode, self.reaped = None, False
        self.lock = threading.Lock()

    def feed(self, data):
        view = memoryview(data)
        while view:
            view = view[os.write(self.write_end, view):]

    def kill(self):
        with self.lock:
            if self.returncode is None:
                self.returncode = -9
                os.close(self.write_end)
                self.sound.remove(self.name)

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.reaped = True
        return self.returncode


class Sound:
    """Stands in for PipeWire: the sinks, the default one, pactl and pw-record."""

    def __init__(self):
        self.sinks = [SPEAKERS, HEADPHONES]
        self.default = SPEAKERS
        self.records = []
        self.calls = []             # pactl arguments
        self.broken = set()         # pactl commands that fail
        self.no_pactl = self.no_pw_record = False
        self.hidden = False         # new speakers do not show up
        self.grab = False           # new speakers become the default on their own
        self.fallback = {}          # speaker -> the default before it was made the default
        self.delay = 0.0            # how long pactl takes
        self.after_list = None      # called once, when the sinks have been listed

    def spawn(self, argv, kwargs):
        if self.no_pw_record:
            raise FileNotFoundError(2, "No such file or directory", argv[0])
        record = Record(self, argv, kwargs)
        self.records.append(record)
        if record.name and not self.hidden:
            self.sinks.append(record.name)
            if self.grab:
                self.fallback[record.name], self.default = self.default, record.name
        return record

    def remove(self, name):
        """As PipeWire does when a node goes away."""
        if name in self.sinks:
            self.sinks.remove(name)
            if self.default == name:
                before = self.fallback.get(name)
                self.default = before if before in self.sinks else self.sinks[0]

    def run(self, argv, **kwargs):
        assert argv[0] == sd.PACTL, argv
        if self.no_pactl:
            raise FileNotFoundError(2, "No such file or directory", argv[0])
        args = tuple(argv[1:])
        self.calls.append(args)
        if self.delay:
            time.sleep(min(self.delay, kwargs["timeout"]))
            if self.delay > kwargs["timeout"]:
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        out = ""
        if args[0] in self.broken:
            return subprocess.CompletedProcess(argv, 1, "", "Failure: broken\n")
        if args == ("get-default-sink",):
            out = self.default + "\n"
        elif args == ("list", "short", "sinks"):
            out = "".join(f"{n}\t{name}\tPipeWire\ts16le 2ch 48000Hz\tIDLE\n"
                          for n, name in enumerate(self.sinks))
            if self.after_list:
                action, self.after_list = self.after_list, None
                action()
        else:
            assert args[0] == "set-default-sink" and args[1] in self.sinks, args
            self.fallback[args[1]], self.default = self.default, args[1]
        return subprocess.CompletedProcess(argv, 0, out, "")

    def changes(self):
        return [a for a in self.calls if a[0] == "set-default-sink"]


class AudioMixin:
    def fake_sound(self):
        self.sound = Sound()
        other = sd.subprocess.Popen

        def popen(argv, **kwargs):
            if argv[0] == sd.PW_RECORD:
                return self.sound.spawn(argv, kwargs)
            return other(argv, **kwargs)

        self.patch_popen(popen)
        p = mock.patch.object(sd.subprocess, "run", self.sound.run)
        p.start()
        self.addCleanup(p.stop)

    def screen(self, ip="192.0.2.1", guid=GUID, model="Pixel Tablet", **args):
        args.setdefault("approval", "off")
        v = self.viewer(ip=ip, **args)
        v.send(identification(instance=guid, model=model))
        wait_until(lambda: v.session in self.gate.screens, what="screen session")
        return v

    def audio(self, ip="192.0.2.1", guid=GUID, interface=None, receive_buffer=None, **args):
        v = self.viewer(ip=ip, **args)
        if interface is not None:
            v.transport.interface = interface
        if receive_buffer:
            v.client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, receive_buffer)
        v.send(identification(client_type=3, payload=guid.encode("utf-16-le").ljust(78, b"\0")))
        return v

    def playing(self, viewer):
        """The pw-record process of an accepted audio connection, ready to be fed."""
        def ready():
            stream = viewer.session.stream
            if not stream or not stream.proc:
                return False
            return stream.mode != "sink" or self.sound.default == stream.name

        wait_until(ready, what="audio")
        return viewer.session.stream.proc

    def refused(self, viewer):
        self.assertEqual(viewer.read_to_end(), [])  # closed without a word
        self.assertEqual(self.sound.records, [])
        self.assertEqual(self.sound.calls, [])
        wait_until(viewer.session.done.is_set, what="the connection to be closed")

    def ended(self, viewer, record):
        viewer.read_to_end()
        wait_until(viewer.session.done.is_set, what="audio to end")
        self.assertIsNotNone(record.returncode)
        self.assertTrue(record.reaped)

    def packet(self, viewer):
        header, payload = viewer.read_message()
        self.assertEqual(len(header), 128)
        self.assertEqual(struct.unpack_from("<iI", header), (sd.T_AUDIO, len(payload)))
        self.assertEqual(header[8:], bytes(120))
        return payload


class AudioCase(AudioMixin, Case):
    def setUp(self):
        super().setUp()
        self.fake_sound()


class Permission(AudioCase):
    def test_no_screen_session(self):
        self.refused(self.audio(approval="off"))

    def test_screen_not_approved_yet(self):
        screen = self.viewer()
        screen.send(identification())
        self.prompt()
        self.refused(self.audio())
        self.assertEqual(len(FakeNotify.instances), 1)  # audio never asks
        self.assertFalse(screen.session.stop.is_set())

    def test_never_asks_even_for_a_remembered_device(self):
        self.gate.remember(GUID, with_input=True)
        self.refused(self.audio(approval="remember"))
        self.assertEqual(FakeNotify.instances, [])

    def test_approved_by_the_prompt(self):
        screen = self.viewer()
        screen.send(identification())
        self.approve(screen)
        wait_until(lambda: screen.session in self.gate.screens, what="screen session")
        self.playing(self.audio())
        self.assertEqual(len(FakeNotify.instances), 1)

    def test_another_address(self):
        self.screen()
        self.refused(self.audio(ip="192.0.2.2"))

    def test_another_device_id(self):
        self.screen()
        self.refused(self.audio(guid="guid-2"))

    def test_no_device_id(self):
        self.screen(guid="")
        self.refused(self.audio(guid=""))

    def test_switched_off(self):
        self.screen(audio="off")
        self.refused(self.audio())

    def test_screen_already_closed(self):
        screen = self.screen()
        screen.send(message(sd.T_DISCONNECT))
        wait_until(screen.session.done.is_set, what="screen to close")
        self.refused(self.audio())

    def test_refused_connections_give_their_slot_back(self):
        for _ in range(sd.MAX_UNAPPROVED_PER_IP + 1):
            self.refused(self.audio())
        self.assertEqual(sum(self.gate.unapproved.values()), 0)

    def test_limits_apply_before_it_is_taken(self):
        for _ in range(sd.MAX_UNAPPROVED_PER_IP):
            self.viewer()
        self.assertIsNone(self.viewer().session)

    def test_accepted_connection_frees_its_slot(self):
        self.screen()
        self.playing(self.audio())
        self.assertEqual(sum(self.gate.unapproved.values()), 0)

    def test_full_length_identification(self):
        self.screen()
        v = self.viewer()
        v.send(identification(client_type=3))
        self.playing(v)

    def test_nothing_is_created_for_it(self):
        self.screen()
        calls, devices = len(self.hypr.calls), len(FakeUInput.instances)
        audio = self.audio()
        self.playing(audio)
        self.assertEqual((len(self.hypr.calls), len(FakeUInput.instances)), (calls, devices))
        self.assertIsNone(audio.session.monitor)

    def test_its_messages_are_ignored(self):
        screen = self.screen()
        audio = self.audio()
        self.playing(audio)
        transform = screen.session.monitor.transform
        audio.send(key(KEY_A) + touch() + rotation(2) + stream_state(sd.STREAM_PAUSE)
                   + identification(instance=GUID))
        audio.consumed()
        screen.send(key(KEY_B))  # a marker: input of the screen session still works
        wait_until(lambda: self.key_events(), what="key of the screen")
        self.assertEqual({code for code, _ in self.key_events()}, {LINUX_B})
        self.assertEqual([e for d in FakeUInput.instances for e in d.events
                          if e[0] == sd.EV_ABS], [])
        self.assertEqual(screen.session.monitor.transform, transform)
        self.assertTrue(screen.session.playing.is_set())
        self.assertIsNone(audio.session.monitor)
        self.assertFalse(audio.session.stop.is_set())


class Stream(AudioCase):
    def test_virtual_speaker(self):
        self.screen()
        record = self.playing(self.audio())
        argv = record.argv
        self.assertEqual(argv[:10], ["pw-record", "--raw", "--rate", "48000", "--channels", "2",
                                     "--format", "s16", "--latency", "10ms"])
        self.assertEqual(argv[-1], "-")
        for text in ('media.class = "Audio/Sink"', f'node.name = "{record.name}"',
                     'node.description = "Pixel Tablet"', "node.virtual = true"):
            self.assertIn(text, argv[argv.index("-P") + 1])
        self.assertRegex(record.name, r"^sidedisplay-audio-\d+$")
        self.assertTrue(record.kwargs["start_new_session"])
        self.assertEqual(self.sound.default, record.name)

    def test_packets(self):
        self.screen()
        audio = self.audio()
        record = self.playing(audio)
        record.feed(chunk(1) + chunk(2)[:700])
        self.assertEqual(self.packet(audio), chunk(1))
        record.feed(chunk(2)[700:])  # only whole packets
        self.assertEqual(self.packet(audio), chunk(2))

    def test_silence_is_not_sent(self):
        self.screen()
        audio = self.audio()
        record = self.playing(audio)
        silence = bytes(sd.AUDIO_CHUNK)
        almost = silence[:-1] + b"\1"
        record.feed(silence * 3 + chunk(1) + silence * 3 + almost + silence + chunk(2))
        self.assertEqual([self.packet(audio) for _ in range(3)], [chunk(1), almost, chunk(2)])

    def test_nothing_but_audio_is_sent(self):
        self.screen()
        audio = self.audio()
        record = self.playing(audio)
        threading.Event().wait(sd.PING_INTERVAL * 4)
        record.feed(chunk(1))
        self.assertEqual(self.packet(audio), chunk(1))
        audio.session.send_disconnect()
        record.kill()
        self.assertEqual(audio.read_to_end(), [])

    def test_a_slow_viewer_gets_recent_audio_in_whole_packets(self):
        # This is about the bounded queue; with so small a receive buffer TCP can stall for
        # longer than a packet may wait (StalledSending covers that).
        self.patch("AUDIO_MAX_AGE", 60.0)
        self.screen()
        audio = self.audio(receive_buffer=4096)
        record = self.playing(audio)
        sock = audio.transport.sock
        self.assertEqual(sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NOTSENT_LOWAT),
                         sd.AUDIO_NOTSENT)
        self.assertEqual(sock.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF),
                         2 * sd.AUDIO_SNDBUF)
        # At most 100 ms wait here: the queue and what the kernel has not sent yet.
        self.assertLessEqual((sd.AUDIO_QUEUE * sd.AUDIO_CHUNK + sd.AUDIO_NOTSENT) / 192000, 0.1)
        count = 4000
        record.feed(b"".join(chunk(n) for n in range(1, count + 1)))  # capture never blocks
        self.assertLessEqual(len(audio.session.stream.queue), sd.AUDIO_QUEUE)
        numbers = []
        while not numbers or numbers[-1] != count:
            payload = self.packet(audio)
            numbers.append(struct.unpack_from("<H", payload)[0])
            self.assertEqual(payload, chunk(numbers[-1]))
        self.assertEqual(numbers, sorted(set(numbers)))
        self.assertLess(len(numbers), count // 2)

    def test_mirror_changes_nothing(self):
        self.screen(audio="mirror")
        audio = self.audio()
        record = self.playing(audio)
        self.assertEqual(record.argv[record.argv.index("-P") + 1],
                         "{ stream.capture.sink = true }")
        record.feed(chunk(1))
        self.assertEqual(self.packet(audio), chunk(1))
        audio.send(message(sd.T_DISCONNECT))
        self.ended(audio, record)
        self.assertEqual(self.sound.calls, [])

    def test_model_name_in_the_properties(self):
        self.screen(model='Tab" } node.name = "x\\ {\x1b')
        record = self.playing(self.audio())
        properties = record.argv[record.argv.index("-P") + 1]
        description = properties.split('node.description = "')[1].split('" node.virtual')[0]
        for forbidden in '"\\{}\x1b':
            self.assertNotIn(forbidden, description)
        self.assertEqual(sd.speaker_description('"{}\\'), "Android device")

    def test_status(self):
        screen = self.screen()
        self.assertEqual(screen.session.status()["audio"], "off")
        audio = self.audio()
        record = self.playing(audio)
        self.assertEqual(screen.session.status()["audio"], "sink")
        self.assertIsNone(audio.session.status())
        table = sd.status_table([screen.session.status()]).splitlines()
        self.assertEqual((table[0].split()[-1], table[1].split()[-1]), ("AUDIO", "sink"))
        audio.send(message(sd.T_DISCONNECT))
        self.ended(audio, record)
        self.assertEqual(screen.session.status()["audio"], "off")


class DefaultOutput(AudioCase):
    def start(self):
        screen = self.screen()
        audio = self.audio()
        return screen, audio, self.playing(audio)

    def stop(self, audio, record):
        audio.send(message(sd.T_DISCONNECT))
        self.ended(audio, record)

    def test_restored(self):
        screen, audio, record = self.start()
        self.stop(audio, record)
        self.assertEqual(self.sound.changes(), [("set-default-sink", record.name),
                                                ("set-default-sink", SPEAKERS)])
        self.assertFalse(screen.session.stop.is_set())

    def test_left_alone_after_the_user_changed_it(self):
        _, audio, record = self.start()
        self.sound.default = HEADPHONES
        self.stop(audio, record)
        self.assertEqual(self.sound.default, HEADPHONES)
        self.assertEqual(len(self.sound.changes()), 1)

    def test_previous_output_is_gone(self):
        _, audio, record = self.start()
        self.sound.sinks.remove(SPEAKERS)
        self.stop(audio, record)
        self.assertEqual(len(self.sound.changes()), 1)

    def test_two_viewers_ending_in_the_order_they_came(self):
        _, first, first_record = self.start()
        self.screen(ip="192.0.2.2", guid="guid-2")
        second = self.audio(ip="192.0.2.2", guid="guid-2")
        second_record = self.playing(second)
        self.stop(first, first_record)
        self.assertEqual(self.sound.default, second_record.name)
        self.stop(second, second_record)
        self.assertEqual(self.sound.default, SPEAKERS)

    def test_second_connection_replaces_the_first(self):
        screen, first, first_record = self.start()
        second = self.audio()
        second_record = self.playing(second)
        self.ended(first, first_record)
        self.assertIs(screen.session.audio, second.session)
        self.assertEqual(self.sound.default, second_record.name)
        second_record.feed(chunk(1))
        self.assertEqual(self.packet(second), chunk(1))
        self.stop(second, second_record)
        self.assertEqual(self.sound.default, SPEAKERS)

    def test_screen_closing_ends_audio(self):
        screen, audio, record = self.start()
        screen.send(message(sd.T_DISCONNECT))
        self.ended(audio, record)
        self.assertEqual(self.sound.default, SPEAKERS)

    def test_disconnect_command_ends_audio(self):
        screen, audio, record = self.start()
        server = sd.ControlServer(lambda: [screen.session, audio.session], self.gate)
        reply = server.answer(b'{"command": "disconnect", "target": "all"}')
        self.assertEqual(reply["disconnected"], [screen.session.number])
        self.ended(audio, record)
        self.assertEqual(self.sound.default, SPEAKERS)

    def test_server_shutdown(self):
        screen, audio, record = self.start()
        for viewer in (screen, audio):
            viewer.session.thread = viewer.thread
        sd.end_sessions([screen.session, audio.session])
        self.assertTrue(audio.session.done.is_set())
        self.assertTrue(record.reaped)
        self.assertEqual(self.sound.default, SPEAKERS)


class SharedDefaultOutput(AudioCase):
    def start(self, number=1):
        ip, guid = f"192.0.2.{number}", f"guid-{number}"
        self.screen(ip=ip, guid=guid)
        audio = self.audio(ip=ip, guid=guid)
        return audio, self.playing(audio)

    def stop(self, audio, record):
        audio.send(message(sd.T_DISCONNECT))
        self.ended(audio, record)

    def hidden_start(self, count):
        """Audio connections whose speakers exist but have not shown up yet."""
        self.sound.hidden = True
        viewers = []
        for number in range(1, count + 1):
            ip, guid = f"192.0.2.{number}", f"guid-{number}"
            self.screen(ip=ip, guid=guid)
            viewers.append(self.audio(ip=ip, guid=guid))
        wait_until(lambda: len(self.sound.records) == count, what="pw-record")
        return viewers

    def show(self):
        self.sound.sinks += [r.name for r in self.sound.records]

    def test_two_viewers_starting_at_once(self):
        viewers = self.hidden_start(2)  # both have read the same output
        self.show()
        wait_until(lambda: len(self.sound.changes()) == 2, what="both speakers")
        records = {v.session.stream.name: (v, v.session.stream.proc) for v in viewers}
        newest = records.pop(self.sound.default)
        (other,) = records.values()
        self.stop(*newest)
        self.assertEqual(self.sound.default, other[1].name)
        self.stop(*other)
        self.assertEqual(self.sound.default, SPEAKERS)

    def test_output_chosen_while_the_speaker_appears(self):
        (audio,) = self.hidden_start(1)
        self.sound.default = HEADPHONES
        self.show()
        record = self.playing(audio)
        self.stop(audio, record)
        self.assertEqual(self.sound.default, HEADPHONES)

    def test_output_chosen_while_restoring(self):
        audio, record = self.start()
        self.sound.after_list = lambda: setattr(self.sound, "default", HEADPHONES)
        self.stop(audio, record)
        self.assertEqual(self.sound.default, HEADPHONES)
        self.assertEqual(len(self.sound.changes()), 1)

    def test_a_reconnecting_viewer_does_not_lose_the_first_output(self):
        self.sound.default = HEADPHONES
        first = self.start()
        second = self.start(2)
        for _ in range(35):
            audio = self.audio(ip="192.0.2.2", guid="guid-2")
            self.ended(*second)
            second = audio, self.playing(audio)
        self.stop(*first)
        self.stop(*second)
        self.assertEqual(self.sound.default, HEADPHONES)

    def test_a_chosen_output_is_the_one_to_go_back_to(self):
        first = self.start()
        second = self.start(2)
        self.sound.default = HEADPHONES
        self.stop(*second)
        third = self.start(3)
        self.stop(*third)
        self.assertEqual(self.sound.default, first[1].name)
        self.stop(*first)
        self.assertEqual(self.sound.default, HEADPHONES)

    def test_output_chosen_between_viewers_ending_newest_first(self):
        first = self.start()
        self.sound.default = HEADPHONES
        second = self.start(2)
        self.stop(*second)
        self.assertEqual(self.sound.default, first[1].name)
        self.stop(*first)
        self.assertEqual(self.sound.default, HEADPHONES)

    def test_output_chosen_between_viewers_ending_oldest_first(self):
        first = self.start()
        self.sound.default = HEADPHONES
        second = self.start(2)
        self.stop(*first)
        self.assertEqual(self.sound.default, second[1].name)
        self.stop(*second)
        self.assertEqual(self.sound.default, HEADPHONES)

    def test_unreadable_output_keeps_the_known_one(self):
        first = self.start()
        self.sound.default = HEADPHONES
        second = self.start(2)
        # Fails the read right before the change, not the one before the speaker exists.
        self.sound.after_list = lambda: self.sound.broken.add("get-default-sink")
        with self.assertLogs(sd.log, "WARNING"):
            third = self.start(3)
        self.sound.broken.clear()
        for viewer in (third, second, first):
            self.stop(*viewer)
        self.assertEqual(self.sound.default, HEADPHONES)

    def second_takes_the_default_itself(self):
        """Headphones are chosen, then the second speaker is the default before it is made so."""
        first = self.start()
        self.sound.default = HEADPHONES
        self.sound.grab = True
        second = self.start(2)
        # The speaker is the default before the server has done anything about it.
        wait_until(lambda: len(self.sound.changes()) == 2, what="the second speaker")
        return first, second

    def second_cannot_read_the_default(self):
        """Headphones are chosen, then reading them fails as the second speaker takes over."""
        first = self.start()
        self.sound.default = HEADPHONES
        self.sound.after_list = lambda: self.sound.broken.add("get-default-sink")
        with self.assertLogs(sd.log, "WARNING"):
            second = self.start(2)
        self.sound.broken.clear()
        return first, second

    def ends_on_headphones_newest_first(self, first, second):
        self.stop(*second)
        self.assertEqual(self.sound.default, first[1].name)
        self.stop(*first)
        self.assertEqual(self.sound.default, HEADPHONES)

    def ends_on_headphones_oldest_first(self, first, second):
        self.stop(*first)
        self.assertEqual(self.sound.default, second[1].name)
        self.stop(*second)
        self.assertEqual(self.sound.default, HEADPHONES)

    def test_speaker_taking_the_default_itself_ending_newest_first(self):
        self.ends_on_headphones_newest_first(*self.second_takes_the_default_itself())

    def test_speaker_taking_the_default_itself_ending_oldest_first(self):
        self.ends_on_headphones_oldest_first(*self.second_takes_the_default_itself())

    def test_unreadable_output_chosen_between_viewers_ending_newest_first(self):
        self.ends_on_headphones_newest_first(*self.second_cannot_read_the_default())

    def test_unreadable_output_chosen_between_viewers_ending_oldest_first(self):
        self.ends_on_headphones_oldest_first(*self.second_cannot_read_the_default())


class Shutdown(AudioCase):
    def start(self):
        self.patch("SHUTDOWN_TIMEOUT", 0.2)
        self.patch("REMOVAL_WAIT", 0.2)
        screen = self.screen()
        audio = self.audio()
        record = self.playing(audio)
        for viewer in (screen, audio):
            viewer.session.thread = viewer.thread
        return [screen.session, audio.session], record

    def finish(self, sessions):
        self.sound.delay = 0.0
        for session in sessions:
            wait_until(session.done.is_set, what="sessions to close")

    def test_pw_record_is_reaped_although_pactl_is_slow(self):
        sessions, record = self.start()
        self.sound.delay = 1.0
        sd.end_sessions(sessions)
        self.assertIsNotNone(record.returncode)
        self.assertTrue(record.reaped)
        self.finish(sessions)

    def test_pactl_gets_one_limit_for_the_whole_shutdown(self):
        self.patch("PACTL_SHUTDOWN_TIMEOUT", 0.3)
        sessions, record = self.start()
        self.sound.delay = 60.0
        began = time.monotonic()
        sd.end_sessions(sessions)
        wait_until(sessions[1].done.is_set, timeout=1.0, what="audio to give up on pactl")
        self.assertLess(time.monotonic() - began, 1.5)
        self.assertTrue(record.reaped)
        self.finish(sessions)


class StalledSending(AudioCase):
    def test_old_packets_are_not_sent(self):
        self.screen()
        audio = self.audio()
        record = self.playing(audio)
        stalled, resume = threading.Event(), threading.Event()
        send = audio.session.send

        def stalling_send(*args):
            stalled.set()
            resume.wait(3.0)
            send(*args)

        with mock.patch.object(audio.session, "send", stalling_send):
            record.feed(chunk(1))
            self.assertTrue(stalled.wait(3.0))
            record.feed(chunk(2) + chunk(3))
            wait_until(lambda: len(audio.session.stream.queue) == 2, what="queued packets")
            threading.Event().wait(0.15)
            record.feed(bytes(sd.AUDIO_CHUNK))  # silence
            resume.set()
            self.assertEqual(self.packet(audio), chunk(1))
            record.feed(chunk(4))
            self.assertEqual(self.packet(audio), chunk(4))


class Failures(AudioCase):
    def one_warning(self, make_it_fail):
        """The audio connection closes with one warning; the screen session goes on."""
        screen = self.screen()
        with self.assertLogs(sd.log, "WARNING") as logs:
            audio = self.audio()
            make_it_fail(audio)
            audio.read_to_end()
            wait_until(audio.session.done.is_set, what="audio to end")
        self.assertEqual(len(logs.output), 1, logs.output)
        self.assertIn("audio", logs.output[0])
        self.assertFalse(screen.session.stop.is_set())
        self.assertIsNotNone(screen.session.monitor)
        self.assertEqual(screen.session.status()["audio"], "off")
        self.assertTrue(all(r.reaped for r in self.sound.records))
        self.assertEqual(self.sound.default, SPEAKERS)

    def test_pw_record_dies(self):
        self.one_warning(lambda audio: self.playing(audio).kill())

    def test_no_pw_record(self):
        self.sound.no_pw_record = True
        self.one_warning(lambda audio: None)

    def test_no_pactl(self):
        self.sound.no_pactl = True
        self.one_warning(lambda audio: None)
        self.assertEqual(self.sound.records, [])

    def test_pactl_cannot_set_the_default(self):
        self.sound.broken.add("set-default-sink")
        self.one_warning(lambda audio: None)

    def test_speaker_does_not_appear(self):
        self.patch("AUDIO_SINK_WAIT", 0.2)
        self.sound.hidden = True
        self.one_warning(lambda audio: None)


class Tailscale(AudioMixin, TailscaleCase):
    def setUp(self):
        super().setUp()
        self.fake_sound()
        self.gate.remember_node(NODE, "pixel", True)

    def tailscale_screen(self, interface=TAILSCALE0):
        v = self.connect(interface=interface)
        if interface != TAILSCALE0:
            self.approve(v)
        wait_until(lambda: v.session in self.gate.screens, what="screen session")
        return v

    def test_same_node(self):
        screen = self.tailscale_screen()
        audio = self.audio(ip=IP, interface=TAILSCALE0)
        record = self.playing(audio)
        self.assertEqual(audio.session.node.id, screen.session.node.id)
        record.feed(chunk(1))
        self.assertEqual(self.packet(audio), chunk(1))

    def test_another_node(self):
        self.tailscale_screen()
        self.programs.outputs[IP] = whois_output(node_id="nOTHER")
        self.refused(self.audio(ip=IP, interface=TAILSCALE0))

    def test_audio_not_verified(self):
        self.tailscale_screen()
        self.programs.status = 1
        self.refused(self.audio(ip=IP, interface=TAILSCALE0))

    def test_only_the_screen_came_over_tailscale(self):
        self.tailscale_screen()
        self.refused(self.audio(ip=IP, interface=2))

    def test_only_audio_came_over_tailscale(self):
        self.tailscale_screen(interface=2)
        self.refused(self.audio(ip=IP, interface=TAILSCALE0))

    def test_forgetting_the_node_ends_audio(self):
        screen = self.tailscale_screen()
        audio = self.audio(ip=IP, interface=TAILSCALE0)
        record = self.playing(audio)
        sd.forget_tailscale(self.gate, "all", lambda: [screen.session, audio.session])
        self.ended(audio, record)
        self.assertEqual(self.sound.default, SPEAKERS)

    def test_tailscale_section(self):
        self.connect(tailscale_section={"audio": "off"})
        wait_until(lambda: self.gate.screens, what="screen session")
        self.refused(self.audio(ip=IP, interface=TAILSCALE0))


class Settings(unittest.TestCase):
    def load(self, text, *argv):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "config.toml")
            with open(path, "w") as f:
                f.write(text)
            args = sd.parse_args(["--config", path, *argv])
            sd.apply_config(args)
        return args

    def test_default(self):
        self.assertEqual(sd.parse_args([]).audio, "sink")

    def test_every_level(self):
        args = self.load('audio = "mirror"\n[device."Tab"]\naudio = "off"\n'
                         '[tailscale]\naudio = "sink"\n')
        self.assertEqual(args.audio, "mirror")
        device = sd.session_args(args, "Tab")
        self.assertEqual(device.audio, "off")
        self.assertEqual(sd.tailscale_args(device).audio, "sink")

    def test_command_line_wins(self):
        args = self.load('[device."Tab"]\naudio = "mirror"\n', "--audio", "off")
        self.assertEqual(sd.session_args(args, "Tab").audio, "off")

    def test_bad_value(self):
        with self.assertRaises(sd.ConfigError):
            self.load('audio = "loud"\n')


if __name__ == "__main__":
    unittest.main()
