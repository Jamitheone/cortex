#!/usr/bin/env python3
"""Cortex: a local brain for a folder of notes, docs and code. SQLite + FTS5 store, incremental sync, ranked recall.
Usage: brain.py [--notes DIR] [--db FILE] [--scrub] ingest | sync | ask "who is X" | search "q" | stats | --check
Stdlib only. Notes folder: --notes, or CORTEX_NOTES, or ./notes next to this file. Db: --db, or CORTEX_DB, or ./cortex.db.
The db is derived data. Delete it any time and `ingest` rebuilds it. Your notes are only ever read, never written."""
import fnmatch, hashlib, json, math, os, re, sqlite3, sys, tempfile, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
NOTES = Path(os.environ.get("CORTEX_NOTES") or HERE / "notes").expanduser()
DB = Path(os.environ.get("CORTEX_DB") or HERE / "cortex.db").expanduser()
SCRUB = os.environ.get("CORTEX_SCRUB") == "1"  # redact phone numbers and emails in anything the app shows
SCHEMA_VERSION = 2  # bump to rebuild the (derived) db on schema change
SCHEMA = """
CREATE TABLE IF NOT EXISTS notes(id INTEGER PRIMARY KEY, path TEXT UNIQUE, stem TEXT, title TEXT, body TEXT);
CREATE TABLE IF NOT EXISTS people(id INTEGER PRIMARY KEY, name TEXT UNIQUE, org TEXT, role TEXT, aliases TEXT, card TEXT DEFAULT '', path TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS facts(id INTEGER PRIMARY KEY, subject TEXT, text TEXT, source TEXT, origin TEXT DEFAULT 'desc');
CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, mtime INTEGER, size INTEGER, sha TEXT);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS edges(src TEXT, dst TEXT, rel TEXT, UNIQUE(src,dst,rel));
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(kind UNINDEXED, ref UNINDEXED, title, slug, body, tokenize='porter unicode61');
"""
BM25_W = "bm25(fts, 0, 0, 6, 6, 1)"  # per-column weights: title and slug count 6x body
LINK = re.compile(r"\[\[([^\]|#]+)|\]\(([^)\s#]+?)\.md")
DOC_EXT = {".md", ".markdown", ".txt", ".rst", ".org"}
CODE_EXT = {".py", ".js", ".jsx", ".mjs", ".ts", ".tsx", ".go", ".rs", ".java", ".kt", ".swift", ".rb", ".php", ".c", ".h", ".cc", ".cpp", ".hpp",
            ".cs", ".sh", ".sql", ".html", ".css", ".lua", ".r", ".scala", ".dart"}
SKIP_DIRS = {"node_modules", "__pycache__", "venv", ".venv", "site-packages"}
MAX_BYTES = 512 * 1024  # ponytail: bigger files are bundles, dumps or lockfiles, not knowledge. Raise it if yours are real.
# ponytail: symbols and imports by regex, not a parser. Good for "where is X defined" and file-to-file edges in most
# languages; it will miss exotic syntax. Swap in a real parser per language if call graphs are ever needed.
SYMBOL = re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:pub\s+)?(?:public\s+|private\s+|static\s+)*"
                    r"(?:def|class|function|func|fn|struct|interface|enum|trait|type|const|let|var)\s+([A-Za-z_]\w+)", re.M)
IMPORT = re.compile(r"^\s*(?:from\s+([\w.]+)\s+import|import\s+([\w.]+)\s*$|(?:import|export)\b[^'\"\n]*from\s+['\"]([^'\"]+)['\"]"
                    r"|import\s+['\"]([^'\"]+)['\"]|.*\brequire\(\s*['\"]([^'\"]+)['\"]\s*\)|#include\s+\"([^\"]+)\"|use\s+([\w:]+))", re.M)


def configure(notes=None, db=None):
    global NOTES, DB
    if notes: NOTES = Path(notes).expanduser()
    if db: DB = Path(db).expanduser()


def parse_args(argv):
    """Pull --notes/--db/--scrub out of argv (the app shares this), apply them, return the remaining args."""
    global SCRUB
    rest, i = [], 0
    while i < len(argv):
        if argv[i] in ("--notes", "--db") and i + 1 < len(argv):
            configure(**{argv[i][2:]: argv[i + 1]}); i += 2
        elif argv[i] == "--scrub":
            SCRUB = True; i += 1
        else:
            rest.append(argv[i]); i += 1
    return rest


def _slug(path):
    """File stem as words, so a name like ada-vance.md is matchable as 'ada vance'."""
    return re.sub(r"[_\-.]+", " ", Path(path).stem)


def _chunks(body, lo=350, hi=900):
    """Passage windows for retrieval (long notes score poorly as one document). Split on blank lines/headings."""
    out, cur = [], ""
    for ln in body.splitlines():
        brk = not ln.strip() or ln.startswith("#")
        if cur and (len(cur) + len(ln) > hi or (brk and len(cur) >= lo)):
            out.append(cur.strip()); cur = ""
        cur += ln + "\n"
    if cur.strip():
        out.append(cur.strip())
    return out or [body]


def _fm(body):
    """Flat `key: value` pairs from a leading --- frontmatter block (what Obsidian writes). Lists like [a, b] stay strings."""
    m = re.match(r"---\s*\n(.*?)\n---", body, re.S)
    return {k.strip().lower(): v.strip().strip("\"'") for k, v in re.findall(r"^([\w-]+):[ \t]*(.*)$", m.group(1), re.M)} if m else {}


def _norm(s):
    return re.sub(r"[\s_\-]+", " ", s).strip().lower()


def connect(db):
    Path(db).parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(db, timeout=30)  # a sync run may write while CORTEX / a reader has the db open
    try:
        c.execute("PRAGMA journal_mode=WAL")
    except sqlite3.OperationalError:
        pass
    if c.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:  # derived data: rebuild, never migrate
        for t in ("notes", "people", "facts", "edges", "fts", "files", "meta"):
            c.execute(f"DROP TABLE IF EXISTS {t}")
        c.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    c.executescript(SCHEMA)
    return c


def _ignores(root):
    """Patterns from .cortexignore and .gitignore at the root. ponytail: root files only, no `!` negation, good for 95% of repos."""
    pats = []
    for fn in (".cortexignore", ".gitignore"):
        try:
            for ln in (Path(root) / fn).read_text(encoding="utf-8", errors="ignore").splitlines():
                ln = ln.strip()
                if ln and not ln.startswith(("#", "!")):
                    pats.append(ln.strip("/"))
        except OSError:
            pass
    return pats


def _ignored(rel, name, pats):
    return any(fnmatch.fnmatch(name, p) or fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(rel, p + "/*") for p in pats)


def _files(root):
    """Every note, doc and source file under root (DOC_EXT + CODE_EXT). Skips dot-folders (.obsidian, .git, .trash), dependency
    folders, anything .cortexignore / .gitignore names, and files over MAX_BYTES. Unreadable files are skipped, never fatal."""
    out, root, pats = [], Path(root), _ignores(root)
    for dp, dns, fns in os.walk(root):
        base = Path(dp).relative_to(root).as_posix()
        base = "" if base == "." else base + "/"
        dns[:] = sorted(d for d in dns if not d.startswith(".") and d not in SKIP_DIRS and not _ignored(base + d, d, pats))
        for fn in sorted(fns):
            p = Path(dp) / fn
            if p.suffix.lower() in DOC_EXT | CODE_EXT and not fn.startswith(".") and not _ignored(base + fn, fn, pats):
                try:
                    ok = p.is_file() and os.access(p, os.R_OK) and p.stat().st_size <= MAX_BYTES
                except OSError:
                    ok = False
                if ok:
                    out.append(p)
                elif not p.is_file() or not os.access(p, os.R_OK):
                    print(f"cortex: WARNING skipping unreadable or dangling path {p}", file=sys.stderr)
    return out


def _read(p):
    b = p.read_text(encoding="utf-8", errors="ignore")
    return "" if "\0" in b[:2048] else b  # binary that happens to carry a text extension


def _is_code(rel):
    return Path(rel).suffix.lower() in CODE_EXT


def _symbols(body, cap=60):
    """Names a source file defines, plus camelCase split apart, so 'graph context' finds getGraphContext."""
    names = list(dict.fromkeys(SYMBOL.findall(body)))[:cap]
    return " ".join(names + [re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", n) for n in names if re.search(r"[a-z][A-Z]", n)])


def _put_note(c, rel, body, replace=False):
    """One note -> notes row, passage chunks, and its description fact. replace=True drops the old rows first."""
    if replace:
        c.execute("DELETE FROM fts WHERE ref=? AND kind IN ('chunk','fact') ", (rel,))
        c.execute("DELETE FROM facts WHERE source=? AND origin='desc'", (rel,))
    stem, code = Path(rel).stem, _is_code(rel)
    m = None if code else re.search(r"^name:\s*(.+)$", body, re.M)
    h = None if code else re.search(r"^#\s+(.+)$", body, re.M)  # in code a leading "# ..." is a comment, not a heading
    title = (m or h).group(1).strip().strip("\"'") if (m or h) else (Path(rel).name if code else stem)
    slug = (_slug(rel) + " " + _symbols(body)) if code else _slug(rel)
    c.execute("INSERT OR REPLACE INTO notes(path,stem,title,body) VALUES(?,?,?,?)", (rel, stem, title, body))
    for ch in _chunks(body):
        c.execute("INSERT INTO fts VALUES('chunk',?,?,?,?)", (rel, title, slug, ch))
    if code:
        return
    d = re.search(r'^description:\s*"?(.+?)"?\s*$', body, re.M)
    if d:
        c.execute("INSERT INTO facts(subject,text,source,origin) VALUES(?,?,?,'desc')", (title, d.group(1), rel))
        c.execute("INSERT INTO fts VALUES('fact',?,?,?,?)", (rel, title, _slug(rel), d.group(1)))


def _derive(c):
    """Everything computed across notes: people (notes with `type: person` frontmatter), link edges, mention edges.
    Rebuilt wholesale on every ingest/sync: cheap, and it keeps the graph right when a note elsewhere is renamed or removed."""
    c.execute("DELETE FROM fts WHERE kind='person'")
    c.execute("DELETE FROM people")
    c.execute("DELETE FROM edges")
    keys, stems = {}, {}  # normalised file stem or title -> path, so [[Marisol Quenby]] finds marisol-quenby.md
    rows = c.execute("SELECT path, stem, title FROM notes ORDER BY path").fetchall()
    for path, stem, title in rows:
        if _is_code(path):
            stems.setdefault(stem, []).append(path)
        else:  # docs win [[links]]; a note called "brain" should not resolve to brain.py
            keys.setdefault(_norm(stem), path); keys.setdefault(_norm(title), path)
    for stem, ps in stems.items():
        if len(ps) == 1: keys.setdefault(_norm(stem), ps[0])
    for path, body in c.execute("SELECT path, body FROM notes").fetchall():
        if _is_code(path):  # import edges: a unique file of that name, else the one in the same folder, else nothing (never guess)
            here = path.rsplit("/", 1)[0] if "/" in path else ""
            for g in IMPORT.findall(body):
                spec = re.sub(r"\.(h|hpp|js|jsx|mjs|ts|tsx|py|css)$", "", next(x for x in g if x))
                name = [n for n in re.split(r"[./:\\]+", spec) if n]
                cands = stems.get(name[-1], []) if name else []
                tgt = cands[0] if len(cands) == 1 else next((p for p in cands if (p.rsplit("/", 1)[0] if "/" in p else "") == here), None)
                if tgt and tgt != path:
                    c.execute("INSERT OR IGNORE INTO edges VALUES(?,?,?)", (path, tgt, "imports"))
            continue
        fm = _fm(body)
        name = (fm.get("name") or "").strip()
        if fm.get("type", "").lower() == "person" and len(name) >= 3:
            al = ", ".join(a.strip() for a in fm.get("aliases", "").strip("[]").split(",") if a.strip())
            bits = "; ".join(x for x in (fm.get("role"), fm.get("org")) if x)
            card = f"{name}: {bits}" if bits else ""
            c.execute("INSERT OR IGNORE INTO people(name,org,role,aliases,card,path) VALUES(?,?,?,?,?,?)",
                      (name, fm.get("org", ""), fm.get("role", ""), al, card, path))
            c.execute("INSERT INTO fts VALUES('person',?,?,?,?)", (name, name, _slug(name), f"{fm.get('org','')} {fm.get('role','')} {al}"))
        for a, b in LINK.findall(body):
            tgt = keys.get(_norm((a or b).strip().split("/")[-1]))
            if tgt and tgt != path:
                c.execute("INSERT OR IGNORE INTO edges VALUES(?,?,?)", (path, tgt, "links_to"))
    for (name, own) in c.execute("SELECT name, path FROM people WHERE name LIKE '% %'").fetchall():
        for (path,) in c.execute("SELECT DISTINCT ref FROM fts WHERE kind='chunk' AND fts MATCH ?", (f'"{name}"',)).fetchall():
            if path != own:
                c.execute("INSERT OR IGNORE INTO edges VALUES(?,?,?)", (path, "person:" + name, "mentions"))


def _counts(c):
    return {t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("notes", "people", "facts", "edges")}


def _sig(p):
    st = p.stat()
    return int(st.st_mtime_ns // 1000), st.st_size


def _sha(b):
    return hashlib.sha1(b.encode("utf-8", "ignore")).hexdigest()


def ingest(c, root=None):
    """Full rebuild from the notes tree. One transaction: readers see the old brain or the new one, never half."""
    root = Path(root or NOTES)
    for t in ("notes", "people", "facts", "edges", "fts", "files"):
        c.execute(f"DELETE FROM {t}")
    for p in _files(root):
        body = _read(p)
        rel = p.relative_to(root).as_posix()
        _put_note(c, rel, body)
        c.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?)", (rel, *_sig(p), _sha(body)))
    _derive(c)
    c.execute("INSERT OR REPLACE INTO meta VALUES('synced_at',?)", (str(int(time.time())),))
    c.commit()
    return _counts(c)


FULL_REBUILD_OVER = 300  # more changed files than this and a full rebuild is the cheaper, safer path


def sync(c, root=None):
    """Incremental ingest: stat every note, re-read only files whose mtime/size moved and whose sha actually changed,
    drop notes whose file is gone, then re-derive. A no-op pass writes nothing.
    Returns {'added','changed','removed','mode'} where mode is 'noop' | 'sync' | 'full'."""
    root = Path(root or NOTES)
    known = {r[0]: (r[1], r[2], r[3]) for r in c.execute("SELECT path,mtime,size,sha FROM files")}
    if not known or not c.execute("SELECT 1 FROM notes LIMIT 1").fetchone():
        return {"added": len(_files(root)), "changed": 0, "removed": 0, "mode": "full", "counts": ingest(c, root)}
    cur, added, changed, touch = {}, [], [], []
    for p in _files(root):
        rel = p.relative_to(root).as_posix()
        cur[rel] = p
        sig = _sig(p)
        old = known.get(rel)
        if old and (old[0], old[1]) == sig:
            continue
        body = _read(p)
        sha = _sha(body)
        if old and old[2] == sha:
            touch.append((rel, *sig, sha))  # mtime moved, content did not
        else:
            (changed if old else added).append((rel, p, body, sig, sha))
    removed = [r for r in known if r not in cur]
    if not (added or changed or removed):
        if touch:  # mtime moved, bytes did not: remember the new stat so the next pass stays cheap
            c.executemany("INSERT OR REPLACE INTO files VALUES(?,?,?,?)", touch)
            c.commit()
        return {"added": 0, "changed": 0, "removed": 0, "mode": "noop"}
    if len(added) + len(changed) + len(removed) > FULL_REBUILD_OVER:
        return {"added": len(added), "changed": len(changed), "removed": len(removed), "mode": "full", "counts": ingest(c, root)}
    try:
        for rel, *rest in touch:
            c.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?)", (rel, *rest))
        for rel in removed:
            c.execute("DELETE FROM files WHERE path=?", (rel,))
            c.execute("DELETE FROM notes WHERE path=?", (rel,))
            c.execute("DELETE FROM fts WHERE ref=? AND kind IN ('chunk','fact')", (rel,))
            c.execute("DELETE FROM facts WHERE source=? AND origin='desc'", (rel,))
        for rel, p, body, sig, sha in added + changed:
            _put_note(c, rel, body, replace=True)
            c.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?)", (rel, *sig, sha))
        _derive(c)
        c.execute("INSERT OR REPLACE INTO meta VALUES('synced_at',?)", (str(int(time.time())),))
        c.commit()
    except Exception:
        c.rollback()
        raise
    return {"added": len(added), "changed": len(changed), "removed": len(removed), "mode": "sync", "counts": _counts(c)}


DEBUG = False
STOP = set("""a an the is are was were be been am do does did has have had of for to in on at by with from as it its this that these
those who whom whose what which when where why how s i me my we our you your he she they them his her their and or not no
go goes get tell about""".split())
# Score multipliers by location: (path prefix, factor for fact questions, factor for "who is" questions).
# Edit freely. Journal and daily notes mention far more than they define, so they rank below the notes that define things.
EXCLUDE = set()
PRIOR = [("journal/", 0.8, 0.35), ("archive/", 0.4, 0.3)]
DAILY = re.compile(r"(^|/)\d{4}-\d{2}-\d{2}\.md$")
PHONE = re.compile(r"(?<![\w$])(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?!\d)")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


def _stem(t):
    for suf in ("ing", "ed", "ly", "es", "s", "e"):
        if len(t) > len(suf) + 2 and t.endswith(suf):
            return t[:-len(suf)]
    return t


def _terms(text):
    text = re.sub(r"['’]s\b", "", text.lower())
    out = []
    for t in re.findall(r"\w+", text):
        if t not in STOP and t not in out:
            out.append(t)
    return out


def _q(text, terms=None):
    return " OR ".join(f'"{t}"' for t in (terms if terms is not None else re.findall(r"\w+", text.lower())))


def redact(txt):
    """Phone numbers and emails out, only when --scrub / CORTEX_SCRUB=1 (handy for a demo server on real notes)."""
    return EMAIL.sub("[email]", PHONE.sub("[phone]", txt)) if SCRUB else txt


def _clean(txt):
    return re.sub(r"\*\*|`", "", redact(txt)).strip()


def search(c, q, n=10, kind=None):
    sql = "SELECT kind, ref, title, snippet(fts,4,'[',']','...',12) FROM fts WHERE fts MATCH ?"
    args = [_q(q)]
    if kind:
        sql += " AND kind=?"; args.append(kind)
    return c.execute(sql + f" ORDER BY {BM25_W} LIMIT ?", args + [n]).fetchall()


def _prior(ref, who):
    if DAILY.match(ref):
        return 0.8 if not who else 0.35
    for pre, p_fact, p_who in PRIOR:
        if ref.startswith(pre):
            return p_who if who else p_fact
    return 1.0


SYN = {"school": ["student", "college", "university"], "price": ["pricing", "cost", "fee"], "cost": ["price", "pricing"],
       "live": ["located", "stored"], "blocked": ["block"], "number": ["phone"]}
PRICEQ = {"price", "cost", "pay", "paying", "paid", "fee", "rate", "charge", "much"}


def _evidence(chunks, terms, idf, syn, qtext, lead=(), k=3, width=240):
    """Best sentences across the note's matching passages, scored by IDF-weighted query-term hits. Numbers get a
    bonus for price questions and dates for 'when' questions (answer-type heuristic); first hit gets a lead bonus."""
    st = {}
    for t in terms:
        for v in [t] + syn.get(t, []):
            st[_stem(v)] = max(st.get(_stem(v), 0), idf[t])
    money = bool(PRICEQ & set(re.findall(r"\w+", qtext.lower())))
    when = bool(re.match(r"\s*when\b", qtext.lower()))
    units, seen = [], set()
    for text in chunks:
        for ln in text.splitlines():
            if len(ln) < 4 or ln.startswith(("---", "metadata:", "originSessionId")):
                continue
            ln = re.sub(r"^(description:\s*|[-*#>|\s]+)", "", ln.strip())
            for sent in (re.split(r"(?<=[.!?])\s+(?=[A-Z0-9*(\[])", ln) if len(ln) > 320 else [ln]):
                if sent not in seen:
                    seen.add(sent)
                    units.append((sent, {_stem(w) for w in re.findall(r"\w+", sent.lower())}))
    # local IDF: within this note a term that is in every sentence (the note's own subject) says little about which one answers
    U = len(units) or 1
    top = math.log(1 + (U + 0.5) / 0.5)
    loc = {s_: 0.4 + 0.6 * math.log(1 + (U - df + 0.5) / (df + 0.5)) / top for s_ in st for df in [sum(1 for _, h in units if s_ in h)]}
    scored = []
    for sent, have in units:
        sc = sum(w * loc[s_] for s_, w in st.items() if s_ in have)
        if not sc:
            continue
        if sent in lead:
            sc *= 1.5
        if money and re.search(r"\$\s?\d", sent):
            sc *= 1.5
        if when and re.search(r"\d{1,2}/\d{1,2}|\b20\d\d-\d\d-\d\d", sent):
            sc *= 1.3
        scored.append((-sc, len(scored), sent))
    scored.sort()
    out = []
    for _, _, sent in scored[:k]:
        if len(sent) > width:
            low = sent.lower()
            hits = [low.find(v) for v in st if low.find(v) >= 0]
            m = min(hits, default=0)
            a = max(0, m - width // 3)
            sent = ("..." if a else "") + sent[a:a + width] + "..."
        out.append(_clean(sent))
    return out


def _lead(body, n=3):
    """First sentences of the note proper (after frontmatter): the definition of what the note is about."""
    body = re.sub(r"\A---.*?\n---\s*", "", body, flags=re.S)
    out = []
    for ln in body.splitlines():
        ln = re.sub(r"^[-*#>|\s]+", "", ln.strip())
        if len(ln) > 3:
            out += re.split(r"(?<=[.!?])\s+(?=[A-Z0-9*(\[])", ln)
        if len(out) >= n:
            break
    return out[:n]


def _entities(question):
    """Capitalised / ALLCAPS words after the first word: names, orgs, acronyms. Weighted up (they carry the question)."""
    words = re.findall(r"[A-Za-z0-9]+(?:['\u2019]s)?", question)
    return {re.sub(r"['\u2019]s$", "", w).lower() for w in words[1:] if w[0].isupper() and w.lower() not in STOP}


def ask(c, question, n=5):
    """Returns {'person': name|None, 'facts': [text], 'sources': [path]}, best first.
    Ranking: FTS5 BM25 (title/slug columns weighted 6x), then re-scored per note by IDF-weighted term coverage,
    a boost when the note's file name matches the entity, and location priors (journal/daily notes
    are down-ranked, esp. for 'who is' questions). facts[i] is the evidence line(s) from sources[i]."""
    ql = question.lower()
    who = bool(re.match(r"\s*who(\s|'s|’s|$)", ql))
    person = card = None
    best = 0
    ppath = ""
    for name, al, cd, pp in c.execute("SELECT name,aliases,card,path FROM people"):
        for cand in [name] + [a.strip() for a in al.split(",")]:
            if len(cand) >= 4 and re.search(r"(?<!\w)" + re.escape(cand.lower()) + r"(?!\w)", ql) and len(cand) > best:
                person, card, best, ppath = name, cd, len(cand), pp
    terms = _terms(person if (who and person) else question) or _terms(question) or re.findall(r"\w+", ql)
    syn = {t: [v for v in SYN.get(t, [])] for t in terms}
    ents = _entities(question)
    N = max(1, c.execute("SELECT count(*) FROM notes").fetchone()[0])
    idf = {}
    for t in terms:
        try:
            df = c.execute("SELECT count(DISTINCT ref) FROM fts WHERE kind='chunk' AND fts MATCH ?", (f'"{t}"',)).fetchone()[0]
        except sqlite3.OperationalError:
            df = 0
        idf[t] = math.log(1 + (N - df + 0.5) / (df + 0.5)) * (2.0 if t in ents else 1.0)
    tot = sum(idf.values()) or 1.0
    allq = list(dict.fromkeys(terms + [v for t in terms for v in syn[t]]))
    rows = {}  # ref -> [(score, text)] best first; passages (chunk) and short summaries (fact) compete equally
    sql = f"SELECT ref, body, {BM25_W} FROM fts WHERE fts MATCH ? AND kind IN ('chunk','fact') ORDER BY {BM25_W} LIMIT 300"
    for ref, text, sc in c.execute(sql, (_q("", allq),)):
        if ref not in EXCLUDE:
            rows.setdefault(ref, []).append((-sc, text))
    ranked = []
    for ref, rs in rows.items():
        row = c.execute("SELECT stem, body FROM notes WHERE path=?", (ref,)).fetchone()
        if not row:
            continue
        stem, body = row
        sc = rs[0][0] + (0.25 * rs[1][0] if len(rs) > 1 else 0)
        have = {_stem(w) for w in re.findall(r"\w+", (stem.replace("_", " ") + " " + body).lower())}
        cov_doc = sum(w for t, w in idf.items() if any(_stem(v) in have for v in [t] + syn[t])) / tot
        pass_have = {_stem(w) for w in re.findall(r"\w+", (stem.replace("_", " ") + " " + rs[0][1]).lower())}
        cov_pass = sum(w for t, w in idf.items() if any(_stem(v) in pass_have for v in [t] + syn[t])) / tot
        cov = 0.5 * cov_doc + 0.5 * cov_pass
        slugs = {_stem(w) for w in re.findall(r"[a-z0-9]+", stem.lower())}
        sl = sum(w for t, w in idf.items() if any(_stem(v) in slugs for v in [t] + syn[t])) / tot
        mult = _prior(ref, who) * (0.35 + cov) ** 2 * (1 + 2.0 * sl)
        hub = re.match(r"(.*/)?(people|contacts|clients|team)/", ref)
        if hub and (who or any(_stem(e) in slugs for e in ents)):
            mult *= 1.5  # canonical note for a person/client named in the question
        if _is_code(ref) and {x.lower() for x in SYMBOL.findall(body)} & set(re.findall(r"\w+", ql)):
            mult *= 2.0  # the file that defines a symbol named in the question beats the files that only call it
        ranked.append((sc * mult, ref, rs))
        if DEBUG:
            print(f"  dbg {ref[:60]:60} raw={sc:6.2f} prior={_prior(ref, who):.2f} cov={cov:.2f} sl={sl:.2f} -> {sc*mult:6.2f}")
    ranked.sort(key=lambda r: -r[0])
    facts, sources, scores = [], [], []
    if who and person and card:
        facts.append(_clean(card)); sources.append(ppath); scores.append(ranked[0][0] if ranked else 1.0)
    for rsc, ref, rs in ranked:
        if len(sources) >= n:
            break
        if ref in sources:  # the person's own note is already the first source (card)
            continue
        body = c.execute("SELECT body FROM notes WHERE path=?", (ref,)).fetchone()
        body = body[0] if body else ""
        ev = _evidence([body[:20000]], terms, idf, syn, question, lead=_lead(body))
        d = re.search(r'^description:\s*"?(.+?)"?\s*$', body, re.M)
        if who and d and not any(_clean(d.group(1))[:60] in e for e in ev):
            ev.insert(0, _clean(d.group(1))[:300])
        facts.append(" | ".join(ev) if ev else _clean(rs[0][1][:200])); sources.append(ref); scores.append(round(float(rsc), 4))
    return {"person": person, "facts": facts, "sources": sources, "scores": scores}


def stats(c):
    return _counts(c)


def check():
    with tempfile.TemporaryDirectory() as td:
        r = Path(td)
        (r / "people").mkdir(); (r / "journal").mkdir(); (r / ".obsidian").mkdir()
        (r / "people/ada-vance.md").write_text("---\nname: Ada Vance\ntype: person\nrole: lead cartographer\norg: Tern Survey\naliases: [Ada]\n---\nSee [[Harbor Map]].\n")
        (r / "harbor-map.md").write_text("# Harbor Map\nAda Vance drafts the Harbor Map in blue ink. Ships on the 14th.\n")
        (r / "pancakes.md").write_text("# Pancakes\nunrelated pancakes\n")
        (r / ".obsidian/workspace.md").write_text("# hidden\nplugin state, never ingested\n")
        (r / "journal/2026-01-05.md").write_text("# Monday\nAda Vance Ada Vance Ada Vance mentioned in passing. Call 212-555-0100 or ada@example.com.\n")
        c = connect(r / "t.db")
        n = ingest(c, r)
        assert n["notes"] == 4 and n["people"] == 1, n                        # dot-folders skipped, person from frontmatter
        assert search(c, "pancakes")[0][1] == "pancakes.md"                   # search
        assert ("people/ada-vance.md", "harbor-map.md", "links_to") in c.execute("SELECT * FROM edges").fetchall()  # [[Harbor Map]] -> harbor-map.md
        assert ("harbor-map.md", "person:Ada Vance", "mentions") in c.execute("SELECT * FROM edges").fetchall()     # name mentioned
        a = ask(c, "who is Ada Vance")
        assert a["person"] == "Ada Vance" and a["sources"][0] == "people/ada-vance.md" and "cartographer" in a["facts"][0], a
        assert a["sources"].index("harbor-map.md") < a["sources"].index("journal/2026-01-05.md"), a  # journal down-ranked
        assert "212-555-0100" in " ".join(ask(c, "ada phone")["facts"]) and not SCRUB            # scrub is opt-in
        assert sync(c, r)["mode"] == "noop"                                    # incremental: unchanged tree is a no-op
        (r / "new.md").write_text("# New\nfresh kumquat note\n")
        sr = sync(c, r)
        assert sr["mode"] == "sync" and sr["added"] == 1 and search(c, "kumquat")[0][1] == "new.md", sr
        (r / "new.md").unlink()
        assert sync(c, r)["removed"] == 1 and not search(c, "kumquat")         # removal drops the note
        (r / "src").mkdir(); (r / "gen").mkdir()                               # code is knowledge too
        (r / "src/chart.py").write_text("# draws things\nimport inkwell\n\ndef plotHarborDepth(x):\n    return x\n")
        (r / "src/inkwell.py").write_text("BLUE = 1\n")
        (r / "gen/junk.py").write_text("def never(): pass\n"); (r / ".gitignore").write_text("gen/\n*.log\n")
        sync(c, r)
        assert ask(c, "where is plotHarborDepth")["sources"][0] == "src/chart.py"            # symbol lookup
        (r / "src/caller.py").write_text("from chart import plotHarborDepth\nplotHarborDepth(1); plotHarborDepth(2); plotHarborDepth(3)\n")
        sync(c, r)
        assert ask(c, "where is plotHarborDepth defined")["sources"][0] == "src/chart.py"    # definer outranks a heavier caller
        assert search(c, "harbor depth")[0][1] == "src/chart.py"                              # camelCase split
        assert ("src/chart.py", "src/inkwell.py", "imports") in c.execute("SELECT * FROM edges").fetchall()
        assert c.execute("SELECT title FROM notes WHERE path='src/chart.py'").fetchone()[0] == "chart.py"  # comment is not a title
        assert not c.execute("SELECT 1 FROM notes WHERE path LIKE 'gen/%'").fetchone()        # .gitignore honoured
        assert all("\\" not in p for (p,) in c.execute("SELECT path FROM notes"))            # posix paths on every OS
        c.close()  # Windows cannot delete a temp dir while the database file is still open
    d = NOTES  # bundled demo corpus
    if d.is_dir() and len(_files(d)) >= 20:
        with tempfile.TemporaryDirectory() as td:
            c = connect(Path(td) / "d.db"); n = ingest(c, d)
            assert n["notes"] >= 20 and n["edges"] >= 40 and n["people"] >= 4, n
            a = ask(c, "who is Marisol Quenby")
            assert a["person"] == "Marisol Quenby" and a["sources"][0].startswith("people/"), a
            assert ask(c, "when does the Lichen Atlas go to press")["sources"][0] == "projects/lichen-atlas.md"
            print("demo corpus:", n)
            c.close()
    print("brain --check OK")


if __name__ == "__main__":
    a = parse_args(sys.argv[1:])
    if not a or a[0] == "--check":
        check()
    else:
        c = connect(DB)
        if a[0] == "ingest":
            print(ingest(c))
        elif a[0] == "sync":
            print(sync(c))
        elif a[0] == "stats":
            print(stats(c))
        elif a[0] == "ask":
            print(json.dumps(ask(c, " ".join(a[1:])), indent=1))
        elif a[0] == "search":
            for r in search(c, " ".join(a[1:])): print(r)
        else:
            sys.exit(__doc__)
