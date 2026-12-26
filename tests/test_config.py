"""The configuration file: precedence, validation and device sections."""

import contextlib
import io
import os
import unittest
from unittest import mock

from helpers import Case, FakeUInput, identification, sd, wait_until

DEVICE = '[device."TXZ-W09"]\n'


class ConfigCase(Case):
    def write(self, text, path=None):
        path = path or os.path.join(self.tmp.name, "hypr-sidedisplay", "config.toml")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        return path

    def load(self, *argv):
        args = sd.parse_args(list(argv))
        sd.apply_config(args)
        return args

    def refused(self, text, *words):
        self.write(text)
        with self.assertRaises(sd.ConfigError) as error:
            self.load()
        message = str(error.exception)
        self.assertNotIn("\n", message)
        for word in words:
            self.assertIn(word, message)


class Precedence(ConfigCase):
    def test_command_line_device_top_level_default(self):
        self.write("quality = 40\nfps = 20\nwindow = 5\nscale = 2\n"
                   + DEVICE + "quality = 50\nfps = 25\n")
        args = self.load("--quality", "60")
        other = sd.session_args(args, "Pixel")
        own = sd.session_args(args, "TXZ-W09")
        self.assertEqual((other.quality, other.fps, other.window), (60, 20, 5))
        self.assertEqual((own.quality, own.fps, own.window), (60, 25, 5))
        self.assertEqual((own.scale, own.codec, own.pen), (2.0, "auto", "tablet"))
        self.assertIs(type(own.scale), float)

    def test_a_default_given_on_the_command_line_still_wins(self):
        self.write("window = 9\nposition = \"0x0\"\n" + DEVICE + "window = 8\n")
        args = self.load("--window=3", "--position", "auto-right")
        own = sd.session_args(args, "TXZ-W09")
        self.assertEqual((own.window, own.position), (3, "auto-right"))
        self.assertIn("position", own.given)

    def test_what_is_given(self):
        self.write("fps = 30\n" + DEVICE + "scale = 1.5\n")
        args = self.load("--pen", "touch")
        self.assertEqual(args.given, {"fps", "pen"})
        self.assertEqual(sd.session_args(args, "TXZ-W09").given, {"fps", "pen", "scale"})
        self.assertNotIn("scale", sd.session_args(args, "TXZ-W0").given)  # exact match only

    def test_underscores_and_all_top_level_keys(self):
        self.write('jpeg_parts = 1\nfull-frames = true\nno-usb = true\nverbose = true\n'
                   'name = "desk"\nport = 1234\napproval = "remember"\n'
                   'no-remember-layout = true\nusb_devices = "all"\n')
        args = self.load()
        self.assertEqual((args.jpeg_parts, args.full_frames, args.no_usb, args.verbose),
                         (1, True, True, True))
        self.assertEqual((args.name, args.port, args.approval, args.usb_devices),
                         ("desk", 1234, "remember", "all"))
        self.assertTrue(args.no_remember_layout)

    def test_the_shared_settings_are_not_changed(self):
        self.write(DEVICE + "quality = 50\n")
        args = self.load()
        before = dict(vars(args))
        sd.session_args(args, "TXZ-W09").quality = 1
        self.assertEqual(vars(args), before)


class Files(ConfigCase):
    def test_no_file_at_the_default_path_is_fine(self):
        self.assertIsNone(self.load().quality)

    def test_a_missing_file_that_was_asked_for_is_an_error(self):
        with self.assertRaisesRegex(sd.ConfigError, "nowhere.toml"):
            self.load("--config", os.path.join(self.tmp.name, "nowhere.toml"))

    def test_another_path(self):
        self.write("fps = 10\n")
        path = self.write("fps = 11\n", os.path.join(self.tmp.name, "other.toml"))
        self.assertEqual(self.load("--config", path).fps, 11)

    def test_broken_files(self):
        self.refused("fps = [\n", "config.toml")
        self.refused("fps = 1\nfps = 2\n", "config.toml")
        with open(os.path.join(self.tmp.name, "hypr-sidedisplay", "config.toml"), "wb") as f:
            f.write(b"\xff\xfe")
        with self.assertRaises(sd.ConfigError):
            self.load()

    def test_main_exits_with_the_message(self):
        self.write("colour = 1\n")
        with mock.patch.object(sd.sys, "argv", ["sidedisplay.py"]), \
                self.assertRaises(SystemExit) as exit_:
            sd.main()
        self.assertIn("'colour'", exit_.exception.code)

    def test_the_example_is_valid_even_with_everything_enabled(self):
        example = os.path.join(sd.HERE, "contrib", "config.toml.example")
        with open(example) as f:
            lines = f.read().splitlines()
        enabled = [line[1:] if line.startswith("#") and not line.startswith("# ") else line
                   for line in lines]
        args = self.load("--config", self.write("\n".join(enabled)))
        self.assertIn("TXZ-W09", args.devices)
        self.load("--config", example)


class Validation(ConfigCase):
    def test_bad_values_name_the_key(self):
        for line, key in (("colour = 1", "colour"), ("config = \"x\"", "config"),
                          ("quality = 0", "quality"), ("quality = 101", "quality"),
                          ("quality = \"70\"", "quality"), ("quality = true", "quality"),
                          ("fps = 30.0", "fps"), ("window = 0", "window"),
                          ("port = 70000", "port"), ("scale = nan", "scale"),
                          ("scale = inf", "scale"), ("scale = true", "scale"),
                          ("subsampling = 6", "subsampling"), ("jpeg-parts = 2", "jpeg-parts"),
                          ("codec = \"av1\"", "codec"), ("view-only = 1", "view-only"),
                          ("position = 5", "position"), ("device = 3", "device"),
                          ("jpeg-parts = 1\njpeg_parts = 1", "jpeg_parts")):
            with self.subTest(line):
                self.refused(line + "\n", repr(key))
                self.refused(DEVICE + line + "\n", "TXZ-W09")

    def test_security_keys_are_refused_in_a_device_section(self):
        for line in ('approval = "off"', 'bind = "0.0.0.0"', "port = 1", 'usb-devices = "all"',
                     'name = "x"', "no-usb = true", "no-discovery = true", "verbose = true",
                     "no-remember-layout = true"):
            with self.subTest(line):
                self.refused(DEVICE + line + "\n", "not allowed in a device section",
                             repr(line.split()[0]), "TXZ-W09")

    def test_the_command_line_has_the_same_ranges(self):
        for argv in (["--quality", "0"], ["--fps", "241"], ["--scale", "nan"], ["--port", "0"],
                     ["--window", "65"]):
            with self.subTest(argv), contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit):
                sd.parse_args(argv)


class ViewOnly(ConfigCase):
    def test_a_device_section_cannot_lift_it(self):
        self.write("view-only = true\n" + DEVICE + "view-only = false\n")
        self.assertTrue(sd.session_args(self.load(), "TXZ-W09").view_only)
        self.write(DEVICE + "view-only = false\n")
        self.assertTrue(sd.session_args(self.load("--view-only"), "TXZ-W09").view_only)

    def test_prompt_and_devices_agree(self):
        self.write(DEVICE + "view-only = true\n")
        args = self.load()
        with mock.patch.object(sd.Session, "__init__", self.with_args(args)):
            v = self.viewer()
        v.send(identification(model="TXZ-W09"))
        self.assertNotIn("keyboard", self.prompt().argv[-1])
        self.approve(v)
        self.assertEqual(FakeUInput.instances, [])
        self.assertFalse(args.view_only)

    def test_another_model_keeps_input(self):
        self.write(DEVICE + "view-only = true\n")
        args = self.load()
        with mock.patch.object(sd.Session, "__init__", self.with_args(args)):
            v = self.viewer()
        v.send(identification())
        self.assertIn("keyboard", self.prompt().argv[-1])
        self.approve(v)
        wait_until(lambda: len(FakeUInput.instances) == 3, what="devices")

    @staticmethod
    def with_args(args):
        original = sd.Session.__init__
        return lambda self, transport, _, gate: original(self, transport, args, gate)


if __name__ == "__main__":
    unittest.main()
