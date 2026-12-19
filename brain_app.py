#!/usr/bin/env python3
"""Cortex UI. Stdlib http.server + one HTML page + JSON API over brain.py. Nothing leaves your machine.
Start: python3 brain_app.py [--notes DIR] [--db FILE] [--port 5871] [--host 127.0.0.1] [--scrub]   then open http://127.0.0.1:5871
App:   python3 brain_app.py --app    remembers your folder in ~/.cortex, opens your browser, has an Open folder button
Self-check: python3 brain_app.py --check
Reads the db built by `brain.py ingest`; edits to your notes are picked up live (the app syncs when files change)."""
import hashlib, json, os, re, shutil, subprocess, sys, tempfile, threading, time, urllib.request, urllib.parse, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import brain

PORT = 5871


def scrub(o):
    if not brain.SCRUB: return o
    if isinstance(o, str): return brain.redact(o)
    if isinstance(o, list): return [scrub(x) for x in o]
    if isinstance(o, dict): return {k: scrub(v) for k, v in o.items()}
    return o


def db():
    return brain.connect(brain.DB)


def api_search(q):
    c = db()
    out = []
    for kind, ref, title, snip in brain.search(c, q, 25):
        nid = None
        if kind != "person":
            r = c.execute("SELECT id FROM notes WHERE path=?", (ref,)).fetchone()
            nid = r[0] if r else None
        out.append({"kind": kind, "ref": ref, "title": title, "snippet": snip, "id": nid})
    return {"q": q, "results": out}


def api_note(nid):
    c = db()
    r = c.execute("SELECT id,path,title,body FROM notes WHERE id=?", (nid,)).fetchone()
    if not r: return None
    _, path, title, body = r
    def nm(p):
        x = c.execute("SELECT id,title FROM notes WHERE path=?", (p,)).fetchone()
        return {"id": x[0], "title": x[1], "path": p} if x else None
    out = [nm(d) for (d,) in c.execute("SELECT dst FROM edges WHERE src=? AND rel='links_to'", (path,))]
    back = [nm(s) for (s,) in c.execute("SELECT src FROM edges WHERE dst=? AND rel='links_to'", (path,))]
    ppl = [d[7:] for (d,) in c.execute("SELECT dst FROM edges WHERE src=? AND dst LIKE 'person:%'", (path,))]
    return {"id": r[0], "path": path, "title": title, "body": body[:20000],
            "links": [x for x in out if x], "backlinks": [x for x in back if x], "people": ppl[:40]}


def api_people():
    return {"people": [{"name": n, "org": o, "role": r} for n, o, r in db().execute("SELECT name,org,role FROM people ORDER BY name")]}


def api_person(name):
    c = db()
    r = c.execute("SELECT name,org,role,aliases,card FROM people WHERE name=?", (name,)).fetchone()
    if not r: return None
    notes = []
    for (p,) in c.execute("SELECT src FROM edges WHERE dst=? AND rel='mentions'", ("person:" + name,)):
        x = c.execute("SELECT id,title,path FROM notes WHERE path=?", (p,)).fetchone()
        if x: notes.append({"id": x[0], "title": x[1], "path": x[2]})
    a = brain.ask(c, "who is " + name)
    return {"name": r[0], "org": r[1], "role": r[2], "aliases": r[3], "card": r[4],
            "facts": a.get("facts", []), "sources": a.get("sources", []), "notes": notes[:60]}


def api_graph(nid):
    """Neighborhood of a note: itself, its linked notes, backlinks, mentioned people (1 hop)."""
    c = db()
    r = c.execute("SELECT path,title FROM notes WHERE id=?", (nid,)).fetchone()
    if not r: return None
    path, title = r
    nodes = {path: {"id": path, "label": title, "type": "center", "nid": nid}}
    links = []
    def add(p):
        if p in nodes: return
        if p.startswith("person:"):
            nodes[p] = {"id": p, "label": p[7:], "type": "person"}
        else:
            x = c.execute("SELECT id,title FROM notes WHERE path=?", (p,)).fetchone()
            nodes[p] = {"id": p, "label": x[1] if x else p, "type": "note", "nid": x[0] if x else None}
    for s, d, rel in c.execute("SELECT src,dst,rel FROM edges WHERE src=? LIMIT 40", (path,)).fetchall() + \
                     c.execute("SELECT src,dst,rel FROM edges WHERE dst=? LIMIT 40", (path,)).fetchall():
        add(s); add(d); links.append({"source": s, "target": d, "rel": rel})
    return {"nodes": list(nodes.values()), "links": links}


SIM_MAX = 6000     # up to here the page runs a live force layout; above it, a static cluster map (same constant in the page)
GRAPH_LOBES = 8    # communities kept as separate brain lobes in the live layout, the rest fold into one


def api_graph_all():
    """Whole brain for the NEURAL view: every note and person, no cap. Index-pair edges and a community id per node."""
    c = db()
    notes = {p: (i, t) for i, p, t in c.execute("SELECT id,path,title FROM notes")}
    people = {"person:" + n for (n,) in c.execute("SELECT name FROM people")}
    deg, pairs = dict.fromkeys(list(notes) + sorted(people), 0), []
    for s_, d_ in c.execute("SELECT src,dst FROM edges"):
        if s_ == d_ or s_ not in deg or d_ not in deg: continue
        pairs.append((s_, d_)); deg[s_] += 1; deg[d_] += 1
    keep = sorted(deg, key=lambda k: (-deg[k], k))
    idx = {k: i for i, k in enumerate(keep)}
    edges = [[idx[a], idx[b]] for a, b in pairs]
    adj = [[] for _ in keep]
    for a, b in edges: adj[a].append(b); adj[b].append(a)
    lab = list(range(len(keep)))  # label propagation, deterministic order, hubs first
    for _ in range(8):
        moved = 0
        for i in range(len(keep)):
            if not adj[i]: continue
            cnt = {}
            for j in adj[i]: cnt[lab[j]] = cnt.get(lab[j], 0) + 1
            best = max(cnt.items(), key=lambda kv: (kv[1], -kv[0]))[0]
            if best != lab[i]: lab[i] = best; moved += 1
        if not moved: break
    size = {}
    for l in lab: size[l] = size.get(l, 0) + 1
    lobes = GRAPH_LOBES if len(keep) <= SIM_MAX else min(250, max(GRAPH_LOBES, int(len(keep) ** 0.5 / 2)))
    top = {l: n for n, (l, k) in enumerate(sorted(size.items(), key=lambda kv: (-kv[1], kv[0]))[:lobes]) if k > 1}
    nodes = []
    for i, k in enumerate(keep):
        isp = k.startswith("person:")
        nodes.append({"id": i, "key": k, "label": k[7:] if isp else notes[k][1], "type": "person" if isp else "note",
                      "degree": deg[k], "nid": None if isp else notes[k][0], "grp": top.get(lab[i], lobes)})
    return {"nodes": nodes, "edges": edges, "lobes": lobes + 1, "total": len(keep)}


_GC = {"sig": None, "b": b""}


def graph_bytes():
    """The graph as JSON bytes, rebuilt only when the brain changed (communities on a big brain take seconds)."""
    c = db()
    sig = (tuple(api_stats().values()), (c.execute("SELECT v FROM meta WHERE k='synced_at'").fetchone() or ("",))[0], str(brain.DB), brain.SCRUB)
    if _GC["sig"] != sig:
        _GC.update(sig=sig, b=json.dumps(scrub(api_graph_all()), separators=(",", ":")).encode())
    return _GC["b"]


def api_recall(q):
    """Real recall ranking (brain.ask) with normalised scores, for the CORTEX recall animation."""
    c = db()
    a = brain.ask(c, q, 12)
    sc = a.get("scores") or [1.0] * len(a["sources"])
    top = max([x for x in sc if x > 0] or [1.0])
    out = []
    for path, fact, v in zip(a["sources"], a["facts"], sc):
        r = c.execute("SELECT id,title FROM notes WHERE path=?", (path,)).fetchone()
        if not r: continue
        out.append({"path": path, "id": r[0], "title": r[1], "score": round(max(0.05, v / top), 3), "snippet": fact[:160]})
    return {"q": q, "person": a.get("person"), "sources": out}


_PULSE = {"t": 0.0, "cost": 0.0}


def api_pulse(since):
    """Notes edited since `since` (epoch secs). Syncs the db first so the graph stays current. Short labels only.
    ponytail: a polling walk with backoff (a big tree is re-walked at most every 10x what the walk costs). A file watcher is the upgrade."""
    now = time.time()
    ev = []
    if since > 0 and now - _PULSE["t"] >= _PULSE["cost"] * 10:
        for p in brain._files(brain.NOTES):
            try: mt = p.stat().st_mtime
            except OSError: continue
            if mt > since: ev.append({"kind": "edit", "label": p.stem[:40], "t": round(mt, 1), "match": [p.relative_to(brain.NOTES).as_posix()]})
        if ev: brain.sync(db())
        _PULSE.update(t=time.time(), cost=time.time() - now)
    return {"now": round(now, 1), "events": ev[:12]}


APP = False  # --app: folder remembered in ~/.cortex, Quit button shown
HOME = Path.home() / ".cortex"


def app_db(notes):
    return HOME / (hashlib.sha1(str(notes).encode()).hexdigest()[:12] + ".db")


def pick_folder():
    """Native folder dialog using only what the OS ships. {'path': str}, {'cancel': True}, or {'path': None} when there is no dialog."""
    if sys.platform == "darwin":
        cmd = ["osascript", "-e", 'POSIX path of (choose folder with prompt "Open a folder in Cortex")']
    elif os.name == "nt":
        cmd = ["powershell", "-NoProfile", "-STA", "-Command", "Add-Type -AssemblyName System.Windows.Forms; "
               "$f = New-Object System.Windows.Forms.FolderBrowserDialog; if ($f.ShowDialog() -eq 'OK') { $f.SelectedPath }"]
    else:
        cmd = next((x for x in (["zenity", "--file-selection", "--directory"], ["kdialog", "--getexistingdirectory"]) if shutil.which(x[0])), None)
    if not cmd: return {"path": None}
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=600, creationflags=0x08000000 if os.name == "nt" else 0).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return {"path": None}
    return {"path": out} if out else {"cancel": True}


def open_folder(path):
    """Point the running app at another folder. Its index lives in ~/.cortex, the folder itself is only read."""
    p = Path(str(path)).expanduser()
    if not str(path).strip() or not p.is_dir(): return {"error": f"Not a folder: {path}"}
    p = p.resolve()
    brain.configure(notes=p, db=app_db(p))
    brain.sync(db())
    HOME.mkdir(parents=True, exist_ok=True)
    (HOME / "config.json").write_text(json.dumps({"notes": str(p)}))
    return {"ok": True, "folder": str(p), **api_stats()}


def api_stats():
    c = db()
    return {t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("notes", "people", "facts", "edges")}


ROUTES = [
    (r"^/api/search$", lambda m, q: api_search(q.get("q", [""])[0]) if q.get("q", [""])[0].strip() else {"q": "", "results": []}),
    (r"^/api/note/(\d+)$", lambda m, q: api_note(int(m.group(1)))),
    (r"^/api/people$", lambda m, q: api_people()),
    (r"^/api/person/(.+)$", lambda m, q: api_person(urllib.parse.unquote(m.group(1)))),
    (r"^/api/recall$", lambda m, q: api_recall(q.get("q", [""])[0]) if q.get("q", [""])[0].strip() else {"q": "", "sources": []}),
    (r"^/api/pulse$", lambda m, q: api_pulse(float(q.get("since", ["0"])[0] or 0))),
    (r"^/api/graph$", lambda m, q: graph_bytes()),
    (r"^/api/config$", lambda m, q: {"cortex": True, "notes": str(brain.NOTES), "app": APP}),
    (r"^/api/graph/(\d+)$", lambda m, q: api_graph(int(m.group(1)))),
    (r"^/api/stats$", lambda m, q: api_stats()),
]


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def _send(self, code, ctype, data):
        b = data.encode() if isinstance(data, str) else data
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _hostok(self):  # a page on another site must not reach this server by pointing its own name at 127.0.0.1
        return (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]") in ("127.0.0.1", "localhost", "::1")

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        ok = self.client_address[0] in ("127.0.0.1", "::1") and self._hostok() and self.headers.get("X-Cortex") == "1"
        if not ok:  # only this machine, only our own page (the custom header cannot be sent cross-site without a preflight we never answer)
            return self._send(403, "application/json", '{"error":"forbidden"}')
        try:
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
            path = urllib.parse.urlparse(self.path).path
            if path == "/api/pick": res = pick_folder()
            elif path == "/api/open": res = open_folder(body.get("path", ""))
            elif path == "/api/quit" and APP:
                res = {"ok": True}; threading.Thread(target=self.server.shutdown, daemon=True).start()
            else: return self._send(404, "application/json", '{"error":"not found"}')
        except Exception as e:
            return self._send(500, "application/json", json.dumps({"error": str(e)[:200]}))
        self._send(200, "application/json", json.dumps(res))

    def do_GET(self):
        if self.loopback and not self._hostok():
            return self._send(403, "application/json", '{"error":"forbidden"}')
        u = urllib.parse.urlparse(self.path)
        if u.path in ("/", "/index.html"):
            return self._send(200, "text/html; charset=utf-8", PAGE)
        q = urllib.parse.parse_qs(u.query)
        for pat, fn in ROUTES:
            m = re.match(pat, u.path)
            if m:
                try:
                    res = fn(m, q)
                except Exception as e:
                    return self._send(500, "application/json", json.dumps({"error": str(e)[:200]}))
                if res is None:
                    return self._send(404, "application/json", '{"error":"not found"}')
                return self._send(200, "application/json", res if isinstance(res, bytes) else json.dumps(scrub(res)))
        self._send(404, "application/json", '{"error":"not found"}')


def serve(port, host="127.0.0.1"):
    H.loopback = host in ("127.0.0.1", "localhost", "::1")
    return ThreadingHTTPServer((host, port), H)


def app_main(port):
    """Double-click mode: reopen the last folder (the demo notes the first time), index it, open the browser."""
    global APP
    APP = True
    url = f"http://127.0.0.1:{port}"
    try:  # already running: just bring the page up
        if json.loads(urllib.request.urlopen(url + "/api/config", timeout=1).read()).get("cortex"):
            return webbrowser.open(url)
    except Exception:
        pass
    try: last = Path(json.loads((HOME / "config.json").read_text())["notes"])
    except Exception: last = None
    notes = last if last and last.is_dir() else brain.HERE / "notes"
    brain.configure(notes=notes, db=app_db(notes))
    brain.sync(db())
    try: srv = serve(port)
    except OSError: srv = serve(0)
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    print(f"Cortex on {url}  (notes: {brain.NOTES})", flush=True)
    threading.Timer(0.4, webbrowser.open, [url]).start()
    srv.serve_forever()


PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Cortex</title><style>
:root{--bg:#04080f;--panel:#08121d;--line:#0e3a4a;--cy:#22d3ee;--am:#f5a524;--tx:#b8d4de;--dim:#5b7d8a}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at top,#0a1a2a,var(--bg) 60%);color:var(--tx);font:14px/1.55 ui-monospace,Menlo,monospace;min-height:100vh}
header{display:flex;gap:16px;align-items:center;padding:12px 20px;border-bottom:1px solid var(--line);position:sticky;top:0;background:#04080fe6;z-index:2}
h1{margin:0;font-size:13px;letter-spacing:.3em;color:var(--cy);text-transform:uppercase}h1 b{color:var(--am)}
#q{flex:1;max-width:560px;background:var(--panel);border:1px solid var(--line);color:var(--cy);padding:8px 12px;font:inherit;outline:none}
#q:focus{border-color:var(--cy);box-shadow:0 0 12px #22d3ee33}
nav a{color:var(--dim);margin-right:14px;text-decoration:none;text-transform:uppercase;font-size:11px;letter-spacing:.15em}nav a:hover{color:var(--am)}
#stats{margin-left:auto;color:var(--dim);font-size:11px}
main{max-width:1100px;margin:0 auto;padding:20px}
.lbl{color:var(--am);font-size:11px;letter-spacing:.2em;text-transform:uppercase;margin:18px 0 6px}
.card{background:var(--panel);border:1px solid var(--line);border-left:2px solid var(--cy);padding:10px 14px;margin:8px 0}
.card:hover{border-left-color:var(--am)}a{color:var(--cy);cursor:pointer;text-decoration:none}a:hover{color:var(--am)}
.k{display:inline-block;font-size:10px;padding:0 6px;border:1px solid var(--am);color:var(--am);margin-right:8px;text-transform:uppercase}
.snip{color:var(--dim);font-size:12px}mark,.snip b{color:var(--am);background:none}
pre{white-space:pre-wrap;word-wrap:break-word;background:var(--panel);border:1px solid var(--line);padding:14px;margin:0;max-height:60vh;overflow:auto}
h2{margin:0 0 4px;color:var(--cy);font-size:18px;font-weight:600}.path{color:var(--dim);font-size:11px}
.pill{display:inline-block;border:1px solid var(--line);padding:1px 8px;margin:2px 4px 2px 0;font-size:12px}
svg{width:100%;height:440px;background:var(--panel);border:1px solid var(--line)}
.row{display:grid;grid-template-columns:1fr 1fr;gap:16px}@media(max-width:760px){.row{grid-template-columns:1fr}header{flex-wrap:wrap}}

#gl,#nc{position:fixed;inset:0;display:none;z-index:0}#nc{cursor:grab}#gl{background:#03060c}
body.neural #nc,body.neural #gl{display:block}#quit{display:none}body.neural main{display:none}body.neural{overflow:hidden;background:#03060c}
body.neural header{background:#04080f99;border-bottom-color:#0e3a4a88;backdrop-filter:blur(4px)}
.vig{position:fixed;inset:0;pointer-events:none;z-index:1;display:none;background:radial-gradient(ellipse at center,transparent 45%,#000000b3 100%)}
.hud{position:fixed;z-index:1;display:none;pointer-events:none;font-size:10px;letter-spacing:.14em;text-transform:uppercase;color:var(--dim);line-height:1.8}
.hud b{color:var(--cy);font-weight:400}.hud i{color:var(--am);font-style:normal}
body.neural .vig,body.neural .hud{display:block}
#hud-bl{left:18px;bottom:14px}#hud-br{right:18px;bottom:14px;text-align:right}#hud-bm{left:50%;bottom:14px;transform:translateX(-50%);text-align:center}
#res{position:fixed;z-index:3;top:96px;right:18px;width:330px;max-height:62vh;overflow:auto;background:#08121de6;border:1px solid var(--line);border-left:2px solid var(--am);padding:8px 12px;transform:translateX(120%);transition:transform .7s cubic-bezier(.2,.8,.2,1)}
#res.on{transform:none}#res .h{color:var(--am);font-size:10px;letter-spacing:.2em;text-transform:uppercase;margin-bottom:4px}
#res a{display:block;padding:4px 0;font-size:12px;border-bottom:1px solid #0e3a4a55}#res a i{display:block;height:2px;margin-top:3px;background:linear-gradient(90deg,var(--am),var(--cy))}
#ttl{position:fixed;z-index:1;left:20px;top:62px;pointer-events:none;display:none}body.neural #ttl{display:block}
#ttl b{display:block;font-size:20px;letter-spacing:.5em;color:var(--cy);font-weight:600;text-shadow:0 0 14px #22d3ee88}#ttl span{font-size:10px;letter-spacing:.25em;color:var(--dim);text-transform:uppercase}
#modes{position:fixed;z-index:3;top:62px;right:18px;display:none;gap:0}body.neural #modes{display:flex}
#modes a{border:1px solid var(--line);padding:3px 12px;font-size:10px;letter-spacing:.2em;color:var(--dim);background:#04080fb3;cursor:pointer;margin-left:-1px}
#modes a.on{color:#03060c;background:var(--cy);border-color:var(--cy)}#modes a[data-m=recall].on{background:var(--am);border-color:var(--am)}#modes a[data-m=dream].on{background:#8aa4ff;border-color:#8aa4ff}
#hud-live{display:inline-block;max-width:46vw;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;vertical-align:bottom}
html,body{max-width:100%;overflow-x:hidden}
@media(max-width:600px){
header{gap:8px;padding:8px 16px}h1{font-size:11px;letter-spacing:.2em}nav{order:2}nav a{margin-right:10px}#stats{display:none}
#nbhd{display:none}/* 19-node graph can't be legible at phone width; the backlink/links-out pills below give the same navigation */
#q{order:3;flex:1 1 100%;max-width:none;min-width:0}
main{padding:16px}
#hud-bm{display:none}.hud{font-size:9px;letter-spacing:.1em;line-height:1.6}
#hud-bl{left:16px;bottom:12px}#hud-br{left:16px;right:auto;bottom:62px;text-align:left}
#hud-live{max-width:calc(100vw - 110px)}
#ttl{left:16px;top:100px}#ttl b{font-size:14px;letter-spacing:.3em}#ttl span{display:none}
#modes{right:16px;top:100px}#modes a{padding:3px 8px;letter-spacing:.12em}
#res{top:136px;right:16px;left:16px;width:auto;max-height:42vh}
}
@media(max-width:400px){#ttl,#modes{top:138px}#res{top:172px}}
@media(prefers-reduced-motion:reduce){#res{transition:none}#q:focus{box-shadow:none}}
</style></head><body>
<header><h1>Cortex</h1><input id="q" placeholder="ask the brain..." autofocus><nav><a href="#/">Neural</a><a href="#/search">Search</a><a href="#/people">People</a><a id="fold" title="Open another folder">Open folder</a><a id="quit">Quit</a></nav><span id="stats"></span></header>
<canvas id="gl"></canvas><canvas id="nc"></canvas><div class="vig"></div>
<div class="hud" id="hud-bl">NODES <b id="hud-n">0</b><br>EDGES <b id="hud-e">0</b><br>SIGNAL <i id="hud-live">listening</i></div>
<div class="hud" id="hud-bm">drag <i>pan</i> / wheel <i>zoom</i> / drag node <i>poke</i> / click <i>open</i> / ask <i>recalls</i></div>
<div class="hud" id="hud-br">PULSES <b id="hud-p">0</b><br>RENDER <b id="hud-fps">0</b></div>
<div id="ttl"><b>CORTEX</b><span>how your notes think</span></div><div id="modes"><a data-m="recall">Recall</a><a data-m="live" class="on">Live</a><a data-m="dream">Dream</a></div>
<div id="res"></div>
<main id="m"></main>
<script>
const $=s=>document.querySelector(s),m=$('#m');
const esc=s=>String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const j=async u=>{const r=await fetch(u);if(!r.ok)throw new Error(u+' '+r.status);return r.json()};
const hl=s=>esc(s).replace(/\[(.*?)\]/g,'<b>$1</b>');
$('#q').addEventListener('keydown',e=>{if(e.key!=='Enter')return;
 if(document.body.classList.contains('neural')&&e.target.value.trim()){neuralSearch(e.target.value.trim());return}
 location.hash='#/s/'+encodeURIComponent(e.target.value)});
function neuralSearch(q){NEURAL.recall(q)}
async function search(q){$('#q').value=q;const d=await j('/api/search?q='+encodeURIComponent(q));
 m.innerHTML='<div class="lbl">'+d.results.length+' results for "'+esc(q)+'"</div>'+d.results.map(r=>{
  const href=r.kind==='person'?'#/p/'+encodeURIComponent(r.ref):(r.id?'#/n/'+r.id:'#');
  return '<div class="card"><span class="k">'+esc(r.kind)+'</span><a href="'+href+'">'+esc(r.title)+'</a><div class="snip">'+hl(r.snippet)+'</div></div>'}).join('')||'<div class="card">Nothing.</div>'}
function pills(a,f){return a.map(f).join('')||'<span class="snip">none</span>'}
// make [[wikilinks]] in a note body clickable: resolve each to its note id, leave unresolved ones as plain text
function linkifyBody(body,links){const map={};links.forEach(l=>{map[l.title]=l.id});
 return body.replace(/\[\[([^\]|]+)(?:\|([^\]]+))?\]\]/g,(m,t,alias)=>{const id=map[t.trim()];
  return id!=null?'<a href="#/n/'+id+'">'+(alias||t)+'</a>':m})}
async function note(id){const [d,g]=await Promise.all([j('/api/note/'+id),j('/api/graph/'+id)]);
 m.innerHTML='<h2>'+esc(d.title)+'</h2><div class="path">'+esc(d.path)+'</div>'+
 '<div id="nbhd"><div class="lbl">Neighborhood</div><svg id="g"></svg></div>'+
 '<div class="row"><div><div class="lbl">Backlinks ('+d.backlinks.length+')</div>'+pills(d.backlinks,x=>'<a class="pill" href="#/n/'+x.id+'">'+esc(x.title)+'</a>')+'</div>'+
 '<div><div class="lbl">Links out ('+d.links.length+') / People</div>'+pills(d.links,x=>'<a class="pill" href="#/n/'+x.id+'">'+esc(x.title)+'</a>')+pills(d.people,x=>'<a class="pill" style="border-color:var(--am)" href="#/p/'+encodeURIComponent(x)+'">'+esc(x)+'</a>')+'</div></div>'+
 '<div class="lbl">Body</div><pre>'+linkifyBody(esc(d.body),d.links.concat(d.backlinks))+'</pre>';graph(g)}
function graph(g){const s=$('#g'),W=s.clientWidth||900,H=440,cx=W/2,cy=H/2,N=g.nodes;
 const labelPx=Math.min(W*0.3,170),maxLbl=Math.max(7,Math.floor(labelPx/7.2)),rx=Math.max(50,W/2-labelPx-14),ry=H*0.42; // fit nodes + right-anchored labels inside W (was a fixed 1.9x stretch that clipped on mobile)
 const pos={},c=N.find(n=>n.type==='center'),o=N.filter(n=>n!==c);
 pos[c.id]={x:cx,y:cy};o.forEach((n,i)=>{const a=i/o.length*6.2832,f=i%2?.85:1;pos[n.id]={x:cx+Math.cos(a)*rx*f,y:cy+Math.sin(a)*ry*f}});
 let h='';g.links.forEach(l=>{const a=pos[l.source],b=pos[l.target];if(a&&b)h+='<line x1="'+a.x+'" y1="'+a.y+'" x2="'+b.x+'" y2="'+b.y+'" stroke="#0e5a70" stroke-width="1"/>'});
 N.forEach(n=>{const p=pos[n.id],col=n.type==='center'?'#f5a524':n.type==='person'?'#f5a524':'#22d3ee',r=n.type==='center'?9:5;
  const href=n.type==='person'?'#/p/'+encodeURIComponent(n.label):(n.nid?'#/n/'+n.nid:null);
  const t=(n.label.length>maxLbl?n.label.slice(0,maxLbl-1)+'~':n.label);
  const body='<circle cx="'+p.x+'" cy="'+p.y+'" r="'+r+'" fill="'+(n.type==='person'?'none':col)+'" stroke="'+col+'" stroke-width="1.5"/><text x="'+(p.x+r+4)+'" y="'+(p.y+4)+'" fill="'+col+'" font-size="10" font-family="monospace">'+esc(t)+'</text>';
  h+=href?'<a href="'+href+'" style="cursor:pointer">'+body+'</a>':body});
 s.innerHTML=h}
async function people(){const d=await j('/api/people');m.innerHTML='<div class="lbl">People ('+d.people.length+')</div>'+d.people.map(p=>'<div class="card"><a href="#/p/'+encodeURIComponent(p.name)+'">'+esc(p.name)+'</a> <span class="snip">'+esc([p.role,p.org].filter(Boolean).join(' / '))+'</span></div>').join('')}
async function person(n){const d=await j('/api/person/'+encodeURIComponent(n));
 m.innerHTML='<h2>'+esc(d.name)+'</h2><div class="path">'+esc([d.role,d.org].filter(Boolean).join(' / '))+'</div>'+(d.card?'<div class="card">'+esc(d.card)+'</div>':'')+
 (d.aliases?'<div class="lbl">Aliases</div><div class="snip">'+esc(d.aliases)+'</div>':'')+
 '<div class="lbl">Known facts</div>'+(d.facts.map((f,i)=>'<div class="card">'+esc(f)+'<div class="path">'+esc(d.sources[i]||'')+'</div></div>').join('')||'<div class="snip">none</div>')+
 '<div class="lbl">Mentioned in ('+d.notes.length+')</div>'+pills(d.notes,x=>'<a class="pill" href="#/n/'+x.id+'">'+esc(x.title)+'</a>')}
async function route(){const h=location.hash.slice(1)||'/',p=h.split('/');
 $('#res').classList.remove('on');
 if(h==='/'||h===''||h==='/neural'){NEURAL.show();return}NEURAL.hide();
 try{if(p[1]==='s')await search(decodeURIComponent(p.slice(2).join('/')));else if(p[1]==='n')await note(p[2]);else if(p[1]==='p')await person(decodeURIComponent(p.slice(2).join('/')));else if(p[1]==='people')await people();
 else m.innerHTML='<div class="lbl">Type a query and press Enter</div><div class="card">Your notes as a brain. SQLite + FTS5, local only.</div>'}
 catch(e){m.innerHTML='<div class="card">Error: '+esc(e.message)+'</div>'}}
/* ===== NEURAL view: hand-written force layout (Barnes-Hut) + signal cascade on canvas ===== */
const NEURAL=(()=>{
const cv=$('#nc'),glc=$('#gl');let gl=null;try{gl=glc.getContext('webgl2',{alpha:false,antialias:true})}catch(e){}
if(!gl){glc.style.display='none';cv.style.background='#03060c'}
const cx2=cv.getContext('2d',{alpha:!!gl}),RM=matchMedia('(prefers-reduced-motion: reduce)').matches;
const MAXP=1100,MAXR=160,SPAWN_P=0.2,IDLE_CAP=180,IDLE_ST=.5;
let W=0,H=0,DPR=1,running=false,loaded=false,raf=0;
let N=0,E=0,HL,X,Y,VX,VY,FX,FY,DEG,TYP,GRP,PH,EN,LAST,PIN,EA,EB,EL,ADJS,ADJ,KEY,LABEL,NID,keyIdx=new Map();
let anchors=[],cam={x:0,y:0,s:0.8},alpha=1,tNow=0,fps=60,fpsAcc=0,fpsN=0,spawnCnt=0,pps=0,ppsAcc=0,fireCnt=0,fps_shown=60;
const P={e:new Int32Array(MAXP),d:new Int8Array(MAXP),t:new Float32Array(MAXP),sp:new Float32Array(MAXP),st:new Float32Array(MAXP),n:0};
const R={x:new Float32Array(MAXR),y:new Float32Array(MAXR),a:new Float32Array(MAXR),c:new Uint8Array(MAXR),n:0};
// glow sprites (cyan, amber, white) pre-rendered once, drawn additively
const spr=[[34,211,238],[245,165,36],[225,245,255]].map(c=>{const s=document.createElement('canvas');s.width=s.height=64;const g=s.getContext('2d');
 const r=g.createRadialGradient(32,32,0,32,32,32);r.addColorStop(0,'rgba('+c+',1)');r.addColorStop(.18,'rgba('+c+',.55)');r.addColorStop(.5,'rgba('+c+',.12)');r.addColorStop(1,'rgba('+c+',0)');
 g.fillStyle=r;g.fillRect(0,0,64,64);return s});
const CSS_COL=['34,211,238','245,165,36','225,245,255'];

function size(){DPR=Math.min(devicePixelRatio||1,2);W=innerWidth;H=innerHeight;for(const k of [cv,glc]){k.width=W*DPR;k.height=H*DPR;k.style.width=W+'px';k.style.height=H+'px'}}

// ---- WebGL2 layer: every node and every edge in two draw calls, so the map has no node cap. Signals and labels stay on the 2D canvas above it. ----
const SIM_MAX=6000; // ponytail: above this the layout is a static cluster map, no physics on the main thread. A worker-run simulation is the upgrade.
let GLS=null,POS,EP,EIN=0,posDirty=true,STATIC=false,FIT=.8,FITS=.8;
function glInit(){
 const sh=(t,src)=>{const o=gl.createShader(t);gl.shaderSource(o,src);gl.compileShader(o);if(!gl.getShaderParameter(o,gl.COMPILE_STATUS))throw new Error(gl.getShaderInfoLog(o));return o};
 const pg=(v,f)=>{const o=gl.createProgram();gl.attachShader(o,sh(gl.VERTEX_SHADER,v));gl.attachShader(o,sh(gl.FRAGMENT_SHADER,f));gl.linkProgram(o);return o};
 const pn=pg(`#version 300 es
in vec2 q;in vec2 p;in vec2 dt;in float en;uniform vec2 cam;uniform vec2 vp;uniform float s;uniform float dim;uniform float dens;out vec2 uv;out vec4 col;
void main(){float hub=min(1.,dt.x/30.),r=(1.6+sqrt(min(dt.x,100.))*.9)*s*(1.+en*.9),d=max(r*(2.4+en*2.4),1.4);
gl_Position=vec4(((p-cam)*s+q*d)/vp*vec2(2,-2),0,1);uv=q;
vec3 c=dt.y>.5?vec3(.961,.647,.141):(hub>.55?vec3(.882,.961,1.):vec3(.133,.827,.933));col=vec4(c,min(1.,(.28+hub*.35)*dens+en*.85)*dim);}`,`#version 300 es
precision mediump float;in vec2 uv;in vec4 col;out vec4 o;
void main(){float r=length(uv);if(r>1.)discard;float g=r<.18?mix(1.,.55,r/.18):r<.5?mix(.55,.12,(r-.18)/.32):mix(.12,0.,(r-.5)/.5);o=vec4(col.rgb*g*col.a,1.);}`);
 const pe=pg(`#version 300 es
in vec2 p;uniform vec2 cam;uniform vec2 vp;uniform float s;void main(){gl_Position=vec4((p-cam)*s/vp*vec2(2,-2),0,1);}`,`#version 300 es
precision mediump float;uniform vec3 col;out vec4 o;void main(){o=vec4(col,1.);}`);
 const B=gl.ARRAY_BUFFER,nb=()=>gl.createBuffer();
 GLS={pn,pe,vaoN:gl.createVertexArray(),vaoE:gl.createVertexArray(),bQ:nb(),bP:nb(),bD:nb(),bEn:nb(),bE:nb()};
 const at=(prog,name,buf,n,div)=>{const l=gl.getAttribLocation(prog,name);gl.bindBuffer(B,buf);gl.enableVertexAttribArray(l);gl.vertexAttribPointer(l,n,gl.FLOAT,false,0,0);gl.vertexAttribDivisor(l,div)};
 gl.bindBuffer(B,GLS.bQ);gl.bufferData(B,new Float32Array([-1,-1,1,-1,-1,1,1,1]),gl.STATIC_DRAW);
 gl.bindVertexArray(GLS.vaoN);at(pn,'q',GLS.bQ,2,0);at(pn,'p',GLS.bP,2,1);at(pn,'dt',GLS.bD,2,1);at(pn,'en',GLS.bEn,1,1);
 gl.bindVertexArray(GLS.vaoE);at(pe,'p',GLS.bE,2,0);gl.bindVertexArray(null);
 gl.enable(gl.BLEND);gl.blendFunc(gl.ONE,gl.ONE)}
function glBuild(){if(!gl)return;if(!GLS)glInit();POS=new Float32Array(N*2);EP=new Float32Array(E*4);const D=new Float32Array(N*2),B=gl.ARRAY_BUFFER;
 for(let i=0;i<N;i++){D[i*2]=DEG[i];D[i*2+1]=TYP[i]}
 gl.bindBuffer(B,GLS.bD);gl.bufferData(B,D,gl.STATIC_DRAW);gl.bindBuffer(B,GLS.bP);gl.bufferData(B,POS,gl.DYNAMIC_DRAW);
 gl.bindBuffer(B,GLS.bEn);gl.bufferData(B,EN,gl.DYNAMIC_DRAW);gl.bindBuffer(B,GLS.bE);gl.bufferData(B,EP,gl.DYNAMIC_DRAW);posDirty=true}
function glDraw(){const B=gl.ARRAY_BUFFER,s=cam.s,u=(o,n)=>gl.getUniformLocation(o,n);
 gl.viewport(0,0,glc.width,glc.height);gl.clearColor(.012,.024,.047,1);gl.clear(gl.COLOR_BUFFER_BIT);
 if(posDirty||!STATIC){for(let i=0;i<N;i++){POS[i*2]=X[i];POS[i*2+1]=Y[i]}
  // static map: short edges go first, long ones after, each in a scattered order so a prefix of either is a fair sample
  const P=E%7919?7919:7907;let k=0;EIN=E;for(let pass=0;pass<(STATIC?2:1);pass++){for(let i=0;i<E;i++){const e=STATIC?(i*P)%E:i,a=EA[e],b=EB[e];
   if(STATIC&&((X[a]-X[b])**2+(Y[a]-Y[b])**2<9216)!==(pass===0))continue;const o=k++*4;EP[o]=X[a];EP[o+1]=Y[a];EP[o+2]=X[b];EP[o+3]=Y[b]}if(STATIC&&!pass)EIN=k}
  gl.bindBuffer(B,GLS.bP);gl.bufferSubData(B,0,POS);gl.bindBuffer(B,GLS.bE);gl.bufferSubData(B,0,EP);posDirty=false}
 gl.bindBuffer(B,GLS.bEn);gl.bufferSubData(B,0,EN);
 // edge brightness falls with how many edges are on screen, so 200,000 of them read as structure and not as a white sheet
 // zoomed out on a big brain only a sample of edges is drawn (all of them return as you zoom in), and packed nodes dim so hubs and firing nodes stand out
 // long edges cross the whole map, so at most 20,000 of them are drawn and they fade as you zoom in on one neighbourhood
 const z=Math.min(1,FIT/s),vis=EIN*z*z,M=Math.min(EIN,Math.ceil(EIN*Math.min(1,20000/(vis+1)))),MC=Math.min(E-EIN,20000),dens=STATIC?Math.max(.15,Math.min(1,.85*64*s*s)):1,
  ea=Math.max(.02,(.1+Math.min(.22,s*.08))*Math.min(1,Math.sqrt(3000/(Math.min(vis,20000)+1))))*Math.min(DPR,1.6);
 let o=GLS.pe;gl.useProgram(o);gl.uniform2f(u(o,'cam'),cam.x,cam.y);gl.uniform2f(u(o,'vp'),W,H);gl.uniform1f(u(o,'s'),s);gl.uniform3f(u(o,'col'),.078*ea,.47*ea,.588*ea);
 gl.bindVertexArray(GLS.vaoE);gl.drawArrays(gl.LINES,0,M*2);
 if(MC){const ec=Math.max(.006,ea*z*.6);gl.uniform3f(u(o,'col'),.078*ec,.47*ec,.588*ec);gl.drawArrays(gl.LINES,EIN*2,MC*2)}
 o=GLS.pn;gl.useProgram(o);gl.uniform2f(u(o,'cam'),cam.x,cam.y);gl.uniform2f(u(o,'vp'),W,H);gl.uniform1f(u(o,'s'),s);gl.uniform1f(u(o,'dim'),dimK);gl.uniform1f(u(o,'dens'),dens);
 gl.bindVertexArray(GLS.vaoN);gl.drawArraysInstanced(gl.TRIANGLE_STRIP,0,4,N);gl.bindVertexArray(null)}
// Static map for big brains: communities packed on a sunflower spiral (largest in the middle), members on a spiral inside each, hubs at the centre.
function galaxy(L){const cnt=new Int32Array(L),SP=8;for(let i=0;i<N;i++)cnt[GRP[i]]++;
 const ord=Array.from(cnt.keys()).filter(g=>cnt[g]).sort((a,b)=>cnt[b]-cnt[a]),gx=new Float32Array(L),gy=new Float32Array(L);let area=0,bound=1;
 ord.forEach((g,k)=>{const R=SP*Math.sqrt(cnt[g])+24,r=k?Math.sqrt(2*area)+R:0,a=k*2.39996;gx[g]=Math.cos(a)*r;gy[g]=Math.sin(a)*r;area+=R*R;bound=Math.max(bound,r+R)});
 const seen=new Int32Array(L);for(let i=0;i<N;i++){const g=GRP[i],k=seen[g]++,r=SP*Math.sqrt(k+.5),a=k*2.39996;X[i]=gx[g]+Math.cos(a)*r;Y[i]=gy[g]+Math.sin(a)*r;VX[i]=VY[i]=0}
 FITS=Math.min(W,H)/(2.15*bound)}

function build(d,keep){
 const old=keep?{X,Y,VX,VY,keyIdx}:null;
 N=d.nodes.length;E=d.edges.length;
 X=new Float32Array(N);Y=new Float32Array(N);VX=new Float32Array(N);VY=new Float32Array(N);FX=new Float32Array(N);FY=new Float32Array(N);
 DEG=new Int32Array(N);TYP=new Uint8Array(N);GRP=new Uint16Array(N);PH=new Float32Array(N*2);EN=new Float32Array(N);LAST=new Float32Array(N).fill(-9);PIN=new Uint8Array(N);HL=new Float32Array(N);
 KEY=new Array(N);LABEL=new Array(N);NID=new Array(N);const nk=new Map();
 const L=d.lobes||1;anchors=[];for(let g=0;g<L;g++){const a=g/L*6.2832+.4;anchors.push([Math.cos(a)*(g?300:0)*1.25,Math.sin(a)*(g?300:0)*.9])}
 const fresh=[];
 d.nodes.forEach((n,i)=>{KEY[i]=n.key;LABEL[i]=n.label;NID[i]=n.nid;DEG[i]=n.degree;TYP[i]=n.type==='person'?1:0;GRP[i]=Math.min(n.grp,L-1);nk.set(n.key,i);
  PH[i*2]=Math.random()*6.28;PH[i*2+1]=Math.random()*6.28;
  const o=old?old.keyIdx.get(n.key):undefined;
  if(o!==undefined){X[i]=old.X[o];Y[i]=old.Y[o];VX[i]=old.VX[o];VY[i]=old.VY[o]}
  else{const a=anchors[GRP[i]];X[i]=a[0]+(Math.random()-.5)*220;Y[i]=a[1]+(Math.random()-.5)*160;if(old)fresh.push(i)}});
 keyIdx=nk;
 EA=new Int32Array(E);EB=new Int32Array(E);EL=new Float32Array(E);
 const cnt=new Int32Array(N+1);
 d.edges.forEach((e,i)=>{EA[i]=e[0];EB[i]=e[1];cnt[e[0]]++;cnt[e[1]]++});
 ADJS=new Int32Array(N+1);for(let i=0;i<N;i++)ADJS[i+1]=ADJS[i]+cnt[i];
 ADJ=new Int32Array(ADJS[N]*1);const fill=ADJS.slice(0,N);
 for(let i=0;i<E;i++){ADJ[fill[EA[i]]++]=EB[i];ADJ[fill[EB[i]]++]=EA[i]}
 // edge index per adjacency slot not needed: pulses are keyed by edge, found by search below
 STATIC=N>SIM_MAX;
 if(STATIC)galaxy(L);else if(!old){alpha=1;for(let k=0;k<120;k++)step(1)}else{alpha=.5}
 P.n=0;R.n=0;glBuild();
 return fresh;
}

// ---- Barnes-Hut quadtree (flat typed arrays) ----
let QC=0,QX,QY,QH,QM,QSX,QSY,QB,QCH,STK=new Int32Array(256);
function qalloc(n){const cap=n*12+64;QX=new Float32Array(cap);QY=new Float32Array(cap);QH=new Float32Array(cap);QM=new Int32Array(cap);QSX=new Float32Array(cap);QSY=new Float32Array(cap);QB=new Int32Array(cap);QCH=new Int32Array(cap*4)}
function qnew(x,y,h){const c=QC++;QX[c]=x;QY[c]=y;QH[c]=h;QM[c]=0;QSX[c]=0;QSY[c]=0;QB[c]=-1;const b=c*4;QCH[b]=QCH[b+1]=QCH[b+2]=QCH[b+3]=-1;return c}
function qchild(c,q){const h=QH[c]*.5;return QCH[c*4+q]=qnew(QX[c]+((q&1)?h:-h),QY[c]+((q&2)?h:-h),h)}
function qinsert(i){let c=0,dep=0;const px=X[i],py=Y[i],cap=QM.length-2;
 for(;;){const first=QM[c]===0;QM[c]++;QSX[c]+=px;QSY[c]+=py;
  if(first){QB[c]=i;return}
  if(QB[c]>=0){if(dep>30||QC>=cap)return;const b=QB[c];QB[c]=-1;const q=(X[b]>QX[c]?1:0)|(Y[b]>QY[c]?2:0);const ch=QCH[c*4+q]>=0?QCH[c*4+q]:qchild(c,q);QM[ch]=1;QSX[ch]=X[b];QSY[ch]=Y[b];QB[ch]=b}
  if(QC>=cap)return;
  const q=(px>QX[c]?1:0)|(py>QY[c]?2:0);c=QCH[c*4+q]>=0?QCH[c*4+q]:qchild(c,q);dep++}}
function qbuild(){let a=1e9,b=1e9,c=-1e9,d=-1e9;for(let i=0;i<N;i++){const x=X[i],y=Y[i];if(x<a)a=x;if(x>c)c=x;if(y<b)b=y;if(y>d)d=y}
 QC=0;qnew((a+c)/2,(b+d)/2,Math.max(c-a,d-b)/2+1);for(let i=0;i<N;i++)qinsert(i)}

const REP=46,THETA2=0.81,LEN=26,SPRING=0.11;
function step(dt){if(!FX||!N)return;
 if(!QX||QX.length<N*12+64)qalloc(N);
 qbuild();
 FX.fill(0);FY.fill(0);
 for(let i=0;i<N;i++){const px=X[i],py=Y[i];let fx=0,fy=0,sp=1;STK[0]=0;
  while(sp){const c=STK[--sp],m=QM[c];if(!m)continue;
   const b=QB[c];
   if(b>=0){if(b===i)continue;const dx=px-X[b],dy=py-Y[b],d2=dx*dx+dy*dy+30,f=REP/d2;fx+=dx*f;fy+=dy*f;continue}
   const dx=px-QSX[c]/m,dy=py-QSY[c]/m,d2=dx*dx+dy*dy+30,s2=QH[c]*QH[c]*4;
   if(s2<THETA2*d2){const f=REP*m/d2;fx+=dx*f;fy+=dy*f}
   else{const o=c*4;for(let k=0;k<4;k++){const ch=QCH[o+k];if(ch>=0)STK[sp++]=ch}}}
  FX[i]=fx;FY[i]=fy}
 for(let e=0;e<E;e++){const a=EA[e],b=EB[e];let dx=X[b]-X[a],dy=Y[b]-Y[a];const d=Math.sqrt(dx*dx+dy*dy)+.01;EL[e]=d;
  const k=SPRING*(d-LEN)/d/Math.sqrt(Math.min(DEG[a],DEG[b]));dx*=k;dy*=k;FX[a]+=dx;FY[a]+=dy;FX[b]-=dx;FY[b]-=dy}
 if(RC&&RC.pull>0){const A=RC.A;for(const h of RC.hits){FX[h.i]+=(A[0]-X[h.i])*.05*h.s*RC.pull;FY[h.i]+=(A[1]-Y[h.i])*.05*h.s*RC.pull}}
 const drift=RM?0:.05,t=tNow;
 for(let i=0;i<N;i++){const an=anchors[GRP[i]];
  FX[i]+=(an[0]-X[i])*.0035-X[i]*.0006+Math.sin(t*.35+PH[i*2])*drift;
  FY[i]+=(an[1]-Y[i])*.0035-Y[i]*.0006+Math.cos(t*.29+PH[i*2+1])*drift;
  if(PIN[i]){VX[i]=VY[i]=0;continue}
  let vx=(VX[i]+FX[i]*dt*alpha)*.82,vy=(VY[i]+FY[i]*dt*alpha)*.82;const v=vx*vx+vy*vy;if(v>64){const k=8/Math.sqrt(v);vx*=k;vy*=k}
  VX[i]=vx;VY[i]=vy;X[i]+=vx*dt;Y[i]+=vy*dt}
 alpha=Math.max(RM?.03:.12,alpha*.992);
}

// ---- signals ----
let EIDX=null;function edgeMap(){EIDX=new Map();for(let e=0;e<E;e++){EIDX.set(EA[e]*N+EB[e],e);EIDX.set(EB[e]*N+EA[e],e)}}
function emit(a,b,st){if(!FX||!N||P.n>=MAXP)return;if(!EIDX)edgeMap();const e=EIDX.get(a*N+b);if(e===undefined)return;
 const i=P.n++;P.e[i]=e;P.d[i]=EA[e]===a?1:-1;P.t[i]=0;P.sp[i]=(.9+Math.random()*.7)*(RM?.35:1)*SPEED;P.st[i]=st;spawnCnt++;ppsAcc++}
function ring(i,c){if(RM||R.n>=MAXR)return;const r=R.n++;R.x[r]=X[i];R.y[r]=Y[i];R.a[r]=1;R.c[r]=c}
function fire(i,st,from){if(!FX||!N||i<0||i>=N)return;
 const gain=RM?.4:1;EN[i]=Math.min(1.6,EN[i]+(.55+Math.min(DEG[i],40)*.012)*st*gain);LAST[i]=tNow;fireCnt++;
 ring(i,TYP[i]?1:(DEG[i]>14?2:0));
 if(st<.14)return;
 const s0=ADJS[i],s1=ADJS[i+1],deg=s1-s0;if(!deg)return;
 const knee=RC?800:IDLE_CAP,lf=P.n<knee?1:Math.max(0,(MAXP-P.n)/(MAXP-knee));
 const pf=Math.min(.95,SPAWN_P+Math.min(deg,60)*.012)*(mode==='dream'?.15:1)*lf;
 for(let k=s0;k<s1;k++){const j=ADJ[k];if(j===from)continue;if(Math.random()<pf*st*(deg>12?.55:1.1))emit(i,j,st*(.72+Math.random()*.1))}
}
function spontaneous(dt){if(!FX||!N)return;if(P.n>IDLE_CAP)return;const rate=(RM?.8:1.6)*dt;let n=rate;while(n>0){if(Math.random()<n){let i=(Math.random()*N)|0;for(let t=0;t<3;t++){const j=(Math.random()*N)|0;if(DEG[j]>DEG[i])i=j}fire(i,IDLE_ST,-1)}n--}}
function arrive(i,st,from){if(tNow-LAST[i]<.35){EN[i]=Math.min(1.6,EN[i]+.12);return}fire(i,st,from)}
function updSignals(dt){if(!FX||!N)return;
 for(let i=0;i<P.n;){const e=P.e[i],len=EL[e]+1;P.t[i]+=P.sp[i]*dt*70/len;
  if(P.t[i]>=1){const to=P.d[i]>0?EB[e]:EA[e],from=P.d[i]>0?EA[e]:EB[e],st=P.st[i];
   const l=--P.n;P.e[i]=P.e[l];P.d[i]=P.d[l];P.t[i]=P.t[l];P.sp[i]=P.sp[l];P.st[i]=P.st[l];arrive(to,st,from);continue}
  i++}
 for(let r=0;r<R.n;){R.a[r]-=dt*1.6;if(R.a[r]<=0){const l=--R.n;R.x[r]=R.x[l];R.y[r]=R.y[l];R.a[r]=R.a[l];R.c[r]=R.c[l]}else r++}
 const dec=Math.exp(-dt*2.2),hd=Math.exp(-dt*(RC?.04:.7));for(let i=0;i<N;i++){if(HL[i]>.002){HL[i]*=hd;if(EN[i]<HL[i])EN[i]=HL[i]}if(EN[i]>.002&&EN[i]>HL[i])EN[i]=Math.max(HL[i],EN[i]*dec)}
}

// ---- render ----
let mode='live',prevMode='live',auto=false,idleT=performance.now(),SPEED=1,dimK=1,RC=null,since=0,pulseT=0,tick=[];
const dream={cur:-1,steps:0,next:0};
function setMode(m,isAuto){if(m==='recall'&&!RC){$('#q').focus();$('#q').select();return}
 if(m!=='recall'&&RC){RC=null;panel(false)}
 mode=m;auto=!!isAuto;if(m==='dream'){SPEED=.4}else SPEED=1;dream.cur=-1;
 document.querySelectorAll('#modes a').forEach(a=>a.classList.toggle('on',a.dataset.m===m));
 $('#hud-live').textContent=m==='dream'?(isAuto?'idle, consolidating':'dreaming'):m==='recall'?'recalling':'listening'}
function touch(){idleT=performance.now();if(auto&&mode==='dream')setMode('live')}
['mousemove','mousedown','wheel','keydown','touchstart'].forEach(ev=>addEventListener(ev,touch,{passive:true}));
document.querySelectorAll('#modes a').forEach(a=>a.addEventListener('click',()=>setMode(a.dataset.m)));
function panel(on,d){const r=$('#res');if(!on){r.classList.remove('on');return}
 r.innerHTML='<div class="h">recall: '+esc(d.q.slice(0,40))+'</div>'+d.sources.map(x=>'<a href="#/n/'+x.id+'">'+esc(x.title.slice(0,46))+'<i style="width:'+Math.round(x.score*100)+'%"></i></a>').join('');
 requestAnimationFrame(()=>r.classList.add('on'))}
async function recall(q){touch();let d;try{d=await j('/api/recall?q='+encodeURIComponent(q))}catch(e){return}
 if(!N)return;const hits=[];d.sources.forEach(x=>{const i=keyIdx.get(x.path);if(i!==undefined)hits.push({i,s:x.score,done:false})});
 prevMode=mode==='recall'?'live':mode;mode='recall';auto=false;SPEED=1;document.querySelectorAll('#modes a').forEach(a=>a.classList.toggle('on',a.dataset.m==='recall'));
 $('#hud-live').textContent='recalling';RC={t0:performance.now(),hits,A:[0,0],pull:0,fade:1,label:(d.sources[0]||{title:'no match'}).title.slice(0,40),d,panel:false}}
function randHub(){if(!N)return 0;let b=(Math.random()*N)|0;for(let k=0;k<12;k++){const j=(Math.random()*N)|0;if(DEG[j]>DEG[b])b=j}return b}
async function pulse(){if(!N)return;try{const d=await j('/api/pulse?since='+since);since=d.now;
 d.events.forEach((ev,k)=>{let idx=ev.match.map(p=>keyIdx.get(p)).filter(x=>x!==undefined);if(!idx.length)idx=[randHub()];
  idx.slice(0,5).forEach((i,m)=>setTimeout(()=>{if(mode==='dream')return;fire(i,1.15,-1);ring(i,2)},k*220+m*120));
  tick.unshift(ev.label);tick=tick.slice(0,3);$('#hud-live').textContent=tick[0]+(tick.length>1?' / '+tick[1]:'')})}catch(e){}}
function dreamTick(dt){if(!FX||!N)return;dream.next-=dt;if(dream.next>0)return;dream.next=.7+Math.random()*.8;
 if(dream.cur<0||dream.steps<=0){dream.cur=randHub();dream.steps=5+((Math.random()*6)|0)}
 const s0=ADJS[dream.cur],s1=ADJS[dream.cur+1];if(s1<=s0){dream.steps=0;return}
 let tot=0;for(let k=s0;k<s1;k++)tot+=DEG[ADJ[k]];let r=Math.random()*tot,nx=ADJ[s0];for(let k=s0;k<s1;k++){r-=DEG[ADJ[k]];if(r<=0){nx=ADJ[k];break}}
 emit(dream.cur,nx,.3);dream.cur=nx;dream.steps--}
function wrapA(a){while(a>Math.PI)a-=6.2832;while(a<-Math.PI)a+=6.2832;return a}
function recallUpdate(){if(!FX||!N)return;const t=(performance.now()-RC.t0)/1000;RC.t=t;
 if(t>=2.2&&!RC.panel){RC.panel=true;panel(true,RC.d)}
 let sx=0,sy=0,sw=0;RC.hits.forEach(h=>{sx+=X[h.i]*h.s;sy+=Y[h.i]*h.s;sw+=h.s});if(sw){RC.A=[sx/sw,sy/sw]}
 RC.hits.forEach((h,k)=>{if(!h.done&&t>=(RM?.2:1.4)+k*.13){h.done=true;HL[h.i]=Math.max(HL[h.i],.4+h.s*1.1);fire(h.i,.38+.4*h.s,-1);ring(h.i,2)}});
 RC.pull=Math.min(1,Math.max(0,(t-2.6)/1.2))*(t>11?Math.max(0,1-(t-11)/2):1);
 if(t<3&&!RM){cam.x+=(RC.A[0]-cam.x)*.02;cam.y+=(RC.A[1]-cam.y)*.02}
 if(!RM&&t<1.4){const a=-1.57+t/1.4*7.85,ox=W/2,oy=H/2,s=cam.s;for(let i=0;i<N;i++){const dx=(X[i]-cam.x)*s,dy=(Y[i]-cam.y)*s;if(Math.abs(wrapA(Math.atan2(dy,dx)-a))<.07&&EN[i]<.4)EN[i]=.4}}
 if(t>13){RC=null;panel(false);setMode(prevMode,false)}}
function drawRecall(c,s,ox,oy){const t=RC.t||0;
 if(!RM&&t<1.5){const a=-1.57+t/1.4*7.85,R=Math.max(W,H),cx=W/2,cy=H/2,g=c.createRadialGradient(cx,cy,0,cx,cy,R);g.addColorStop(0,'rgba(245,165,36,.0)');g.addColorStop(1,'rgba(245,165,36,.20)');
  c.fillStyle=g;c.beginPath();c.moveTo(cx,cy);c.arc(cx,cy,R,a-.22,a+.01);c.closePath();c.fill();c.strokeStyle='rgba(245,200,120,.5)';c.lineWidth=1;c.beginPath();c.moveTo(cx,cy);c.lineTo(cx+Math.cos(a)*R,cy+Math.sin(a)*R);c.stroke()}
 const th=Math.min(1,Math.max(0,(t-2.4)/1.2))*(t>11?Math.max(0,1-(t-11)/2):1);if(th<=0)return;
 const ax=RC.A[0]*s+ox,ay=RC.A[1]*s+oy;
 RC.hits.forEach((h,k)=>{const hx=X[h.i]*s+ox,hy=Y[h.i]*s+oy,mx=(hx+ax)/2+(ay-hy)*.18,my=(hy+ay)/2-(ax-hx)*.18;
  c.strokeStyle='rgba(245,165,36,'+((.15+.5*h.s)*th).toFixed(3)+')';c.lineWidth=(1+3.2*h.s)*Math.max(.7,s);c.beginPath();c.moveTo(hx,hy);c.quadraticCurveTo(mx,my,ax,ay);c.stroke();
  const u=RM?.5:((tNow*.55+k*.23)%1),bx=(1-u)*(1-u)*hx+2*u*(1-u)*mx+u*u*ax,by=(1-u)*(1-u)*hy+2*u*(1-u)*my+u*u*ay,d=(6+8*h.s)*Math.max(.8,s);
  c.globalAlpha=th*.9;c.drawImage(spr[2],bx-d,by-d,d*2,d*2);c.globalAlpha=1});
 const pr=1+.15*Math.sin(tNow*3),d=(22+16*th)*pr;c.globalAlpha=th;c.drawImage(spr[2],ax-d*1.6,ay-d*1.6,d*3.2,d*3.2);c.drawImage(spr[1],ax-d,ay-d,d*2,d*2);c.globalAlpha=1;
 if(!RM){const rr=((tNow*.8)%1);c.strokeStyle='rgba(245,200,120,'+((1-rr)*.5*th).toFixed(3)+')';c.beginPath();c.arc(ax,ay,10+rr*60,0,6.2832);c.stroke()}}
const lblCap=60;let hover=-1,drag=-1,dragMoved=0,panning=false,lastM=[0,0],downAt=[0,0],pulseLabel=null;
function w2sx(x){return (x-cam.x)*cam.s+W/2}function w2sy(y){return (y-cam.y)*cam.s+H/2}
function render(){if(!FX||!N||!EA)return;
 const c=cx2;c.setTransform(DPR,0,0,DPR,0,0);c.globalCompositeOperation='source-over';
 if(gl){glDraw();c.clearRect(0,0,W,H)}else{c.fillStyle='#03060c';c.fillRect(0,0,W,H)}
 c.globalCompositeOperation='lighter';
 const s=cam.s,ox=W/2-cam.x*s,oy=H/2-cam.y*s;
 // no WebGL2: the 2D path still draws edges and nodes (fine for a few thousand nodes)
 c.lineWidth=1;c.strokeStyle='rgba(20,120,150,'+(.1+Math.min(.22,s*.08))+')';c.beginPath();
 if(!gl)for(let e=0;e<E;e++){const a=EA[e],b=EB[e],ax=X[a]*s+ox,ay=Y[a]*s+oy,bx=X[b]*s+ox,by=Y[b]*s+oy;
  if((ax<0&&bx<0)||(ax>W&&bx>W)||(ay<0&&by<0)||(ay>H&&by>H))continue;c.moveTo(ax,ay);c.lineTo(bx,by)}
 c.stroke();
 if(hover>=0){c.strokeStyle='rgba(245,165,36,.55)';c.beginPath();for(let k=ADJS[hover];k<ADJS[hover+1];k++){const j=ADJ[k];c.moveTo(X[hover]*s+ox,Y[hover]*s+oy);c.lineTo(X[j]*s+ox,Y[j]*s+oy)}c.stroke()}
 // nodes
 if(!gl)for(let i=0;i<N;i++){const sx=X[i]*s+ox,sy=Y[i]*s+oy;if(sx<-40||sx>W+40||sy<-40||sy>H+40)continue;
  const en=EN[i],hub=Math.min(1,DEG[i]/30),r=(1.6+Math.sqrt(DEG[i])*.9)*s*(1+en*.9);
  const sp=TYP[i]?spr[1]:(hub>.55?spr[2]:spr[0]);
  c.globalAlpha=Math.min(1,.28+hub*.35+en*.85)*dimK;const d=r*(2.4+en*2.4);c.drawImage(sp,sx-d,sy-d,d*2,d*2)}
 c.globalAlpha=1;
 // rings
 c.lineWidth=1.2;for(let r=0;r<R.n;r++){const a=R.a[r],rad=(1-a)*34*s+4;c.strokeStyle='rgba('+CSS_COL[R.c[r]]+','+(a*.5).toFixed(3)+')';c.beginPath();c.arc(R.x[r]*s+ox,R.y[r]*s+oy,rad,0,6.2832);c.stroke()}
 // pulses with short trails
 c.lineCap='round';
 for(let i=0;i<P.n;i++){const e=P.e[i],a=P.d[i]>0?EA[e]:EB[e],b=P.d[i]>0?EB[e]:EA[e],t=P.t[i],t0=Math.max(0,t-.16);
  const ax=X[a],ay=Y[a],dx=X[b]-ax,dy=Y[b]-ay,px=(ax+dx*t)*s+ox,py=(ay+dy*t)*s+oy,tx=(ax+dx*t0)*s+ox,ty=(ay+dy*t0)*s+oy,st=P.st[i];
  const col=TYP[b]?CSS_COL[1]:(st>.7?CSS_COL[2]:CSS_COL[0]);
  c.strokeStyle='rgba('+col+','+(.18+st*.5).toFixed(2)+')';c.lineWidth=1.4*Math.max(.7,s);c.beginPath();c.moveTo(tx,ty);c.lineTo(px,py);c.stroke();
  const d=(5+st*5)*Math.max(.8,s);c.globalAlpha=.55+st*.45;c.drawImage(TYP[b]?spr[1]:(st>.7?spr[2]:spr[0]),px-d,py-d,d*2,d*2)}
 c.globalAlpha=1;
 if(RC)drawRecall(c,s,ox,oy);
 // labels: hover, hubs when zoomed
 c.globalCompositeOperation='source-over';c.font='11px ui-monospace,Menlo,monospace';c.textBaseline='middle';
 if(s>1.25){let n=0;for(let i=0;i<N&&n<lblCap;i++){if(DEG[i]<(s>2.4?8:18))continue;const sx=X[i]*s+ox,sy=Y[i]*s+oy;if(sx<0||sx>W||sy<0||sy>H)continue;
  c.fillStyle=TYP[i]?'rgba(245,165,36,.75)':'rgba(150,225,240,.7)';c.fillText(LABEL[i].slice(0,34),sx+8,sy);n++}}
 if(RC&&RC.t>2.6){const ax=RC.A[0]*s+ox,ay=RC.A[1]*s+oy;c.fillStyle='rgba(255,230,180,.95)';c.font='12px ui-monospace,Menlo,monospace';c.fillText('ANSWER  '+RC.label,ax+22,ay-18);c.font='11px ui-monospace,Menlo,monospace'}
 if(hover>=0){const sx=X[hover]*s+ox,sy=Y[hover]*s+oy,t=LABEL[hover].slice(0,60),w=c.measureText(t).width;
  c.fillStyle='rgba(4,8,15,.85)';c.fillRect(sx+10,sy-10,w+12,20);c.strokeStyle='#0e3a4a';c.strokeRect(sx+10.5,sy-9.5,w+11,19);
  c.fillStyle=TYP[hover]?'#f5a524':'#22d3ee';c.fillText(t,sx+16,sy)}
}

let lastT=0,hudT=0,pollT=0;
function frame(ts){
 if(!running)return;raf=requestAnimationFrame(frame);
 if(!FX||!N||!EA){lastT=ts;return}
 const dtr=Math.min(.05,(ts-lastT)/1000||.016);lastT=ts;tNow=ts/1000;
 fpsAcc+=dtr;fpsN++;
 const t0=performance.now();
 if(RC)recallUpdate();if(!STATIC)step(1);if(mode==='live'||mode==='recall')spontaneous(dtr*(RC?.4:1));else if(mode==='dream')dreamTick(dtr);
 dimK+=((mode==='dream'?.55:1)-dimK)*.04;
 if(mode==='live'&&!RC&&performance.now()-idleT>60000)setMode('dream',true);
 if(mode==='live'&&ts-pulseT>4000){pulseT=ts;pulse()}
 updSignals(dtr);render();
 const cost=performance.now()-t0;
 if(ts-hudT>500){fps_shown=Math.round(fpsN/fpsAcc);fpsN=0;fpsAcc=0;pps=Math.round(ppsAcc*1000/(ts-hudT));ppsAcc=0;hudT=ts;
  $('#hud-fps').textContent=fps_shown+' fps / '+cost.toFixed(1)+' ms';$('#hud-n').textContent=N;$('#hud-e').textContent=E;$('#hud-p').textContent=pps+'/s ('+P.n+' live)'}
 if(ts-pollT>20000){pollT=ts;poll()}
}
let lastNotes=null;
async function poll(){try{await j('/api/pulse?since='+Date.now()/1000);const s=await j('/api/stats');const sig=s.notes+':'+s.edges;if(lastNotes!==null&&sig!==lastNotes)await refresh(true);lastNotes=sig}catch(e){}}
async function refresh(burst){const d=await j('/api/graph');const fresh=build(d,true);EIDX=null;
 if(burst)fresh.forEach((i,k)=>setTimeout(()=>{fire(i,1.2,-1);ring(i,1)},k*120))}

// ---- interaction ----
function pick(mx,my){let best=-1,bd=1e9;const s=cam.s;for(let i=0;i<N;i++){const dx=w2sx(X[i])-mx,dy=w2sy(Y[i])-my,r=Math.max(7,(2+Math.sqrt(DEG[i]))*s*1.6),d=dx*dx+dy*dy;if(d<r*r&&d<bd){bd=d;best=i}}return best}
function s2w(mx,my){return [(mx-W/2)/cam.s+cam.x,(my-H/2)/cam.s+cam.y]}
cv.addEventListener('mousedown',e=>{downAt=lastM=[e.clientX,e.clientY];dragMoved=0;const i=pick(e.clientX,e.clientY);if(i>=0){drag=i;PIN[i]=1;alpha=Math.max(alpha,.5)}else panning=true});
addEventListener('mousemove',e=>{if(!running)return;const mx=e.clientX,my=e.clientY;
 if(drag>=0){const w=s2w(mx,my);X[drag]=w[0];Y[drag]=w[1];VX[drag]=VY[drag]=0;posDirty=true;alpha=Math.max(alpha,.45)}
 else if(panning){cam.x-=(mx-lastM[0])/cam.s;cam.y-=(my-lastM[1])/cam.s}
 else hover=e.target===cv?pick(mx,my):-1;
 dragMoved+=Math.abs(mx-lastM[0])+Math.abs(my-lastM[1]);lastM=[mx,my];cv.style.cursor=drag>=0||panning?'grabbing':(hover>=0?'pointer':'grab')});
addEventListener('mouseup',e=>{if(!running)return;
 if(drag>=0){PIN[drag]=0;if(Math.abs(e.clientX-downAt[0])+Math.abs(e.clientY-downAt[1])<5){openNode(drag)}else fire(drag,1,-1)}
 drag=-1;panning=false});
cv.addEventListener('wheel',e=>{e.preventDefault();const b=s2w(e.clientX,e.clientY),f=Math.exp(-e.deltaY*.0015);cam.s=Math.max(STATIC?FITS*.5:.15,Math.min(8,cam.s*f));
 cam.x=b[0]-(e.clientX-W/2)/cam.s;cam.y=b[1]-(e.clientY-H/2)/cam.s},{passive:false});
function openNode(i){location.hash=TYP[i]?'#/p/'+encodeURIComponent(LABEL[i]):(NID[i]?'#/n/'+NID[i]:'#/')}
addEventListener('resize',()=>{if(running)size()});

// ---- real data hook: search fires matching nodes, cascade spreads ----
function fireSearch(results){let hit=0;results.forEach((r,k)=>{const key=r.kind==='person'?'person:'+r.ref:r.ref,i=keyIdx.get(key);
  if(i!==undefined){hit++;setTimeout(()=>{fire(i,1.25,-1);ring(i,2)},k*90)}});return hit}

function show(){$('body').classList.add('neural');if(!loaded){loaded=true;size();
  j('/api/graph').then(d=>{build(d,false);
   cam.s=Math.min(W,H*1.4)/1150;
   if(N>0){let x0=1/0,y0=1/0,x1=-1/0,y1=-1/0;                 // fit the live graph to its real node bounds, so any size fills the view
    for(let i=0;i<N;i++){if(X[i]<x0)x0=X[i];if(X[i]>x1)x1=X[i];if(Y[i]<y0)y0=Y[i];if(Y[i]>y1)y1=Y[i]}
    cam.x=(x0+x1)/2;cam.y=(y0+y1)/2;
    cam.s=Math.max(.2,Math.min(Math.min(W/Math.max(x1-x0,1),H/Math.max(y1-y0,1))*.78,4))}
   if(STATIC)cam.s=FITS;FIT=cam.s;EIDX=null}).catch(e=>{loaded=false;$('#hud-p').textContent='graph load failed'})}else size();
 running=true;touch();lastT=performance.now();raf=requestAnimationFrame(frame)}
function hide(){running=false;cancelAnimationFrame(raf);$('body').classList.remove('neural')}
return {show,hide,fireSearch,recall,setMode,isLoaded:()=>N>0,info:()=>({N,E,EIN,STATIC,gl:!!gl,fps:fps_shown,s:cam.s}),
 // real cost of one full frame in ms, GPU included (readPixels waits for the draw to finish). In the console: NEURAL.bench()
 bench:(n=20)=>{const t=performance.now(),px=new Uint8Array(4);for(let i=0;i<n;i++){render();if(gl)gl.readPixels(0,0,1,1,gl.RGBA,gl.UNSIGNED_BYTE,px)}return +((performance.now()-t)/n).toFixed(2)},
 zoom:(k)=>{cam.s*=k}};
})();

const post=(u,b)=>fetch(u,{method:'POST',headers:{'X-Cortex':'1','Content-Type':'application/json'},body:JSON.stringify(b||{})}).then(r=>r.json());
$('#fold').addEventListener('click',async()=>{let p=(await post('/api/pick')).path;if(p===undefined)return;if(p===null)p=prompt('Full path of the folder to open');if(!p)return;
 $('#stats').textContent='indexing '+p+' ...';const r=await post('/api/open',{path:p});if(r.error){alert(r.error);return}location.hash='#/';location.reload()});
$('#quit').addEventListener('click',async()=>{await post('/api/quit');document.body.innerHTML='<main><div class="card">Cortex has quit. You can close this tab.</div></main>'});
j('/api/config').then(c=>{$('#fold').title='Open another folder (now: '+c.notes+')';if(c.app)$('#quit').style.display='inline'}).catch(()=>{});
addEventListener('hashchange',route);route();
j('/api/stats').then(s=>$('#stats').textContent=s.notes+' notes / '+s.people+' people / '+s.edges+' edges');
</script></body></html>"""


def check():
    global PORT
    PH = re.compile(r"(?<![\w$])\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}(?!\d)|[\w.+-]+@[\w-]+\.[\w.-]+")
    old_notes, old_db, old_scrub = brain.NOTES, brain.DB, brain.SCRUB

    def run(notes, dbfile, fn):
        brain.NOTES, brain.DB = Path(notes), Path(dbfile)
        brain.ingest(db())
        srv = serve(0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            fn(lambda p: urllib.request.urlopen(f"http://127.0.0.1:{srv.server_address[1]}{p}"))
        finally:
            srv.shutdown(); srv.server_close()

    try:
        with tempfile.TemporaryDirectory() as td:  # fixture with a planted phone and email to prove --scrub
            r = Path(td); (r / "n").mkdir()
            (r / "n/rae.md").write_text("---\nname: Rae Ostrander\ntype: person\nrole: tester\n---\n# Rae Ostrander\nCall 212-555-0142 or rae@example.com. See [[hub]].\n")
            (r / "n/hub.md").write_text("# Hub\nRae Ostrander tests things.\n")
            brain.SCRUB = True

            def fixture(get):
                assert not PH.search(get("/api/search?q=Rae").read().decode())
                assert not PH.search(get("/api/note/1").read().decode()) and not PH.search(get("/api/note/2").read().decode())
                assert not PH.search(get("/api/person/Rae%20Ostrander").read().decode())
                print("fixture: --scrub removes phone and email from every response")
            run(r / "n", r / "t.db", fixture)
        brain.SCRUB = False

        def demo(get):
            x = get("/"); page = x.read().decode(); assert x.status == 200
            assert '<canvas id="nc"' in page and "CORTEX" in page and "<title>Cortex</title>" in page
            assert not re.search(r"https?://|<script[^>]+src=|<link[^>]+href=|@import|url\(\s*['\"]?(?!#)", page), "external asset in page"
            ga = json.loads(get("/api/graph").read()); n = len(ga["nodes"])
            assert n >= 20 and len(ga["edges"]) >= 40 and all(0 <= a < n and 0 <= b < n for a, b in ga["edges"]), "graph"
            assert {x["grp"] for x in ga["nodes"]} and any(x["type"] == "person" for x in ga["nodes"])
            rc = json.loads(get("/api/recall?q=" + urllib.parse.quote("when does the Lichen Atlas go to press")).read())
            assert rc["sources"][0]["path"] == "projects/lichen-atlas.md" and rc["sources"][0]["score"] == 1.0, rc
            d = json.loads(get("/api/search?q=riso").read()); assert d["results"], d
            hit = next(h for h in d["results"] if h["id"])
            nt = json.loads(get(f"/api/note/{hit['id']}").read()); assert nt["body"] and nt["links"] + nt["backlinks"], nt
            g = json.loads(get(f"/api/graph/{hit['id']}").read()); assert len(g["nodes"]) >= 2 and g["links"]
            people = json.loads(get("/api/people").read())["people"]; assert len(people) >= 4
            p = json.loads(get("/api/person/" + urllib.parse.quote(people[0]["name"])).read()); assert p["facts"] and p["notes"], p
            pu = json.loads(get("/api/pulse?since=1").read()); assert pu["events"] and pu["events"][0]["match"], pu  # files are newer than epoch 1
            assert json.loads(get("/api/stats").read())["notes"] >= 20
            assert ga["total"] == n and json.loads(get("/api/config").read())["cortex"]                    # nothing held back from the map
            port = get("/api/stats").url.split(":")[2].split("/")[0]
            def raw(method, path, headers):
                r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method, headers=headers, data=b"{}" if method == "POST" else None)
                try: return urllib.request.urlopen(r).status
                except urllib.error.HTTPError as e: return e.code
            assert raw("GET", "/api/stats", {"Host": "evil.example"}) == 403                              # DNS rebinding cannot read notes
            assert raw("POST", "/api/open", {}) == 403 and raw("POST", "/api/quit", {"X-Cortex": "1"}) == 404   # no cross-site writes, no quit outside app mode
            try: get("/api/note/99999"); assert False
            except urllib.error.HTTPError as e: assert e.code == 404
            print(f"demo corpus: {n} nodes, {len(ga['edges'])} edges, recall #1 = {rc['sources'][0]['title']}, {len(people)} people")
        with tempfile.TemporaryDirectory() as td:
            run(old_notes, Path(td) / "d.db", demo)
    finally:
        brain.NOTES, brain.DB, brain.SCRUB = old_notes, old_db, old_scrub
    print("brain_app --check OK")


if __name__ == "__main__":
    a = brain.parse_args(sys.argv[1:])
    if a and a[0] == "--check":
        check()
    else:
        port = int(a[a.index("--port") + 1]) if "--port" in a else PORT
        host = a[a.index("--host") + 1] if "--host" in a else "127.0.0.1"
        if "--app" in a or (getattr(sys, "frozen", False) and not a):  # a downloaded build has no arguments: it is the app
            sys.exit(app_main(port))
        if not brain.NOTES.is_dir():
            sys.exit(f"cortex: notes folder not found: {brain.NOTES}\nPoint at one with --notes DIR or CORTEX_NOTES=DIR")
        if api_stats()["notes"] == 0:
            print(f"cortex: ingesting {brain.NOTES} ...", flush=True)
            brain.ingest(db())
        print(f"Cortex on http://{host}:{port}  (notes: {brain.NOTES})")
        serve(port, host).serve_forever()
