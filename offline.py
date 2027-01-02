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
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import jobs

FORMAT = 1
KIND = "offline_book"
REFRESH = "offline_refresh"      # same build, reusing the old bundle's dictionary/kanji/grammar answers (sync.py)
S = None                 # the server module (set by setup / handle)
_LOCK = threading.Lock()
_SYNC_LOCK = threading.Lock()

# rough bytes per character of book text, used before a bundle exists (measured on real books)
EST = {"text": 100, "dict": 90}


def enc(s):
    """encodeURIComponent: what the UI uses for every query value."""
    return urllib.parse.quote(str(s), safe="-_.!~*'()")


# ---------------------------------------------------------------- job queue (jobs.py: persistent, one heavy job at a time)

def _book_jobs(device=None):
    """Newest offline_book job per tid."""
    out = {}
    js = jobs.list_jobs(device=device, kind=KIND, limit=200) + jobs.list_jobs(kind=REFRESH, limit=200)
    for j in sorted(js, key=lambda j: -j["id"]):
        tid = (j.get("params") or {}).get("tid")
        if tid is not None and int(tid) not in out:
            out[int(tid)] = j
    return out


# ---------------------------------------------------------------- calling the reader's own endpoints in-process

def call(method, path, body=None, now=None, device=None):
    """Run one request through server.H.route exactly as a loopback client would, without a socket.
    -> (status, headers dict, body bytes). `now` makes a write happen at that time (synced offline events);
    `device` says which paired device the write really came from (sync.py's reading-activity log)."""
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
    h.sync_device = device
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
    """The offline_book job (jobs.Cancelled from report() propagates; the half-built folder is removed)."""
    try:
        return _build(params, report)
    except BaseException:
        shutil.rmtree(root() / f".book_{int(params['tid'])}.building", ignore_errors=True)
        raise


def _old_table(tid, name):
    try:
        return json.loads((bdir(tid) / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def refresh(params, report=lambda *a, **k: None):
    """The offline_refresh job: rebuild an existing bundle, re-asking only for answers the old one doesn't have
    (chapters, book info, word marks and the UI are always fresh). full=True or no bundle yet: a normal build."""
    tid = int(params["tid"])
    old = manifest(tid)
    p = dict(params, audio=bool(params.get("audio", (old or {}).get("audio", True))))
    if old and not params.get("full"):
        p["reuse"] = True
    return build(p, report)


def _build(params, report):
    """Build: build <DATA>/offline/book_<tid>/ (into a temp folder, swapped in when verified)."""
    tid, with_audio = int(params["tid"]), bool(params.get("audio", True))
    t0 = time.time()
    sigs = bundle_sigs(tid)              # before reading anything: a change during the build makes it stale again
    old_man = manifest(tid) if params.get("reuse") else None
    reuse = {n: _old_table(tid, n) for n in ("dict.json", "kanji.json", "grammar.json")} if old_man else {}
    old_all = {k: v for t in reuse.values() for k, v in t.items()}
    reused = 0

    def cached_json(key):
        nonlocal reused
        if key in old_all:
            reused += 1
            return 200, old_all[key]
        return call_json(key)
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
        st, d = cached_json(key)
        if st == 200:
            dict_t[key] = d
        if k % 500 == 0:
            report(0.35 + 0.2 * k / max(1, len(keys)), f"dictionary {k}/{len(keys)}")
    kanji = list(dict.fromkeys(ch for x in toks if x.get("k") and not x.get("name") for ch, v in x["k"].items() if v))
    kanji_err = 0
    kkeys = [f"/api/kanji?k={enc(ch)}" for ch in kanji]
    with ThreadPoolExecutor(4) as ex:       # each one is an AnkiConnect round trip: a few at a time
        for k, (key, (st, d)) in enumerate(zip(kkeys, ex.map(cached_json, kkeys))):
            if st == 200:
                kanji_t[key] = d
            else:
                kanji_err += 1
            if k % 100 == 0:
                report(0.55 + 0.1 * k / max(1, len(kanji)), f"kanji {k}/{len(kanji)}")
    points = set()
    for k, s in enumerate(sents):
        key = f"/api/grammar?text={enc(s)}"
        st, d = cached_json(key)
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
            st, d = cached_json(key)
            if st == 200:
                gram_t[key] = d
            else:
                point_err += 1
    points = done
    put("dict.json", json.dumps(dict_t, ensure_ascii=False, separators=(",", ":")).encode())
    put("kanji.json", json.dumps(kanji_t, ensure_ascii=False, separators=(",", ":")).encode())
    put("grammar.json", json.dumps(gram_t, ensure_ascii=False, separators=(",", ":")).encode())

    # 3. word recordings: every one already cached on the Mac, plus — for the words you don't know yet, most frequent
    #    first, up to phone_word_audio words / phone_word_audio_mb MB — fetched now (JapanesePod101, throttled and cached
    #    on the Mac forever; VOICEVOX when it has none), so 🔊 works offline for the words that matter
    wdir = Path(S.AUDIO_CACHE) / "words"
    n_words = n_fetched = 0
    freq = {}
    for x in toks:
        if x.get("w") and not x.get("name") and not x.get("known"):
            k, _w, _rd = say_request(x)
            freq[k] = freq.get(k, 0) + 1
    want = sorted(freq, key=lambda k: -freq[k])[:max(0, int(S.CFG.get("phone_word_audio", 400) or 0))]
    budget = max(0, int(S.CFG.get("phone_word_audio_mb", 20) or 0)) * 1_000_000
    used = 0

    def add_word(key, data, ct):
        nonlocal n_words, used
        h = hashlib.sha1(key.encode()).hexdigest()[:16]
        rel = f"words/{h}{'.mp3' if ct == 'audio/mpeg' else '.wav'}"
        if not (tmp / rel).exists():
            (tmp / "words").mkdir(exist_ok=True)
            (tmp / rel).write_bytes(data)
            used += len(data)
        routes[key] = rel
        ctypes[rel] = ct
        n_words += 1
    for key, (w, rd) in says.items():
        reading = S.hira(rd) if rd else S.word_reading(w)
        mp3 = wdir / f"{hashlib.sha1(f'{w}|{reading}'.encode()).hexdigest()[:16]}.mp3"
        if mp3.exists():
            add_word(key, mp3.read_bytes(), "audio/mpeg")
    for k, key in enumerate(want):
        if key in routes:
            continue
        if used >= budget:
            break
        w, rd = says[key]
        got = S.word_audio_offline(w, rd) if hasattr(S, "word_audio_offline") else None
        if got:
            add_word(key, got[0], got[1])
            n_fetched += 1
        if k % 20 == 0:
            report(0.86 + 0.02 * k / max(1, len(want)), f"word recordings {k}/{len(want)}")
    report(0.88, "audio")

    # 3b. manga: the page images of the current volume and the next ones (text for every volume is above)
    n_pages = 0
    if t["kind"] == "manga":
        for vol in manga_vols(tid):
            with S.db() as c:
                pg = c.execute("SELECT page, img FROM manga_pages WHERE text_id=? AND vol=? ORDER BY page", (tid, vol)).fetchall()
            for r in pg:
                src = Path(r["img"])
                if not src.is_file() or src.suffix.lower() not in S.IMG_EXT:
                    continue
                rel = f"manga/{tid}/{vol}/{r['page']}{src.suffix.lower()}"
                (tmp / rel).parent.mkdir(parents=True, exist_ok=True)
                _link_or_copy(src, tmp / rel)
                routes[f"/manga/{tid}/{vol}/{r['page']}"] = rel
                ctypes[rel] = _ctype(rel)
                n_pages += 1
        report(0.9, f"{n_pages} manga pages")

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
    files, same = [], set()
    old_sha = {x["path"]: x for x in (old_man or {}).get("files", [])}
    for f in sorted(p for p in tmp.rglob("*") if p.is_file()):
        rel = f.relative_to(tmp).as_posix()
        st_new, o = f.stat(), old_sha.get(rel)
        try:
            st_old = (bdir(tid) / rel).stat() if o else None
        except OSError:
            st_old = None
        if st_old and st_old.st_ino == st_new.st_ino and st_old.st_dev == st_new.st_dev and o["bytes"] == st_new.st_size:
            files.append({"path": rel, "bytes": st_new.st_size, "sha256": o["sha256"]})   # same file: already verified
            same.add(rel)
        else:
            files.append({"path": rel, "bytes": st_new.st_size, "sha256": sha256_file(f)})
    built = time.time()
    man = {"format": FORMAT, "tid": tid, "title": t["title"], "kind": t["kind"], "built": built,
           "version": bundle_version(files), "sigs": sigs,
           "full_built": (old_man.get("full_built") or old_man.get("built")) if old_man else built,
           "reused_answers": reused,
           "anki_snapshot": S.IX.built, "index_version": hashlib.sha256(ui).hexdigest()[:12], "audio": with_audio,
           "files": files, "total_bytes": sum(x["bytes"] for x in files), "routes": routes,
           "tables": ["dict.json", "kanji.json", "grammar.json"], "content_types": ctypes,
           "counts": {"chapters": len(chapters), "sentences": len(sents), "define": len(dict_t), "kanji": len(kanji_t),
                      "kanji_failed": kanji_err, "grammar": len(sents), "grammar_points": len(points) - point_err,
                      "word_audio": n_words, "word_audio_new": n_fetched, "manga_pages": n_pages},
           "expires": time.time() + keep_days() * 86400}
    for x in files:      # re-read everything before it's offered
        if x["path"] not in same and sha256_file(tmp / x["path"]) != x["sha256"]:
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
            "version": man["version"], "reused": bool(old_man), "seconds": round(time.time() - t0, 1)}


jobs.register(KIND, build)
jobs.register(REFRESH, refresh)


def manga_vols(tid):
    """Volumes of a manga whose page images go into its bundle: the current one and the next phone_manga_vols - 1."""
    n = max(1, int(S.CFG.get("phone_manga_vols", 3) or 3))
    with S.db() as c:
        t = c.execute("SELECT chapter FROM texts WHERE id=?", (int(tid),)).fetchone()
        vols = [r[0] for r in c.execute("SELECT DISTINCT vol FROM manga_pages WHERE text_id=? ORDER BY vol", (int(tid),))]
    cur = (t[0] or 0) if t else 0
    return [v for v in vols if cur <= v < cur + n]


def bundle_version(files):
    """Short id of a bundle's exact contents (changes iff some file's sha256 / path changes)."""
    h = hashlib.sha256()
    for x in sorted(files, key=lambda x: x["path"]):
        h.update(f'{x["path"]}\0{x["sha256"]}\n'.encode())
    return h.hexdigest()[:16]


_anki_sig = [None, None]


def _sha(*parts):
    return hashlib.sha1(json.dumps(parts, ensure_ascii=False, default=str).encode()).hexdigest()[:16]


def bundle_sigs(tid):
    """What a bundle was built from, in four cheap fingerprints (compared by sync.py to spot a stale bundle):
    content = the book's chapters/audio, state = read marks / pins / word marks / readings / grammar choices
    (NOT the reading position: the phone patches that itself), anki = the studied-kanji set, ui = index.html."""
    tid = int(tid)
    with S.db() as c:
        t = c.execute("SELECT title, kind, status, dropped, kept, reread_from, level FROM texts WHERE id=?", (tid,)).fetchone()
        chs = c.execute("SELECT idx, title, n_sent, chars, length(body) FROM chapters WHERE text_id=? ORDER BY idx", (tid,)).fetchall()
        aud = c.execute("SELECT part, path, dur FROM book_audio WHERE text_id=? ORDER BY part", (tid,)).fetchall()
        bs = tuple(c.execute("SELECT COUNT(*), ROUND(TOTAL(t0), 1), TOTAL(length(marks)) FROM book_sync WHERE text_id=?", (tid,)).fetchone())
        q = lambda sql, *a: tuple(c.execute(sql, a).fetchone())  # noqa: E731
        state = [tuple(t) if t else None,
                 q("SELECT COUNT(*), MAX(ts) FROM reads WHERE text_id=?", tid),
                 [tuple(r) for r in c.execute("SELECT chapter, idx, hi FROM pins WHERE text_id=? ORDER BY chapter", (tid,))],
                 q("SELECT COUNT(*), MAX(ts) FROM finished WHERE text_id=?", tid),
                 q("SELECT COUNT(*), MAX(ts) FROM readings"),
                 q("SELECT COUNT(*) FROM book_readings WHERE text_id=?", tid),
                 q("SELECT COUNT(*), MAX(ts) FROM names"),
                 q("SELECT COUNT(*), MAX(ts) FROM weak_pending"),
                 q("SELECT COUNT(*), MAX(ts) FROM hidden_grammar"),
                 q("SELECT COUNT(*), MAX(ts) FROM grammar_wrong")]
    state.append(S.known_sig())
    key = (S.IX.built, len(S.IX.kanji))
    if _anki_sig[0] != key:
        _anki_sig[:] = [key, _sha(sorted(k for k, v in S.IX.kanji.items() if v == "studied"),
                                  sorted(k for k, v in S.IX.kanji.items() if v == "suspended"), len(S.IX.points))]
    ui = hashlib.sha256((Path(S.HERE) / "index.html").read_bytes()).hexdigest()[:12]
    vols = manga_vols(tid) if t and t["kind"] == "manga" else []      # manga: which volumes carry page images
    return {"content": _sha([tuple(r) for r in chs], [tuple(r) for r in aud], *([vols] if vols else [])), "state": _sha(state),
            "anki": _anki_sig[1], "ui": ui, "sync": _sha(bs)}     # sync: the read-along timings (re-timed books)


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
    for tid, j in _book_jobs(device).items():
        row = next((x for x in out if x["tid"] == tid), None)
        if row is None and j["state"] in ("queued", "processing", "failed", "cancelled"):
            row = {"tid": tid, "title": None, "state": j["state"], "bytes": None, "built": None, "expires": None}
            out.append(row)
        if row is not None:
            row["job"] = {k: j.get(k) for k in ("id", "state", "progress", "eta_s", "msg", "error")}
            if j["state"] in ("queued", "processing") and tid in have:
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
    if e.get("type") == "word":
        sig += [e.get("word"), e.get("state")]
    if e.get("type") in ("lookup", "listen"):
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
                            tids.add(e["tid"])
                        continue
                result = _apply(typ, e, ts, device)
                with S.db() as c:
                    c.execute("INSERT OR IGNORE INTO offline_events VALUES(?,?,?,?,?,?,?,?,?)",
                              (key, device, typ, e.get("tid"), e.get("ch"), json.dumps(e.get("idx")), ts, time.time(), result))
                if result == "applied":
                    applied += 1
                else:
                    skipped += 1
                if e.get("tid") is not None:
                    tids.add(e["tid"])
            except Exception as ex:  # noqa: BLE001
                errors.append({"i": i, "error": str(ex)[:200]})
    return {"applied": applied, "skipped": skipped, "errors": errors, "positions": positions(tids)}


def _apply(typ, e, ts, device=None):
    if typ == "lookup":
        st, _h, out = call("POST", "/api/lookup", e.get("body") or {}, now=ts, device=device)
        if st != 200:
            raise RuntimeError(out[:200].decode(errors="replace"))
        return "applied"
    if typ == "listen":                # 🎧 read-along / shadowing heard offline: {body: {items: [...]}} (items dedupe by uid)
        st, _h, out = call("POST", "/api/listen", e.get("body") or {}, now=ts, device=device)
        if st != 200:
            raise RuntimeError(out[:200].decode(errors="replace"))
        return "applied"
    if typ == "ab_position":           # 🎧 an audiobook place: {tid: "ab12", part, t, ts}; newest wins
        import audiobooks
        ab = ab_id(e.get("tid"))
        if ab is None:
            raise ValueError("bad audiobook id")
        return audiobooks.set_position(ab, int(e.get("part") or 0), float(e.get("t") or 0), ts, device or "phone")
    if typ == "word":                  # a word marked known / unknown / reset offline: the newest mark wins
        w, state = str(e.get("word") or ""), e.get("state")
        if not w:
            raise ValueError("no word")
        with S.db() as c:
            cur = c.execute("SELECT ts FROM words WHERE word=?", (w,)).fetchone()
            if cur and cur[0] is not None and cur[0] > ts:
                return "stale"           # marked again later (on the Mac): keep that
            if state in ("known", "unknown"):
                c.execute("INSERT OR REPLACE INTO words(word, state, ts) VALUES(?,?,?)", (w, state, ts))
            else:
                c.execute("DELETE FROM words WHERE word=?", (w,))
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
    st, _h, out = call("POST", path, body, now=ts, device=device)
    if st != 200:
        raise RuntimeError(out[:200].decode(errors="replace"))
    return "applied"


def positions(tids):
    out = {}
    with S.db() as c:
        for tid in sorted(tids, key=str):
            ab = ab_id(tid)
            if ab is not None:
                r = c.execute("SELECT part, t, ts FROM audiobook_pos WHERE ab_id=?", (ab,)).fetchone()
                if r:
                    out[f"ab{ab}"] = {"part": r["part"], "t": r["t"], "ts": r["ts"]}
                continue
            tid = int(tid)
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
    try:
        prune()
    except OSError:
        pass


def ab_id(tid):
    """'ab12' (an audiobook bundle, audiobooks.py) -> 12, else None."""
    t = str(tid or "")
    return int(t[2:]) if t.startswith("ab") and t[2:].isdigit() else None


def handle(h, method, p, q):
    global S
    if S is None:
        setup(__import__("sys").modules[type(h).__module__])
    import audiobooks
    import grammarpack
    if p == "/api/offline/estimate" and method == "GET" and q.get("tid") == grammarpack.TID:
        return h.send(200, grammarpack.estimate())
    if p in ("/api/offline/prepare", "/api/offline/remove") and method == "POST":
        b = h.body()
        h.body = lambda: b         # already read: hand the same body on
        if b.get("tid") == grammarpack.TID:          # 文 the grammar pack (grammarpack.py)
            if p.endswith("/remove"):
                with grammarpack._LOCK:
                    shutil.rmtree(grammarpack.bdir(), ignore_errors=True)
                return h.send(200, {"ok": True})
            dev = getattr(h, "device", None)
            return h.send(200, {"job": grammarpack.enqueue(dev["id"] if dev else b.get("device_id"),
                                                           force=bool(b.get("rebuild")) or grammarpack.manifest() is None,
                                                           why=["asked"])})
    if p == "/api/offline/estimate" and method == "GET" and ab_id(q.get("tid")) is not None:
        d = audiobooks.estimate(ab_id(q.get("tid")))
        return h.send(200 if d else 404, d or {"error": "not found"})
    if p in ("/api/offline/prepare", "/api/offline/remove") and method == "POST":
        b = h.body()
        ab = ab_id(b.get("tid"))
        if ab is not None:
            if p.endswith("/remove"):
                shutil.rmtree(audiobooks.bundle_dir(ab), ignore_errors=True)
                return h.send(200, {"ok": True})
            dev = getattr(h, "device", None)
            try:
                return h.send(200, {"job": audiobooks.prepare(ab, dev["id"] if dev else b.get("device_id"), bool(b.get("rebuild")))})
            except LookupError:
                return h.send(404, {"error": "not found"})
        h.body = lambda: b         # already read: hand the same body to the book code below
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
        # a "ready" job whose bundle is gone (removed / pruned) or an explicit rebuild: build again
        force = bool(b.get("rebuild")) or manifest(tid) is None
        dev = getattr(h, "device", None)
        j = jobs.enqueue(KIND, {"tid": tid, "audio": audio}, key=f"{tid}:{int(audio)}",
                         device_id=dev["id"] if dev else b.get("device_id"), force=force)
        return h.send(200, {"job": j})
    if p == "/api/offline/list" and method == "GET":
        dev = getattr(h, "device", None)
        d = listing(q.get("device") or (dev["id"] if dev else None))
        d["bundles"] += audiobooks.listing()
        g = grammarpack.listing_row()
        if g:
            d["bundles"].append(g)
        return h.send(200, d)
    if p == "/api/offline/sync" and method == "POST":
        b = h.body()
        dev = getattr(h, "device", None)
        if dev:                  # a paired phone: its own id, whatever the body says
            b["device_id"] = dev["id"]
        return h.send(200, sync(b))
    if p == "/api/offline/remove" and method == "POST":
        tid = int(h.body().get("tid") or 0)
        with _LOCK:
            shutil.rmtree(bdir(tid), ignore_errors=True)
        return h.send(200, {"ok": True})
    if method == "GET" and p.startswith("/api/offline/book_"):
        name, _, rel = p[len("/api/offline/"):].partition("/")
        if not (name[5:].isdigit() or ab_id(name[5:]) is not None or name[5:] == grammarpack.TID) or not rel:
            return h.send(404, {"error": "not found"})
        base = (grammarpack.bdir() if name[5:] == grammarpack.TID else audiobooks.bundle_dir(ab_id(name[5:]))
                if ab_id(name[5:]) is not None else bdir(name[5:])).resolve()
        rel = urllib.parse.unquote(rel)
        f = (base / rel).resolve()
        if base not in f.parents or not f.is_file() or not (base / "manifest.json").exists():
            return h.send(404, {"error": "not found"})
        return h.send_file_range(f, _ctype(f))
    return h.send(404, {"error": "not found"})
