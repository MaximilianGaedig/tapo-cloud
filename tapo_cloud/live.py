"""24 h recording of a camera's live view over the TP-Link cloud relay (no LAN, no RTSP, no gateway at the cameras).

The relay closes a live session after ~120 s without a client heartbeat (close_reason "get_lack_heart_beat", measured
2026-12-19 on C520WS and TC72), so a heartbeat goes out every 15 s as the Tapo app does (Android 7295:
AbstractRelayClient.N0 every 15000 ms, libtpp2pcommon.util.a.c). When a session still ends, the next one opens at
once and is appended to the current file. Files are MPEG-TS as the camera sends it (no re-encode), one per 10 clock minutes:
  DEST/<camera>/<YYYYMMDD>/<HHMMSS>.ts
A file is switched only between sessions, so each one starts at a session's first (key)frame. One JSON line per
session on stdout: bytes, seconds, the gap before it, and why it ended.

Resolution: "VGA" is the camera's sub stream (640x360, ~0.2 Mbit/s), "HD" the main stream (2560x1440, ~2.3 Mbit/s).
The relay picks the stream from the relay request's "resolution", which ontapo's request_relay fixes at "HD"; the
request is built here with the same fields.
"""

import asyncio
import json
import time
from datetime import datetime
from pathlib import Path

from ontapo import _crypto
from ontapo._http import new_client
from ontapo.errors import RelayError, Unauthorized
from ontapo.relay import RelayParams, StreamType
from ontapo.stream import (_control_error, _control_frame, _open_relay, _read_headers, _read_part, _read_status,
                           _relay_head, _stream_refused)

SLOT_S = 600  # one file per 10 clock minutes
IDLE_S = 12.0  # no part for this long: the session is over
HEARTBEAT_S = 15.0
# The app's keep-alive part, byte for byte (client boundary, JSON, Content-Length).
_HB = '{"type": "notification", "params": {"event_type": "heartbeat"}}'
HEARTBEAT = (f"----client-stream-boundary--\r\nContent-Type: application/json\r\nContent-Length: {len(_HB)}\r\n\r\n"
             f"{_HB}\r\n").encode()


async def request_relay(session, cipc_host, device_id, track_id, resolution):
    """ontapo.relay.request_relay with the stream resolution as a parameter (ontapo sends "HD" always)."""
    body = json.dumps({
        "cloudType": 2,
        "customParams": '{"audio_config":{"encode_type":"G711ulaw","sample_rate":"16"}}',
        "dataTimeoutCount": 0, "deviceId": device_id, "deviceType": "SMART.IPCAMERA",
        "playerId": session.terminal_uuid, "preConnection": 0, "resolution": resolution, "rootCaVer": "1",
        "streamType": int(StreamType.PREVIEW), "trackId": track_id,
    }).encode()
    headers = {
        "Authorization": session.token, "X-Client-Id": session.terminal_uuid, "X-Source": "tapo-app",
        "X-Brand": "TPLINK", "X-Ca-Type": "cloud-self", "X-Request-Signature": "OnTapo",
        "Content-Type": "application/json; charset=UTF-8",
        "User-Agent": f"Tapo_APP/ontapo/{_crypto.APP_VERSION}_Android/Android 15",
    }
    async with new_client() as client:
        resp = await client.post(f"https://{cipc_host}/v2/relay/request", content=body, headers=headers)
    if resp.status_code == 401:
        raise Unauthorized("relay request unauthorized")
    data = resp.json() if resp.content else {}
    if resp.status_code != 200 or data.get("errorCode", 0) != 0:
        raise RelayError(f"relay request failed (http {resp.status_code}, code {data.get('errorCode')})")
    r = data.get("result", {})
    return RelayParams(relay_ip=r.get("relayIp", ""), relay_token=r.get("relayToken", ""),
                       relay_url=r.get("relayUrl", ""), relay_business_url=r.get("relayBusinessUrl", ""),
                       elb_cookie=r.get("elbCookie", ""), cdn_url=r.get("cdnUrl", ""))


def slot_path(dest, camera, now):
    """The file a session starting at `now` (local datetime) appends to."""
    start = now.replace(minute=now.minute - now.minute % (SLOT_S // 60), second=0, microsecond=0)
    return Path(dest) / camera / start.strftime("%Y%m%d") / f"{start.strftime('%H%M%S')}.ts"


async def session(relay, terminal_uuid, track_id, resolution, out, first=None):
    """One live session into the open file `out`; returns (bytes, why it ended). first["t"]: time of the first video."""
    reader, writer, host, req_path = await _open_relay(relay, terminal_uuid, track_id)
    written, last_json = 0, ""

    async def heartbeat():
        while True:
            await asyncio.sleep(HEARTBEAT_S)
            writer.write(HEARTBEAT)
            await writer.drain()

    beat = asyncio.create_task(heartbeat())
    try:
        writer.write(_relay_head(relay, terminal_uuid, track_id, req_path, host).encode())
        writer.write(_control_frame(
            '{"type":"request","seq":1,"params":{"preview":'
            f'{{"audio":["default"],"channels":[0],"resolutions":["{resolution}"]}}}},"method":"get"}}'))
        await writer.drain()
        status = await _read_status(reader)
        hdr = await _read_headers(reader)
        if status != 200:
            raise RelayError(f"relay preview HTTP {status} ({hdr.get('x-request-type')})")
        while True:
            try:
                ct, payload = await asyncio.wait_for(_read_part(reader), timeout=IDLE_S)
            except TimeoutError:
                return written, f"idle {IDLE_S:.0f} s; last control: {last_json[:160]}"
            except asyncio.IncompleteReadError:
                return written, f"relay closed; last control: {last_json[:160]}"
            if "video/mp2t" in ct:
                if not written and first is not None:
                    first["t"] = time.time()
                out.write(payload)
                written += len(payload)
            elif "application/json" in ct:
                last_json = payload.decode("utf-8", "replace")
                code = _control_error(payload)
                if code:
                    raise _stream_refused(code)
    finally:
        beat.cancel()
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


async def record(s, cipc_host, device_id, camera, dest, resolution="VGA", load=None, save=lambda s: None):
    """Record forever. Errors back off 5 s doubling to 5 min; a session with data resets the backoff.
    The session file is shared with the other tapo-cloud processes: on a 401 take theirs if it is newer, else refresh."""
    track_id = f"preview-{device_id}"
    backoff, ended = 5, time.time()
    while True:
        t0 = time.time()
        path = slot_path(dest, camera, datetime.now())
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            relay = await request_relay(s, cipc_host, device_id, track_id, resolution)
            with open(path, "ab") as out:
                first = {}
                n, why = await session(relay, s.terminal_uuid, track_id, resolution, out, first)
            print(json.dumps({"file": str(path), "bytes": n, "seconds": round(time.time() - t0, 1),
                              "gap_s": round(t0 - ended + first.get("t", t0) - t0, 1), "end": why},
                             ensure_ascii=False), flush=True)
            ended = time.time()
            if n:
                backoff = 5
                continue
            raise RelayError("session ended without video")
        except Unauthorized as e:
            other = load() if load else None
            try:
                if other and other.token != s.token:
                    s.token, s.refresh_token = other.token, other.refresh_token
                else:
                    await s.refresh()
                    save(s)
                print(json.dumps({"camera": camera, "token": "renewed", "after": str(e)[:100]}), flush=True)
                continue
            except Exception as e2:
                print(json.dumps({"camera": camera, "error": f"token: {type(e2).__name__}: {e2}"[:300],
                                  "retry_s": 300}), flush=True)
                await asyncio.sleep(300)
        except Exception as e:
            print(json.dumps({"camera": camera, "error": f"{type(e).__name__}: {e}"[:300], "retry_s": backoff},
                             ensure_ascii=False), flush=True)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 300)
