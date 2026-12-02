{ config, pkgs, ... }:

# Paperless-ngx: Dokumentenarchiv mit Texterkennung. Nativ aus nixpkgs, kein Container.
# https://paperless.<DOMAIN> (services/local-https.nix, Pi-hole -> 10.0.0.6) oder http://10.0.0.5:28981.
# Nur Heimnetz/WireGuard, bewusst NICHT ueber den VPS.
# Erste Anmeldung: Benutzer "admin", Passwort (wird beim ersten Start erzeugt):
#   sudo cat /var/lib/paperless-secrets/admin-password
# Danach in der Oberflaeche aendern, die Datei wird nur beim ersten Anlegen benutzt.
#
# Alles (Dokumente, SQLite, Suchindex) liegt auf der NVMe: HDDs bleiben im Spindown, stuendliche
# Snapshots und die naechtliche Kopie nach tank laufen ueber fast/services mit. Das ist KEIN
# Backup ausserhalb des Servers.
let
  cfg = config.nas;
  port = 28981;
  dataDir = "${cfg.servicesDir}/paperless";
  secrets = "/var/lib/paperless-secrets";
  passwordFile = "${secrets}/admin-password";
in
{
  services.paperless = {
    enable = true;
    address = "0.0.0.0";
    inherit port dataDir passwordFile;
    # null = alle Sprachen, dafuer fertig aus dem Binaer-Cache statt selbst gebaut
    tesseractLanguages = null;
    # Taeglicher Export (Dokumente + Metadaten, versionsunabhaengig wiederherstellbar), haelt Paperless
    # dafuer kurz an. modules/config-backup.nix kopiert ihn nach tank/backup/configs.
    exporter = {
      enable = true;
      onCalendar = "*-*-* 03:20:00";
    };
    settings = {
      PAPERLESS_OCR_LANGUAGE = "deu+eng";
      # Lesbare Ordner auf der Platte: Jahr/Absender/Titel
      PAPERLESS_FILENAME_FORMAT = "{{ created_year }}/{{ correspondent }}/{{ title }}";
      # Digital signierte PDFs (viele Rechnungen) sonst "DigitalSignatureError"; betrifft nur die
      # Archivkopie, das Original bleibt unveraendert
      PAPERLESS_OCR_USER_ARGS = { invalidate_digital_signatures = true; };
      # Zugriff ueber den lokalen HTTPS-Proxy. Kein PAPERLESS_URL: das wuerde die IP-Adresse aussperren
      PAPERLESS_CSRF_TRUSTED_ORIGINS = "https://paperless.${cfg.private.DOMAIN}";
      PAPERLESS_PROXY_SSL_HEADER = [ "HTTP_X_FORWARDED_PROTO" "https" ];
      # Ein Dokument gleichzeitig, reicht fuer einen Haushalt und spart RAM
      PAPERLESS_TASK_WORKERS = 1;
      PAPERLESS_WEBSERVER_WORKERS = 1;
    };
  };

  # Nur paperless darf die Dokumente lesen
  systemd.tmpfiles.settings."10-paperless".${dataDir}.d.mode = "0750";

  # Laeuft vor allen Paperless-Diensten. tmpfiles kann beim Booten vor dem Einhaengen der SSD laufen,
  # deshalb die Ordner hier (mit eingehaengter SSD) noch einmal sicherstellen. "+" = als root.
  systemd.services.paperless-secret-key.serviceConfig.ExecStartPre =
    let
      prepare = pkgs.writeShellScript "paperless-prepare" ''
        set -eu
        export PATH=${pkgs.coreutils}/bin
        install -d -m 0750 -o paperless -g paperless \
          ${dataDir} ${dataDir}/index ${dataDir}/media ${dataDir}/consume
        install -d -m 0700 -o root -g root ${secrets}
        if [ ! -s ${passwordFile} ]; then
          umask 077
          head -c 18 /dev/urandom | base64 | tr '+/' '-_' > ${passwordFile}.tmp
          mv ${passwordFile}.tmp ${passwordFile}
        fi
      '';
    in
    [ "+${prepare}" ];
  systemd.services.paperless-task-queue.serviceConfig.Nice = 10; # OCR hinter anderen Diensten

  networking.firewall.interfaces.${cfg.lanInterface}.allowedTCPPorts = [ port ];
}
