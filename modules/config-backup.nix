{ config, lib, pkgs, ... }:

# Konfigurationen aller Systeme als Archive fuer ein externes Backup:
#   /mnt/tank/backup/configs/<system>-<datum>.tar.zst   (die letzten 14 je System)
# Enthaelt ZUGANGSDATEN im Klartext (Schluessel, Tokens): nur lmlzr darf lesen, extern nur
# verschluesselt ablegen. Ausserdem Datenbanken der Programme (*-apps) und der
# Paperless-Export (paperless-export/). Keine Medien und Fotos. Von Hand: sudo systemctl start config-backup
#
# Entfernte Systeme werden nur gelesen (ssh + tar). vmdocker und VPS ohne root: was dort nur root
# lesen darf (z. B. /etc/wireguard, /etc/letsencrypt auf dem VPS), fehlt in den Archiven.
# OPNsense ist nicht dabei (kein Zugang): config.xml dort selbst herunterladen.
let
  cfg = config.nas;
  keep = 14;
  home = "/home/lmlzr";
  dest = "${cfg.root}/backup/configs";
  jellyfinBackups = "/config/data/data/backups"; # services/jellyfin.nix
  ssh = "ssh -i ${home}/.ssh/id_ed25519 -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=15 -o StrictHostKeyChecking=yes -o UserKnownHostsFile=${home}/.ssh/known_hosts";
in
{
  systemd.services.config-backup = {
    description = "Konfigurationen aller Systeme nach ${dest}";
    wants = [ "network-online.target" ];
    after = [ "network-online.target" ];
    unitConfig = {
      RequiresMountsFor = [ cfg.root cfg.servicesDir "${cfg.root}/immich" "${cfg.root}/backup/vmdocker" ];
      ConditionPathIsMountPoint = cfg.root; # nie auf die Systemplatte schreiben
    };
    onFailure = lib.optional (config.systemd.services ? "notify-mail@") "notify-mail@%n.service";
    path = with pkgs; [ coreutils findutils gnutar zstd openssh gnugrep gnused sqlite curl rsync config.virtualisation.docker.package ];
    serviceConfig = {
      Type = "oneshot";
      UMask = "0077";
      PrivateTmp = true;
      Nice = 15;
      IOSchedulingClass = "idle";
      TimeoutStartSec = "30min";
    };
    script = ''
      set +e -uo pipefail # Fehler je System einzeln melden, die uebrigen trotzdem sichern
      dest=${dest}
      day=$(date +%F)
      fehler=0
      melden() { echo "FEHLER: $1" >&2; fehler=1; }
      install -d -m 0700 -o lmlzr -g users "$dest"
      install -m 0644 ${./config-backup-readme.md} "$dest/../README.md" || melden README

      # Erst nach vollstaendigem, lesbarem Archiv umbenennen; nur dann alte Staende loeschen.
      # Archiv kommt unkomprimiert auf stdin, $1 = System.
      ablegen() {
        local name=$1 tmp="$dest/.$1.tmp"
        if zstd -q -f -10 -o "$tmp" && zstd -dcq "$tmp" | tar -tf - >/dev/null; then
          chown lmlzr:users "$tmp"
          mv "$tmp" "$dest/$name-$day.tar.zst"
          find "$dest" -maxdepth 1 -type f -name "$name-????-??-??.tar.zst" | sort | head -n -${toString keep} | xargs -r -d '\n' rm --
          echo "$name: $(du -h "$dest/$name-$day.tar.zst" | cut -f1)"
        else
          rm -f "$tmp"; return 1
        fi
      }

      # --- neotokyo: Repo mit uncommitteter Arbeit, private Werte, Schluessel, kleine Dienst-Daten
      work=$(mktemp -d)
      mkdir -p "$work/sqlite"
      while IFS= read -r db; do # laufende SQLite-Datenbanken sauber kopieren
        out="$work/sqlite/$(echo "''${db#/}" | tr / _)"
        sqlite3 "file:$db?mode=ro" ".timeout 10000" ".backup '$out'" || melden "SQLite $db"
      done < <(find /var/lib/freshrss /var/lib/trakt-rss -xdev -type f \( -name '*.sqlite' -o -name '*.db' \) 2>/dev/null)
      # Nur vorhandene Pfade, tar bricht sonst ab
      pfade=()
      for p in ${home}/Nixos-Server ${home}/.config ${home}/.ssh ${home}/.gitconfig ${home}/.arr-keys.env \
               ${home}/smtp-keys.env ${home}/app-key ${home}/bin ${home}/raucherpause ${home}/pihole-lancache.md \
               ${home}/lancache-prefill-fix/build.sh ${home}/.claude/settings.json \
               ${home}/.claude/projects/-home-lmlzr/memory \
               /etc/secrets /etc/ssh /etc/nixos /var/lib/secrets /var/lib/acme-secrets /var/lib/acme \
               /var/lib/paperless-secrets /var/lib/samba/private /var/lib/nixos /var/lib/btc-lottery \
               /var/lib/game-loader /var/lib/trakt-rss /var/lib/freshrss /var/lib/freshrss-admin-passwort \
               /var/lib/check_mk_agent /var/lib/steam-prefill /var/lib/NetworkManager/system-connections; do
        [ -e "$p" ] && pfade+=("''${p#/}")
      done
      for p in ${home}/lancache-prefill-fix/*.patch ${home}/lancache-prefill-fix/*.py; do
        [ -e "$p" ] && pfade+=("''${p#/}")
      done
      tar -C / --exclude='*.sqlite-wal' --exclude='*.sqlite-shm' --exclude='${lib.removePrefix "/" home}/.config/chromium' \
          --warning=no-file-changed -cf - "''${pfade[@]}" -C "$work" sqlite \
        | ablegen neotokyo
      # tar 1 = Datei aenderte sich beim Lesen, unkritisch
      st=("''${PIPESTATUS[@]}"); [ "''${st[0]}" -le 1 ] && [ "''${st[1]}" -eq 0 ] || melden neotokyo

      # --- Dienste auf neotokyo: Konfigurationsdateien und die eigenen Backups der Programme,
      # ohne Datenbanken, Caches und Dokumente
      ( cd ${cfg.servicesDir} && {
          find . -xdev \( -name incomplete -o -name volumes -o -name venv -o -name node_modules -o -iname '*cache*' -not -name 'lancache-manager' \
                 -o -iname logs -o -name log -o -iname metadata -o -path ./paperless/media -o -path ./paperless/consume \
                 -o -path ./immich-thumbs -o -path ./mysql -o -path ./alt-truenas -o -path ./lancache-dashboard \
                 -o -iname backups \) -prune -o -type f -size -2M \
               \( -name '*.xml' -o -name '*.conf' -o -name '*.json' -o -name '*.yml' -o -name '*.yaml' -o -name '*.ini' \
                  -o -name '*.env' -o -name '.env' -o -name '*.toml' -o -name '*.cfg' -o -name '*.properties' \) -print0
          for d in sonarr radarr lidarr prowlarr bookshelf tdarr jellyfin audiobookshelf; do # neuestes eigenes Backup je Programm
            [ -d "$d" ] && find "$d" -xdev -type f -ipath '*/backups/*' \( -name '*.zip' -o -name '*.audiobookshelf' \) -printf '%T@ ./%p\n' \
              | sort -n | tail -1 | cut -d' ' -f2- | tr '\n' '\0'
          done
        } > "$work/liste" ) || melden "Dateiliste Dienste"
      tar -C ${cfg.servicesDir} --null --no-recursion -T "$work/liste" --warning=no-file-changed --ignore-failed-read -cf - \
        | ablegen neotokyo-dienste
      st=("''${PIPESTATUS[@]}"); [ "''${st[0]}" -le 1 ] && [ "''${st[1]}" -eq 0 ] || melden neotokyo-dienste
      rm -rf "$work"

      # --- Programme auf neotokyo: eigene Backups bzw. sauber kopierte Datenbanken (Benutzer,
      # Wiedergabestaende, Lesefortschritt ...)
      work=$(mktemp -d)
      db() { # ordner quelle: konsistente Kopie einer laufenden SQLite-Datenbank
        [ -f "$2" ] || { melden "$1: $2 fehlt"; return; }
        mkdir -p "$work/$1"
        sqlite3 "file:$2?mode=ro" ".timeout 30000" ".backup '$work/$1/$(basename "$2")'" || melden "SQLite $2"
      }
      # Jellyfin: eigene Backup-Funktion (Datenbank mit Benutzern und Wiedergabestaenden, Configs; ohne Bilder und Untertitel).
      # Zum Zurueckspielen nach ${jellyfinBackups} legen, dann Dashboard > Backups.
      mkdir -p "$work/jellyfin"
      antwort=$(sed -n 's/^JELLYFIN_KEY=["'\''']*\([^"'\''']*\).*/header = "X-Emby-Token: \1"/p' ${home}/.arr-keys.env \
        | curl -sS -f -K - --max-time 900 -X POST -H 'Content-Type: application/json' \
            -d '{"Metadata":false,"Trickplay":false,"Subtitles":false,"Database":true}' http://127.0.0.1:8096/Backup/Create)
      zip=$(grep -oE '${jellyfinBackups}/jellyfin-backup-[0-9]+\.zip' <<<"$antwort" | head -1)
      if [ -n "$zip" ] && cp "$zip" "$work/jellyfin/"; then
        rm -- "$zip" # nur das eben erzeugte, liegt jetzt im Archiv
      else
        melden "Jellyfin-Backup"
      fi
      db audiobookshelf ${cfg.servicesDir}/audiobookshelf/config/absdatabase.sqlite
      for d in items authors; do
        [ -d ${cfg.servicesDir}/audiobookshelf/metadata/$d ] && cp -r ${cfg.servicesDir}/audiobookshelf/metadata/$d "$work/audiobookshelf/"
      done
      db komga ${cfg.servicesDir}/komga/database.sqlite
      db komga ${cfg.servicesDir}/komga/tasks.sqlite
      db seerr ${cfg.servicesDir}/seerr/db/db.sqlite3
      cp ${cfg.servicesDir}/seerr/settings.json "$work/seerr/" || melden "Seerr"
      db kapowarr ${cfg.servicesDir}/kapowarr/db/Kapowarr.db
      db mylar3 ${cfg.servicesDir}/mylar3/mylar.db
      db ersatztv ${cfg.servicesDir}/ersatztv/config/ersatztv.sqlite3
      # RomM: MariaDB-Dump (Passwort bleibt im Container) und hochgeladene Dateien
      mkdir -p "$work/romm"
      docker exec romm-db sh -c 'MYSQL_PWD="$MARIADB_PASSWORD" exec mariadb-dump --single-transaction -u "$MARIADB_USER" "$MARIADB_DATABASE"' > "$work/romm/romm.sql" \
        && tail -c 200 "$work/romm/romm.sql" | grep -q 'Dump completed' || melden "RomM-Datenbank"
      cp -r ${cfg.servicesDir}/romm/assets "$work/romm/" || melden "RomM assets"
      # Immich: neuester Datenbank-Dump (macht Immich selbst um 02:00), Fotos liegen in tank/immich
      mkdir -p "$work/immich"
      dump=$(find ${cfg.root}/immich/backups -maxdepth 1 -type f -name '*.sql.gz' -mtime -3 -printf '%T@ %p\n' 2>/dev/null | sort -n | tail -1 | cut -d' ' -f2-)
      [ -n "$dump" ] && cp "$dump" "$work/immich/" || melden "kein Immich-Dump der letzten 3 Tage"
      tar -C "$work" -cf - . | ablegen neotokyo-apps
      st=("''${PIPESTATUS[@]}"); [ "''${st[0]}" -eq 0 ] && [ "''${st[1]}" -eq 0 ] || melden neotokyo-apps
      rm -rf "$work"

      # --- Paperless: Export aus services/paperless.nix (03:20), nur der aktuelle Stand
      ex=${config.services.paperless.exporter.directory}
      if [ -n "$(find "$ex/manifest.json" -mmin -2880 2>/dev/null)" ]; then
        rsync -rt --delete --chown=lmlzr:users --chmod=D0700,F0600 "$ex/" "$dest/paperless-export/" || melden "Paperless-Export kopieren"
      else
        melden "kein Paperless-Export der letzten 2 Tage"
      fi

      # --- Programme auf vmdocker: aus der naechtlichen Kopie (04:00, Container waren angehalten)
      vm=${cfg.root}/backup/vmdocker/docker/data
      ha=$(find "$vm/homeassistant/config/backups" -maxdepth 1 -type f -name 'Automatic_backup_*.tar' -printf '%T@ %f\n' 2>/dev/null | sort -n | tail -1 | cut -d' ' -f2-)
      if [ -n "$ha" ]; then
        tar -C "$vm" -cf - mealie/data nutritrace "homeassistant/config/backups/$ha" | ablegen vmdocker-apps
        st=("''${PIPESTATUS[@]}"); [ "''${st[0]}" -le 1 ] && [ "''${st[1]}" -eq 0 ] || melden vmdocker-apps
      else
        melden "kein Home-Assistant-Backup in der vmdocker-Kopie"
      fi

      # --- andere Systeme, nur lesend
      holen() { # name ziel befehl
        ${ssh} "$2" "$3" </dev/null | ablegen "$1"
        local st=("''${PIPESTATUS[@]}"); [ "''${st[0]}" -eq 0 ] && [ "''${st[1]}" -eq 0 ] || melden "$1"
      }
      holen proxmox root@10.0.0.2 "tar -C / --exclude='*.deb' --exclude=root/.cache --warning=no-file-changed -cf - etc usr/local/sbin root var/spool/cron/crontabs"
      holen vmdocker lmlzr@10.0.0.3 "tar -C / --ignore-failed-read --warning=no-failed-read --warning=no-file-changed --exclude=home/lmlzr/.cache -cf - etc usr/local/sbin docker/compose home/lmlzr"
      holen vps lmlzr@10.10.0.1 "tar -C / --ignore-failed-read --warning=no-failed-read --warning=no-file-changed --exclude=home/lmlzr/.cache -cf - etc home/lmlzr"

      exit $fehler
    '';
  };

  # Nach der vmdocker-Kopie (04:00), die HDDs sind dann ohnehin wach
  systemd.timers.config-backup = {
    wantedBy = [ "timers.target" ];
    timerConfig = { OnCalendar = "*-*-* 04:15:00"; Persistent = true; };
  };
}
