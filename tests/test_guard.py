"""Exercise the actual Linux event stream without privileged flags or pushes."""
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

spec = importlib.util.spec_from_file_location("guard", Path(__file__).resolve().parents[1] / "monitor/tapo-guard.py")
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


class Archive(unittest.TestCase):
    def test_move_restart_and_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            day = base / "tapo/Front/20261125"
            live = base / "tapo-live/Hall"
            day.mkdir(parents=True)
            live.mkdir(parents=True)
            clip = day / "20261125-101010.ts"
            clip.write_bytes(b"example")
            notify, protect = Mock(return_value=False), Mock()
            with guard.Guard(base, base, notify, protect) as monitor:
                monitor.scan()
                notify.assert_not_called()
                self.assertIn(guard.IMMUTABLE, [a.args[1] for a in protect.call_args_list])
                clip.rename(base / "moved")
                monitor.step(1)
                self.assertIn(clip.name, notify.call_args.args[1])
                notify.return_value = True
                monitor.step(0)
                self.assertEqual(notify.call_count, 2)
                today = live / "20261220"
                today.mkdir()
                new = today / "123456.ts"
                new.touch()
                monitor.step(1)
                self.assertEqual(protect.call_args.args[1], guard.APPEND)
            new.rename(base / "offline")
            with guard.Guard(base, base, notify, protect) as monitor:
                monitor.scan()
                self.assertEqual(notify.call_count, 3)
                self.assertIn(new.name, notify.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
