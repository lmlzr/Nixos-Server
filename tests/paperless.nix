# VM-Test: Paperless startet mit leerem Datenordner, Anmeldung, OCR-Import auf Deutsch.
# Ausfuehren: nix build .#checks.x86_64-linux.paperless -L
{ pkgs }:
pkgs.testers.runNixOSTest {
  name = "paperless";
  nodes.server = { lib, pkgs, ... }: {
    options.nas.private = lib.mkOption { type = lib.types.attrsOf lib.types.str; default = { DOMAIN = "example.com"; }; };
    imports = [ ../modules/storage-paths.nix ../services/paperless.nix ];
    config = {
      nas.fastPool = null;
      nas.lanInterface = "eth1";
      time.timeZone = "Europe/Berlin";
      virtualisation.memorySize = 4096;
      virtualisation.cores = 4;
      virtualisation.diskSize = 4096;
      environment.systemPackages = [ pkgs.imagemagick pkgs.jq pkgs.curl ];
    };
  };
  nodes.client = { pkgs, ... }: { environment.systemPackages = [ pkgs.curl ]; };
  testScript = ''
    start_all()
    server.wait_for_unit("paperless-web.service", timeout=300)
    server.wait_for_open_port(28981)
    server.succeed("test \"$(stat -c %a /var/lib/paperless-secrets)\" = 700")
    server.succeed("test \"$(stat -c '%a %U' /mnt/tank/services/paperless)\" = '750 paperless'")
    server.wait_until_succeeds("curl -sf -o /dev/null http://127.0.0.1:28981/accounts/login/", timeout=120)
    client.wait_until_succeeds("curl -sf -o /dev/null http://server:28981/accounts/login/", timeout=60)

    auth = "-u admin:$(cat /var/lib/paperless-secrets/admin-password)"
    with subtest("falsches Passwort abgelehnt"):
        server.fail("curl -sf -u admin:falsch http://127.0.0.1:28981/api/documents/")
    with subtest("Anmeldung ueber den HTTPS-Proxy (CSRF) und ueber die IP"):
        pw = server.succeed("cat /var/lib/paperless-secrets/admin-password").strip()
        def login(hdr, origin):
            server.succeed("rm -f /tmp/c")
            tok = server.succeed(f"curl -sf {hdr} -c /tmp/c http://127.0.0.1:28981/accounts/login/ | grep -oP 'csrfmiddlewaretoken. value=.\\K[^\"]+' | head -1").strip()
            sess = server.succeed("sed -n 's/^.*csrftoken\\t//p' /tmp/c").strip()
            return server.succeed(f"curl -s -o /dev/null -w '%{{http_code}}' {hdr} -H 'Cookie: csrftoken={sess}' -H 'Origin: {origin}' -H 'Referer: {origin}/accounts/login/' --data-urlencode login=admin --data-urlencode password={pw} --data-urlencode csrfmiddlewaretoken={tok} http://127.0.0.1:28981/accounts/login/")
        proxy = "-H 'Host: paperless.example.com' -H 'X-Forwarded-Proto: https'"
        assert login(proxy, "https://paperless.example.com") == "302"
        assert login("", "http://127.0.0.1:28981") == "302"
        assert login(proxy, "https://boese.example.net") == "403"

    with subtest("Deutsches Bild-Dokument wird erkannt"):
        server.succeed("convert -size 1400x400 -font ${pkgs.dejavu_fonts}/share/fonts/truetype/DejaVuSans.ttf xc:white -pointsize 60 -fill black -annotate +40+150 'Stromrechnung fuer Strasse 12' -annotate +40+280 'Grüße aus Köln' /tmp/a.png")
        server.succeed(f"curl -sf {auth} -F document=@/tmp/a.png http://127.0.0.1:28981/api/documents/post_document/")
        server.wait_until_succeeds(f"curl -sf {auth} 'http://127.0.0.1:28981/api/documents/' | jq -e '.count == 1'", timeout=180)
        print(server.succeed(f"curl -sf {auth} http://127.0.0.1:28981/api/documents/ | jq -r '.results[0].content'"))
        server.succeed(f"curl -sf {auth} http://127.0.0.1:28981/api/documents/ | jq -r '.results[0].content' | grep -i 'Köln'")
    with subtest("Suche und Statistik"):
        server.wait_until_succeeds(f"curl -sf {auth} 'http://127.0.0.1:28981/api/documents/?query=Stromrechnung' | jq -e '.count == 1'", timeout=60)
        server.succeed(f"curl -sf {auth} http://127.0.0.1:28981/api/statistics/ | jq -e '.documents_total == 1'")
    with subtest("Export enthaelt das Dokument, Paperless laeuft danach wieder"):
        server.succeed("systemctl start --wait paperless-exporter.service")
        server.succeed("jq -e 'length > 0' /mnt/tank/services/paperless/export/manifest.json")
        server.succeed("find /mnt/tank/services/paperless/export -name '*.png' | grep -q .")
        server.wait_until_succeeds(f"curl -sf {auth} http://127.0.0.1:28981/api/documents/ | jq -e '.count == 1'", timeout=180)
    with subtest("Neustart behaelt Passwort und Daten"):
        server.succeed("systemctl restart paperless-secret-key paperless-scheduler paperless-web paperless-task-queue paperless-consumer")
        server.wait_until_succeeds(f"curl -sf {auth} http://127.0.0.1:28981/api/documents/ | jq -e '.count == 1'", timeout=180)
        print(server.succeed("free -m; systemctl status system-paperless.slice --no-pager | head -8"))
  '';
}
