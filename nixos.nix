# NixOS module: services.tapo-cloud. One SD pull (and optionally one live recorder) per camera, plus the monitors.
# Sign in once as `user` (tapo-cloud login / mfa): the session lives in that user's ~/.local/state/tapo-cloud.
self:
{ config, lib, pkgs, ... }:
let
  cfg = config.services.tapo-cloud;
  pkg = cfg.package;
  share = "${pkg}/share/tapo-cloud";
  python = "${pkgs.python3}/bin/python3";
  ids = lib.attrNames cfg.cameras;
  home = config.users.users.${cfg.user}.home;
  env = {
    HOME = home;
    TAPO_CAMERAS = lib.concatStringsSep "," (lib.mapAttrsToList (id: name: "${id}=${name}") cfg.cameras);
    TAPO_DEST = "${cfg.backupRoot}/tapo";
    TAPO_LIVE_DIR = "${cfg.backupRoot}/tapo-live";
    TAPO_PULL_UNIT = "tapo-pull-{}.service";
    TAPO_LIVE_UNIT = "tapo-live-{}.service";
    TAPO_PULL_SCRIPT = "${share}/tapo-pull";
    TAPO_FFPROBE = "${pkgs.ffmpeg-headless}/bin/ffprobe";
    TAPO_BACKUP_ROOT = cfg.backupRoot;
  } // lib.optionalAttrs (cfg.nightPersonMinutes != { }) {
    TAPO_NIGHT_PERSON_MIN = lib.concatStringsSep "," (lib.mapAttrsToList (n: m: "${n}=${toString m}") cfg.nightPersonMinutes);
  };
  envFile = lib.optionalAttrs (cfg.environmentFile != null) { EnvironmentFile = cfg.environmentFile; };
  oneshot = name: args: timeout: {
    description = "Tapo ${name}";
    environment = env // { PATH = lib.mkForce "${pkg}/bin:/run/current-system/sw/bin"; TAPO_CLOUD = "${pkg}/bin/tapo-cloud"; };
    unitConfig.RequiresMountsFor = [ cfg.backupRoot ];
    serviceConfig = envFile // {
      Type = "oneshot";
      User = cfg.user;
      StateDirectory = "tapo-${name}";
      ExecStart = "${python} ${share}/monitor/tapo-watch.py ${args}";
      TimeoutStartSec = timeout;
    };
  };
  every = boot: period: {
    wantedBy = [ "timers.target" ];
    timerConfig = { OnBootSec = boot; OnUnitActiveSec = period; };
  };
in
{
  options.services.tapo-cloud = {
    enable = lib.mkEnableOption "Tapo SD-card backup through the TP-Link cloud";
    package = lib.mkOption {
      type = lib.types.package;
      default = self.packages.${pkgs.stdenv.hostPlatform.system}.default;
    };
    user = lib.mkOption {
      type = lib.types.str;
      description = "Existing user that ran `tapo-cloud login` and owns the backups.";
    };
    cameras = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      example = { garden = "Garden"; kitchen = "Küche"; };
      description = "Unit id (ASCII) -> camera name as `tapo-cloud cameras` lists it.";
    };
    backupRoot = lib.mkOption {
      type = lib.types.path;
      default = "/srv/tapo";
      description = "Holds tapo/ (SD clips) and tapo-live/ (24 h recording). Must exist, owned by `user`.";
    };
    live = {
      enable = lib.mkEnableOption "24 h recording of each camera's live view over the cloud relay";
      resolution = lib.mkOption {
        type = lib.types.enum [ "VGA" "HD" ];
        default = "VGA";
        description = "VGA: sub stream, ~2.2 GB/day per camera. HD: main stream, ~25 GB/day.";
      };
    };
    monitor.enable = lib.mkEnableOption "tapo-watch (settings, card, pull, live), tapo-events and tapo-gaps alerts";
    guard.enable = lib.mkEnableOption "tapo-guard: make finished clips immutable and alert when one disappears (runs as root)";
    environmentFile = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = "File with NTFY_URL, NTFY_TOKEN, NTFY_FALLBACK_TOPIC for alerts (kept out of the store).";
    };
    nightPersonMinutes = lib.mkOption {
      type = lib.types.attrsOf lib.types.number;
      default = { };
      example = { Garden = 3; };
      description = "Cameras (by name) to alarm on for a person at night, with the minimum run in minutes. Empty: all, 0.";
    };
  };

  config = lib.mkIf cfg.enable {
    systemd.services = lib.mkMerge [
      (lib.listToAttrs (map (id: lib.nameValuePair "tapo-pull-${id}" {
        description = "Pull Tapo ${cfg.cameras.${id}} SD recordings";
        wantedBy = [ "multi-user.target" ];
        wants = [ "network-online.target" ];
        after = [ "network-online.target" ];
        environment = env;
        unitConfig = { RequiresMountsFor = [ cfg.backupRoot ]; StartLimitIntervalSec = 0; };
        serviceConfig = {
          User = cfg.user;
          ExecStart = "${pkg}/bin/tapo-pull ${cfg.backupRoot}/tapo ${lib.escapeShellArg cfg.cameras.${id}}";
          Restart = "always";
          RestartSec = 60;
          Nice = 10;
        };
      }) ids))
      (lib.mkIf cfg.live.enable (lib.listToAttrs (map (id: lib.nameValuePair "tapo-live-${id}" {
        description = "Record Tapo ${cfg.cameras.${id}} live view over the cloud relay";
        wantedBy = [ "multi-user.target" ];
        wants = [ "network-online.target" ];
        after = [ "network-online.target" ];
        environment = env;
        unitConfig = { RequiresMountsFor = [ cfg.backupRoot ]; StartLimitIntervalSec = 0; };
        serviceConfig = {
          User = cfg.user;
          ExecStart = "${pkg}/bin/tapo-cloud live ${lib.escapeShellArg cfg.cameras.${id}} ${cfg.backupRoot}/tapo-live ${cfg.live.resolution}";
          Restart = "always";
          RestartSec = 30;
          Nice = 5;
        };
      }) ids)))
      (lib.mkIf cfg.monitor.enable {
        tapo-watch = oneshot "watch" "" "15min";
        tapo-pull-watch = oneshot "pull-watch" "pulls" "5min";
        tapo-events = oneshot "events" "events" "5min";
        tapo-gaps = (oneshot "gaps" "" "5min") // {
          serviceConfig = envFile // {
            Type = "oneshot";
            User = cfg.user;
            StateDirectory = "tapo-gaps";
            ExecStart = "${python} ${share}/monitor/tapo-gaps.py ${share}/monitor/tapo-watch.py";
          };
        };
      })
      (lib.mkIf cfg.guard.enable {
        tapo-guard = {
          description = "Seal Tapo recordings and report archive loss";
          wantedBy = [ "multi-user.target" ];
          environment = env;
          unitConfig = { RequiresMountsFor = [ cfg.backupRoot ]; StartLimitIntervalSec = 0; };
          serviceConfig = envFile // {
            ExecStart = "${python} ${share}/monitor/tapo-guard.py ${share}/monitor/tapo-watch.py";
            Restart = "always";
            RestartSec = 15;
            StateDirectory = "tapo-guard";
            StateDirectoryMode = "0700";
            ProtectSystem = "strict";
            ReadWritePaths = [ "${cfg.backupRoot}/tapo" "${cfg.backupRoot}/tapo-live" ];
            NoNewPrivileges = true;
            CapabilityBoundingSet = [ "CAP_DAC_READ_SEARCH" "CAP_FOWNER" "CAP_LINUX_IMMUTABLE" ];
          };
        };
      })
    ];
    systemd.timers = lib.mkIf cfg.monitor.enable {
      tapo-watch = every "10min" "15min";
      tapo-pull-watch = every "1min" "1min";
      tapo-events = every "5min" "3min";
      tapo-gaps = every "1min" "10s";
    };
  };
}
