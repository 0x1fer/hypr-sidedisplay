"""Remembering where a device's monitor was."""

import json
import math
import os
import re
import threading
import time
import unittest

from helpers import Case, FakeHypr, FakeTransport, identification, rotation, sd

MAIN = {"name": "DP-1", "x": 0, "y": 0, "width": 2560, "height": 1440, "scale": 1.0,
        "transform": 0, "disabled": False, "mirrorOf": "none"}


class LayoutHypr(FakeHypr):
    """Also lists monitors: the given ones and, at `placed`, every virtual one."""

    def __init__(self):
        super().__init__()
        self.others = [MAIN]
        self.placed = {"x": 2560, "y": 100, "scale": 1.5}
        self.queries = []       # time limits of "monitors -j"
        self.broken = None

    def __call__(self, *args, check=True, timeout=None):
        if args[:2] == ("monitors", "-j"):
            self.queries.append(timeout)
            if self.broken:
                raise self.broken
            virtual = [{"name": name, "width": w, "height": h, "transform": t, **self.placed}
                       for name, (w, h, t) in self.outputs.items()]
            return json.dumps(self.others + virtual)
        return super().__call__(*args, check=check, timeout=timeout)


class LayoutCase(Case):
    def setUp(self):
        super().setUp()
        self.hypr = sd.Capturer.hypr = LayoutHypr()
        self.patch("hypr", self.hypr)

    def connect(self, instance="guid-1", early=None, **args):
        args.setdefault("no_remember_layout", False)
        session = self.session(FakeTransport(trusted=True), **args)
        if early:
            data = rotation(early)
            session.handle(sd.T_ROTATION, data, b"")
        data = identification(instance=instance)
        session.on_identification(data[:sd.HEADER_SIZE], data[sd.HEADER_SIZE:])
        return session

    def applied(self):
        """(position, scale) of the last monitor rule."""
        rules = [c[1] for c in self.hypr.calls if c[0] == "eval" and "hl.monitor" in c[1]]
        found = re.search(r'position = "([^"]*)", scale = ([^,]+),', rules[-1])
        return found[1], float(found[2])

    def save(self, x, y, scale=1.0, guid="guid-1"):
        self.gate.remember_layout(guid, x, y, scale)

    def stored(self):
        with open(self.gate.layout_file) as f:
            return json.load(f)["layouts"]


class Saving(LayoutCase):
    def test_close_saves_and_the_next_session_restores(self):
        session = self.connect()
        self.assertEqual(self.applied(), ("auto-right", 1.0))
        session.close()
        self.assertEqual(self.stored(), [{"id": "guid-1", "x": 2560, "y": 100, "scale": 1.5}])
        self.assertEqual(os.stat(self.gate.layout_file).st_mode & 0o777, 0o600)
        self.assertEqual(self.hypr.queries[-1], sd.LAYOUT_TIMEOUT)
        self.hypr.outputs.clear()
        self.connect()
        self.assertEqual(self.applied(), ("2560x100", 1.5))

    def test_shutdown_saves_too(self):
        session = self.connect()
        sd.end_sessions([session])
        self.assertEqual(self.stored()[0]["x"], 2560)
        self.assertEqual(self.hypr.count("output", "remove"), 1)

    def test_turned_off_or_without_an_id(self):
        self.connect(no_remember_layout=True).close()
        self.connect(instance="").close()
        self.assertFalse(os.path.exists(self.gate.layout_file))
        # Only the look at what each rule made of "auto-right"; none at close.
        self.assertEqual(self.hypr.queries, [sd.LAYOUT_TIMEOUT] * 2)

    def test_only_an_approved_session_saves(self):
        session = self.connect()
        session.approved = False
        session.close()
        self.assertFalse(os.path.exists(self.gate.layout_file))

    def test_a_hanging_or_failing_query_does_not_keep_the_monitor(self):
        session = self.connect()
        self.hypr.broken = RuntimeError("no answer")
        with self.assertLogs("sidedisplay", "WARNING"):
            session.close()
        self.assertEqual(self.hypr.count("output", "remove"), 1)

    def test_a_failing_write_is_a_warning(self):
        session = self.connect()
        os.makedirs(self.gate.layout_file)  # a directory in the way
        with self.assertLogs("sidedisplay", "WARNING"):
            session.close()
        self.assertEqual(self.hypr.count("output", "remove"), 1)
        self.assertTrue(session.done.is_set())

    def test_the_oldest_record_goes_first(self):
        for n in range(sd.MAX_LAYOUTS + 1):
            self.save(n, 0, guid=f"g{n}")
        self.save(1, 1, guid="g1")
        self.assertEqual(len(self.stored()), sd.MAX_LAYOUTS)
        self.assertIsNone(self.gate.layout("g0"))
        self.assertEqual(self.stored()[-1]["id"], "g1")


class Restoring(LayoutCase):
    # The new monitor is 800x600.
    def place(self, x, y, scale=1.0, **args):
        self.save(x, y, scale)
        self.hypr.outputs.clear()
        self.connect(**args).close()
        return self.applied()[0]

    def test_positions_that_touch_without_overlapping(self):
        for x, y in ((2560, 0), (-800, 1000), (100, 1440), (100, -600), (2560, 1439)):
            with self.subTest((x, y)):
                self.assertEqual(self.place(x, y), f"{x}x{y}")

    def test_overlapping_and_detached_positions(self):
        for x, y in ((0, 0), (2559, 0), (100, 100), (2561, 0), (5000, 0), (2560, 1440)):
            with self.subTest((x, y)):
                self.assertEqual(self.place(x, y), "auto-right")

    def test_the_new_monitor_is_measured_with_its_scale(self):
        self.assertEqual(self.place(-400, 0, scale=2.0), "-400x0")
        self.assertEqual(self.place(-400, 0, scale=1.0), "auto-right")

    def test_scale_and_rotation_of_other_monitors(self):
        self.hypr.others = [dict(MAIN, scale=1.67, transform=1)]  # 864x1536 logical
        self.assertEqual(self.place(864, 0), "864x0")
        self.assertEqual(self.place(2560, 0), "auto-right")

    def test_an_early_rotation_counts(self):
        self.assertEqual(self.place(-600, 0, early=2), "-600x0")
        self.assertEqual(self.place(-600, 0), "auto-right")

    def test_disabled_monitors_do_not_count(self):
        self.hypr.others = [dict(MAIN, disabled=True)]
        self.assertEqual(self.place(2560, 0), "auto-right")

    def test_what_was_set_wins(self):
        self.save(2560, 0, 2.0)
        self.connect(position="auto-left", given={"position"})
        self.assertEqual(self.applied(), ("auto-left", 2.0))
        self.hypr.outputs.clear()
        self.connect(scale=1.25, given={"scale"})
        self.assertEqual(self.applied(), ("2560x0", 1.25))

    def test_broken_records_are_ignored(self):
        os.makedirs(os.path.dirname(self.gate.layout_file), mode=0o700, exist_ok=True)
        good = {"id": "ok", "x": 1, "y": 2, "scale": 1}
        bad = [None, 3, {"id": "guid-1"}, {"id": 5, "x": 0, "y": 0, "scale": 1}]
        bad += [dict(good, id="guid-1", **change) for change in (
            {"x": "1"}, {"x": 1.5}, {"x": True}, {"y": 10 ** 9}, {"scale": math.nan},
            {"scale": math.inf}, {"scale": 0}, {"scale": 99}, {"scale": None})]
        for record in bad:
            with self.subTest(record):
                with open(self.gate.layout_file, "w") as f:
                    json.dump({"layouts": [record, good]}, f)
                self.assertIsNone(self.gate.layout("guid-1"))
                self.assertEqual(self.gate.layout("ok"), (1, 2, 1.0))

    def test_broken_files_are_ignored(self):
        os.makedirs(os.path.dirname(self.gate.layout_file), mode=0o700, exist_ok=True)
        for text in ("{", "[]", '{"layouts": 5}', "x" * (sd.MAX_STATE_BYTES + 1)):
            with self.subTest(text[:20]):
                with open(self.gate.layout_file, "w") as f:
                    f.write(text)
                with self.assertLogs("sidedisplay", "WARNING"):
                    self.assertIsNone(self.gate.layout("guid-1"))

    def test_an_unreadable_monitor_list_means_the_default(self):
        self.save(2560, 0)
        self.hypr.others = [{"name": "DP-1"}]
        with self.assertLogs("sidedisplay", "WARNING"):
            self.connect()
        self.assertEqual(self.applied()[0], "auto-right")


class Turning(LayoutCase):
    # Saved at -800,1000 an 800x600 monitor touches MAIN; turned to 600x800 it does not.
    def deliver(self, session, data):
        session.handle(sd.struct.unpack_from("<i", data)[0], data[:sd.HEADER_SIZE],
                       data[sd.HEADER_SIZE:])

    def restored(self, shown=(-800, 1000), **args):
        """A session restored to the saved position; `shown` is where its monitor is then."""
        self.save(-800, 1000)
        session = self.connect(**args)
        self.hypr.placed = {"x": shown[0], "y": shown[1], "scale": 1.0}
        return session

    def test_the_first_rule_is_already_turned(self):
        self.save(-600, 0)
        self.connect(early=2)
        rules = [c[1] for c in self.hypr.calls if c[0] == "eval" and "hl.monitor" in c[1]]
        self.assertEqual(len(rules), 1)
        self.assertIn('position = "-600x0"', rules[0])
        self.assertIn("transform = 1", rules[0])

    def test_a_restored_position_that_no_longer_fits_is_given_up(self):
        for change in (rotation(2), identification(width=600, height=800)):
            with self.subTest(change[:4]):
                self.hypr.outputs.clear()
                session = self.restored()
                self.assertEqual(self.applied()[0], "-800x1000")
                self.deliver(session, change)
                self.assertEqual(self.applied()[0], "auto-right")
                session.close()

    def test_a_restored_position_that_still_fits_stays(self):
        session = self.restored()
        self.deliver(session, rotation(3))
        self.assertEqual(self.applied()[0], "-800x1000")

    def test_a_monitor_moved_by_hand_stays_there(self):
        session = self.restored(shown=(2560, 0))
        self.deliver(session, rotation(2))
        self.assertEqual(self.applied()[0], "2560x0")
        self.hypr.placed.update(x=5000)         # moved again, now detached
        self.deliver(session, rotation(1))
        self.assertEqual(self.applied()[0], "5000x0")

    def test_an_unanswered_query_gives_up_a_restored_position(self):
        for change in (rotation(2), identification(width=600, height=800)):
            with self.subTest(change[:4]):
                self.hypr.outputs.clear()
                self.hypr.broken = None
                session = self.restored()
                self.hypr.broken = RuntimeError("no answer")
                with self.assertLogs("sidedisplay", "WARNING"):
                    self.deliver(session, change)
                self.assertEqual(self.applied()[0], "auto-right")
                with self.assertLogs("sidedisplay", "WARNING"):
                    session.close()

    def test_an_unanswered_query_keeps_a_position_set_by_hand(self):
        session = self.restored(shown=(2560, 0))
        self.deliver(session, rotation(2))
        self.hypr.broken = RuntimeError("no answer")
        with self.assertLogs("sidedisplay", "WARNING"):
            self.deliver(session, rotation(1))
        self.assertEqual(self.applied()[0], "2560x0")

    def test_an_unanswered_query_without_a_new_size_changes_nothing(self):
        session = self.restored()
        self.hypr.broken = RuntimeError("no answer")
        with self.assertLogs("sidedisplay", "WARNING"):
            self.deliver(session, identification(quality=50))
        self.assertEqual(self.applied()[0], "-800x1000")

    def test_a_change_holds_the_placement_lock(self):
        held = []

        def watch(*args, **kwargs):
            if args[:2] == ("monitors", "-j") or (args[0] == "eval" and "hl.monitor" in args[1]):
                held.append(self.gate.placement_lock.locked())
            return self.hypr(*args, **kwargs)

        self.patch("hypr", watch)
        for change in (rotation(3), identification(width=640, height=480)):
            with self.subTest(change[:4]):
                self.hypr.outputs.clear()
                session = self.restored()
                held.clear()
                self.deliver(session, change)
                # The query and the rule, and a look at where a default position put it.
                self.assertEqual(held, [True] * (3 if self.applied()[0] == "auto-right" else 2))
                self.assertFalse(self.gate.placement_lock.locked())
                session.close()

    def test_a_change_without_the_lock_takes_the_default_position(self):
        self.patch("PLACEMENT_WAIT", 0.05)
        for change in (rotation(3), identification(width=640, height=480)):
            with self.subTest(change[:4]):
                self.hypr.outputs.clear()
                session = self.restored()
                with self.gate.placement_lock:
                    self.deliver(session, change)
                self.assertEqual(self.applied()[0], "auto-right")
                session.close()

    def test_a_change_without_the_lock_keeps_a_position_set_by_hand(self):
        self.patch("PLACEMENT_WAIT", 0.05)
        session = self.restored(shown=(2560, 0))
        with self.gate.placement_lock:
            self.deliver(session, rotation(2))
        self.assertEqual(self.applied()[0], "2560x0")

    def test_a_position_that_was_set_stays(self):
        session = self.restored(position="-800x1000", given={"position"})
        self.deliver(session, rotation(2))
        self.assertEqual(self.applied()[0], "-800x1000")


class TwoAtOnce(LayoutCase):
    def test_they_do_not_take_the_same_place(self):
        for guid in ("a", "b"):
            self.save(2560, 0, guid=guid)
        self.hypr.placed = {"x": 2560, "y": 0, "scale": 1.0}
        self.hypr.gate = threading.Event()
        self.addCleanup(self.hypr.gate.set)
        threads = []
        for guid in ("a", "b"):
            session = self.session(FakeTransport(trusted=True), no_remember_layout=False)
            data = identification(instance=guid)
            threads.append(threading.Thread(
                target=session.on_identification, daemon=True,
                args=(data[:sd.HEADER_SIZE], data[sd.HEADER_SIZE:])))
        threads[0].start()
        self.assertTrue(self.hypr.in_eval.wait(3))     # its monitor is not listed yet
        threads[1].start()
        time.sleep(0.1)
        self.hypr.gate.set()
        for thread in threads:
            thread.join(3)
        positions = [re.search(r'position = "([^"]*)"', c[1])[1]
                     for c in self.hypr.calls if c[0] == "eval" and "hl.monitor" in c[1]]
        self.assertEqual(sorted(positions), ["2560x0", "auto-right"])

    def test_without_the_lock_the_default_position_is_taken(self):
        self.patch("PLACEMENT_WAIT", 0.05)
        self.save(2560, 0, 2.0)
        with self.gate.placement_lock:
            self.connect()
        self.assertEqual(self.applied(), ("auto-right", 2.0))


if __name__ == "__main__":
    unittest.main()
