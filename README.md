# tapo-cloud

Back up Tapo camera recordings through the TP-Link cloud: no port forwarding, no RTSP, no box next to the cameras.
Built on [ontapo](https://github.com/noriellecruz/ontapo) (MIT), which does the cloud protocol.

What is in here:

| piece | what it does |
|---|---|
| `tapo-pull DEST CAMERA` | copies every SD-card recording of one camera to `DEST/<camera>/<YYYYMMDD>/<start>.ts`, oldest first, 1:1 (the camera's own MPEG-TS, no re-encode), and keeps following the card. Loop-recording cards overwrite their oldest footage, so this is how motion clips outlive the card. |
| `tapo-cloud live CAMERA DEST [VGA\|HD]` | 24/7 recording of the live view over the cloud relay, one file per 10 minutes. |
| `tapo-cloud cameras\|detection\|history\|download\|events\|call ...` | read settings, list days with footage, download one day, list detections, call any device method. `tapo-cloud` alone prints the list. |
| `monitor/tapo-watch.py` | every 15 min: camera offline, a setting changed against the approved baseline (detection areas included), card not loop-recording, pull about to be overtaken by the card's overwriting, live recording stopped. Alerts to ntfy when the set of problems changes. |
| `monitor/tapo-watch.py pulls` | every minute: an SD pull made no progress for 30 min, with the cause. |
| `monitor/tapo-watch.py events` | every 3 min: detection without a break for 20+ min, or a person at night (23-05). One alarm each. |
| `monitor/tapo-gaps.py` | a clip still not fetched 2 h after it was recorded, with the estimated time the card overwrites it. |
| `monitor/tapo-guard.py` | optional, root: makes finished clips immutable (`chattr +i`) and alerts when any file in the archive disappears, also for losses while it was not running. |
| `contrib/tapo-rtsp.sh` | LAN alternative to `live`: records a camera's RTSP stream with ffmpeg (needs the camera reachable and a camera account). |

Tested on C520WS (fw 1.2.7) and TC72, EU region, running 24/7 since 2026-12.

## Limits worth knowing

- The cloud plays SD footage at 1x speed (faster scales drop frames, see `docs/download-speed.md`), so a camera's
  backlog takes as long as its footage. A camera allows one playback session: one `tapo-pull` per camera, and nothing
  else playing back that card at the same time (the Tapo app's playback counts).
- Setting changes (`set*` methods) are rejected over the cloud for these models; reads work. That is why
  `tapo-watch` alerts on changed settings instead of putting them back.
- `live`: a recorder running across midnight may keep writing into the previous day's file until its session
  reconnects. Not fixed yet.

## Sign in (once)

The password is only read from the environment and never stored; the session (token + refresh token) goes to
`~/.local/state/tapo-cloud/session.json` (0600) and refreshes itself. Sign in as the user the services run as.

```sh
TAPO_USER=you@example.com TAPO_PASS='...' tapo-cloud login
# {"status": "mfa_required"}: TP-Link mailed a 6-digit code
tapo-cloud mfa 123456
tapo-cloud cameras        # the names below are these
```

(`tapo-cloud mfa` without a code tries to read it from a local Thunderbird over Marionette; ignore that.)

## Install: NixOS

```nix
# flake inputs: tapo-cloud.url = "github:<owner>/tapo-cloud";
imports = [ inputs.tapo-cloud.nixosModules.default ];
services.tapo-cloud = {
  enable = true;
  user = "you";                                  # signed in as above
  cameras = { garden = "Garden"; kitchen = "Küche"; }; # unit id -> camera name
  backupRoot = "/srv/tapo";                      # create it, owned by `user`
  live.enable = true;                            # 24 h VGA recording, ~2.2 GB/day per camera
  monitor.enable = true;
  guard.enable = true;
  environmentFile = "/run/secrets/tapo.env";     # NTFY_URL=..., see systemd/env.example
  nightPersonMinutes = { Garden = 3; }; # leave indoor cameras (Küche) out
};
```

Units: `tapo-pull-<id>`, `tapo-live-<id>`, `tapo-watch`, `tapo-pull-watch`, `tapo-events`, `tapo-gaps` (+ timers),
`tapo-guard`.

## Install: any Linux with systemd (user units)

```sh
git clone <this repo> ~/tapo-cloud && cd ~/tapo-cloud
python3 -m venv .venv && .venv/bin/pip install .      # needs ffmpeg (ffprobe) on the system
.venv/bin/tapo-cloud login                            # with TAPO_USER/TAPO_PASS, then mfa, as above
mkdir -p ~/.config/tapo-cloud ~/.config/systemd/user ~/backup
cp systemd/env.example ~/.config/tapo-cloud/env && chmod 600 ~/.config/tapo-cloud/env   # edit it
cp systemd/*.service systemd/*.timer ~/.config/systemd/user/
systemctl --user daemon-reload
for cam in Front Garden; do systemctl --user enable --now "tapo-pull@$(systemd-escape "$cam").service"; done
systemctl --user enable --now tapo-watch.timer tapo-pull-watch.timer tapo-events.timer tapo-gaps.timer
loginctl enable-linger "$USER"                        # keep running when logged out
```

The units expect the checkout at `~/tapo-cloud` and write to `~/backup/tapo` (and `~/backup/tapo-live` for the
optional `tapo-live@`). `tapo-guard` needs root (`CAP_LINUX_IMMUTABLE`); run it as a system unit, see `nixos.nix` for
the hardening it ran with.

## Configuration of the monitors

Environment (the env file above, or the NixOS options):

| variable | meaning |
|---|---|
| `TAPO_CAMERAS` | `Front,Garden`, or `id=Name` pairs when units are named by id |
| `NTFY_URL`, `NTFY_TOKEN` | ntfy topic URL (e.g. `https://ntfy.sh/<long random topic>`), optional bearer token |
| `NTFY_FALLBACK_TOPIC` | optional second topic on ntfy.sh |
| `TAPO_NIGHT_PERSON_MIN` | `Front=3,Garden=0`: cameras to alarm on for a person at night and the minimum run in minutes |
| `TAPO_DEST`, `TAPO_LIVE_DIR`, `TAPO_BACKUP_ROOT` | default `~/backup/tapo`, `~/backup/tapo-live`, `~/backup` |
| `TAPO_PULL_UNIT`, `TAPO_LIVE_UNIT`, `TAPO_SYSTEMCTL` | unit name patterns and `systemctl --user` for user units |
| `BASELINE` | approved settings, default in the state dir; delete it to approve the current settings |

Without any `NTFY_*` the monitors only print to the journal.

## How the archive stays correct

Downloads are staged outside `DEST` and published only after ffprobe confirms the stream length matches the card's
entry; existing files are never overwritten (a damaged one gets a sibling in `recovered/`). Per-camera retry queues
live in `DEST/../.tapo-queue/<camera>.sqlite`, and a daily sweep re-reads whole card days because the camera's date
index can omit a day.

## Development

```sh
nix develop -c python3 -m unittest discover -s tests   # or: .venv/bin/python -m unittest discover -s tests
```

SD clips are the camera's own files (main stream bitrate x recorded time). A 24/7 `live` recording: VGA ~0.2 Mbit/s
= ~2.2 GB/day per camera, HD ~2.3 Mbit/s = ~25 GB/day.
