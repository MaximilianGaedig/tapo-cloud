#!/usr/bin/env python3
"""Watch the Tapo cameras and their SD-card pull (tapo-pull units); alert to ntfy on a change of state.

Configuration (environment):
  TAPO_CAMERAS          comma-separated camera names as `tapo-cloud cameras` shows them (required); "id=Name" when
                        the units are named by id (tapo-pull-garden) rather than by the escaped name
  TAPO_DEST             tapo-pull's destination (default ~/backup/tapo)
  TAPO_LIVE_DIR         `tapo-cloud live` destination (default ~/backup/tapo-live); cameras without a live dir are skipped
  TAPO_PULL_UNIT        systemd unit of a camera's pull, {} = its id (default tapo-pull@{}.service, id = systemd-escaped name)
  TAPO_LIVE_UNIT        the same for the live recorder (default tapo-live@{}.service)
  TAPO_SYSTEMCTL        "systemctl" or "systemctl --user" (default systemctl)
  TAPO_NIGHT_PERSON_MIN events: cameras to alarm on and the minimum person run at night, e.g. "Front=3,Garden=0"
                        (default: every camera, 0 = any person)
  BASELINE              approved settings (default $STATE_DIRECTORY/baseline.json)
  NTFY_URL              ntfy topic URL to post alerts to, e.g. https://ntfy.sh/my-secret-topic
  NTFY_TOKEN            optional bearer token for NTFY_URL
  NTFY_FALLBACK_TOPIC   optional second topic on ntfy.sh
No NTFY_* set: problems are only printed (journal).

Every run reads, for each camera, through `tapo-cloud` (the owner account's session; the cloud gateway's per-model
schema still rejects most set* shapes, incl. detection areas, so settings are alerted on, not restored):
  - its settings (detection incl. motion area, record plan, notifications, main video stream) and compares them with
    the approved baseline ($BASELINE, written from the live settings on the first run): any difference alerts;
  - its SD card: reachable, loop recording on, and the oldest recording still on the card;
and, from the pulled files, how far the pull is. Problems:
  offline   the camera did not answer twice in a row
  settings  a setting differs from the baseline (listed old -> new)
  card      loop recording off or card not "normal"
  stalled   no pull progress or complete SD reconciliation for over 30 min (separate pulls timer)
  losing    the card is full and overwriting, and the pull is less than a day ahead of its overwrite edge
  live      the 24 h recording (tapo-live-* units, the live view over the cloud relay) wrote no segment for 15 min;
            one problem per cause (camera offline in the cloud, recorder unit down, cloud live stream failing). It
            clears only after an hour of recording again, so a short return does not send an all-clear and a new alert.
Alerts go out when the set of problems changes (new ones, and once when they clear), like login-check. Problem texts
are stable (no running minute counts), or every run would be a change and alert again.

To approve changed settings as the new baseline: delete $BASELINE; the next run records the live settings.
"""
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HOME = Path.home()


def unit_id(name):
    """systemd-escape for a template instance: tapo-pull@<this>.service (%I gives the name back)."""
    out = []
    for i, ch in enumerate(name):
        if ch == "/":
            out.append("-")
        elif (ch.isascii() and (ch.isalnum() or ch in ":_.")) and not (i == 0 and ch == "."):
            out.append(ch)
        else:
            out.extend(f"\\x{b:02x}" for b in ch.encode())
    return "".join(out)


# "Name" or "id=Name" (id: the unit instance, e.g. kitchen=Küche with units tapo-pull-kitchen)
PAIRS = [(p.split("=", 1) if "=" in p else (unit_id(p), p)) for p in
         (c.strip() for c in os.environ.get("TAPO_CAMERAS", "").split(",")) if p]
NAMES = [name for _, name in PAIRS]
CAMERAS = {name: os.environ.get("TAPO_PULL_UNIT", "tapo-pull@{}.service").format(i) for i, name in PAIRS}
DEST = Path(os.environ.get("TAPO_DEST", HOME / "backup/tapo"))
TC = os.environ.get("TAPO_CLOUD", "tapo-cloud")
STATE = Path(os.environ.get("STATE_DIRECTORY", "/tmp"))
BASELINE = Path(os.environ.get("BASELINE", STATE / "baseline.json"))
STALL_S = 30 * 60


def tc(*args):
    r = subprocess.run([TC, *args], capture_output=True, text=True, timeout=180)
    t = r.stdout
    return json.loads(t[t.index("{"):]) if "{" in t else {}


# Sections every camera must answer (intrusion is not supported on the C520WS).
SECTIONS = ["motion", "motion_regions", "person", "vehicle", "pet", "linecrossing", "tamper", "record_plan", "msg_push",
            "video"]


def settings(cam):
    """The camera's settings; a section the cloud failed to read is retried, then left out (not compared)."""
    got = {}
    for _ in range(3):
        d = tc("detection", cam).get(cam, {})
        got.update({k: v for k, v in d.items() if k in SECTIONS and not (isinstance(v, dict) and "error" in v)})
        if "video" not in got:
            v = tc("call", cam, "getVideoQualities", '{"video":{"name":["main"]}}').get(cam, {})
            if "video" in v:
                got["video"] = v
        if all(k in got for k in SECTIONS):
            break
        time.sleep(5)
    return got


def flat(obj, prefix=""):
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            out.update(flat(v, f"{prefix}.{k}" if prefix else k))
        return out
    if isinstance(obj, list):
        return {prefix: json.dumps(obj, sort_keys=True, ensure_ascii=False)}
    return {prefix: obj}


def card(cam):
    sd = str(tc("history", cam, "1").get(cam, {}).get("sd", ""))
    if "SDCard(" not in sd:
        return None
    since = None
    if "recording_since=datetime.datetime(" in sd:
        y, mo, d = sd.split("recording_since=datetime.datetime(")[1].split(",")[:3]
        since = dt.date(int(y), int(mo), int(d))
    # ontapo's loop_recording is the card's loop_record_status: "1" only while a full card overwrites. The setting
    # itself is harddisk.loop; a card that has not filled up yet reads loop_recording=False with loop on.
    cfg = tc("call", cam, "getCircularRecordingConfig", '{"harddisk_manage":{"name":"harddisk"}}').get(cam, {})
    loop_cfg = cfg.get("harddisk_manage", {}).get("harddisk", {}).get("loop")
    return {"normal": "state='normal'" in sd, "loop": loop_cfg == "on" if loop_cfg else "loop_recording=True" in sd,
            "overwriting": "loop_recording=True" in sd, "since": since}


def pull_position(cam):
    """(day being pulled, seconds since the last clip was written) from the files."""
    files = list((DEST / cam).glob("*/*.ts"))
    if not files:
        return None, None
    newest = max(files, key=lambda f: f.stat().st_mtime)
    return dt.datetime.strptime(newest.parent.name, "%Y%m%d").date(), time.time() - newest.stat().st_mtime


LIVE = Path(os.environ.get("TAPO_LIVE_DIR", HOME / "backup/tapo-live"))
LIVE_STALE_S = 15 * 60
LIVE_CLEAR_S = 60 * 60
LIVE_UNIT = {name: os.environ.get("TAPO_LIVE_UNIT", "tapo-live@{}.service").format(i) for i, name in PAIRS}  # cloud recorders


def live_age(cam):
    """Seconds since the camera's newest RTSP segment was written (None: nothing recorded yet)."""
    days = sorted(p for p in (LIVE / cam).glob("*") if p.is_dir() and any(p.iterdir()))
    if not days:
        return None
    return time.time() - max(f.stat().st_mtime for f in days[-1].iterdir())


def hm(ts):
    t = dt.datetime.fromtimestamp(ts)
    return t.strftime("%H:%M") if t.date() == dt.date.today() else t.strftime("%d.%m %H:%M")


def live_check(ages, now, st, offline=frozenset(), unit_up=None):
    """The live-recording problem (or None) and its detail lines, from each camera's segment age (seconds, None = never).

    st (persisted) per camera: down (problem open), down_at (last segment when it went down), ok_since (recording
    again since), cause. A camera goes down after LIVE_STALE_S without a segment and comes back up only after
    LIVE_CLEAR_S of fresh segments. The cause is named when the camera goes down and kept while the problem is open,
    so the text stays stable (a renamed problem would alert again). offline: cameras that did not answer the cloud.
    """
    unit_up = unit_up or (lambda cam: unit_active(LIVE_UNIT[cam]))
    for cam, age in ages.items():
        c = st.setdefault(cam, {"down": False, "down_at": None, "ok_since": None, "cause": None})
        fresh = age is not None and age <= LIVE_STALE_S
        if fresh:
            c["ok_since"] = c["ok_since"] or now - age
            if c["down"] and now - c["ok_since"] >= LIVE_CLEAR_S:
                c.update(down=False, down_at=None, cause=None)
            continue
        c["ok_since"] = None
        if not c["down"] or not c.get("cause"):
            c.update(down=True, down_at=c.get("down_at") or (None if age is None else now - age))
            if cam in offline:
                c["cause"] = "the camera is offline in the cloud"
            elif not unit_up(cam):
                c["cause"] = "the recorder unit is not running"
            else:
                c["cause"] = "the cloud live stream fails"
    down = {cam: c for cam, c in st.items() if cam in ages and c["down"]}
    if not down:
        return None, []
    by_cause = {}
    for cam, c in down.items():
        by_cause.setdefault(c["cause"], []).append(cam)
    keys, details = [], []
    for cause, cams in sorted(by_cause.items()):
        keys.append(f"live {', '.join(cams)}: no 24 h recording, {cause}")
        last = [down[c]["down_at"] for c in cams if down[c]["down_at"]]
        line = f"{', '.join(cams)}: last segment {hm(max(last))}" if last else f"{', '.join(cams)}: never recorded"
        hint = {"the camera is offline in the cloud": "it resumes by itself when the camera is back online",
                "the recorder unit is not running": "check the camera's live recorder unit",
                }.get(cause, "see the live recorder's journal")
        details.append(f"{line} ({hint}).")
    details.append("SD-card recording and the cloud pull are not affected. All-clear after 1 h of recording again.")
    return "; ".join(keys), details


def unit_active(unit):
    return subprocess.run([*os.environ.get("TAPO_SYSTEMCTL", "systemctl").split(), "is-active", "-q", unit]).returncode == 0


def notify_enabled():
    return bool(os.environ.get("NTFY_URL") or os.environ.get("NTFY_FALLBACK_TOPIC"))


def main():
    STATE.mkdir(parents=True, exist_ok=True)
    base = json.loads(BASELINE.read_text()) if BASELINE.exists() else None
    live, problems, lines = {}, set(), []
    misses = json.loads((STATE / "misses.json").read_text()) if (STATE / "misses.json").exists() else {}
    today = dt.date.today()
    for cam in CAMERAS:
        c = card(cam)
        if c is None:
            misses[cam] = misses.get(cam, 0) + 1
            if misses[cam] >= 2:
                problems.add(f"offline {cam}")
            lines.append(f"{cam}: no answer ({misses[cam]}x)")
            continue
        misses[cam] = 0
        s = settings(cam)
        live[cam] = s
        if base is not None and cam in base:
            # only sections read this time are compared; a section that could not be read is not a change
            old = flat({k: v for k, v in base[cam].items() if k in s})
            new = flat(s)
            for k in sorted(set(old) | set(new)):
                if old.get(k) != new.get(k):
                    problems.add(f"settings {cam} {k}: {old.get(k)} -> {new.get(k)}")
        if not (c["normal"] and c["loop"]):
            problems.add(f"card {cam}: state normal={c['normal']} loop={c['loop']}")
        day, age = pull_position(cam)
        # Only a full, looping card overwrites its oldest day.
        if c["overwriting"] and day and c["since"] and day < today - dt.timedelta(days=1) and (day - c["since"]).days < 1:
            problems.add(f"losing {cam}: pulling {day}, card overwrites from {c['since']}")
        lines.append(f"{cam}: card since {c['since']}, pulling {day}, last clip {int(age // 60) if age else '?'} min ago")
    (STATE / "misses.json").write_text(json.dumps(misses))
    live_path = STATE / "live.json"
    live_st = json.loads(live_path.read_text()) if live_path.exists() else {}
    live_cams = [cam for cam in CAMERAS if (LIVE / cam).is_dir()]
    live_key, live_details = live_check({cam: live_age(cam) for cam in live_cams}, time.time(), live_st,
                                         offline={cam for cam in CAMERAS if misses.get(cam, 0) >= 2})
    live_path.write_text(json.dumps(live_st, ensure_ascii=False))
    if live_key:
        problems.add(live_key)
        lines += live_details
    if base is None and len(live) == len(CAMERAS) and all(all(k in v for k in SECTIONS) for v in live.values()):
        BASELINE.write_text(json.dumps(live, indent=1, ensure_ascii=False))
        lines.append(f"baseline recorded in {BASELINE}")
    print("\n".join(lines + sorted(problems)))

    prev_path = STATE / "problems.json"
    prev = set(json.loads(prev_path.read_text())) if prev_path.exists() else set()
    # Texts of the old format (running minute counts) are dropped without an all-clear: their problem is still open
    # and comes back below under its stable text.
    prev = {p for p in prev if not re.match(r"^live \S+: no RTSP segment for", p) and not re.search(r"no clip for \d+ min$", p)}
    if problems != prev and notify_enabled():
        new, gone = sorted(problems - prev), sorted(prev - problems)
        title = f"Tapo: {len(problems)} problem(s)" if problems else "Tapo: all OK again"
        body = "\n".join([*(f"NEW {p}" for p in new), *(f"FIXED {p}" for p in gone)])
        if live_key and live_key in new:
            body += "\n" + "\n".join(live_details)
        body += "\n(journalctl -u tapo-watch)"
        send(title, body)
    prev_path.write_text(json.dumps(sorted(problems)))
    return 0


def pull_cause(root, unit):
    if not unit_active(unit):
        return f"unit {unit} is not running"
    try:
        with (root / ".pull-state").open("rb") as stream:
            stream.seek(max(0, os.fstat(stream.fileno()).st_size - 512))
            state = stream.read().decode(errors="replace").strip().split("\n")[-1]
    except OSError:
        return "pull status unavailable"
    # Only forward known diagnostics, never arbitrary file or relay text.
    if re.fullmatch(r"(reading SD index|empty SD index|(?:downloading|download failed) [0-9]{8}-[0-9]{6}\.ts)"
                    r"( [A-Za-z]+)?", state):
        return state
    return "no completed SD check from running unit"


def pulls_main(now=None):
    """One owner notification per outage, independent of camera activity."""
    now = time.time() if now is None else now
    path = STATE / "pulls.json"
    previous = json.loads(path.read_text()) if path.exists() else {}
    current, alerts = {}, {}
    for cam, unit in CAMERAS.items():
        root = DEST / cam
        old = previous.get(cam, {})
        try:
            last = (root / ".pull-ok").stat().st_mtime
        except FileNotFoundError:
            last = old.get("last", now)
        current[cam] = {"last": last}
        if now - last <= STALL_S:
            continue
        if old.get("alerted") and old.get("last") == last:
            current[cam]["alerted"] = True
        else:
            alerts[cam] = pull_cause(root, unit)
    failed = False
    if alerts:
        body = "\n".join(f"{cam}: {cause}" for cam, cause in alerts.items())
        print(body)
        if send("Tapo: SD pull stalled over 30 min", body + "\nCheck the tapo-pull units.", once=True):
            for cam in alerts:
                current[cam]["alerted"] = True
        else:
            failed = True
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(current))
    tmp.replace(path)
    return int(failed)


def send(title, body, priority="4", once=False):
    delivered = False
    reqs = []
    if os.environ.get("NTFY_URL"):
        headers = {"Title": title.encode("ascii", "replace").decode(), "Priority": priority}
        if os.environ.get("NTFY_TOKEN"):
            headers["Authorization"] = f"Bearer {os.environ['NTFY_TOKEN']}"
        reqs.append(urllib.request.Request(os.environ["NTFY_URL"], data=body.encode(), headers=headers))
    if os.environ.get("NTFY_FALLBACK_TOPIC"):
        reqs.append(urllib.request.Request("https://ntfy.sh/", data=json.dumps({
            "topic": os.environ["NTFY_FALLBACK_TOPIC"], "title": title, "message": body, "priority": int(priority)}).encode(),
            headers={"Content-Type": "application/json"}))
    for req in reqs:
        try:
            urllib.request.urlopen(req, timeout=20).read()
            delivered = True
            if once:
                break
        except Exception as e:
            print(f"ntfy: {type(e).__name__}", file=sys.stderr)
    return delivered


# `tapo-watch.py events` (own timer, every 3 min): alarming detections, each alerted once.
# Calibrated on one normal day: the longest uninterrupted detection was 16 min (a camera facing a street, daytime)
# and 13 min (someone arriving by car). A camera that sees a street needs a minimum run for people at night.
LONG_RUN_MIN = 20            # any camera, any time: detection going on without a break this long
NIGHT = (23, 5)              # 23:00-05:00
# at night: a person in a run at least this long (0: any person); leave indoor cameras out
NIGHT_PERSON_RUN_MIN = ({k.strip(): float(v) for k, v in (p.split("=") for p in os.environ["TAPO_NIGHT_PERSON_MIN"].split(","))}
                        if os.environ.get("TAPO_NIGHT_PERSON_MIN") else dict.fromkeys(NAMES, 0))
EVENT_CAMERAS = list(NIGHT_PERSON_RUN_MIN)
RUN_GAP_S = 90               # events closer than this are one run


def runs(events):
    out, cur = [], None
    for e in sorted(events, key=lambda e: e["start"]):
        s, t = dt.datetime.fromisoformat(e["start"]), dt.datetime.fromisoformat(e["end"])
        if cur and (s - cur["end"]).total_seconds() <= RUN_GAP_S:
            cur["end"] = max(cur["end"], t)
            cur["kinds"] |= set(e["detected"])
        else:
            cur = {"start": s, "end": t, "kinds": set(e["detected"])}
            out.append(cur)
    return out


def events_main():
    STATE.mkdir(parents=True, exist_ok=True)
    seen_path = STATE / "event-alerts.json"
    seen = set(json.loads(seen_path.read_text())) if seen_path.exists() else set()
    now = dt.datetime.now()
    days = [now.date()] + ([now.date() - dt.timedelta(days=1)] if now.hour < 1 else [])
    for cam in EVENT_CAMERAS:
        evs = []
        for d in days:
            try:
                r = subprocess.run([TC, "events", cam, d.isoformat(), d.isoformat()], capture_output=True, text=True, timeout=120)
            except subprocess.TimeoutExpired:  # cloud or host stalled: next run retries
                print(f"{cam} {d}: event list timed out, skipped")
                continue
            evs += [json.loads(l) for l in r.stdout.splitlines() if l.startswith('{"start')]
        for run in runs(evs):
            if (now - run["end"]).total_seconds() > 3 * 3600:
                continue
            mins = (run["end"] - run["start"]).total_seconds() / 60
            night = run["start"].hour >= NIGHT[0] or run["start"].hour < NIGHT[1]
            why = None
            if mins >= LONG_RUN_MIN:
                why = f"detection without a break for {int(mins)} min"
            elif night and "person" in run["kinds"] and mins >= NIGHT_PERSON_RUN_MIN.get(cam, 0):
                why = f"person at night ({int(mins)} min)"
            if not why:
                continue
            key = f"{cam} {run['start'].isoformat()}"
            if key in seen:
                continue
            seen.add(key)
            ongoing = (now - run["end"]).total_seconds() < 300
            body = (f"{cam}: {why}, since {run['start']:%H:%M}" + (" (still going)" if ongoing else f" until {run['end']:%H:%M}")
                    + f"\ndetected: {', '.join(sorted(run['kinds']))}")
            print(body)
            if notify_enabled():
                send(f"Tapo ALARM {cam}".encode("ascii", "replace").decode(), body, priority="5")
    seen_path.write_text(json.dumps(sorted(seen)[-500:]))
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["pulls"]:
        sys.exit(pulls_main())
    sys.exit(events_main() if sys.argv[1:] == ["events"] else main())
