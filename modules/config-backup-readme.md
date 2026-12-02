# Externes Backup: was muss mit?

Diese Datei schreibt der Dienst `config-backup` (modules/config-backup.nix) jede Nacht neu.
Änderungen deshalb dort machen, nicht hier. Größen: Stand 01.12.2026.

## Vorher

- **Nur auf ein verschlüsseltes Ziel kopieren** (z. B. LUKS). In `configs/` stehen Schlüssel und Tokens
  im Klartext, in `configs/paperless-export/` liegen private Dokumente.
- Ziel am besten mit ext4, xfs oder ZFS formatieren. exFAT/NTFS verlieren Besitzer und Rechte.
- Alles mit `sudo` kopieren, sonst fehlen Dateien.
- Prüfen, ob der letzte Lauf geklappt hat: `systemctl status config-backup` und das Datum der Archive.

## Das Wichtigste (muss mit)

| Was | Pfad | Größe |
|---|---|---|
| Configs, Datenbanken, Paperless | `/mnt/tank/backup/configs/` | mind. 7 GB |
| vmdocker: alle Container-Daten | `/mnt/tank/backup/vmdocker/` | 2,3 GB |
| Immich: Fotos und Videos | `/mnt/tank/immich/` | 6,3 GB |
| Persönliche Dateien (lmlzr und dbglas) | `/mnt/tank/share/` | 171 GB |
| Dienste komplett, inkl. Gameserver (`pterodactyl-wings`) | neuester Snapshot von `/mnt/fast/services/` | 82 GB |

`tank/backup/services` (Kopie der Dienste) ist nicht eingehängt und taucht beim Kopieren von Dateien
**nicht** auf. Deshalb die Dienste aus dem Snapshot nehmen (siehe Befehle).

## Wenn Platz ist (schwer oder mühsam wiederzubeschaffen)

| Was | Pfad | Größe |
|---|---|---|
| Hörbücher | `/mnt/tank/media/Audiobooks/`, `Audiobooks-Extras/` | 140 GB (ohne Extras) |
| Manga | `/mnt/tank/media/Manga/` | 169 GB |
| Comics | `/mnt/tank/media/Comics/` | 48 GB |
| Musik | `/mnt/tank/media/Music/` | 24 GB |
| Bücher | `/mnt/tank/media/Books/` | 2 GB |
| Spiele/ROMs | `/mnt/tank/media/Roms/` | 506 GB |
| ISOs | `/mnt/tank/media/ISOs/` | 34 GB |

## Nicht nötig

Filme und Serien (`Movies`, `TV`, wiederbeschaffbar; `tank/media` gesamt 7,8 TB), `downloads`, `Transcode`,
`/mnt/tank/lancache`, `/mnt/fast/incomplete`.

## Von Hand sichern (macht kein Job)

- [ ] **OPNsense:** System > Konfiguration > Sicherungen, `config.xml` herunterladen
- [ ] **Home Assistant:** Verschlüsselungsschlüssel der Backups (Einstellungen > Backups).
      Ohne ihn sind die HA-Backups wertlos. Getrennt aufbewahren.
- [ ] **VPS**, nur für root lesbar: `/etc/wireguard`, `/etc/letsencrypt`, `/etc/ufw`, `/etc/eturnal.yml`,
      `/etc/turn_server_pkey.pem`
      auf dem VPS: `sudo tar -C / -czf /root/vps-root.tgz etc root --exclude=root/vps-root.tgz`
- [ ] **vmdocker**, nur für root lesbar: `/root` (u. a. der SSH-Schlüssel für das Backup) und Teile von `/etc`
- [ ] **PostgreSQL-Datenbank von LiteLLM:** nur über den Dienste-Snapshot gesichert
- [ ] Passwort des verschlüsselten Ziels und die 2FA-Wiederherstellungscodes, **nicht** auf derselben Platte

## Befehle (Ziel: /mnt/extern)

Zuerst prüfen, dass die externe Platte wirklich eingehängt ist. `--delete` entfernt im Ziel, was
hier nicht mehr da ist.

```bash
Z=/mnt/extern
mountpoint "$Z" || echo "NICHT EINGEHÄNGT - abbrechen!"

sudo rsync -aHAX --delete /mnt/tank/backup/configs/  "$Z/configs/"
sudo rsync -aHAX --delete /mnt/tank/backup/vmdocker/ "$Z/vmdocker/"
sudo rsync -aHAX --delete /mnt/tank/immich/          "$Z/immich/"
sudo rsync -aHAX --delete /mnt/tank/share/           "$Z/share/"

# Dienste aus dem neuesten Tages-Snapshot (Datenbanken in sich stimmig, anders als im Betrieb)
S=$(ls -d /mnt/fast/services/.zfs/snapshot/autosnap_*_daily | sort | tail -1)
[ -n "$S" ] && sudo rsync -aHAX --delete "$S/" "$Z/services/"

# optional
for d in Audiobooks Audiobooks-Extras Manga Comics Music Books; do
  sudo rsync -aHAX --delete "/mnt/tank/media/$d/" "$Z/media/$d/"
done

sync
cp /mnt/tank/backup/README.md "$Z/"
```

In `vmdocker/` stehen Besitzer und Rechte in erweiterten Attributen (rsync `--fake-super`). `-X` muss
deshalb mit, sonst stimmen nach dem Zurückspielen die Rechte nicht.

## Was steckt in configs/?

`<system>-<datum>.tar.zst`, je System die letzten 14 Stände.

| Archiv | Inhalt |
|---|---|
| `neotokyo` | Nix-Repo, private Werte, Schlüssel, FreshRSS, Game Loader, Samba |
| `neotokyo-dienste` | Config-Dateien, neueste eigene Backups (Sonarr, Radarr, Lidarr, Prowlarr, Bookshelf, Tdarr) |
| `neotokyo-apps` | Jellyfin, Audiobookshelf, Komga, Seerr, Kapowarr, Mylar3, ErsatzTV, RomM, Immich-Datenbank |
| `vmdocker` | `/etc`, Compose-Dateien, Home mit Homepage-Keys |
| `vmdocker-apps` | Mealie, NutriTrace, neuestes Home-Assistant-Backup |
| `proxmox` | `/etc` mit VM-Definitionen, Skripte, `/root` (nicht die VM-Platten) |
| `vps` | `/etc` (ohne root-Dateien), Home |
| `paperless-export/` | Ordner: alle Dokumente und Metadaten, nur aktueller Stand |

## Zurückspielen

```bash
zstd -dc neotokyo-apps-DATUM.tar.zst | tar -tf -           # Inhalt ansehen
mkdir test && zstd -dc neotokyo-apps-DATUM.tar.zst | tar -C test -xf -   # auspacken
```

- **Jellyfin:** ZIP nach `/config/data/data/backups/` legen, dann Dashboard > Backups. Gleiche Version nötig.
- **SQLite (Audiobookshelf, Komga, Seerr, Kapowarr, Mylar3, ErsatzTV):** Dienst stoppen, Datei ersetzen,
  alte `-wal`/`-shm` daneben löschen, Besitzer setzen, Dienst starten.
- **RomM:** `romm.sql` in die MariaDB im Container `romm-db` einspielen.
- **Immich:** Datenbank-Dump und `/mnt/tank/immich` müssen zusammenpassen (gleiches Datum).
- **Paperless:** `paperless-manage document_importer ORDNER` in eine leere Installation.
- **Home Assistant:** Backup hochladen, Schlüssel eingeben.
- **Sonarr usw.:** System > Backup > Restore.

Eine Wiederherstellung wurde noch nicht geprobt.
