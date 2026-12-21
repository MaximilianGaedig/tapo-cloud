"""tapo-cloud: read and change Tapo camera settings through the TP-Link cloud, built on ontapo.

The account password only ever arrives in the environment (TAPO_USER, TAPO_PASS, e.g. from a password manager)
for `login`; the session (token, refresh token) is kept in a 0600 file and never printed.
Everything else prints camera settings as JSON.

  tapo-cloud login [tapo|alt]       sign in (app key pair, default tapo); prints {"status": "ok"} or {"status": "mfa_required"}
  tapo-cloud mfa [CODE]             finish an e-mail MFA login started by `login` (no CODE: read it from Thunderbird)
  tapo-cloud cameras                list cameras (name, model, id)
  tapo-cloud detection [CAMERA]     detection, record and alarm settings of one or all cameras
  tapo-cloud history [CAMERA] [DAYS] SD card, loop recording and every day with footage
  tapo-cloud download CAMERA DATE DIR [FIRST] [COUNT]   clips of one day as .ts files
  tapo-cloud live CAMERA DEST [VGA|HD]  record the live view over the cloud relay for ever (24 h recording)
  tapo-cloud call CAMERA METHOD [JSON]   any device method, e.g. setDetectionConfig '{...}'

CAMERA is a camera's name (case-insensitive) or device id.
"""

import asyncio
import time
import json
import os
import re
import sys
from pathlib import Path

from ontapo import OnTapo
from ontapo.errors import MFARequired

from ontapo._http import new_client

from . import thunderbird
from .account import MFA_EMAIL, Account

STATE = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "tapo-cloud"

# What `detection` reads; method names and payloads follow pytapo (JurajNyiri/pytapo), which the Tapo app uses.
DETECTION_QUERIES = {
    "motion": ("getDetectionConfig", {"motion_detection": {"name": ["motion_det"]}}),
    "motion_regions": ("getDetectionConfig", {"motion_detection": {"table": ["region_info"]}}),
    "person": ("getPersonDetectionConfig", {"people_detection": {"name": ["detection"]}}),
    "vehicle": ("getVehicleDetectionConfig", {"vehicle_detection": {"name": ["detection"]}}),
    "pet": ("getPetDetectionConfig", {"pet_detection": {"name": ["detection"]}}),
    "linecrossing": ("getLinecrossingDetectionConfig", {"linecrossing_detection": {"name": ["detection"]}}),
    "intrusion": ("getIntrusionDetectionConfig", {"intrusion_detection": {"name": ["detection"]}}),
    "tamper": ("getTamperDetectionConfig", {"tamper_detection": {"name": ["tamper_det"]}}),
    "record_plan": ("getRecordPlan", {"record_plan": {"name": ["chn1_channel"]}}),
    "msg_push": ("getMsgPushConfig", {"msg_push": {"name": ["chn1_msg_push_info"]}}),
}


def _write_private(path, data):
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    tmp.replace(path)


def _session_dict(s):
    # ontapo defaults the device API to the Asia server (aps1); the account's region is in the login host the
    # region redirect left us on (e.g. euw1-wap.i.tplinkcloud.com), as TapoWebcam's tapo_cloud_auth does
    m = re.search(r"//([a-z]+\d)-", s.account_base or "")
    if m:
        s.app_server = f"{m.group(1)}-app-server.iot.i.tplinkcloud.com"
    return s.to_dict()


def _load_session():
    path = STATE / "session.json"
    if not path.exists():
        sys.exit("no session: run `tapo-cloud login` first")
    return OnTapo.from_dict(json.loads(path.read_text()))


def _save_session(s):
    _write_private(STATE / "session.json", _session_dict(s))


def out(obj):
    print(json.dumps(obj, indent=2, ensure_ascii=False))


async def login(keys="tapo"):
    user, password = os.environ.get("TAPO_USER", ""), os.environ.get("TAPO_PASS", "")
    if not user or not password:
        sys.exit("TAPO_USER and TAPO_PASS must be set (e.g. from your password manager)")
    old = STATE / "session.json"
    terminal = json.loads(old.read_text()).get("terminalUUID") if old.exists() else None  # a bound terminal skips MFA
    async with new_client() as client:
        acc = Account(client, user, terminal, keys=keys)
        data, result = await acc.login(password)
        if result.get("token"):
            return _finish(acc, result)
        if not result.get("MFAProcessId"):
            return out({"status": "failed", "error_code": data.get("error_code"), "msg": data.get("msg"),
                        "result_error": result.get("errorMsg")})
        sent_at = int(time.time() * 1000) - 5000
        sent = await acc.request_code(password, MFA_EMAIL)
        _write_private(STATE / "pending.json", {"email": user, "terminalUUID": acc.terminal_uuid, "base": acc.base,
                                                "keys": keys, "process_id": result["MFAProcessId"]})
        if sent.get("error_code") == 0:
            # one approval for the whole login: read the code from Thunderbird and finish in this run
            code = await asyncio.to_thread(thunderbird.wait_for_code, sent_at)
            if code:
                return await mfa(code)
        user_part, _, domain = user.partition("@")
        return out({"status": "mfa_required", "supported_types": result.get("supportedMFATypes"),
                    "send_response": {k: sent.get(k) for k in ("error_code", "msg")},
                    "account": f"{user_part[:1]}***@{domain}", "next": "tapo-cloud mfa [CODE]"})


def _finish(acc, result):
    s = OnTapo(token=result["token"], refresh_token=result.get("refreshToken", ""), terminal_uuid=acc.terminal_uuid,
               account_base=acc.base, email=acc.email)
    _save_session(s)
    (STATE / "pending.json").unlink(missing_ok=True)
    return out({"status": "ok"})


async def mfa(code=None):
    """Finish the login. terminalBindEnabled makes the cloud remember this terminal, so later logins from the
    same terminalUUID (kept in the session file) are not challenged again."""
    pending = STATE / "pending.json"
    if not pending.exists():
        sys.exit("no pending login: run `tapo-cloud login` first")
    d = json.loads(pending.read_text())
    if not code:  # take it from Thunderbird: the newest code mail since the code was requested
        code = await asyncio.to_thread(thunderbird.wait_for_code, int(pending.stat().st_mtime * 1000) - 60000, 120)
        if not code:
            return out({"status": "no_code", "reason": "no Tapo verification mail in Thunderbird yet"})
    async with new_client() as client:
        acc = Account(client, d["email"], d["terminalUUID"], d["base"], d["keys"])
        data = await acc.check_code(code.strip(), d["process_id"], MFA_EMAIL)
    result = data.get("result") or {}
    if not result.get("token"):
        return out({"status": "rejected", "error_code": data.get("error_code"), "msg": data.get("msg"),
                    "result_error": result.get("errorMsg")})
    return _finish(acc, result)


async def _cameras(s):
    cams = await s.cameras()
    _save_session(s)  # a refresh may have rotated the token
    return cams


def _pick(cams, which):
    if not which:
        return cams
    hit = [c for c in cams if which.lower() in (c.name.lower(), c.device_id.lower())]
    if not hit:
        sys.exit(f"no camera {which!r}; have: {', '.join(c.name for c in cams)}")
    return hit


async def _on_camera(s, cam, method, params):
    """One method on one camera; device errors come back as data so a sweep keeps going."""
    s.app_server = cam.app_server or s.app_server
    try:
        return await s.request(cam.device_id, method, params)
    except Exception as e:  # unsupported method, schema rejection, offline camera
        return {"error": f"{type(e).__name__}: {e}"}


async def cameras():
    s = _load_session()
    try:
        out([{"name": c.name, "model": c.model, "id": c.device_id} for c in await _cameras(s)])
    finally:
        await s.aclose()


async def detection(which=None):
    s = _load_session()
    try:
        result = {}
        for cam in _pick(await _cameras(s), which):
            result[cam.name] = {"model": cam.model}
            for key, (method, params) in DETECTION_QUERIES.items():
                result[cam.name][key] = await _on_camera(s, cam, method, params)
        _save_session(s)
        out(result)
    finally:
        await s.aclose()


async def history(which=None, days="400"):
    """What is on each camera's SD card: card state, loop recording, every day with footage and per-day totals."""
    s = _load_session()
    try:
        report = {}
        for cam in _pick(await _cameras(s), which):
            s.app_server = cam.app_server or s.app_server
            dev = s.device(cam.device_id, name=cam.name)
            r = report[cam.name] = {}
            for key, fn in (("sd", dev.sd_card_status), ("circular", dev.get_circular_recording),
                            ("last_alarm", dev.get_last_alarm), ("firmware", dev.get_firmware_status),
                            ("device", dev.device_info)):
                try:
                    v = await fn()
                    r[key] = v if isinstance(v, dict) else {k: getattr(v, k) for k in vars(v)} if hasattr(v, "__dict__") else str(v)
                except Exception as e:
                    r[key] = {"error": f"{type(e).__name__}: {e}"}
            try:
                now = await dev.camera_now()
                start = (now - __import__("datetime").timedelta(days=int(days))).strftime("%Y%m%d")
                dates = await dev.recording_dates(start, now.strftime("%Y%m%d"))
                per_day = {}
                for d in dates:
                    clips = await dev.search_day(d)
                    per_day[d] = {"clips": len(clips), "minutes": round(sum(c.duration_seconds for c in clips) / 60, 1),
                                  "types": {str(t): sum(1 for c in clips if c.video_type == t)
                                            for t in sorted({c.video_type for c in clips})},
                                  "first": clips[0].start.strftime("%H:%M") if clips else None,
                                  "last": clips[-1].end.strftime("%H:%M") if clips else None}
                r["camera_now"] = now.isoformat()
                r["days"] = per_day
            except Exception as e:
                r["days"] = {"error": f"{type(e).__name__}: {e}"}
        _save_session(s)
        out(report)
    finally:
        await s.aclose()


async def download(which, date, outdir, first="0", count="999999", step="1", seconds="0"):
    """Download the clips of one camera-local day (YYYYMMDD) as .ts files named by start time; prints a JSON line per
    clip. Skips files that already exist, so it can resume."""
    import ontapo.relay as relay
    s = _load_session()
    m = re.search(r"^([a-z]+\d)-", s.app_server or "")
    if m:  # ontapo's relay host is hard-wired to aps1; use the account's region (as TapoWebcam does)
        relay.CIPC_HOST = f"{m.group(1)}-cipc-api.i.tplinkcloud.com"
    try:
        cam = _pick(await _cameras(s), which)[0]
        s.app_server = cam.app_server or s.app_server
        dev = s.device(cam.device_id, name=cam.name)
        clips = (await dev.search_day(date))[int(first)::int(step)][:int(count)]
        if int(seconds):  # only the first SECONDS of each clip (sampling)
            from datetime import timedelta
            from ontapo.models import Clip
            clips = [Clip(c.start, min(c.end, c.start + timedelta(seconds=int(seconds))), c.video_type) for c in clips]
        Path(outdir).mkdir(parents=True, exist_ok=True)
        for c in clips:
            path = Path(outdir) / f"{c.start.strftime('%Y%m%d-%H%M%S')}.ts"
            if path.exists() and path.stat().st_size:
                print(json.dumps({"file": str(path), "skipped": True}), flush=True)
                continue
            # A failed clip is retried right away with backoff: waiting for the next full pass (weeks at
            # real time) can lose it, because loop recording overwrites the oldest day first.
            for attempt, backoff in enumerate((10, 30, 90, 300, None), 1):
                t0 = time.time()
                try:
                    n = await dev.download(c, str(path))
                    print(json.dumps({"file": str(path), "bytes": n, "seconds": round(time.time() - t0, 1),
                                      "clip_s": c.duration_seconds, "attempt": attempt}), flush=True)
                    break
                except Exception as e:
                    path.unlink(missing_ok=True)
                    print(json.dumps({"file": str(path), "error": f"{type(e).__name__}: {e}", "attempt": attempt,
                                      "final": backoff is None}), flush=True)
                    if backoff is None:
                        break
                    await asyncio.sleep(backoff)
            await asyncio.sleep(3)  # back-to-back sessions fail with -71101
        _save_session(s)
    finally:
        await s.aclose()


async def clips(which, days="400"):
    """Every clip on the camera's card: one JSON line per clip (start, end, seconds, type)."""
    s = _load_session()
    try:
        cam = _pick(await _cameras(s), which)[0]
        s.app_server = cam.app_server or s.app_server
        dev = s.device(cam.device_id, name=cam.name)
        now = await dev.camera_now()
        start = (now - __import__("datetime").timedelta(days=int(days))).strftime("%Y%m%d")
        for d in await dev.recording_dates(start, now.strftime("%Y%m%d")):
            for c in await dev.search_day(d):
                print(json.dumps({"start": c.start.isoformat(), "end": c.end.isoformat(),
                                  "seconds": c.duration_seconds, "type": c.video_type}), flush=True)
        _save_session(s)
    finally:
        await s.aclose()


EVENT_BITS = {2: "motion", 32: "person", 128: "vehicle"}  # events_1 bits, matched against viewed frames 2026-11-25


async def events(which, first_day, last_day):
    """Every detection event the camera logged (searchDetectionList, paged per day): one JSON line each with its
    start, end and what was detected. Ranges longer than a day or pages over 50 fail with -71105."""
    from datetime import date, datetime, timedelta
    s = _load_session()
    try:
        cam = _pick(await _cameras(s), which)[0]
        d, last = date.fromisoformat(first_day), date.fromisoformat(last_day)
        while d <= last:
            start = int(datetime(d.year, d.month, d.day).timestamp())
            i = 0
            while True:
                r = await _on_camera(s, cam, "searchDetectionList", {"playback": {"search_detection_list": {
                    "start_index": i, "channel": 0, "start_time": start, "end_time": start + 86399,
                    "end_index": i + 49}}})
                if "error" in r:
                    print(json.dumps({"day": str(d), "error": r["error"]}), flush=True)
                    break
                page = r.get("playback", {}).get("search_detection_list", [])
                for e in page:
                    print(json.dumps({"start": datetime.fromtimestamp(e["start_time"]).isoformat(),
                                      "end": datetime.fromtimestamp(e["end_time"]).isoformat(),
                                      "detected": [n for b, n in EVENT_BITS.items() if e.get("events_1", 0) & b],
                                      "alarm_type": e.get("alarm_type"), "bits": e.get("events_1")}), flush=True)
                if len(page) < 50:
                    break
                i += 50
            d += timedelta(days=1)
        _save_session(s)
    finally:
        await s.aclose()


async def snapshot(which, out_path):
    """A still of the live view now (over the cloud relay; needs ffmpeg on PATH)."""
    import ontapo.relay as relay
    s = _load_session()
    m = re.search(r"^([a-z]+\d)-", s.app_server or "")
    if m:
        relay.CIPC_HOST = f"{m.group(1)}-cipc-api.i.tplinkcloud.com"
    try:
        cam = _pick(await _cameras(s), which)[0]
        s.app_server = cam.app_server or s.app_server
        print(await s.device(cam.device_id, name=cam.name).snapshot(out_path))
        _save_session(s)
    finally:
        await s.aclose()


async def keep(which, events_file, outdir, kind="person", seconds="0", gap="0"):
    """Download only the clips that overlap an event of KIND (motion/person/vehicle) from an `events` JSONL log, so
    a card can be saved without the rain and street traffic. Resumable like `download`.
    SECONDS > 0 takes only the start of each clip; GAP > 0 merges events less than GAP seconds apart into one
    incident and takes only its first clip (a quick look at what happened, not an archive)."""
    import ontapo.relay as relay
    from datetime import datetime
    wanted = []
    for line in open(events_file):
        e = json.loads(line)
        if kind in e.get("detected", []):
            a, b = datetime.fromisoformat(e["start"]), datetime.fromisoformat(e["end"])
            if int(gap) and wanted and (a - wanted[-1][1]).total_seconds() < int(gap):
                wanted[-1] = (wanted[-1][0], max(b, wanted[-1][1]))
            else:
                wanted.append((a, b))
    taken = set()
    s = _load_session()
    m = re.search(r"^([a-z]+\d)-", s.app_server or "")
    if m:
        relay.CIPC_HOST = f"{m.group(1)}-cipc-api.i.tplinkcloud.com"
    try:
        cam = _pick(await _cameras(s), which)[0]
        s.app_server = cam.app_server or s.app_server
        dev = s.device(cam.device_id, name=cam.name)
        Path(outdir).mkdir(parents=True, exist_ok=True)
        for day in sorted({a.strftime("%Y%m%d") for a, _ in wanted}):
            for c in await dev.search_day(day):
                cs, ce = c.start.replace(tzinfo=None), c.end.replace(tzinfo=None)
                hit = [i for i, (a, b) in enumerate(wanted) if a < ce and b > cs]
                if not hit or (int(gap) and hit[0] in taken):
                    continue
                taken.add(hit[0])
                if int(seconds):
                    from datetime import timedelta
                    from ontapo.models import Clip
                    c = Clip(c.start, min(c.end, c.start + timedelta(seconds=int(seconds))), c.video_type)
                path = Path(outdir) / f"{c.start.strftime('%Y%m%d-%H%M%S')}.ts"
                if path.exists() and path.stat().st_size:
                    continue
                t0 = time.time()
                try:
                    n = await dev.download(c, str(path))
                    print(json.dumps({"file": str(path), "bytes": n, "seconds": round(time.time() - t0, 1)}), flush=True)
                except Exception as e:
                    path.unlink(missing_ok=True)
                    print(json.dumps({"file": str(path), "error": f"{type(e).__name__}: {e}"}), flush=True)
                await asyncio.sleep(3)
        _save_session(s)
    finally:
        await s.aclose()


async def call(which, method, params_json="{}"):
    s = _load_session()
    try:
        params = json.loads(params_json)
        out({cam.name: await _on_camera(s, cam, method, params) for cam in _pick(await _cameras(s), which)})
        _save_session(s)
    finally:
        await s.aclose()


async def live(which, dest, resolution="VGA"):
    """Record CAMERA's live view over the cloud relay forever into DEST/<camera>/<YYYYMMDD>/<HHMMSS>.ts (live.py)."""
    from . import live as lv
    s = _load_session()
    m = re.search(r"^([a-z]+\d)-", s.app_server or "")
    cipc = f"{m.group(1)}-cipc-api.i.tplinkcloud.com" if m else "aps1-cipc-api.i.tplinkcloud.com"
    try:
        cam = _pick(await _cameras(s), which)[0]
        await lv.record(s, cipc, cam.device_id, cam.name, dest, resolution, load=_load_session, save=_save_session)
    finally:
        await s.aclose()


def main():
    args = sys.argv[1:]
    commands = {"login": login, "mfa": mfa, "cameras": cameras, "detection": detection, "call": call,
                "history": history, "clips": clips, "events": events, "snapshot": snapshot, "keep": keep, "download": download,
                "live": live}
    if not args or args[0] not in commands:
        sys.exit(__doc__)
    asyncio.run(commands[args[0]](*args[1:]))


if __name__ == "__main__":
    main()
