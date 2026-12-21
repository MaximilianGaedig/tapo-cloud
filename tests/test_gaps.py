"""Owner notification tests, without network delivery."""
from contextlib import closing
from pathlib import Path
import runpy
import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch


class Gaps(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.queue = self.base / ".tapo-queue"
        self.queue.mkdir()
        self.db = sqlite3.connect(self.queue / "Front.sqlite")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE scan(swept, horizon);
            INSERT INTO scan VALUES(10000, 864000);
            CREATE TABLE clips(name, end, seconds, ready, daily);
            INSERT INTO clips VALUES('20261125-121339.ts', 10000, 84, 0, 0);
        """)
        self.send = Mock(return_value=True)

    def check(self, now):
        fn = runpy.run_path(str(Path(__file__).resolve().parents[1] / "monitor/tapo-gaps.py"))["check"]
        return fn(self.base / "tapo", self.base, ["Front"], self.send, now)

    def test_strict_two_hours_restart_resolution_and_new_gap(self):
        self.check(17200)
        self.send.assert_not_called()
        self.check(17201)
        self.check(17300)
        self.send.assert_called_once()
        body = self.send.call_args.args[1]
        self.assertIn("Front", body)
        self.assertIn("121339", body)
        self.assertIn("1970-01-11", body)
        self.db.execute("UPDATE clips SET ready=1")
        self.db.commit()
        self.check(17301)
        self.db.execute("UPDATE clips SET ready=0")
        self.db.commit()
        self.check(17302)
        self.assertEqual(self.send.call_count, 2)

    def test_garden_014230_repaired_before_015822(self):
        # The 01:48:54 audit preceded the 01:55 publication. The timer first
        # ran at 01:58:22 and must discard the recovered finding silently.
        with closing(sqlite3.connect(self.queue / "Garden.sqlite")) as db:
            self.db.backup(db)
            db.execute("UPDATE clips SET name=?, end=?, seconds=98, daily=?, ready=1",
                       ("20261220-014230.ts", 1797727448, 1797727734))
            db.execute("UPDATE scan SET swept=1797727734")
            db.commit()
        clip = self.base / "tapo/Garden/20261220/20261220-014230.ts"
        clip.parent.mkdir(parents=True)
        clip.write_bytes(b"recording")
        state = self.base / "gaps.json"
        fn = runpy.run_path(str(Path(__file__).resolve().parents[1] / "monitor/tapo-gaps.py"))["check"]
        fn(self.base / "tapo", self.base, ["Garden"], self.send, 1797728302)
        self.send.assert_not_called()
        state.write_text(json.dumps({"Garden": {"20261220-014230.ts/1797727734": 0}}))
        fn(self.base / "tapo", self.base, ["Garden"], self.send, 1797728312)
        self.assertFalse(json.loads(state.read_text())["Garden"])

    def test_publication_before_queue_update_and_short_file(self):
        clip = self.base / "tapo/Front/20261125/20261125-121339.ts"
        clip.parent.mkdir(parents=True)
        self.check(17201)
        self.send.assert_called_once()
        clip.write_bytes(b"arrived")
        probe = self.base / "probe"
        probe.write_text("#!/usr/bin/env bash\necho 84\n")
        probe.chmod(0o755)
        with patch.dict(os.environ, TAPO_FFPROBE=str(probe)):
            self.check(17202)
            self.assertFalse(json.loads((self.base / "gaps.json").read_text())["Front"])
            self.check(17203)
            self.send.assert_called_once()
            probe.write_text("#!/usr/bin/env bash\necho 3\n")
            self.check(17204)
            self.assertEqual(self.send.call_count, 2)
            recovered = clip.parent / "recovered" / clip.name
            recovered.parent.mkdir()
            recovered.write_bytes(b"complete")
            probe.write_text("#!/usr/bin/env bash\ncase \"${!#}\" in *recovered*) echo 84;; *) echo 3;; esac\n")
            self.check(17205)
            self.assertFalse(json.loads((self.base / "gaps.json").read_text())["Front"])

    def test_daily_gap_waits_two_hours_and_retries_failed_delivery(self):
        self.db.execute("UPDATE clips SET daily=10000")
        self.db.commit()
        self.check(10500)
        self.check(17200)
        self.send.assert_not_called()
        self.send.return_value = False
        self.assertEqual(self.check(17201), 1)
        self.send.return_value = True
        self.check(17211)
        self.check(17221)
        self.assertEqual(self.send.call_count, 2)
        self.db.execute("UPDATE clips SET daily=96400, ready=1")
        self.db.commit()
        self.check(96401)
        self.assertEqual(self.send.call_count, 2)


if __name__ == "__main__":
    unittest.main()
