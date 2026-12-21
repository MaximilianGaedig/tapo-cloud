import os
from pathlib import Path
import subprocess
import tempfile
import unittest

PULL = Path(__file__).resolve().parents[1] / "tapo-pull"


class Rollover(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dest = Path(tmp.name) / "tapo"
        for cam in ("Front", "Hall", "Garden"):
            for day in ("20261219", "20261220"):
                (self.dest / cam / day).mkdir(parents=True)
        self.front = self.dest / "Front/20261220/20261220-000321.ts"
        self.other = self.dest / "Garden/20261220/20261220-000221.ts"
        self.other.write_bytes(b"other camera")
        self.before = self.dest / "Front/20261219/20261219-235901.ts"
        self.before.write_bytes(b"yesterday")
        # Run one real pass with an isolated clock and fake SD card. The old
        # loop consulted date at cleanup time, after the day list was built.
        for tool, body in {
            "date": "echo 20261220",
            "sleep": "kill -TERM $PPID",
            "cloud": r"""
case "$1" in
history) echo '{"Front":{"days":{"20261219":{},"20261220":{}}}}' ;;
clips|sweep)
 echo '{"start":"2026-12-19T23:59:01+01:00","end":"2026-12-20T00:00:03+01:00","seconds":62,"type":2}'
 echo '{"start":"2026-12-20T00:03:21+01:00","end":"2026-12-20T00:04:29+01:00","seconds":68,"type":2}' ;;
download)
 [ "$3" = 20261220 ] || exit 0
 f="$4/20261220-000321.ts"
 echo call >> "$LOG"
 printf video > "$f"
 [ "$FAIL" != interrupt ] || exit 1
 [ "$FAIL" != short ] || exit 0
 echo "{\"file\": \"$f\", \"bytes\": 5, \"clip_s\": 68}" ;;
esac
""",
        }.items():
            script = self.dest / tool
            script.write_text("#!/usr/bin/env bash\n" + body)
            script.chmod(0o755)
        probe = self.dest / "ffprobe"
        probe.write_text('#!/usr/bin/env bash\ncase "$(cat "${!#}")" in bad) echo 1;; *) echo 100;; esac\n')
        probe.chmod(0o755)
        self.log = self.dest / "calls"

    def run_pass(self, fail=""):
        return subprocess.run([PULL, self.dest, "Front", "--once"], timeout=5,
            env=dict(os.environ, PATH=f"{self.dest}:{os.environ['PATH']}",
                     TAPO_CARD_DRIVER=str(self.dest / "cloud"), FAIL=fail, LOG=str(self.log)))

    def test_midnight_and_repeat(self):
        result = self.run_pass()
        self.assertTrue(self.front.is_file(), "first post-midnight clip disappeared")
        self.assertEqual(self.front.read_bytes(), b"video")
        self.assertEqual(self.other.read_bytes(), b"other camera")
        self.assertEqual(self.before.read_bytes(), b"yesterday")
        self.assertEqual(result.returncode, 0)
        self.run_pass().check_returncode()
        self.assertEqual(self.log.read_text().splitlines(), ["call"])

    def test_quiet_camera_cannot_remove_another_cameras_event(self):
        # A Hall scan with no events must leave the entire Front and Garden
        # archives intact, even immediately after the local date changes.
        self.front.write_bytes(b"archived")
        cloud = self.dest / "cloud"
        cloud.write_text("#!/usr/bin/env bash\n" +
                         """if [ "$1" = history ]; then echo '{"Hall":{"days":{"20261219":{}}}}'; exit 0; fi
echo '{"start":"2026-12-19T23:59:01+01:00","end":"2026-12-20T00:00:03+01:00"}'""")
        (self.dest / "Hall/20261219/20261219-235901.ts").write_bytes(b"previous")
        result = subprocess.run([PULL, self.dest, "Hall", "--once"], timeout=5,
                                env=dict(os.environ, PATH=f"{self.dest}:{os.environ['PATH']}", TAPO_CARD_DRIVER=str(cloud)))
        self.assertTrue(self.front.is_file(), "Hall removed Front's event")
        result.check_returncode()
        self.assertEqual(self.front.read_bytes(), b"archived")
        self.assertEqual(self.other.read_bytes(), b"other camera")
        self.assertTrue((self.dest / "Hall/.pull-ok").exists())

    def test_cli_exit_zero_without_success_record(self):
        # tapo-cloud can exhaust the per-clip retries and still exit zero.
        self.assertNotEqual(self.run_pass("short").returncode, 0)
        self.assertFalse(self.front.exists())
        self.assertFalse((self.dest / "Front/.pull-ok").exists())

    def test_interrupted_download(self):
        self.assertNotEqual(self.run_pass("interrupt").returncode, 0)
        self.assertFalse(self.front.exists())
        self.assertFalse((self.dest / "Front/.pull-ok").exists())
        self.run_pass().check_returncode()
        self.assertEqual(self.front.read_bytes(), b"video")

    def test_append_only_state_and_external_staging(self):
        old = self.front.parents[1] / ".pull-state"
        old.write_text("before")
        self.run_pass("interrupt")
        self.assertTrue(old.read_text().startswith("before\n"))
        self.assertEqual(list(self.front.parent.iterdir()), [])

    def test_no_replace_even_if_target_appears_during_download(self):
        script = self.dest / "cloud"
        script.write_text(script.read_text().replace('echo call', f'echo kept > "{self.front}"\n echo call'))
        self.assertNotEqual(self.run_pass().returncode, 0)
        self.assertEqual(self.front.read_text(), "kept\n")

    def test_short_transport_stream_despite_correct_card_metadata(self):
        tool = self.dest / "probe"
        tool.write_text("#!/usr/bin/env bash\necho 2.5\n")
        tool.chmod(0o755)
        from unittest.mock import patch
        with patch.dict(os.environ, TAPO_FFPROBE=str(tool)):
            self.assertNotEqual(self.run_pass().returncode, 0)
            self.assertFalse(self.front.exists())

    def test_same_start_fetches_longest_using_original_index(self):
        script = self.dest / "cloud"
        script.write_text(script.read_text().replace('clips|sweep)', '''clips|sweep)
 echo '{"start":"2026-12-20T00:03:21+01:00","end":"2026-12-20T00:03:23+01:00","seconds":2}' ''').replace(
            'echo call', 'echo "$5"'))
        self.run_pass().check_returncode()
        self.assertEqual(self.log.read_text().splitlines(), ["1"])

    def test_retry_after_restarts_and_omitted_day(self):
        import sqlite3
        script = self.dest / "cloud"
        script.write_text(script.read_text().replace(
            'echo \'{"start":"2026-12-20', '[ ! -e "$LOG" ] || exit 0\n echo \'{"start":"2026-12-20'))
        for _ in range(3):
            self.assertNotEqual(self.run_pass("interrupt").returncode, 0)
        self.run_pass().check_returncode()
        self.assertEqual(self.front.read_bytes(), b"video")
        self.assertEqual(len(self.log.read_text().splitlines()), 4)
        db = sqlite3.connect(self.dest.parent / ".tapo-queue/Front.sqlite")
        self.assertEqual(db.execute("SELECT attempts,ready FROM clips WHERE name=?", (self.front.name,)).fetchone(), (4,1))
        self.assertEqual(len(list((self.dest.parent / ".tapo-incoming").glob("*/*.ts"))), 3)
        db.close()

    def test_size_mismatch(self):
        script = self.dest / "cloud"
        script.write_text(script.read_text().replace('"bytes\\": 5', '"bytes\\": 4'))
        self.assertNotEqual(self.run_pass().returncode, 0)
        self.assertFalse(self.front.exists())

    def test_truncated_existing_clip_is_recovered_without_overwrite(self):
        self.front.write_bytes(b"bad")
        self.run_pass().check_returncode()
        self.assertEqual(self.front.read_bytes(), b"bad")
        self.assertEqual((self.front.parent / "recovered" / self.front.name).read_bytes(), b"video")

    def test_partial_listing_followed_by_error_keeps_new_clip(self):
        tool = self.dest / "cloud"
        tool.write_text(tool.read_text().replace('type":2}\' ;;', 'type":2}\'\n exit 1 ;;'))
        self.assertNotEqual(self.run_pass().returncode, 0)
        self.assertEqual(self.front.read_bytes(), b"video")

    def test_daily_direct_sweep_repairs_omitted_card_day(self):
        import sqlite3
        script = self.dest / "cloud"
        script.write_text(script.read_text().replace('clips|sweep)', 'clips|sweep)\n [ "$1" = sweep ] || exit 1'))
        self.assertEqual(self.run_pass().returncode, 0)
        db = sqlite3.connect(self.dest.parent / ".tapo-queue/Front.sqlite")
        daily, ready = db.execute("SELECT daily,ready FROM clips WHERE name=?", (self.front.name,)).fetchone()
        self.assertGreater(daily, 0)
        self.assertTrue(ready)
        db.close()

    def test_bad_card_day_does_not_hide_today(self):
        import asyncio
        import datetime
        import io
        import runpy
        from contextlib import redirect_stdout
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock, patch

        now = datetime.datetime(2026, 12, 20, tzinfo=datetime.timezone.utc)
        clip = SimpleNamespace(start=now, end=now + datetime.timedelta(seconds=5), duration_seconds=5)
        async def search(day):
            if day == "20261218":
                raise OSError()
            return [clip] if day == "20261220" else []

        dev = SimpleNamespace(camera_now=AsyncMock(return_value=now), search_day=search,
                              recording_dates=AsyncMock(return_value=["20261218"]))
        session = SimpleNamespace(device=Mock(return_value=dev), aclose=AsyncMock())
        cam = SimpleNamespace(device_id="0", app_server="euw1-app-server", name="Front")
        api = SimpleNamespace(_load_session=lambda: session, _cameras=AsyncMock(return_value=[cam]),
                              _save_session=Mock())
        relay = SimpleNamespace()
        output = io.StringIO()
        with patch.dict("sys.modules", {"ontapo": SimpleNamespace(relay=relay), "ontapo.relay": relay,
                                       "tapo_cloud.__main__": api}), redirect_stdout(output):
            with self.assertRaises(RuntimeError):
                asyncio.run(runpy.run_path(str(PULL))["card"]("sweep", "Front"))
        self.assertIn("2026-12-20T00:00:00", output.getvalue())
