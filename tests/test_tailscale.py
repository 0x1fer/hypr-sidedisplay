"""Tailscale identity: verification, "Always allow", forgetting and the [tailscale] settings.

tailscale and notify-send are faked; the only real sockets are on the loopback interface."""

import contextlib
import io
import json
import os
import socket
import struct
import subprocess
import threading
import time
import unittest
from unittest import mock

from helpers import (Case, FakeCapturer, FakeNotify, FakeUInput, identification, message, sd,
                     tcp_pair, wait_until)

IP, OTHER_IP = "100.101.102.103", "100.101.102.104"
TAILSCALE0 = 7  # the fake interface index
NODE = "nSTABLE1CNTRL"


def whois_output(ip=IP, node_id=NODE, name="pixel", login="user@example.com"):
    return json.dumps({"Node": {"StableID": node_id, "ComputedName": name,
                                "Name": name + ".tail.ts.net.",
                                "Addresses": [ip + "/32", "fd7a:115c:a1e0::1/128"]},
                       "UserProfile": {"LoginName": login}}).encode()


class Process:
    def __init__(self, argv, out=b"", status=0, finished=True):
        self.argv, self.out, self.status = argv, out, status
        self.returncode, self.killed = None, False
        self.done = threading.Event()
        if finished:
            self.done.set()

    def communicate(self, timeout=None):
        if not self.done.wait(timeout):
            raise subprocess.TimeoutExpired(self.argv, timeout)
        self.returncode = self.status
        return self.out, None

    def kill(self):
        self.killed, self.status = True, -9
        self.done.set()

    def send_signal(self, number):
        self.kill()


class Programs:
    """Stands in for subprocess.Popen: tailscale, prompts and informational notifications."""

    def __init__(self):
        self.outputs = {}       # address -> whois output; others get the default node
        self.status = 0
        self.hanging = set()    # addresses whose whois never answers
        self.whois = []         # Process
        self.notices = []       # argv of notifications without buttons
        self.no_notices = False

    def __call__(self, argv, **kwargs):
        if argv[0] == sd.TAILSCALE:
            assert argv[1:3] == ["whois", "--json"], argv
            ip = argv[3]
            proc = Process(argv, self.outputs.get(ip, whois_output(ip)), self.status,
                           finished=ip not in self.hanging)
            self.whois.append(proc)
            return proc
        if "-A" in argv:
            return FakeNotify(argv, **kwargs)
        if self.no_notices:
            raise OSError("no notify-send")
        self.notices.append(argv)
        return Process(argv)


class TailscaleCase(Case):
    def setUp(self):
        super().setUp()
        self.programs = Programs()
        self.patch_popen(self.programs)

        def index(name):
            if name != sd.TAILSCALE_INTERFACE:
                raise OSError("no such interface")
            return TAILSCALE0

        p = mock.patch.object(sd.socket, "if_nametoindex", index)
        p.start()
        self.addCleanup(p.stop)

    def connect(self, ip=IP, interface=TAILSCALE0, guid="guid-1", model="Pixel Tablet",
                preferred=0, **args):
        v = self.viewer(ip=ip, **args)
        v.transport.interface = interface
        v.send(identification(instance=guid, model=model, preferred=preferred))
        return v

    def approved(self, viewer):
        wait_until(lambda: viewer.session.approved, what="approval")

    def buttons(self, prompt):
        return [a.split("=")[0] for flag, a in zip(prompt.argv, prompt.argv[1:]) if flag == "-A"]

    def saved(self):
        return {d["id"]: d["input"] for d in self.gate.nodes()}

    def capturer(self):
        wait_until(lambda: FakeCapturer.instances, what="capturer")
        return FakeCapturer.instances[-1]


class Verification(TailscaleCase):
    def not_trusted(self, **connect):
        """With a saved permission for the node, the viewer is still asked, the usual way."""
        self.gate.remember_node(NODE, "pixel", True)
        v = self.connect(**connect)
        prompt = self.prompt()
        self.assertEqual(self.buttons(prompt), ["allow", "deny"])
        self.assertNotIn("Tailscale", prompt.argv[-1])
        self.assertIsNone(v.session.node)
        self.assertFalse(v.session.approved)
        self.assert_nothing_created()
        return v

    def test_address_outside_the_range(self):
        for ip in ("192.0.2.1", "100.128.0.1"):
            with self.subTest(ip):
                FakeNotify.instances = []
                self.gate = sd.Gatekeeper()
                self.not_trusted(ip=ip)
        self.assertEqual(self.programs.whois, [])

    def test_another_interface(self):
        self.not_trusted(interface=2)
        self.assertEqual(self.programs.whois, [])

    def test_unknown_interface(self):
        self.not_trusted(interface=None)
        self.assertEqual(self.programs.whois, [])

    def test_no_tailscale_interface(self):
        with mock.patch.object(sd.socket, "if_nametoindex", side_effect=OSError("gone")):
            self.not_trusted()
        self.assertEqual(self.programs.whois, [])

    def test_whois_fails(self):
        self.programs.status = 1
        self.not_trusted()

    def test_whois_cannot_be_run(self):
        def popen(argv, **kwargs):
            if argv[0] == sd.TAILSCALE:
                raise FileNotFoundError(argv[0])
            return self.programs(argv, **kwargs)

        self.patch_popen(popen)
        self.not_trusted()

    def test_whois_times_out(self):
        self.patch("WHOIS_TIMEOUT", 0.2)
        self.programs.hanging.add(IP)
        self.not_trusted()
        self.assertTrue(self.programs.whois[0].killed)

    def test_bad_json(self):
        self.programs.outputs[IP] = b'{"Node": '
        self.not_trusted()

    def test_another_address(self):
        self.programs.outputs[IP] = whois_output(OTHER_IP)
        self.not_trusted()

    def test_empty_stable_id(self):
        self.programs.outputs[IP] = whois_output(node_id="")
        self.not_trusted()

    def test_switched_off(self):
        self.not_trusted(tailscale="off")
        self.assertEqual(self.programs.whois, [])

    def test_unusable_answers(self):
        good = json.loads(whois_output())
        for change in ({"StableID": None}, {"StableID": 5}, {"Addresses": IP + "/32"},
                       {"Addresses": []}, {"Addresses": [int(sd.ipaddress.ip_address(IP))]},
                       {"Addresses": ["100.101.102.0/24"]}, {"Addresses": [IP + "/24"]}):
            with self.subTest(change), self.assertRaises((ValueError, KeyError, TypeError)):
                sd.parse_whois(json.dumps({**good, "Node": {**good["Node"], **change}}), IP)
        for text in ("[]", "null", "{}", '{"Node": []}'):
            with self.subTest(text), self.assertRaises((ValueError, KeyError, TypeError)):
                sd.parse_whois(text, IP)

    def test_names_are_cleaned(self):
        node = sd.parse_whois(whois_output(name="a\u202e\x1b b", login="x\ny"), IP)
        self.assertEqual((node.id, node.name, node.login), (NODE, "a b", "x y"))


class Arrival(unittest.TestCase):
    """The control message as the kernel gives it, on the loopback interface."""

    def test_loopback(self):
        with socket.socket() as listener:
            listener.setsockopt(socket.IPPROTO_IP, sd.IP_PKTINFO, 1)
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            with socket.create_connection(listener.getsockname(), timeout=3):
                server, _ = listener.accept()
                with server:
                    self.assertEqual(sd.arrival_interface(server), socket.if_nametoindex("lo"))

    def test_without_the_option(self):
        client, server, _ = tcp_pair()
        with client, server:
            self.assertIsNone(sd.arrival_interface(server))

    def test_parsing(self):
        def cmsg(level, kind, data):
            raw = struct.pack("@Nii", struct.calcsize("@Nii") + len(data), level, kind) + data
            return raw.ljust(socket.CMSG_SPACE(len(data)), b"\0")

        info = cmsg(socket.IPPROTO_IP, sd.IP_PKTINFO, struct.pack("@i8x", 42))
        other = cmsg(socket.IPPROTO_IP, 2, b"\x40\0\0\0")
        for data, expected in ((other + info, 42), (info[:20], None), (other, None), (b"", None),
                               (bytes(32), None)):
            sock = mock.Mock(getsockopt=mock.Mock(return_value=data))
            with self.subTest(data.hex()):
                self.assertEqual(sd.arrival_interface(sock), expected)


class AlwaysAllow(TailscaleCase):
    def test_saved_and_not_asked_again(self):
        first = self.connect()
        prompt = self.prompt()
        self.assertEqual(self.buttons(prompt), ["allow", "always", "deny"])
        for word in ("pixel", "user@example.com", IP):
            self.assertIn(word, prompt.argv[-1])
        prompt.answer(b"always\n")
        self.approved(first)
        self.assertEqual(self.saved(), {NODE: True})
        self.assertEqual(self.programs.notices, [])
        self.assertEqual(os.stat(self.gate.tailscale_file).st_mode & 0o777, 0o600)
        first.finish()

        second = self.connect(guid="another-id")
        self.approved(second)
        self.assertEqual(len(FakeNotify.instances), 1)
        wait_until(lambda: self.programs.notices, what="notification")
        self.assertIn("pixel", self.programs.notices[0][-1])
        status = second.session.status()
        self.assertEqual((status["link"], status["tailscale"]), ("tailscale", "pixel"))
        self.assertIn("tailscale (pixel)", sd.status_table([status]))

    def test_without_notify_send_it_is_only_logged(self):
        self.gate.remember_node(NODE, "pixel", True)
        self.programs.no_notices = True
        with self.assertLogs("sidedisplay", "INFO") as logs:
            v = self.connect()
            self.approved(v)
            wait_until(lambda: any("cannot run notify-send" in line for line in logs.output))
        self.assertTrue(any("without asking" in line for line in logs.output))

    def test_view_only_is_not_enough_for_input(self):
        first = self.connect(view_only=True)
        self.prompt().answer(b"always\n")
        self.approved(first)
        self.assertEqual(self.saved(), {NODE: False})
        first.finish()

        second = self.connect()
        prompt = self.prompt(1)
        self.assertFalse(second.session.approved)
        prompt.answer(b"always\n")
        self.approved(second)
        self.assertEqual(self.saved(), {NODE: True})
        second.finish()

        third = self.connect(view_only=True)
        self.approved(third)
        self.assertEqual(self.saved(), {NODE: True})
        self.assertEqual(len(FakeNotify.instances), 2)

    def test_allow_is_for_once(self):
        v = self.connect(approval="remember")
        self.prompt().answer(b"allow\n")
        self.approved(v)
        self.assertEqual(self.saved(), {})
        self.assertFalse(self.gate.is_trusted("guid-1", with_input=False))

    def test_a_copied_device_id_does_not_pass(self):
        self.gate.remember("guid-1", with_input=True)
        v = self.connect(approval="remember")
        self.prompt()
        self.assertFalse(v.session.approved)
        self.assert_nothing_created()

    def test_nor_if_whois_fails(self):
        self.gate.remember("guid-1", with_input=True)
        self.programs.status = 1
        v = self.connect(approval="remember")
        prompt = self.prompt()
        self.assertFalse(v.session.approved)
        self.assert_nothing_created()
        prompt.answer(b"allow\n")
        self.approved(v)

    def test_unverified_allow_saves_no_device_id(self):
        self.programs.status = 1
        v = self.connect(approval="remember", guid="new-id")
        self.prompt().answer(b"allow\n")
        self.approved(v)
        self.assertFalse(self.gate.is_trusted("new-id", with_input=False))

    def test_other_networks_keep_their_device_id(self):
        self.gate.remember("guid-1", with_input=True)
        v = self.connect(ip="192.0.2.1", interface=2, approval="remember")
        self.approved(v)
        self.assertEqual(FakeNotify.instances, [])

    def test_no_button_for_an_ordinary_connection(self):
        v = self.connect(ip="192.0.2.1", interface=2)
        prompt = self.prompt()
        self.assertEqual(self.buttons(prompt), ["allow", "deny"])
        prompt.answer(b"always\n")  # not one of its buttons
        self.assertIn(sd.T_DISCONNECT, v.read_to_end())
        self.assertEqual(self.saved(), {})
        self.assert_nothing_created()

    def test_saved_permission_needs_the_same_node(self):
        self.gate.remember_node(NODE, "pixel", True)
        self.programs.outputs[IP] = whois_output(node_id="nOTHER")
        v = self.connect()
        self.prompt()
        self.assertFalse(v.session.approved)

    def test_approval_off(self):
        v = self.connect(approval="off")
        self.approved(v)
        wait_until(lambda: self.programs.notices, what="notification")
        self.assertEqual(FakeNotify.instances, [])
        self.assertEqual(v.session.node.id, NODE)


class Forget(TailscaleCase):
    def setUp(self):
        super().setUp()
        self.patch("CONTROL_TIMEOUT", 0.3)
        self.sessions = []

    def server(self):
        server = sd.ControlServer(lambda: list(self.sessions), self.gate)
        self.addCleanup(server.close)
        server.start()

    def command(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                mock.patch.object(sd.sys, "argv", ["sidedisplay.py", *argv]):
            sd.main()
        return out.getvalue()

    def connect(self, **kwargs):
        v = super().connect(**kwargs)
        self.sessions.append(v.session)
        return v

    def test_by_name_id_or_all(self):
        self.server()
        for target in ("Pixel", NODE, "all"):
            with self.subTest(target):
                self.gate.remember_node(NODE, "pixel", True)
                v = self.connect()
                self.approved(v)
                out = self.command("forget-tailscale", target)
                self.assertIn("forgot pixel", out)
                self.assertIn(f"disconnected {v.session.number}", out)
                self.assertEqual(self.saved(), {})
                self.assertIn(sd.T_DISCONNECT, v.read_to_end())
                self.assertTrue(v.session.done.wait(3))
        count = len(FakeNotify.instances)
        v = self.connect()  # at once: asked again
        self.prompt(count)
        self.assertFalse(v.session.approved)

    def test_a_device_allowed_once_is_disconnected_too(self):
        self.server()
        v = self.connect()
        self.prompt().answer(b"allow\n")
        self.approved(v)
        out = self.command("forget-tailscale", "pixel")
        self.assertIn("no saved permission", out)
        self.assertIn(f"disconnected {v.session.number}", out)

    def test_other_devices_stay(self):
        self.server()
        self.gate.remember_node(NODE, "pixel", True)
        self.gate.remember_node("nOTHER", "phone", False)
        v = self.connect()
        self.approved(v)
        self.command("forget-tailscale", "phone")
        self.assertEqual(self.saved(), {NODE: True})
        self.assertFalse(v.session.leaving)

    def test_an_open_prompt_cannot_save_it_again(self):
        self.server()
        v = self.connect()
        prompt = self.prompt()
        with mock.patch.object(sd.Session, "end", lambda session: None):
            self.command("forget-tailscale", "all")
            prompt.answer(b"always\n")
            v.session.approval_thread.join(3)
        self.assertEqual(self.saved(), {})
        self.assertFalse(v.session.approved)
        self.assert_nothing_created()

    def test_status_lists_saved_devices(self):
        self.server()
        self.assertEqual(self.command("status"), "no viewers connected\n")
        self.gate.remember_node(NODE, "pixel", False)
        out = self.command("status")
        self.assertIn(f"pixel  {NODE}  view-only", out)
        self.assertEqual(json.loads(self.command("status", "--json")), [])

    def test_without_a_server(self):
        self.gate.remember_node(NODE, "pixel", True)
        self.assertIn("forgot pixel", self.command("forget-tailscale", "pixel"))
        self.assertEqual(self.saved(), {})

    def test_unknown_device(self):
        self.server()
        with self.assertRaises(SystemExit) as exit_:
            self.command("forget-tailscale", "nothing")
        self.assertIn("nothing", exit_.exception.code)


class WhileWhoisRuns(TailscaleCase):
    def waiting(self, **kwargs):
        self.programs.hanging.add(IP)
        v = self.connect(**kwargs)
        wait_until(lambda: self.programs.whois, what="whois")
        return v

    def test_others_are_served(self):
        first = self.waiting()
        second = self.connect(ip=OTHER_IP)
        self.prompt().answer(b"allow\n")
        self.approved(second)
        first.send(message(sd.T_PING))
        first.consumed()
        self.assertFalse(first.session.approved)
        self.assertFalse(self.programs.whois[0].done.is_set())

    def test_the_viewer_leaves(self):
        v = self.waiting()
        v.client.close()
        self.assertTrue(v.session.done.wait(3))
        self.assertTrue(self.programs.whois[0].killed)
        self.assertEqual(FakeNotify.instances, [])
        self.assert_nothing_created()

    def test_disconnected_by_the_user(self):
        self.gate.remember_node(NODE, "pixel", True)
        v = self.waiting()
        with mock.patch.object(sd.Session, "end", lambda session: None):
            v.session.disconnect()
        self.programs.whois[0].done.set()
        v.session.approval_thread.join(3)
        self.assertFalse(v.session.approved)
        self.assertEqual(self.programs.notices, [])
        self.assert_nothing_created()


class Settings(TailscaleCase):
    def load(self, text, *argv):
        path = os.path.join(self.tmp.name, "config.toml")
        with open(path, "w") as f:
            f.write(text)
        args = sd.parse_args(["--config", path, *argv])
        sd.apply_config(args)
        return args

    def merged(self, args, model="TXZ-W09"):
        return sd.tailscale_args(sd.session_args(args, model))

    def test_precedence(self):
        args = self.load('quality = 10\nfps = 11\nwindow = 4\nscale = 2\n'
                         '[device."TXZ-W09"]\nquality = 20\nfps = 21\nwindow = 5\n'
                         '[tailscale]\nquality = 30\nfps = 31\njpeg-parts = 1\n',
                         "--quality", "40")
        own = self.merged(args)
        self.assertEqual((own.quality, own.fps, own.window, own.scale, own.jpeg_parts),
                         (40, 31, 5, 2.0, 1))
        self.assertLessEqual({"quality", "fps", "window", "scale", "jpeg_parts"}, own.given)
        self.assertNotIn("codec", own.given)
        self.assertEqual(sd.session_args(args, "TXZ-W09").fps, 21)

    def test_view_only_is_only_tightened(self):
        args = self.load("view-only = true\n[tailscale]\nview-only = false\n")
        self.assertTrue(self.merged(args).view_only)

    def test_keys_of_the_section(self):
        for line in ('position = "0x0"', 'pen = "touch"', 'approval = "off"',
                     'tailscale = "off"', "port = 1"):
            with self.subTest(line), self.assertRaisesRegex(sd.ConfigError,
                                                            "not allowed in a tailscale"):
                self.load(f"[tailscale]\n{line}\n")

    def test_the_option(self):
        self.assertEqual(self.load("").tailscale, "ask")
        self.assertEqual(self.load('tailscale = "off"\n').tailscale, "off")
        self.assertEqual(self.load('tailscale = "off"\n', "--tailscale", "ask").tailscale, "ask")
        with self.assertRaises(sd.ConfigError):
            self.load('tailscale = "on"\n')

    def approve_and_capture(self, **kwargs):
        FakeCapturer.instances = []
        count = len(FakeNotify.instances)
        v = self.connect(**kwargs)
        self.prompt(count).answer(b"allow\n")
        self.approved(v)
        return v, self.capturer()

    def test_the_section_applies_to_a_verified_connection(self):
        section = {"quality": 33, "view_only": True}
        v, capturer = self.approve_and_capture(tailscale_section=section)
        self.assertEqual((capturer.quality, capturer.codec), (33, "h264"))
        self.assertNotIn("keyboard", self.prompt().argv[-1])
        self.assertEqual(FakeUInput.instances, [])

    def test_only_view_only_applies_to_an_unverified_one(self):
        self.programs.status = 1
        section = {"quality": 33, "view_only": True}
        v, capturer = self.approve_and_capture(tailscale_section=section, interface=2)
        self.assertEqual((capturer.quality, capturer.codec), (70, "jpeg"))
        self.assertEqual(FakeUInput.instances, [])
        v.finish()
        v, capturer = self.approve_and_capture(tailscale_section=section, ip=OTHER_IP)
        self.assertEqual((capturer.quality, capturer.codec), (70, "jpeg"))
        self.assertEqual(FakeUInput.instances, [])

    def test_nothing_applies_outside_the_range(self):
        section = {"quality": 33, "view_only": True}
        v, capturer = self.approve_and_capture(tailscale_section=section, ip="192.0.2.1")
        self.assertEqual(capturer.quality, 70)
        self.assertEqual(len(FakeUInput.instances), 3)

    def test_a_given_codec_is_kept(self):
        for codec in ("auto", "mjpeg"):
            with self.subTest(codec):
                self.gate = sd.Gatekeeper()
                v, capturer = self.approve_and_capture(codec=codec, given={"codec"})
                self.assertEqual(capturer.codec, "jpeg")
                v.finish()

    def test_a_viewer_that_cannot_decode_h264(self):
        self.patch("_h264_failed", {"guid-1"})
        v, capturer = self.approve_and_capture()
        self.assertEqual(capturer.codec, "jpeg")


if __name__ == "__main__":
    unittest.main()
