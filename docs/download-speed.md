# Pulling SD recordings faster than real time: what was tried (2026-12-13, C520WS fw 1.2.7)

Baseline: ontapo playback over the cloud relay (relay streamType 1, `{"playback":{... "scale":"1/1"}}`) streams at
playback speed, so one camera's backlog takes as long as its footage. Measured on one camera, 2026-12-12 (65 s clip):

| variant | result |
|---|---|
| scale 1/1 | 65 s wall, every frame (15 fps) |
| scale 2/1 | 70 s wall, no faster |
| scale 4/1 | 129 of 812 frames (keyframes only), not 1:1 |
| scale 16/1 | 20 frames, broken |
| relay streamType 3 or 5 without subType | cloud: -1100 invalid params |
| relay streamType 3 + subType "video" (app's DOWNLOAD_VOD) | relay HTTP 500 |
| relay streamType 3 + subType "cover" (app's DOWNLOAD) + `{"download":{...,"media_type":1}}` | 200, no data |
| relay streamType 1 + `{"download":{...}}` | 200, no data |
| two sessions on one camera | second gets -71101/-71103 (busy) |

Source of the app formats: Tapo Android 7295, `CameraRelayHelper.buildHttpRequestParamV2` (relay body: channelId,
subType, streamType via `a41.a.a`), `f51.a.l` (download body: streams, download_type, channels, client_id, dev_id,
media_type, start_time, end_time, event_type, player_id, last_pts), `kd1.b` (adds `X-Data-Window-Size: 50` on download
streams). Still unknown: the media_type/download_type values the app sends for an SD video download.

Conclusion so far: real time per camera, cameras in parallel (`tapo-pull <dest> <camera>`, one process each).
