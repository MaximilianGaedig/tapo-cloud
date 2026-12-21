#!/usr/bin/env bash
# LAN alternative to `tapo-cloud live`: records one Tapo camera's RTSP stream 1:1 (no re-encode) into 10-minute
# Matroska segments:
#   $DEST/<camera>/<YYYYMMDD>/<HHMMSS>.mkv
# Needs the camera reachable on RTSP (same LAN, VPN or an ssh -L tunnel) and a camera account (Tapo app: camera
# settings > Advanced > Camera account) as JSON {"username","password"} in the systemd credential "account" or $ACCOUNT.
# STREAM: stream1 = main (full resolution), stream2 = sub (640x360, ~0.3 Mbit/s).
# usage: tapo-rtsp.sh DEST CAMERA HOST[:PORT] [stream1|stream2]
set -euo pipefail
dest=$1 cam=$2 host=$3 stream=${4:-stream2}
account=${ACCOUNT:-$CREDENTIALS_DIRECTORY/account}
dir=$dest/$cam
cred=$(python3 -c 'import json,sys,urllib.parse as u; a=json.load(open(sys.argv[1])); print(u.quote(a["username"],safe="")+":"+u.quote(a["password"],safe=""))' "$account")

# The segment muxer does not create directories: keep today's and tomorrow's ready.
mkdirs() { while :; do mkdir -p "$dir/$(date +%Y%m%d)" "$dir/$(date -d tomorrow +%Y%m%d)"; sleep 300; done; }
mkdirs &
trap 'kill $! 2>/dev/null' EXIT
sleep 1

# loglevel error: Tapo RTSP timestamps jitter backwards (~100 "Non-monotonic DTS" warnings a minute per camera).
# -timeout: give up on a dead stream after 10 s (systemd restarts us); clock-aligned segments, timestamps reset per file.
ffmpeg -nostdin -hide_banner -loglevel error \
  -rtsp_transport tcp -timeout 10000000 -i "rtsp://$cred@$host/$stream" \
  -map 0 -c copy \
  -f segment -segment_time 600 -segment_atclocktime 1 -reset_timestamps 1 -strftime 1 \
  "$dir/%Y%m%d/%H%M%S.mkv" 2>&1 | sed -u 's#rtsp://[^@]*@#rtsp://<redacted>@#g'
exit "${PIPESTATUS[0]}"
