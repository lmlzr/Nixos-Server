# Weboberflaeche fuer itch-dl (itch.io) und lgogdownloader (GOG).
# Laedt einzelne Spiele in einen Zwischenordner, prueft das Ergebnis und verschiebt erst dann
# nach <Roms>/win/<Spiel>/ bzw. <Roms>/linux/<Spiel>/, RomM sieht also keine halben Dateien.
# Login per Basic Auth (Benutzer "games", Passwort in <state>/password). POST braucht zusaetzlich
# den Header X-Game-Loader, den fremde Webseiten nicht setzen koennen (CSRF).
# GET /healthz ist ohne Login (Homepage). Aufruf:
#   game-loader <itch-dl> <lgogdownloader> <port> <state-dir> <staging-dir> <roms-dir>
import base64, hmac, json, os, re, secrets, shutil, signal, subprocess, sys, threading, time
import urllib.error, urllib.parse, urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ITCH, GOG = sys.argv[1], sys.argv[2]
PORT = int(sys.argv[3])
STATE, STAGE, ROMS = Path(sys.argv[4]), Path(sys.argv[5]), Path(sys.argv[6])
USER = "games"
CONF, CACHE = STATE / "config", STATE / "cache"
ITCH_CONF, JOBS_FILE, PW_FILE = CONF / "itch-dl" / "config.json", STATE / "jobs.json", STATE / "password"
API = os.environ.get("ITCH_API", "https://api.itch.io")  # nur fuer Tests aenderbar
PLATFORMS = {"win": ("windows", "w"), "linux": ("linux", "l")}

ITCH_RE = re.compile(r"https://([a-z0-9][a-z0-9_-]*)\.itch\.io/([a-z0-9][a-z0-9_-]*)", re.I)
GOG_RE = re.compile(r"[a-z0-9_]{1,120}")
KEY_RE = re.compile(r"[A-Za-z0-9_-]{16,128}")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
ENV = {"PATH": os.environ.get("PATH", ""), "HOME": str(STATE), "XDG_CONFIG_HOME": str(CONF),
       "XDG_CACHE_HOME": str(CACHE), "LANG": "C.UTF-8", "PYTHONUNBUFFERED": "1"}
for k in ("SSL_CERT_FILE", "NIX_SSL_CERT_FILE"):
    if k in os.environ:
        ENV[k] = os.environ[k]

lock = threading.RLock()
wake = threading.Condition(lock)
gog_lock = threading.Lock()  # lgogdownloader nie doppelt: gemeinsame Token-Datei
jobs, queue = [], deque()
login = {"proc": None, "url": "", "out": ""}
cache = {"itch": None, "gog": None}


class Fail(Exception):
    """Fehler mit Text fuer die Oberflaeche."""


# ---------- Ablage ----------

def private_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def itch_key():
    try:
        return json.loads(ITCH_CONF.read_text()).get("api_key", "")
    except (OSError, ValueError):
        return ""


def redact(text):
    key = itch_key()
    if key:
        text = text.replace(key, "***")
    return re.sub(r"(?i)((?:code|token|api_key|access_token|refresh_token)=)[^&\s\"']+", r"\1***", text)


def safe_name(name):
    name = re.sub(r'[\x00-\x1f\\/:*?"<>|]', " ", str(name))
    name = re.sub(r"\s+", " ", name).strip(". ")[:100].strip(". ")
    if not name:
        raise Fail("Kein brauchbarer Spielname.")
    return name


def move_tree(src, dst):
    """Dateien von src nach dst verschieben. Vorhandene, abweichende Dateien werden aufgehoben."""
    files = []
    for root, dirs, names in os.walk(src):
        for n in dirs + names:
            p = Path(root) / n
            if p.is_symlink():
                raise Fail(f"Symlink im Download, abgebrochen: {n}")
        files += [Path(root) / n for n in names]
    if not files:
        raise Fail("Keine passenden Dateien gefunden (gibt es das Spiel für diese Plattform?).")
    old = STAGE / "ersetzt" / time.strftime("%Y-%m-%d_%H%M%S") / dst.name
    replaced = 0
    for f in sorted(files):
        rel = f.relative_to(src)
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink() or target.exists():
            keep = old / rel
            keep.parent.mkdir(parents=True, exist_ok=True)
            os.rename(target, keep)
            replaced += 1
        os.chmod(f, 0o664)
        os.rename(f, target)
    return len(files), replaced


# ---------- Auftraege ----------

def save_jobs():
    with lock:
        data = [{k: v for k, v in j.items() if k not in ("log", "proc")} for j in jobs[-100:]]
    private_write(JOBS_FILE, json.dumps(data))


def add_job(kind, ref, platform):
    with wake:
        if any(j["state"] in ("wartet", "läuft") and (j["kind"], j["ref"], j["platform"]) == (kind, ref, platform)
               for j in jobs):
            raise Fail("Dieses Spiel ist schon in der Liste.")
        if len(queue) >= 50:
            raise Fail("Die Warteschlange ist voll.")
        j = {"id": secrets.token_hex(6), "kind": kind, "ref": ref, "platform": platform, "title": ref,
             "state": "wartet", "info": "", "progress": "", "time": int(time.time()),
             "log": deque(maxlen=300), "proc": None}
        jobs.append(j)
        del jobs[:-100]
        queue.append(j)
        wake.notify()
    save_jobs()
    return j


def run(j, argv, timeout=None):
    """Prozess starten und Ausgabe ins Protokoll lesen. Liefert (Rueckgabewert, Ausgabe)."""
    with lock:
        if j["state"] == "abgebrochen":
            raise Fail("Abgebrochen.")
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             env=ENV, cwd=STATE, start_new_session=True)
        j["proc"] = p
    out, buf = [], ""
    while chunk := p.stdout.read1(65536):
        buf += ANSI_RE.sub("", chunk.decode("utf-8", "replace"))
        parts = re.split(r"([\r\n])", buf)
        buf = parts.pop()[-4000:]
        for text, end in zip(parts[0::2], parts[1::2]):
            text = redact(text.strip())
            if not text:
                continue
            j["progress"] = text[:200]
            if end == "\n":
                j["log"].append(text[:500])
                out.append(text)
                del out[:-5000]
    if buf.strip():
        out.append(redact(buf.strip()))
        j["log"].append(out[-1][:500])
    rc = p.wait()
    j["proc"], j["progress"] = None, ""
    if j["state"] == "abgebrochen":
        raise Fail("Abgebrochen.")
    return rc, out


def do_itch(j, stage):
    if not itch_key():
        raise Fail("Erst den itch.io-API-Key eintragen.")
    rc, _ = run(j, [ITCH, "--download-to", str(stage), "--filter-files-platform", PLATFORMS[j["platform"]][0],
                    "--", j["ref"]])
    metas = list(stage.glob("*/*/metadata.json"))
    if rc or len(metas) != 1:
        raise Fail("itch-dl hat das Spiel nicht geladen, siehe Protokoll.")
    meta = json.loads(metas[0].read_text())
    errors = [e for e in meta.get("errors", []) if "not fatal" not in e]
    if errors:
        raise Fail("Download unvollständig: " + redact(str(errors[0]))[:200])
    j["title"] = safe_name(meta.get("title") or metas[0].parent.name)
    ext = meta.get("external_downloads") or []
    if ext:
        j["log"].append("Nicht auf itch.io gespeichert, von Hand laden: " + " ".join(map(str, ext)))
    return metas[0].parent / "files", ("; weitere Dateien liegen extern" if ext else "")


def do_gog(j, stage):
    base = [GOG, "--directory", str(stage), "--platform", PLATFORMS[j["platform"]][1], "--language", "de,en",
            "--exclude", "e", "--subdir-game", "%title_stripped%", "--subdir-patches", "patch",
            "--game", f"^{j['ref']}$", "--no-color", "--no-unicode", "--check-free-space"]
    with gog_lock:
        rc, _ = run(j, base + ["--download"])
        if rc:
            raise Fail("lgogdownloader meldet einen Fehler, siehe Protokoll (GOG-Anmeldung abgelaufen?).")
        # lgogdownloader meldet Teilfehler nicht immer im Rueckgabewert: jede Datei nachpruefen
        j["log"].append("Prüfe Dateien ...")
        rc, out = run(j, base + ["--status", "--no-fast-status-check"])
    st = [m.groups() for l in out if (m := re.match(r"(OK|ND|MD5|FS|MD5_?\w*) (\S+) (.+)", l))]
    bad = [s for s in st if s[0] != "OK"]
    if rc or not st:
        raise Fail("Kein passender Installer gefunden oder Prüfung nicht möglich.")
    if bad:
        raise Fail(f"{len(bad)} Datei(en) fehlen oder sind beschädigt.")
    dirs = [d for d in stage.iterdir() if d.is_dir()]
    if len(dirs) != 1:
        raise Fail("Unerwartete Ordner im Download.")
    j["title"] = safe_name(dirs[0].name)
    return dirs[0], ""


def work(j):
    stage = STAGE / f"job-{j['id']}"
    stage.mkdir(parents=True)
    try:
        src, note = (do_itch if j["kind"] == "itch" else do_gog)(j, stage)
        with lock:
            if j["state"] == "abgebrochen":
                raise Fail("Abgebrochen.")
            j["state"] = "verschiebt"
        dst = ROMS / j["platform"] / j["title"]
        dst.parent.mkdir(exist_ok=True)
        if dst.parent.is_symlink() or dst.is_symlink():
            raise Fail("Zielordner ist ein Symlink.")
        n, replaced = move_tree(src, dst)
        old = f", {replaced} ältere aufgehoben" if replaced else ""
        j["info"], j["state"] = f"{n} Datei(en){old}{note}", "fertig"
    except Fail as e:
        j["info"] = str(e)
        if j["state"] != "abgebrochen":
            j["state"] = "Fehler"
    except Exception as e:  # der Dienst soll wegen eines Spiels nicht stehen bleiben
        j["info"], j["state"] = redact(f"{type(e).__name__}: {e}")[:200], "Fehler"
        print(redact(repr(e)), file=sys.stderr, flush=True)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def worker():
    while True:
        with wake:
            while not queue:
                wake.wait()
            j = queue.popleft()
            if j["state"] != "wartet":
                continue
            j["state"] = "läuft"
        try:
            work(j)
            save_jobs()
        except Exception as e:
            j["state"], j["info"] = "Fehler", redact(str(e))[:200]
            print(redact(repr(e)), file=sys.stderr, flush=True)


def cancel(job_id):
    with lock:
        j = next((x for x in jobs if x["id"] == job_id), None)
        if not j or j["state"] not in ("wartet", "läuft"):
            raise Fail("Lässt sich nicht mehr abbrechen.")
        j["state"], j["info"] = "abgebrochen", "Abgebrochen."
        if j["proc"]:
            try:
                os.killpg(j["proc"].pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
    save_jobs()


# ---------- itch.io ----------

def itch_get(path, key, **params):
    # wie itch-dl: GET mit dem Key im Body, damit er nicht in Adressen/Protokollen steht
    body = urllib.parse.urlencode({**params, "api_key": key}).encode()
    req = urllib.request.Request(API + path, data=body, method="GET", headers={"User-Agent": "game-loader"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        raise Fail("itch.io lehnt den API-Key ab." if e.code in (401, 403) else f"itch.io antwortet mit {e.code}.")
    except (OSError, ValueError):
        raise Fail("itch.io ist nicht erreichbar.")
    if data.get("errors"):
        raise Fail("itch.io lehnt die Anfrage ab (API-Key gültig?).")
    return data


def itch_set_key(key):
    if not KEY_RE.fullmatch(key):
        raise Fail("Das sieht nicht nach einem API-Key aus.")
    if not itch_get("/profile", key).get("user"):
        raise Fail("itch.io kennt diesen API-Key nicht.")
    private_write(ITCH_CONF, json.dumps({"api_key": key}))
    cache["itch"] = None


def itch_library():
    key = itch_key()
    if not key:
        raise Fail("Erst den itch.io-API-Key eintragen.")
    games = {}
    for page in range(1, 101):
        data = itch_get("/profile/owned-keys", key, page=page)
        keys = data.get("owned_keys") or []
        for k in keys:
            g = k.get("game") or {}
            if ITCH_RE.fullmatch(g.get("url") or ""):
                games[g["url"]] = {"ref": g["url"], "title": str(g.get("title") or g["url"])}
        if not keys or len(keys) < data.get("per_page", 50):
            break
    return sorted(games.values(), key=lambda g: g["title"].lower())


# ---------- GOG ----------

def gog_call(*args, timeout=180):
    if not gog_lock.acquire(timeout=2):
        raise Fail("GOG ist gerade mit einem Download beschäftigt.")
    try:
        p = subprocess.run([GOG, "--no-color", *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           env=ENV, cwd=STATE, timeout=timeout, errors="replace")
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        raise Fail("GOG antwortet nicht.")
    finally:
        gog_lock.release()


def gog_has_login():
    return (CONF / "lgogdownloader" / "galaxy_tokens.json").exists()


def gog_library():
    if not gog_has_login():
        raise Fail("Erst bei GOG anmelden.")
    rc, out, _ = gog_call("--list", "games")
    names = []
    for line in out.splitlines():
        m = re.fullmatch(r"([a-z0-9_]+)(?: \[\d+\])?", ANSI_RE.sub("", line).strip())
        if m:
            names.append(m.group(1))
    if rc or not names:
        raise Fail("GOG liefert keine Spiele (Anmeldung abgelaufen?).")
    return [{"ref": n, "title": n.replace("_", " ")} for n in sorted(set(names))]


def gog_login_start():
    if not gog_lock.acquire(timeout=2):
        raise Fail("GOG ist gerade mit einem Download beschäftigt.")
    try:
        gog_login_stop()
        p = subprocess.Popen([GOG, "--no-color", "--browser-login"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, env=ENV, cwd=STATE, start_new_session=True)
        timer = threading.Timer(30, p.kill)
        timer.start()
        seen = ""
        while "URL: " not in seen and (c := p.stdout.read1(4096)):
            seen += c.decode("utf-8", "replace")
        timer.cancel()
        m = re.search(r"https://[a-z.]*gog\.com/\S+", seen)
        if not m or "URL: " not in seen:
            p.kill()
            p.wait()
            raise Fail("Anmeldung ließ sich nicht starten.")
        with lock:
            login["proc"], login["url"] = p, m.group(0)
        killer = threading.Timer(900, p.kill)  # Anmeldung nicht ewig offen lassen
        killer.daemon = True
        killer.start()
        return login["url"]
    finally:
        gog_lock.release()


def gog_login_stop():
    with lock:
        p, login["proc"], login["url"] = login["proc"], None, ""
    if p and p.poll() is None:
        p.kill()
        p.wait()


def gog_login_finish(url):
    u = urllib.parse.urlsplit(url)
    host = (u.hostname or "").lower()
    # lgogdownloader ruft die Adresse selbst auf: nur GOG zulassen (kein file://, kein LAN)
    if (u.scheme != "https" or u.username or u.port not in (None, 443) or not (host == "gog.com" or host.endswith(".gog.com"))
            or not urllib.parse.parse_qs(u.query).get("code") or re.search(r"[\s\x00-\x1f]", url) or len(url) > 2000):
        raise Fail("Bitte die vollständige GOG-Adresse mit „code=“ einfügen.")
    with lock:
        p = login["proc"]
        login["proc"], login["url"] = None, ""
    if not p or p.poll() is not None:
        raise Fail("Die Anmeldung ist abgelaufen, bitte neu starten.")
    with gog_lock:
        try:
            out, _ = p.communicate((url + "\n").encode(), timeout=90)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
            raise Fail("GOG antwortet nicht.")
    if b"HTTP: Login successful" not in out or b"Galaxy: Login successful" not in out:
        raise Fail("GOG hat die Anmeldung abgelehnt. Der Code gilt nur kurz, bitte neu versuchen.")
    cache["gog"] = None


# ---------- Web ----------

def library(kind, fresh):
    c = cache[kind]
    if fresh or not c or time.time() - c[0] > 3600:
        c = cache[kind] = (time.time(), (itch_library if kind == "itch" else gog_library)())
    return c[1]


def status():
    with lock:
        return {"itch": bool(itch_key()), "gog": gog_has_login(), "login_url": login["url"],
                "free": shutil.disk_usage(ROMS).free,
                "jobs": [{k: j[k] for k in ("id", "kind", "ref", "platform", "title", "state", "info", "progress", "time")}
                         for j in reversed(jobs)]}


PAGE = """<!doctype html><html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Game Loader</title>
<link rel="stylesheet" href="/style.css"></head><body><main>
<header><h1>Game Loader</h1><span id="free" class="mut"></span></header>
<p id="msg" role="status" hidden></p>
<section class="card"><h2>Spiel laden</h2>
<form id="f-itch"><label for="link">itch.io-Link</label>
<div class="row"><input id="link" type="url" placeholder="https://autor.itch.io/spiel" required autocomplete="off">
<select id="plat" aria-label="Plattform"><option value="win">Windows</option><option value="linux">Linux</option></select>
<button>Laden</button></div></form></section>
<section class="card"><h2>Downloads</h2><ul id="jobs"></ul><p id="nojobs" class="mut">Noch keine Downloads.</p></section>
<section class="card"><h2>Bibliothek</h2>
<div class="row"><button type="button" class="alt" id="b-itch">itch.io</button>
<button type="button" class="alt" id="b-gog">GOG</button>
<input id="find" type="search" placeholder="Suchen" aria-label="Bibliothek durchsuchen"></div>
<ul id="lib"></ul></section>
<section class="card"><h2>Zugänge</h2>
<p>itch.io: <b id="s-itch">…</b></p>
<form id="f-key"><label for="key">API-Key (<a href="https://itch.io/user/settings/api-keys" target="_blank" rel="noreferrer">hier erstellen</a>)</label>
<div class="row"><input id="key" type="password" required autocomplete="off"><button class="alt">Speichern</button></div></form>
<p>GOG: <b id="s-gog">…</b></p>
<button type="button" class="alt" id="b-login">Bei GOG anmelden</button>
<form id="f-gog" hidden><p>1. <a id="gogurl" target="_blank" rel="noreferrer">Anmeldeseite öffnen</a> und einloggen.<br>
2. Die Adresse der leeren Seite danach hier einfügen:</p>
<div class="row"><input id="code" type="url" required autocomplete="off" aria-label="Adresse nach der Anmeldung"><button class="alt">Fertig</button></div></form>
</section></main><script src="/app.js"></script></body></html>"""

CSS = """:root{--bg:#f5f5f7;--card:#fff;--fg:#1d1d1f;--mut:#6e6e73;--acc:#0066cc;--ok:#1a7f37;--bad:#c5221f;--line:#d2d2d7}
@media (prefers-color-scheme:dark){:root{--bg:#000;--card:#1c1c1e;--fg:#f5f5f7;--mut:#98989d;--acc:#2997ff;--ok:#30d158;--bad:#ff6961;--line:#38383a}}
*{box-sizing:border-box}[hidden]{display:none!important}
body{background:var(--bg);color:var(--fg);font:16px/1.4 system-ui,sans-serif;margin:0;padding:16px}
main{max-width:760px;margin:auto}header{display:flex;justify-content:space-between;align-items:baseline;gap:12px}
h1{font-size:26px;margin:8px 0 14px}h2{font-size:18px;margin:0 0 12px}
.card{background:var(--card);border-radius:14px;padding:18px;margin-bottom:14px}
.mut,label{color:var(--mut);font-size:14px}label{display:block;margin-bottom:6px}
.row{display:flex;gap:8px;flex-wrap:wrap}.row input{flex:1 1 200px;min-width:0}
input,select,button{font:inherit;padding:10px 12px;border-radius:9px;border:1px solid var(--line);background:var(--bg);color:var(--fg)}
button{border-color:transparent;background:var(--acc);color:#fff;font-weight:600;cursor:pointer;min-height:44px}
button.alt{background:var(--bg);color:var(--acc);border-color:var(--line)}button:disabled{opacity:.5}
a{color:var(--acc)}ul{list-style:none;margin:0;padding:0}
li{padding:10px 0;border-top:1px solid var(--line)}li:first-child{border-top:0}
#lib{max-height:420px;overflow:auto;margin-top:12px}
.line{display:flex;justify-content:space-between;align-items:center;gap:10px}.line>div{min-width:0;overflow-wrap:anywhere}.line>.row{flex:none;justify-content:flex-end}button{white-space:nowrap}
@media (max-width:560px){.line>.row{flex-direction:column}}
.ok{color:var(--ok)}.bad{color:var(--bad)}pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:12px;color:var(--mut);max-height:240px;overflow:auto}
#msg{background:var(--card);border-left:4px solid var(--acc);border-radius:8px;padding:10px 14px}#msg.bad{border-color:var(--bad)}
"""

JS = """'use strict';
const $=i=>document.getElementById(i), open=new Set(); let libItems=[],libKind='',lastJobs='';
function el(t,c,x){const e=document.createElement(t);if(c)e.className=c;if(x!==undefined)e.textContent=x;return e}
let mt;function msg(t,bad){const m=$('msg');m.textContent=t;m.className=bad?'bad':'';m.hidden=false;clearTimeout(mt);mt=setTimeout(()=>m.hidden=true,9000)}
async function api(path,body){const o=body===undefined?{}:{method:'POST',headers:{'X-Game-Loader':'1','Content-Type':'application/json'},body:JSON.stringify(body)};
 const r=await fetch(path,o);const d=await r.json().catch(()=>({error:'Unerwartete Antwort ('+r.status+')'}));if(!r.ok)throw new Error(d.error||r.status);return d}
async function act(btn,fn){btn.disabled=true;try{await fn()}catch(e){msg(e.message,true)}finally{btn.disabled=false}}
const submit=(id,fn)=>$(id).addEventListener('submit',e=>{e.preventDefault();act(e.target.querySelector('button'),fn)});
async function load(kind,ref){await api('/api/jobs',{kind,ref,platform:$('plat').value});msg('In die Warteschlange gelegt.');await refresh()}
async function showLog(id,pre){try{pre.textContent=(await api('/api/log?id='+id)).log||'Kein Protokoll.'}catch(e){pre.textContent=e.message}}
function drawJobs(js){const ul=$('jobs');ul.replaceChildren();$('nojobs').hidden=js.length>0;
 for(const j of js){const li=el('li'),l=el('div','line'),d=el('div');
  d.append(el('div','',j.title+' '),el('div','mut',(j.kind==='itch'?'itch.io':'GOG')+' · '+(j.platform==='win'?'Windows':'Linux')+' · '+new Date(j.time*1000).toLocaleString('de-DE')));
  const c=j.state==='fertig'?'ok':(j.state==='Fehler'?'bad':'mut');d.append(el('div',c,j.state+(j.info?': '+j.info:'')+(j.progress?': '+j.progress:'')));
  l.append(d);const b=el('div','row');
  const lg=el('button','alt','Protokoll');lg.type='button';lg.setAttribute('aria-expanded',open.has(j.id));
  const pre=el('pre');pre.hidden=!open.has(j.id);if(!pre.hidden)showLog(j.id,pre);
  lg.onclick=()=>{pre.hidden=!pre.hidden;lg.setAttribute('aria-expanded',!pre.hidden);if(pre.hidden)open.delete(j.id);else{open.add(j.id);showLog(j.id,pre)}};b.append(lg);
  if(j.state==='wartet'||j.state==='läuft'){const x=el('button','alt','Abbrechen');x.type='button';x.onclick=()=>act(x,async()=>{await api('/api/cancel',{id:j.id});await refresh()});b.append(x)}
  l.append(b);li.append(l,pre);ul.append(li)}}
async function refresh(){const s=await api('/api/status');$('free').textContent=(s.free/1e12).toFixed(2).replace('.',',')+' TB frei';
 $('s-itch').textContent=s.itch?'eingerichtet':'kein API-Key';$('s-gog').textContent=s.gog?'angemeldet':'nicht angemeldet';
 $('f-gog').hidden=!s.login_url;if(s.login_url)$('gogurl').href=s.login_url;
 const k=JSON.stringify(s.jobs);if(k!==lastJobs){lastJobs=k;drawJobs(s.jobs)}}
function drawLib(){const q=$('find').value.toLowerCase(),ul=$('lib');ul.replaceChildren();
 for(const g of libItems.filter(g=>g.title.toLowerCase().includes(q))){const li=el('li'),l=el('div','line');l.append(el('div','',g.title));
  const b=el('button','alt','Laden');b.type='button';b.onclick=()=>act(b,()=>load(libKind,g.ref));l.append(b);li.append(l);ul.append(li)}
 if(!ul.children.length&&libKind)ul.append(el('li','mut','Keine Treffer.'))}
async function lib(kind){$('lib').replaceChildren(el('li','mut','Lade …'));libItems=[];libKind=kind;
 try{libItems=(await api('/api/library',{kind})).games;drawLib()}catch(e){libKind='';$('lib').replaceChildren();throw e}}
$('b-itch').onclick=e=>act(e.target,()=>lib('itch'));$('b-gog').onclick=e=>act(e.target,()=>lib('gog'));$('find').oninput=drawLib;
submit('f-itch',async()=>{await load('itch',$('link').value.trim());$('link').value=''});
submit('f-key',async()=>{await api('/api/itch-key',{key:$('key').value.trim()});$('key').value='';msg('API-Key gespeichert.');await refresh()});
$('b-login').onclick=e=>act(e.target,async()=>{await api('/api/gog-login',{});await refresh()});
submit('f-gog',async()=>{await api('/api/gog-code',{url:$('code').value.trim()});$('code').value='';msg('Bei GOG angemeldet.');await refresh()});
async function tick(){if(!document.hidden)try{await refresh()}catch(e){msg('Keine Verbindung zum Dienst.',true)}setTimeout(tick,3000)}tick();
"""


class H(BaseHTTPRequestHandler):
    timeout = 30
    server_version, sys_version = "game-loader", ""

    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="text/plain; charset=utf-8", **headers):
        b = body.encode()
        self.send_response(code)
        for k, v in {"Content-Type": ctype, "Content-Length": str(len(b)), "Cache-Control": "no-store",
                     "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                     "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
                     "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'", **headers}.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(b)

    def json(self, code, data):
        self.send(code, json.dumps(data, ensure_ascii=False), "application/json; charset=utf-8")

    def allowed(self):
        try:
            user, pw = base64.b64decode(self.headers.get("Authorization", "").removeprefix("Basic ")).decode().split(":", 1)
        except ValueError:
            user, pw = "", ""
        if hmac.compare_digest(user.encode(), USER.encode()) & hmac.compare_digest(pw.encode(), PASSWORD.encode()):
            return True
        if user:
            time.sleep(1)
        self.close_connection = True
        self.send(401, "Anmeldung nötig", **{"WWW-Authenticate": 'Basic realm="Game Loader", charset="UTF-8"'})
        return False

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        if u.path == "/healthz":
            return self.send(200, "ok")
        if not self.allowed():
            return
        if u.path == "/":
            return self.send(200, PAGE, "text/html; charset=utf-8")
        if u.path == "/style.css":
            return self.send(200, CSS, "text/css; charset=utf-8")
        if u.path == "/app.js":
            return self.send(200, JS, "text/javascript; charset=utf-8")
        if u.path == "/api/status":
            return self.json(200, status())
        if u.path == "/api/log":
            want = urllib.parse.parse_qs(u.query).get("id", [""])[0]
            j = next((x for x in list(jobs) if x["id"] == want), None)
            return self.json(200, {"log": "\n".join(list(j["log"]))}) if j else self.json(404, {"error": "Unbekannt."})
        self.send(404, "nicht gefunden")

    do_HEAD = do_GET

    def do_POST(self):
        self.close_connection = True
        if not self.allowed():
            return
        if self.headers.get("X-Game-Loader") != "1":
            return self.json(403, {"error": "Nicht erlaubt."})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 < n <= 10000:
                raise ValueError
            d = json.loads(self.rfile.read(n))
            if not isinstance(d, dict) or not all(isinstance(v, str) for v in d.values()):
                raise ValueError
        except ValueError:
            return self.json(400, {"error": "Ungültige Anfrage."})
        try:
            res = {}
            if self.path == "/api/jobs":
                kind, ref, plat = d.get("kind"), d.get("ref", "").strip(), d.get("platform")
                if plat not in PLATFORMS or kind not in ("itch", "gog"):
                    raise Fail("Ungültige Anfrage.")
                if kind == "itch":
                    ref = ref.split("?")[0].split("#")[0].rstrip("/").lower()
                    if not ITCH_RE.fullmatch(ref):
                        raise Fail("Bitte den Link zu einem einzelnen Spiel: https://autor.itch.io/spiel")
                elif not GOG_RE.fullmatch(ref):
                    raise Fail("Ungültiger Spielname.")
                res = {"id": add_job(kind, ref, plat)["id"]}
            elif self.path == "/api/cancel":
                cancel(d.get("id", ""))
            elif self.path == "/api/library" and d.get("kind") in cache:
                res = {"games": library(d["kind"], d.get("fresh") == "1")}
            elif self.path == "/api/itch-key":
                itch_set_key(d.get("key", ""))
            elif self.path == "/api/gog-login":
                res = {"url": gog_login_start()}
            elif self.path == "/api/gog-code":
                gog_login_finish(d.get("url", ""))
            else:
                return self.json(404, {"error": "Unbekannt."})
            self.json(200, res)
        except Fail as e:
            self.json(400, {"error": str(e)})
        except Exception as e:
            print(redact(repr(e)), file=sys.stderr, flush=True)
            self.json(500, {"error": "Interner Fehler, siehe journalctl -u game-loader"})


def main():
    global PASSWORD
    os.umask(0o002)
    for d in (CONF, CACHE):
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
    STAGE.mkdir(parents=True, exist_ok=True)
    for d in STAGE.glob("job-*"):  # Reste eines abgebrochenen Laufs
        shutil.rmtree(d, ignore_errors=True)
    if not PW_FILE.exists():
        private_write(PW_FILE, secrets.token_urlsafe(15) + "\n")
    PASSWORD = PW_FILE.read_text().strip()
    if not PASSWORD:
        sys.exit("Passwortdatei ist leer")
    try:
        for j in json.loads(JOBS_FILE.read_text()):
            if j["state"] in ("wartet", "läuft", "verschiebt"):
                j["state"], j["info"], j["progress"] = "abgebrochen", "Dienst wurde neu gestartet.", ""
            jobs.append({**j, "log": deque(maxlen=300), "proc": None})
    except (OSError, ValueError, KeyError):
        pass
    threading.Thread(target=worker, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()


main()
