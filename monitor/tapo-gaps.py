"""Independent watchdog for tapo-pull's SD retry queues: a clip still missing 2 h after it was recorded alerts,
with the estimated time the card overwrites it. Does not need a working relay.

usage: tapo-gaps.py [TAPO_WATCH_SCRIPT] (cameras, paths and ntfy come from tapo-watch's configuration)
"""
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import runpy
import sqlite3
import sys
import time


# Use the puller's media checks, including numbered recovery copies. A short
# original alone is not evidence that the full clip arrived.
inspect_clip = runpy.run_path(os.environ.get(
    "TAPO_PULL_SCRIPT", str(Path(__file__).resolve().parents[1] / "tapo-pull")))["inspect"]


def check(dest, state, cameras, send, now):
    path = state / "gaps.json"
    previous = json.loads(path.read_text()) if path.exists() else {}
    current = {"started": previous.get("started", now)}
    failed = False
    for cam in cameras:
        file = dest.parent / ".tapo-queue" / (cam + ".sqlite")
        messages, clips = {}, {}
        try:
            with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True)) as db:
                swept, horizon = db.execute("SELECT swept, horizon FROM scan").fetchone()
                rows = db.execute("""SELECT name, end, seconds, daily FROM clips
                                     WHERE ready=0 AND end < ? ORDER BY end""", (now - 7200,)).fetchall()
            if now - (swept or current["started"]) > 25 * 3600:
                messages["stale"] = "No complete daily SD comparison in 25 hours."
            for name, end, seconds, daily in rows:
                key = f"{name}/{daily}"
                clips[key] = dict(name=name, seconds=seconds, verified=None)
                deadline = datetime.fromtimestamp(end - seconds + horizon).astimezone()
                messages[key] = (f"{name} unfetched >2 h. Estimated overwrite {deadline:%Y-%m-%d %H:%M:%S %Z} "
                                 f"({horizon / 86400:.1f} days observed).")
        except (OSError, sqlite3.Error):
            messages["unavailable"] = "Cannot read SD retry queue."
        reported = previous.get(cam, {})
        sent = {}
        # Publication and the SQLite update are separate operations. Check
        # disk at dispatch, including previously reported rows, so an arrival
        # clears the incident even if the puller stopped between those steps.
        keys = list(messages)
        for offset in range(0, len(keys), 25):
            batch = []
            for key in keys[offset:offset + 25]:
                try:
                    if key in clips and inspect_clip(dest / cam, clips[key]):
                        continue
                except OSError:
                    pass  # An unreadable file cannot prove recovery.
                if key in reported:
                    sent[key] = 1
                else:
                    batch.append(key)
            if not batch:
                continue
            body = "\n".join(f"{cam} {messages[key]}" for key in batch)
            if send("Tapo: SD archive gap", body, priority="5", once=True):
                sent.update(dict.fromkeys(batch, 1))
            else:
                failed = True
        current[cam] = sent
    if current == previous:
        return int(failed)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(current))
    tmp.replace(path)
    return int(failed)


if __name__ == "__main__":
    watch = runpy.run_path(sys.argv[1] if sys.argv[1:] else str(Path(__file__).with_name("tapo-watch.py")))
    sys.exit(check(watch["DEST"], watch["STATE"], watch["CAMERAS"], watch["send"], time.time()))
