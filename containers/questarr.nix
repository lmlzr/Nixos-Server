{ config, lib, pkgs, ... }:

# Questarr: Wunschliste, Suche und Verwaltung fuer PC-Spiele im Stil der *arr-Programme.
# https://github.com/Doezer/Questarr  ->  http://10.0.0.5:5000 (nur im Heimnetz)
# Kein Paket/Modul in nixpkgs, deshalb als Container.
#
# Host-Netz: erreicht Prowlarr (127.0.0.1:9696), RomM (127.0.0.1:8089) und qBittorrent/SABnzbd im
# VPN-Namespace (192.168.15.1) wie Sonarr/Radarr.
# Erster Aufruf legt den Admin an, also direkt nach dem ersten Start einrichten. Alle Zugaenge
# (IGDB, Prowlarr, qBittorrent, RomM) werden in der Oberflaeche eingetragen.
# RomM: Settings -> Import, Bibliothek /roms, "RomM platform folders" an, Transfer "Hardlink".
let
  port = 5000;
  dataDir = "${config.nas.servicesDir}/questarr";
  roms = "${config.nas.mediaDir}/Roms";
  downloads = "${config.nas.mediaDir}/downloads"; # qBittorrent DefaultSavePath, gleicher Pfad
  uid = toString config.users.users.lmlzr.uid;
  gid = "989"; # Gruppe media
in
{
  virtualisation.oci-containers = {
    backend = "docker";

    containers.questarr = {
      image = "ghcr.io/doezer/questarr:v1.6.0";
      volumes = [
        "${dataDir}:/app/data"
        "${roms}:/roms" # RomM "Structure A": <Plattform>/<Spiel>, PC-Spiele in win/
        "${downloads}:${downloads}"
      ];
      environment = {
        PUID = uid;
        PGID = gid;
        TZ = config.time.timeZone;
        PORT = toString port;
        SQLITE_DB_PATH = "/app/data/sqlite.db";
        # Releases nur lokal einordnen, keine Cloud; Unklares nie automatisch laden
        CLASSIFICATION_MODE = "local";
        CLASSIFICATION_HOLD_UNKNOWN = "true";
      };
      extraOptions = [ "--network=host" ];
      autoStart = true;
    };
  };

  systemd.services.docker-questarr = {
    unitConfig.RequiresMountsFor = [ config.nas.servicesDir config.nas.mediaDir ];
    preStart = ''
      install -d -m 0750 -o ${uid} -g ${gid} ${dataDir}
    '';
  };

  networking.firewall.interfaces.${config.nas.lanInterface}.allowedTCPPorts = [ port ];
}
