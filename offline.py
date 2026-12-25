"""📴 Offline books for the phone app: a prepared bundle per book (every chapter's JSON exactly as the reader's
own endpoints answer it, dictionary / kanji / grammar answers for everything in the book, the read-along audio and
the UI itself), downloadable file by file with Range, plus /api/offline/sync to replay what was read offline.

See docs/offline-api.md. server.py calls setup(server_module) at start and handle(handler, method, path, query)
for every /api/offline/... request.
"""
import hashlib
import http.client
import io
import json
import os
import shutil
import threading
import time
import urllib.parse
from pathlib import Path

FORMAT = 1
KIND = "offline_book"
S = None                 # the server module (set by setup / handle)
_LOCK = threading.Lock()
_SYNC_LOCK = threading.Lock()
_JOB_BY_TID = {}         # tid -> job id (this process)

# rough bytes per character of book text, used before a bundle exists (measured on real books)
EST = {"text": 95, "dict": 60}


def enc(s):
    """encodeURIComponent: what the UI uses for every query value."""
    return urllib.parse.quote(str(s), safe="-_.!~*'()")


# ---------------------------------------------------------------- job queue (jobs.py when present, else a shim)

class _LocalJobs:
    """Same register() interface as jobs.py: fn(params, report), report(progress, msg, eta_s).
    One worker thread, one job at a time ("heavy"), dedupe on (kind, key) while queued/processing."""

    def __init__(self):
        self.fns, self.jobs, self.q, self.n = {}, {}, [], 0
        self.cv = threading.Condition()
        threading.Thread(target=self._run, daemon=True).start()

    def register(self, kind, fn):
        self.fns[kind] = fn

    def enqueue(self, kind, params, key=None, device_id=None):
        with self.cv:
            for j in self.jobs.values():
                if j["kind"] == kind and j["key"] == key and j["state"] in ("queued", "processing"):
                    return dict(j)
            self.n += 1
            j = {"id": self.n, "kind": kind, "key": key, "params": params, "state": "queued", "progress": 0.0,
                 "eta_s": None, "msg": "", "result": None, "error": None, "created": time.time(), "started": None,
                 "finished": None, "device_id": device_id}
            self.jobs[j["id"]] = j
            self.q.append(j["id"])
            self.cv.notify()
            return dict(j)

    def get(self, jid):
        j = self.jobs.get(int(jid))
        return dict(j) if j else None

    def _run(self):
        while True:
            with self.cv:
                while not self.q:
                    self.cv.wait()
                j = self.jobs[self.q.pop(0)]
            j.update(state="processing", started=time.time())

            def report(progress, msg="", eta_s=None, j=j):
                j.update(progress=round(float(progress), 4), msg=msg, eta_s=eta_s)
            try:
                j["result"] = self.fns[j["kind"]](j["params"], report)
                j.update(state="ready", progress=1.0)
            except Exception as ex:  # noqa: BLE001
                j.update(state="failed", error=str(ex)[:500])
            j["finished"] = time.time()


try:
    import jobs as J     # agent A's persistent queue
except ImportError:      # until it lands
    J = _LocalJobs()


def _enqueue(params, key, device_id=None):
    for name in ("enqueue", "submit", "add"):
        fn = getattr(J, name, None)
        if fn:
            try:
                return fn(KIND, params, key=key, device_id=device_id)
            except TypeError:
                return fn(KIND, params)
    raise RuntimeError("jobs module has no enqueue()")


def _job(jid):
    fn = getattr(J, "get", None)
    try:
        return fn(jid) if fn and jid is not None else None
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- calling the reader's own endpoints in-process

def call(method, path, body=None, now=None):
    """Run one request through server.H.route exactly as a loopback client would, without a socket.
    -> (status, headers dict, body bytes). `now` makes a write happen at that time (synced offline events)."""
    h = object.__new__(S.H)
    raw = b"" if body is None else json.dumps(body, ensure_ascii=False).encode()
    hd = http.client.HTTPMessage()
    hd["Content-Length"] = str(len(raw))
    if body is not None:
        hd["Content-Type"] = "application/json"
    h.path, h.headers, h.command = path, hd, method
    h.request_version, h.requestline = "HTTP/1.1", f"{method} {path} HTTP/1.1"
    h.rfile, h.wfile = io.BytesIO(raw), io.BytesIO()
    h.client_address = ("127.0.0.1", 0)
    h.offline_now = now
    out = {"status": None, "headers": {}}
    h.send_response = lambda code, msg=None: out.update(status=code)
    h.send_header = lambda k, v: out["headers"].__setitem__(k, v)
    h.end_headers = lambda: None
    try:
        h.route(method)
    except Exception as ex:  # noqa: BLE001
        return 500, {}, json.dumps({"error": str(ex)}).encode()
    return out["status"], out["headers"], h.wfile.getvalue()


def call_json(path):
    st, _h, b = call("GET", path)
    return st, (json.loads(b) if b else None)


# ---------------------------------------------------------------- bundle building

def root():
    return Path(S.DATA) / "offline"


def bdir(tid):
    return root() / f"book_{int(tid)}"


def keep_days():
    return int(S.CFG.get("offline_keep_days") or 60)


def sha256_file(f):
    h = hashlib.sha256()
    with open(f, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


AUDIO_CT = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".m4b": "audio/mp4", ".aac": "audio/aac", ".ogg": "audio/ogg",
            ".opus": "audio/ogg", ".flac": "audio/flac", ".wav": "audio/wav"}


def _ctype(path):
    ext = Path(path).suffix.lower()
    return AUDIO_CT.get(ext) or {".json": "application/json; charset=utf-8", ".html": "text/html; charset=utf-8",
                                 ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif",
                                 ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}.get(ext, "application/octet-stream")


def _link_or_copy(src, dst):
    try:
        os.link(src, dst)        # same disk: no second copy of a 500 MB audiobook
    except OSError:
        shutil.copy2(src, dst)


def define_keys(t):
    """The /api/define and /api/define_ja requests loadDefs() builds for token t (index.html)."""
    word = t.get("d") or t.get("w") or t.get("s")
    return (f"/api/define?d={enc(t.get('d') or '')}&s={enc(t['s'])}&w={enc(t['w'])}&r={enc(t.get('r') or '')}",
            f"/api/define_ja?w={enc(word)}&r={enc(t.get('r') or '')}")


def say_request(t):
    """bindSay(): -> (request key, word, reading param or '')."""
    w = (t.get("d") or t["s"]) if t.get("kana") else (t.get("d") or t.get("w") or t["s"])
    rd = w if t.get("kana") else ""
    return f"/api/word_audio?w={enc(w)}" + (f"&r={enc(rd)}" if rd else ""), w, rd


def build(params, report=lambda *a, **k: None):
    """The offline_book job: build <DATA>/offline/book_<tid>/ (into a temp folder, swapped in when verified)."""
    tid, with_audio = int(params["tid"]), bool(params.get("audio", True))
    t0 = time.time()
    with S.db() as c:
        t = c.execute("SELECT id, title, kind, removed FROM texts WHERE id=?", (tid,)).fetchone()
        if not t or t["removed"]:
            raise ValueError("no such book")
        n_ch = c.execute("SELECT COUNT(*) FROM chapters WHERE text_id=?", (tid,)).fetchone()[0]
        parts = c.execute("SELECT part, path FROM book_audio WHERE text_id=? ORDER BY part", (tid,)).fetchall()
    multi = t["kind"] in S.MULTI
    root().mkdir(parents=True, exist_ok=True)
    tmp = root() / f".book_{tid}.building"
    shutil.rmtree(tmp, ignore_errors=True)
    (tmp / "api").mkdir(parents=True)
    routes, ctypes = {}, {}

    def put(rel, data, key=None):
        f = tmp / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)
        if key:
            routes[key] = rel

    def get_raw(path):
        st, hd, b = call("GET", path)
        if st != 200:
            raise RuntimeError(f"{path}: HTTP {st} {b[:200]!r}")
        return hd, b

    # 1. every chapter, exactly as GET /api/texts/<tid>?ch=<n> answers it
    chapters = []
    chs = range(n_ch) if multi else [None]
    for k, ch in enumerate(chs):
        key = f"/api/texts/{tid}" + (f"?ch={ch}" if ch is not None else "")
        _hd, b = get_raw(key)
        put(f"api/texts_{tid}_ch{ch}.json" if ch is not None else f"api/texts_{tid}.json", b, key)
        chapters.append(json.loads(b))
        el = time.time() - t0
        report(0.35 * (k + 1) / len(chs), f"chapter {k + 1}/{len(chs)}", round(el / (k + 1) * (len(chs) - k - 1) * 2.5))
    if multi:
        _hd, b = get_raw(f"/api/texts/{tid}")
        put(f"api/texts_{tid}.json", b, f"/api/texts/{tid}")
    _hd, b = get_raw(f"/api/book_info/{tid}")
    put(f"api/book_info_{tid}.json", b, f"/api/book_info/{tid}")
    _hd, b = get_raw("/api/texts")
    row = next((x for x in json.loads(b) if x.get("id") == tid), None)
    put("api/texts_list_item.json", json.dumps(row, ensure_ascii=False).encode())
    _hd, b = get_raw("/api/weak")
    put("api/weak.json", b, "/api/weak")
    st, hd, b = call("GET", f"/api/cover/{tid}")
    if st == 200:
        ext = {"image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}.get(hd.get("Content-Type"), ".jpg")
        put("cover" + ext, b, f"/api/cover/{tid}")
        ctypes["cover" + ext] = hd.get("Content-Type", "image/jpeg")

    # 2. what the popups ask for: words, kanji, sentence grammar
    toks = [x for d in chapters for s in d["sentences"] for x in s["toks"]]
    sents = list(dict.fromkeys(s["text"] for d in chapters for s in d["sentences"]))
    dict_t, kanji_t, gram_t, says = {}, {}, {}, {}
    words = [x for x in toks if x.get("w") and not x.get("name")]
    keys = list(dict.fromkeys(k for x in words for k in define_keys(x)))
    for x in toks:
        if x.get("w"):
            k, w, rd = say_request(x)
            says.setdefault(k, (w, rd))
    for k, key in enumerate(keys):
        st, d = call_json(key)
        if st == 200:
            dict_t[key] = d
        if k % 500 == 0:
            report(0.35 + 0.2 * k / max(1, len(keys)), f"dictionary {k}/{len(keys)}")
    kanji = list(dict.fromkeys(ch for x in toks if x.get("k") and not x.get("name") for ch, v in x["k"].items() if v))
    kanji_err = 0
    for k, ch in enumerate(kanji):
        key = f"/api/kanji?k={enc(ch)}"
        st, d = call_json(key)
        if st == 200:
            kanji_t[key] = d
        else:
            kanji_err += 1
        if k % 100 == 0:
            report(0.55 + 0.1 * k / max(1, len(kanji)), f"kanji {k}/{len(kanji)}")
    points = set()
    for k, s in enumerate(sents):
        key = f"/api/grammar?text={enc(s)}"
        st, d = call_json(key)
        if st == 200:
            gram_t[key] = d
            points.update(m["point"] for m in d.get("matches", []))
        if k % 200 == 0:
            report(0.65 + 0.2 * k / max(1, len(sents)), f"grammar {k}/{len(sents)}")
    point_err, direct, done = 0, sorted(points), set()
    for depth, todo in ((0, direct), (1, None)):
        if todo is None:      # one level of "related" points (the card's related buttons)
            todo = sorted({r["point"] for k, d in gram_t.items() if k.startswith("/api/grammar/point?")
                           for r in d.get("related", []) if isinstance(r, dict) and r.get("point")} - done)
        for pt in todo:
            done.add(pt)
            key = f"/api/grammar/point?point={enc(pt)}"
            st, d = call_json(key)
            if st == 200:
                gram_t[key] = d
            else:
                point_err += 1
    points = done
    put("dict.json", json.dumps(dict_t, ensure_ascii=False, separators=(",", ":")).encode())
    put("kanji.json", json.dumps(kanji_t, ensure_ascii=False, separators=(",", ":")).encode())
    put("grammar.json", json.dumps(gram_t, ensure_ascii=False, separators=(",", ":")).encode())

    # 3. word recordings already cached on the Mac (no downloading here)
    wdir = Path(S.AUDIO_CACHE) / "words"
    n_words = 0
    for key, (w, rd) in says.items():
        reading = S.hira(rd) if rd else S.word_reading(w)
        h = hashlib.sha1(f"{w}|{reading}".encode()).hexdigest()[:16]
        mp3 = wdir / f"{h}.mp3"
        if mp3.exists():
            rel = f"words/{h}.mp3"
            if not (tmp / rel).exists():
                (tmp / "words").mkdir(exist_ok=True)
                shutil.copy2(mp3, tmp / rel)
            routes[key] = rel
            ctypes[rel] = "audio/mpeg"
            n_words += 1
    report(0.88, "audio")

    # 4. read-along audio (original files) and the UI
    if with_audio:
        (tmp / "audio").mkdir(exist_ok=True)
        for r in parts:
            src = Path(r["path"])
            if not src.is_file() or src.suffix.lower() not in S.AUDIO_EXT:
                raise RuntimeError(f"audio part {r['part']} missing")
            rel = f"audio/{r['part']}{src.suffix.lower()}"
            _link_or_copy(src, tmp / rel)
            routes[f"/api/book_audio/{tid}/{r['part']}"] = rel
            ctypes[rel] = AUDIO_CT.get(src.suffix.lower(), "audio/mpeg")
    ui = (Path(S.HERE) / "index.html").read_bytes()
    put("index.html", ui)

    # 5. manifest, verified
    report(0.92, "checking")
    files = []
    for f in sorted(p for p in tmp.rglob("*") if p.is_file()):
        rel = f.relative_to(tmp).as_posix()
        files.append({"path": rel, "bytes": f.stat().st_size, "sha256": sha256_file(f)})
    man = {"format": FORMAT, "tid": tid, "title": t["title"], "kind": t["kind"], "built": time.time(),
           "anki_snapshot": S.IX.built, "index_version": hashlib.sha256(ui).hexdigest()[:12], "audio": with_audio,
           "files": files, "total_bytes": sum(x["bytes"] for x in files), "routes": routes,
           "tables": ["dict.json", "kanji.json", "grammar.json"], "content_types": ctypes,
           "counts": {"chapters": len(chapters), "sentences": len(sents), "define": len(dict_t), "kanji": len(kanji_t),
                      "kanji_failed": kanji_err, "grammar": len(sents), "grammar_points": len(points) - point_err,
                      "word_audio": n_words},
           "expires": time.time() + keep_days() * 86400}
    for x in files:      # re-read everything before it's offered
        if sha256_file(tmp / x["path"]) != x["sha256"]:
            raise RuntimeError(f"verify failed: {x['path']}")
    (tmp / "manifest.json").write_text(json.dumps(man, ensure_ascii=False, indent=1), encoding="utf-8")
    with _LOCK:
        final = bdir(tid)
        old = root() / f".book_{tid}.old"
        shutil.rmtree(old, ignore_errors=True)
        if final.exists():
            final.rename(old)
        tmp.rename(final)
        shutil.rmtree(old, ignore_errors=True)
    report(1.0, "ready", 0)
    return {"tid": tid, "total_bytes": man["total_bytes"], "files": len(files), "built": man["built"],
            "seconds": round(time.time() - t0, 1)}


def manifest(tid):
    f = bdir(tid) / "manifest.json"
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _sizes(man):
    out = {"text": 0, "dict": 0, "audio": 0}
    for x in man["files"]:
        p = x["path"]
        k = "audio" if p.startswith("audio/") else "dict" if p.split("/")[0] in ("dict.json", "kanji.json", "grammar.json", "words") else "text"
        out[k] += x["bytes"]
    return out


def estimate(tid, audio=True):
    man = manifest(tid)
    if man and (man.get("audio") or not audio):
        parts = _sizes(man)
        if not audio:
            parts["audio"] = 0
        return {"tid": tid, "bytes": sum(parts.values()), "parts": parts, "ready": True, "built": man["built"]}
    with S.db() as c:
        t = c.execute("SELECT kind, body FROM texts WHERE id=? AND removed IS NULL", (tid,)).fetchone()
        if not t:
            return None
        chars = c.execute("SELECT COALESCE(SUM(chars),0) FROM chapters WHERE text_id=?", (tid,)).fetchone()[0] \
            if t["kind"] in S.MULTI else len(t["body"] or "")
        paths = [r[0] for r in c.execute("SELECT path FROM book_audio WHERE text_id=?", (tid,))]
    ab = sum(Path(p).stat().st_size for p in paths if Path(p).is_file()) if audio else 0
    ui = (Path(S.HERE) / "index.html").stat().st_size
    parts = {"text": chars * EST["text"] + ui, "dict": chars * EST["dict"], "audio": ab}
    return {"tid": tid, "bytes": sum(parts.values()), "parts": parts, "ready": False}


def listing(device=None):
    out = []
    if root().exists():
        for d in sorted(root().glob("book_*")):
            man = manifest(d.name[5:]) if d.name[5:].isdigit() else None
            if not man:
                continue
            out.append({"tid": man["tid"], "title": man["title"], "state": "ready", "bytes": man["total_bytes"],
                        "files": len(man["files"]), "built": man["built"], "audio": man.get("audio", False),
                        "index_version": man.get("index_version"),
                        "expires": man.get("expires") or man["built"] + keep_days() * 86400})
    have = {x["tid"] for x in out}
    for tid, jid in list(_JOB_BY_TID.items()):
        j = _job(jid)
        if not j or (device and j.get("device_id") not in (None, device)):
            continue
        row = next((x for x in out if x["tid"] == tid), None)
        if row is None and j.get("state") in ("queued", "processing", "failed"):
            row = {"tid": tid, "title": None, "state": j["state"], "bytes": None, "built": None, "expires": None}
            out.append(row)
        if row is not None:
            row["job"] = {k: j.get(k) for k in ("id", "state", "progress", "eta_s", "msg", "error")}
            if j.get("state") in ("queued", "processing") and tid in have:
                row["state"] = "updating"
    return {"bundles": out}


def prune():
    """Drop bundles past their retention (they can be prepared again)."""
    now = time.time()
    for d in root().glob("book_*") if root().exists() else []:
        man = manifest(d.name[5:]) if d.name[5:].isdigit() else None
        if man and (man.get("expires") or man["built"] + keep_days() * 86400) < now:
            shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------- sync: replay what was read offline

def _ensure_table(c):
    c.execute("""CREATE TABLE IF NOT EXISTS offline_events(key TEXT PRIMARY KEY, device_id TEXT, type TEXT,
                 tid INTEGER, ch INTEGER, idx TEXT, ts REAL, applied REAL, result TEXT)""")


def _ev_key(device, e):
    idx = e.get("idx")
    sig = [device or "", e.get("type"), e.get("tid"), e.get("ch"), idx, repr(float(e.get("ts") or 0))]
    if e.get("type") == "lookup":
        sig.append(json.dumps(e.get("body") or {}, sort_keys=True, ensure_ascii=False))
    return hashlib.sha1(json.dumps(sig, ensure_ascii=False).encode()).hexdigest()


def sync(b):
    device = str(b.get("device_id") or "")
    events = b.get("events") or []
    applied, skipped, errors, tids = 0, 0, [], set()
    order = sorted(range(len(events)), key=lambda i: float(events[i].get("ts") or 0))
    with _SYNC_LOCK:
        for i in order:
            e = events[i]
            try:
                typ, ts = e.get("type"), float(e["ts"])
                key = _ev_key(device, e)
                with S.db() as c:
                    _ensure_table(c)
                    if c.execute("SELECT 1 FROM offline_events WHERE key=?", (key,)).fetchone():
                        skipped += 1
                        if e.get("tid") is not None:
                            tids.add(int(e["tid"]))
                        continue
                result = _apply(typ, e, ts)
                with S.db() as c:
                    c.execute("INSERT OR IGNORE INTO offline_events VALUES(?,?,?,?,?,?,?,?,?)",
                              (key, device, typ, e.get("tid"), e.get("ch"), json.dumps(e.get("idx")), ts, time.time(), result))
                if result == "applied":
                    applied += 1
                else:
                    skipped += 1
                if e.get("tid") is not None:
                    tids.add(int(e["tid"]))
            except Exception as ex:  # noqa: BLE001
                errors.append({"i": i, "error": str(ex)[:200]})
    return {"applied": applied, "skipped": skipped, "errors": errors, "positions": positions(tids)}


def _apply(typ, e, ts):
    if typ == "lookup":
        st, _h, out = call("POST", "/api/lookup", e.get("body") or {}, now=ts)
        if st != 200:
            raise RuntimeError(out[:200].decode(errors="replace"))
        return "applied"
    tid, ch = int(e["tid"]), int(e.get("ch") or 0)
    if typ == "position":
        idx, off = int(e["idx"]), e.get("off") or 0
        with S.db() as c:
            same = c.execute("SELECT ts FROM positions WHERE text_id=? AND chapter=?", (tid, ch)).fetchone()
            newest = c.execute("SELECT MAX(ts) FROM positions WHERE text_id=?", (tid,)).fetchone()[0]
            if same and same[0] is not None and same[0] >= ts:
                return "stale"           # a newer place for this chapter already (read further on the Mac)
            if newest is not None and newest > ts:
                # newer reading happened in another chapter: keep this chapter's own place, not the book's
                c.execute("INSERT OR REPLACE INTO positions(text_id, chapter, idx, off, ts) VALUES(?,?,?,?,?)",
                          (tid, ch, idx, max(-3000.0, min(500.0, float(off))), ts))
                return "applied"
        body = {"position": idx, "offset": off, "chapter": ch}
        path = f"/api/texts/{tid}/position"
    elif typ in ("read", "readto"):
        body = {"chapter": ch}
        if typ == "readto":
            body["idx"] = int(e["idx"])
        elif e.get("idx") is not None:
            body["idx"] = [int(x) for x in e["idx"]]
        path = f"/api/texts/{tid}/{typ}"
    else:
        raise ValueError(f"unknown event type {typ!r}")
    st, _h, out = call("POST", path, body, now=ts)
    if st != 200:
        raise RuntimeError(out[:200].decode(errors="replace"))
    return "applied"


def positions(tids):
    out = {}
    with S.db() as c:
        for tid in sorted(tids):
            t = c.execute("SELECT chapter, position, updated FROM texts WHERE id=?", (tid,)).fetchone()
            if not t:
                continue
            p = c.execute("SELECT idx, ts FROM positions WHERE text_id=? AND chapter=?", (tid, t["chapter"] or 0)).fetchone()
            out[str(tid)] = {"ch": t["chapter"] or 0, "idx": p["idx"] if p else t["position"], "ts": p["ts"] if p else t["updated"]}
    return out


# ---------------------------------------------------------------- HTTP

def setup(server_module):
    global S
    S = server_module
    J.register(KIND, build)
    try:
        prune()
    except OSError:
        pass


def handle(h, method, p, q):
    global S
    if S is None:
        setup(__import__("sys").modules[type(h).__module__])
    if p == "/api/offline/estimate" and method == "GET":
        d = estimate(int(q.get("tid") or 0), q.get("audio", "1") not in ("0", "false"))
        return h.send(200 if d else 404, d or {"error": "not found"})
    if p == "/api/offline/prepare" and method == "POST":
        b = h.body()
        tid = int(b.get("tid") or 0)
        with S.db() as c:
            if not c.execute("SELECT 1 FROM texts WHERE id=? AND removed IS NULL", (tid,)).fetchone():
                return h.send(404, {"error": "not found"})
        audio = bool(b.get("audio", True))
        j = _enqueue({"tid": tid, "audio": audio}, key=f"book_{tid}:{int(audio)}", device_id=b.get("device_id"))
        _JOB_BY_TID[tid] = j.get("id") if isinstance(j, dict) else getattr(j, "id", None)
        return h.send(200, {"job": j})
    if p == "/api/offline/list" and method == "GET":
        return h.send(200, listing(q.get("device")))
    if p == "/api/offline/sync" and method == "POST":
        return h.send(200, sync(h.body()))
    if p == "/api/offline/remove" and method == "POST":
        tid = int(h.body().get("tid") or 0)
        with _LOCK:
            shutil.rmtree(bdir(tid), ignore_errors=True)
        return h.send(200, {"ok": True})
    if method == "GET" and p.startswith("/api/offline/book_"):
        name, _, rel = p[len("/api/offline/"):].partition("/")
        if not name[5:].isdigit() or not rel:
            return h.send(404, {"error": "not found"})
        base = bdir(name[5:]).resolve()
        rel = urllib.parse.unquote(rel)
        f = (base / rel).resolve()
        if base not in f.parents or not f.is_file() or not (base / "manifest.json").exists():
            return h.send(404, {"error": "not found"})
        return h.send_file_range(f, _ctype(f))
    return h.send(404, {"error": "not found"})
