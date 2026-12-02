{ config, pkgs, ... }:

# Game Loader: Weboberflaeche fuer itch-dl (itch.io) und lgogdownloader (GOG).
# http://10.0.0.5:8102 (nur Heimnetz), Benutzer "games", Passwort:
#   sudo cat /var/lib/game-loader/password
# itch.io-API-Key und GOG-Anmeldung werden auf der Seite eingetragen und liegen nur in
# /var/lib/game-loader, nicht im Repo. Geladen wird nach downloads/game-loader, erst fertige und
# gepruefte Spiele kommen nach Roms/win bzw. Roms/linux (RomM findet sie dort selbst).
# Ersetzte aeltere Dateien liegen unter downloads/game-loader/ersetzt.
let
  cfg = config.nas;
  port = 8102;
  roms = "${cfg.mediaDir}/Roms";
  stage = "${cfg.mediaDir}/downloads/game-loader"; # gleiches Dataset wie Roms -> Verschieben ohne Kopie
in
{
  users.users.game-loader = {
    isSystemUser = true;
    group = "media";
  };

  # Plattform-Ordner muessen fuer die Gruppe media schreibbar sein (Roms selbst ist es nicht)
  systemd.tmpfiles.rules = [
    "d ${roms}/win 2775 lmlzr media -"
    "d ${roms}/linux 2775 lmlzr media -"
    "d ${stage} 2775 game-loader media -"
  ];

  systemd.services.game-loader = {
    description = "Game Loader (itch.io und GOG)";
    wantedBy = [ "multi-user.target" ];
    after = [ "network-online.target" "systemd-tmpfiles-setup.service" ];
    wants = [ "network-online.target" ];
    unitConfig.RequiresMountsFor = [ cfg.mediaDir ];
    environment.SSL_CERT_FILE = "/etc/ssl/certs/ca-certificates.crt";
    serviceConfig = {
      ExecStart = "${pkgs.python3}/bin/python3 -I ${./game-loader.py} ${pkgs.itch-dl}/bin/itch-dl ${pkgs.lgogdownloader}/bin/lgogdownloader ${toString port} /var/lib/game-loader ${stage} ${roms}";
      User = "game-loader";
      Group = "media";
      StateDirectory = "game-loader";
      StateDirectoryMode = "0700";
      UMask = "0002";
      Restart = "on-failure";
      Nice = 10;
      NoNewPrivileges = true;
      ProtectSystem = "strict";
      # Ein gemeinsamer Mount: getrennte ReadWritePaths waeren eigene Mounts, rename() dazwischen
      # schluege mit EXDEV fehl. Die uebrigen Mediathek-Ordner dafuer wieder nur lesbar.
      ReadWritePaths = [ cfg.mediaDir ];
      ReadOnlyPaths = map (d: "-${cfg.mediaDir}/${d}") [
        "Audiobooks" "Audiobooks-Extras" "Books" "Comics" "Comics-Downloads" "Comics-Mylar" "ISOs"
        "Manga" "Manga-Downloads" "Movies" "Music" "Transcode" "TV" "Werbung"
      ];
      ProtectHome = true;
      PrivateTmp = true;
      PrivateDevices = true;
      ProtectKernelTunables = true;
      ProtectKernelModules = true;
      ProtectControlGroups = true;
      RestrictAddressFamilies = [ "AF_INET" "AF_INET6" "AF_UNIX" ];
      RestrictSUIDSGID = true;
      RestrictNamespaces = true;
      LockPersonality = true;
      CapabilityBoundingSet = "";
    };
  };

  networking.firewall.interfaces.${cfg.lanInterface}.allowedTCPPorts = [ port ];
}
