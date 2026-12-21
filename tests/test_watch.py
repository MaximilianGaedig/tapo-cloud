#!/usr/bin/env python3
"""Tests of tapo-watch.py's live-recording check: python3 scripts/tapo-watch-test.py"""
import datetime as dt
import importlib.util
import unittest
from unittest.mock import patch
import tempfile
import os
from pathlib import Path

spec = importlib.util.spec_from_file_location("tapo_watch", Path(__file__).resolve().parents[1] / "monitor/tapo-watch.py")
tw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tw)

CAMS = ["Front", "Garden", "Hall"]
RUN = 15 * 60  # the timer's period


class Live(unittest.TestCase):
    def setUp(self):
        self.st, self.offline, self.units = {}, set(), True
        self.last_seg = 0.0  # time of the newest segment (all cameras together)

    def run_at(self, now):
        ages = {c: now - self.last_seg for c in CAMS}
        return tw.live_check(ages, now, self.st, offline=self.offline, unit_up=lambda cam: self.units)

    def test_outage_is_one_stable_problem_naming_the_cause(self):
        keys = {self.run_at(1000 + RUN * i)[0] for i in range(1, 40)}  # ~10 h of runs without a segment
        self.assertEqual(keys, {"live Front, Garden, Hall: no 24 h recording, the cloud live stream fails"})

    def test_short_return_neither_clears_nor_renames(self):
        k0, _ = self.run_at(2 * RUN)
        t = 3 * RUN
        self.last_seg = t - 60  # recording again for 30 min
        k1, _ = self.run_at(t)
        self.last_seg = t + RUN - 60
        k2, _ = self.run_at(t + RUN)
        self.offline = {"Front", "Garden", "Hall"}  # stale again, now for another reason: the open problem keeps its name
        k3, _ = self.run_at(t + 3 * RUN)
        self.assertEqual({k0, k1, k2, k3}, {k0})

    def test_clears_after_an_hour_of_recording(self):
        self.assertIsNotNone(self.run_at(2 * RUN)[0])
        start = 3 * RUN
        for i in range(5):
            now = start + i * RUN
            self.last_seg = now - 30
            key, _ = self.run_at(now)
        self.assertIsNone(key)  # 4 runs (60 min) after the first fresh segment

    def test_camera_offline_in_the_cloud(self):
        self.offline = {"Front"}
        key, details = self.run_at(2 * RUN)
        self.assertEqual(key, "live Front: no 24 h recording, the camera is offline in the cloud; "
                              "live Garden, Hall: no 24 h recording, the cloud live stream fails")
        self.assertTrue(any("live recorder's journal" in d for d in details))

    def test_recorder_not_running(self):
        self.units = False
        key, _ = self.run_at(2 * RUN)
        self.assertIn("the recorder unit is not running", key)

    def test_resolved_alert(self):
        with tempfile.TemporaryDirectory() as d, patch.object(tw, "STATE", Path(d)), \
                patch.object(tw, "CAMERAS", {}), patch.object(tw, "BASELINE", Path(d)/"base"), \
                patch.object(tw, "live_check", return_value=(None, [])), patch.object(tw, "send") as send, \
                patch.dict(os.environ, NTFY_URL="http://127.0.0.1:9/test"):
            (Path(d)/"base").write_text("{}")
            (Path(d)/"problems.json").write_text('["offline Front"]')
            tw.main()
            self.assertEqual(send.call_args.args[1].splitlines()[0], "FIXED offline Front")

    def test_recording_fine_is_no_problem(self):
        self.last_seg = 2 * RUN - 100
        self.assertEqual(self.run_at(2 * RUN), (None, []))


class Pull(unittest.TestCase):
    def test_quiet_stale_restart_and_rearm(self):
        with tempfile.TemporaryDirectory() as d, patch.object(tw, "DEST", Path(d)), \
                patch.object(tw, "STATE", Path(d)), patch.object(tw, "CAMERAS", {"Front":"tapo-pull@Front.service"}), \
                patch.object(tw, "unit_active", return_value=True) as up, patch.object(tw, "send") as send:
            root = Path(d) / "Front"
            root.mkdir()
            ok = root / ".pull-ok"
            ok.touch()
            os.utime(ok, (1000, 1000))
            (root / ".pull-state").write_text("caught up\nreading SD index TimeoutExpired\n")
            tw.pulls_main(2800)
            send.assert_not_called()
            tw.pulls_main(2801)
            up.return_value = False
            tw.pulls_main(3600)
            send.assert_called_once()
            self.assertIn("Front", send.call_args.args[1])
            self.assertIn("reading SD index TimeoutExpired", send.call_args.args[1])
            os.utime(ok, (3601, 3601))
            tw.pulls_main(3602)
            tw.pulls_main(5402)
            self.assertEqual(send.call_count, 2)
            self.assertIn("unit", send.call_args.args[1])

    def test_notification_retries_on_delivery_failure(self):
        with tempfile.TemporaryDirectory() as d, patch.object(tw, "DEST", Path(d)), \
                patch.object(tw, "STATE", Path(d)), patch.object(tw, "CAMERAS", {"Hall":"unit"}), \
                patch.object(tw, "unit_active", return_value=False), patch.object(tw, "send", return_value=False) as send:
            tw.pulls_main(1000)
            send.assert_not_called()
            tw.pulls_main(2801)
            tw.pulls_main(2900)
            self.assertEqual(send.call_count, 2)


if __name__ == "__main__":
    unittest.main()
