"""＋ LibriVox: public-domain audiobooks in 🇧🇷 Portuguese and 🇫🇷 French, added to the 🎧 audiobook library.

Only LibriVox's own API (librivox.org/api/feed) and its archive.org downloads are used. Everything there is in the
public domain and meant to be downloaded.

  GET  /api/librivox/search?q=…&lang=pt|fr   → {results: [...], catalog: {...}, source}
                                               no q: the newest titles in that language (browse)
  POST /api/librivox/add {id, text: bool}    → {job} (queued download) or {in_library: ab_id}
  GET  /api/librivox/jobs                    → {jobs: [{id, state, done, total, msg, error, ab_id, text_id}]}

Search runs on a small local index of the Portuguese / French part of the catalog (<data>/librivox/catalog.json),
built once in the background (the API has no language filter, so it reads the catalog 500 records at a time,
slowly) and topped up every few days. Until it is ready, searches go to the API directly (title=^q, author=q).

A download is a jobs.py job on its own "net" worker: one book at a time, one file at a time, retries, and each file
resumes where it stopped (HTTP Range) after a failure or a restart. Files land in a hidden staging folder in the
first audiobook folder (config "audiobook_dirs") and the folder is renamed to "<title> - <author>" once complete, with
a .yomu-audiobook.json sidecar (title, author, language pt-BR / fr, part titles) that the audiobook scanner reads.
Then the library is rescanned, so the book shows up in 📚, 聴 Listening and the phone's offline bundles like any
other audiobook. Portuguese books whose text is on Project Gutenberg can also get the e-book imported as a
lang='pt' text. French: audiobook only (no French reading support yet).
"""
import json
import os
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import audiobooks
import jobs
import textsync

S = None
API = "https://librivox.org/api/feed/audiobooks/"
UA = "yomu-reader/1.0 (personal audiobook library; LibriVox API client)"
LANGS = {"pt": "Portuguese", "fr": "French"}            # what the panel offers
TAG = {"Portuguese": "pt-BR", "French": "fr"}           # audiobook language tag in the library
JOB_KIND = "librivox_download"
SYNC_KIND = "librivox_sync"                             # Whisper transcript + read-along alignment (heavy queue)
MODERN = 1860                                           # "Modern first": authors born before this go (browse) / sink (search)
# authors the owner likes for today's language (colloquial, 1900s), shown first when browsing
FEATURED = {"pt": [("alcantara", "machado"), ("mario", "andrade"), ("lima", "barreto"), ("joao", "rio"), ("paulo", "barreto"),
                   ("monteiro", "lobato")],
            "fr": [("maurice", "leblanc"), ("gaston", "leroux"), ("colette",), ("alain", "fournier"), ("jules", "verne")]}
PAGE = 500                                              # the API's largest page
CATALOG_MAX_AGE = 3 * 86400
FIELDS = "{id,title,language,totaltime,totaltimesecs,num_sections,authors,url_text_source,url_zip_file,url_librivox}"
GUTENBERG = re.compile(r"gutenberg\.org/(?:ebooks|etext|files|cache/epub)/(\d+)", re.I)
_cat_lock = threading.Lock()
_CAT = {"building": False, "progress": 0, "error": None}
_PROG = {}                                              # librivox id → {done, total} while downloading
_urlopen = urllib.request.urlopen                       # tests swap this out


def setup(server_module):
    global S
    S = server_module
    jobs.register(JOB_KIND, download_job, resource="net")
    jobs.register(SYNC_KIND, sync_job)                  # "heavy": never two Whisper jobs at once


def _dir():
    d = Path(S.DATA) / "librivox"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---------------------------------------------------------------- network

def http_get(url, timeout=60, tries=3):
    last = None
    for i in range(tries):
        try:
            with _urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as ex:
            if ex.code == 404:
                raise
            last = ex
        except (urllib.error.URLError, OSError) as ex:
            last = ex
        time.sleep(2 * (i + 1))
    raise RuntimeError(f"couldn't reach {urllib.parse.urlparse(url).netloc}: {last}")


def api(**params):
    """One LibriVox API call → list of books ([] when nothing matches)."""
    url = API + "?" + urllib.parse.urlencode({"format": "json", **params}, safe="^{},")
    try:
        d = json.loads(http_get(url).decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as ex:      # the API answers 404 for "no audiobooks found"
        if ex.code == 404:
            return []
        raise
    return d.get("books") or [] if isinstance(d, dict) else []


def download(url, dest, report=None, tries=4):
    """url → dest, resuming a dest.part left by an earlier try. report(fraction) as it goes."""
    part = dest.with_name(dest.name + ".part")
    for i in range(tries):
        have = part.stat().st_size if part.exists() else 0
        headers = {"User-Agent": UA}
        if have:
            headers["Range"] = f"bytes={have}-"
        try:
            with _urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
                status = getattr(r, "status", 200)
                if have and status != 206:            # the server ignored the Range: start over
                    have = 0
                size = int(r.headers.get("Content-Length") or 0) + have
                with open(part, "ab" if have else "wb") as f:
                    got = have
                    while True:
                        buf = r.read(256 * 1024)
                        if not buf:
                            break
                        f.write(buf)
                        got += len(buf)
                        if report and size:
                            report(min(1.0, got / size))
            if size and part.stat().st_size < size:
                raise OSError("download ended early")
            part.replace(dest)
            return dest
        except urllib.error.HTTPError as ex:
            if ex.code == 416 and part.exists():      # asked for bytes past the end: it was complete
                part.replace(dest)
                return dest
            if ex.code == 404:
                raise RuntimeError(f"not found: {url.rsplit('/', 1)[-1]}")
            err = ex
        except (urllib.error.URLError, OSError) as ex:
            err = ex
        time.sleep(min(30, 3 * (i + 1)))
    raise RuntimeError(f"download failed ({err})")


# ---------------------------------------------------------------- the catalog (Portuguese + French only)

def _author(b):
    a = (b.get("authors") or [{}])[0]
    return " ".join(x for x in (a.get("first_name"), a.get("last_name")) if x).strip()


def _year(v):
    m = re.search(r"\d{3,4}", str(v or ""))
    return int(m.group(0)) if m else None


def featured(lang, author):
    toks = set(fold(author).replace("-", " ").split())
    return any(all(t in toks for t in names) for names in FEATURED.get(lang, []))


def brief(b):
    """A LibriVox API record → what the panel shows (only for Portuguese / French books)."""
    lang = next((k for k, v in LANGS.items() if v == b.get("language")), None)
    if not lang:
        return None
    src = b.get("url_text_source") or ""
    secs = int(b.get("totaltimesecs") or 0)
    a = (b.get("authors") or [{}])[0]
    return {"id": str(b.get("id")), "title": (b.get("title") or "").strip(), "author": _author(b), "language": lang,
            "dob": _year(a.get("dob")), "dod": _year(a.get("dod")),
            "language_name": b.get("language"), "totaltime": b.get("totaltime") or "", "secs": secs,
            "sections": int(b.get("num_sections") or 0), "url_text_source": src,
            "gutenberg": bool(GUTENBERG.search(src)),
            # 📖+🎧 the reading text LibriVox's readers used is a full Gutenberg e-text, and yomu reads that language
            "syncable": lang == "pt" and bool(GUTENBERG.search(src)), "url_zip_file": b.get("url_zip_file") or "",
            "url_librivox": b.get("url_librivox") or ""}


def _cat_file():
    return _dir() / "catalog.json"


def catalog():
    try:
        return json.loads(_cat_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"books": [], "fetched": 0, "seen": 0}


def build_catalog(pause=1.0):
    """Read the whole catalog 500 at a time and keep the Portuguese / French books. Later runs start near the end
    (new books are added at the end), so a top-up is a page or two."""
    if not _cat_lock.acquire(blocking=False):
        return
    _CAT.update(building=True, error=None, progress=0)
    try:
        old = catalog()
        books = {b["id"]: b for b in old.get("books") or []}
        offset = max(0, int(old.get("seen") or 0) - 2 * PAGE)
        while True:
            page = api(limit=PAGE, offset=offset, fields=FIELDS)
            for b in page:
                x = brief(b)
                if x:
                    books[x["id"]] = x
            offset += len(page)
            _CAT["progress"] = offset
            if len(page) < PAGE:
                break
            time.sleep(pause)
        data = {"books": sorted(books.values(), key=lambda x: -int(x["id"])), "fetched": time.time(), "seen": offset}
        tmp = _cat_file().with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(_cat_file())
    except Exception as ex:  # noqa: BLE001
        _CAT["error"] = str(ex)[:300]
        print("librivox catalog:", ex)
    finally:
        _CAT["building"] = False
        _cat_lock.release()


def _ensure_catalog(cat):
    if not _CAT["building"] and time.time() - (cat.get("fetched") or 0) > CATALOG_MAX_AGE:
        threading.Thread(target=build_catalog, daemon=True, name="librivox-catalog").start()


def fold(s):
    return "".join(c for c in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(c)).lower()


NOT_FUN = re.compile(r"b[íi]bli|almeida version|bible|evangelh|salmos|hinos|catecismo|sermõ|sermo", re.I)


def rank(books, modern=True, browse=False):
    """📖+🎧 syncable first, then the featured authors, then the most modern author (birth year). Modern first:
    authors born before 1860 are hidden when browsing (unless featured) and sink to the bottom of a search."""
    def old(b):
        return modern and b.get("dob") is not None and b["dob"] < MODERN and not b.get("featured")
    if modern and browse:
        books = [b for b in books if not old(b)]
    if browse:                     # entertainment first: no scripture / hymnals in the browse list (search still finds them)
        books = [b for b in books if not NOT_FUN.search(b["title"] + " " + b["author"])]
    return sorted(books, key=lambda b: (old(b), not b.get("syncable"), not b.get("featured"), -(b.get("dob") or 1850), -int(b["id"])))


def search(q="", lang="pt", limit=60, modern=True):
    lang = lang if lang in LANGS else "pt"
    q = (q or "").strip()
    cat = catalog()
    _ensure_catalog(cat)
    books = [b for b in cat.get("books") or [] if b["language"] == lang and b.get("secs")]   # 0 s = still being recorded
    source = "catalog"
    if q:
        words = fold(q).split()
        books = [b for b in books if all(w in fold(b["title"] + " " + b["author"]) for w in words)]
        if not cat.get("fetched"):                    # no index yet: ask the API directly
            source, seen, books = "live", set(), []
            for params in ({"title": "^" + q}, {"author": q}):
                for b in api(limit=200, fields=FIELDS, **params):
                    x = brief(b)
                    if x and x["language"] == lang and x["id"] not in seen:
                        seen.add(x["id"])
                        books.append(x)
    books = [dict(b, **brief_extra(b)) for b in books]
    books = rank(books, modern, browse=not q)
    out = books[:limit]
    lib, texts, js, synced = library_index(), text_index(), job_index(), synced_texts()
    for b in out:
        b["in_library"] = lib.get(b["id"])
        g = GUTENBERG.search(b["url_text_source"])
        b["text_id"] = texts.get(g.group(1)) if g else None
        b["synced"] = synced.get(b["text_id"]) if b["text_id"] else None
        b["job"] = js.get(b["id"])
    return {"results": out, "total": len(books), "source": source, "lang": lang, "modern": modern,
            "text_import": lang == "pt",
            "catalog": {"ready": bool(cat.get("fetched")), "books": len(cat.get("books") or []), **_CAT}}


def brief_extra(b):
    """Fields worked out at search time (an older catalog file may lack them)."""
    src = b.get("url_text_source") or ""
    return {"featured": featured(b["language"], b["author"]), "dob": b.get("dob"), "dod": b.get("dod"),
            "syncable": b["language"] == "pt" and bool(GUTENBERG.search(src))}


# ---------------------------------------------------------------- what's already here

def root():
    ds = audiobooks.dirs()
    if not ds:
        raise RuntimeError('no audiobook folder: set "audiobook_dirs" in config.json')
    return ds[0]


def library_index():
    """librivox id → audiobook id (or True while the scanner hasn't seen it yet), from the sidecars on disk."""
    found = {}
    for d in audiobooks.dirs():
        try:
            subs = [x for x in d.iterdir() if x.is_dir() and not x.name.startswith(".")]
        except OSError:
            continue
        for x in subs:
            sc = audiobooks.sidecar(x)
            if sc.get("librivox_id"):
                found[str(sc["librivox_id"])] = str(x)
    if not found:
        return {}
    with S.db() as c:
        keys = {r["key"]: r["id"] for r in c.execute("SELECT id, key FROM audiobooks WHERE missing=0")}
    return {k: keys.get(v, True) for k, v in found.items()}


def synced_texts():
    """text id → % of its sentences that have a time (read-along ready), for books imported from here."""
    sql = """SELECT t.id, (SELECT COUNT(*) FROM book_sync s WHERE s.text_id=t.id) n,
                    (SELECT SUM(n_sent) FROM chapters ch WHERE ch.text_id=t.id) tot
             FROM texts t WHERE t.source LIKE 'librivox|gutenberg|%' AND t.removed IS NULL"""
    try:
        with S.db() as c:
            rows = c.execute(sql).fetchall()
    except Exception:  # noqa: BLE001  (no sync tables yet)
        return {}
    return {r[0]: round(100 * r[1] / max(1, r[2] or 0)) for r in rows if r[1]}


def text_index():
    """Gutenberg book number → text id, for e-books imported from here."""
    with S.db() as c:
        rows = c.execute("SELECT id, source FROM texts WHERE source LIKE 'librivox|gutenberg|%' AND removed IS NULL").fetchall()
    return {r["source"].rsplit("|", 1)[-1]: r["id"] for r in rows}


def _job_view(j):
    lv = str((j.get("params") or {}).get("id"))
    p = _PROG.get(lv) or {}
    m = re.search(r"(\d+)/(\d+)", j.get("msg") or "")
    res = j.get("result") if isinstance(j.get("result"), dict) else {}
    return {"id": lv, "job_id": j["id"], "state": j["state"], "done": p.get("done", int(m.group(1)) if m else 0),
            "total": p.get("total", int(m.group(2)) if m else 0), "progress": j.get("progress") or 0,
            "msg": j.get("msg") or "", "error": j.get("error"), "title": (j.get("params") or {}).get("title"),
            "ab_id": res.get("ab_id"), "text_id": res.get("text_id"), "text_error": res.get("text_error")}


def job_index():
    out = {}
    for j in reversed(jobs.list_jobs(kind=JOB_KIND, limit=200)):     # oldest first: the newest job per book wins
        v = _job_view(j)
        out[v["id"]] = v
    for j in reversed(jobs.list_jobs(kind=SYNC_KIND, limit=200)):
        lv = str((j.get("params") or {}).get("id"))
        res = j.get("result") if isinstance(j.get("result"), dict) else {}
        out.setdefault(lv, {"id": lv, "job_id": 0, "state": "ready", "done": 0, "total": 0, "progress": 1, "msg": "", "error": None})
        out[lv]["sync"] = {"job_id": j["id"], "state": j["state"], "progress": j.get("progress") or 0, "msg": j.get("msg") or "",
                           "error": j.get("error"), "coverage": res.get("coverage"), "text_id": (j.get("params") or {}).get("text_id")}
    return out


# ---------------------------------------------------------------- adding a book

def safe_name(s, n=90):
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", s or "").strip(" .")
    return re.sub(r"\s+", " ", s)[:n].strip(" .") or "Untitled"


def add(lv_id, text=True, device=None):
    lv_id = str(int(lv_id))
    lib = library_index()
    if lv_id in lib:
        return {"in_library": lib[lv_id]}
    title = next((b["title"] for b in catalog().get("books") or [] if b["id"] == lv_id), None)
    return {"job": _job_view(jobs.enqueue(JOB_KIND, {"id": lv_id, "text": bool(text), "title": title}, key=lv_id,
                                          device_id=device, force=True))}


def download_job(params, report):
    lv = str(params["id"])
    books = api(id=lv, extended=1, coverart=1)
    if not books:
        raise LookupError(f"LibriVox has no audiobook {lv}")
    b = books[0]
    x = brief(b)
    if not x:
        raise ValueError(f"not a Portuguese or French audiobook ({b.get('language')})")
    secs = [s for s in b.get("sections") or [] if s.get("listen_url")]
    if not secs:
        raise ValueError("this audiobook has no files to download yet")
    base = root()
    base.mkdir(parents=True, exist_ok=True)
    stage = base / f".librivox-{lv}"                 # hidden: the scanner skips it until it's complete
    stage.mkdir(exist_ok=True)
    meta = {"title": x["title"], "author": x["author"], "lang": TAG[b["language"]], "series": None, "vol": None,
            "source": "librivox", "librivox_id": lv, "url": x["url_librivox"], "text_source": x["url_text_source"],
            "parts": {}}
    n = len(secs)
    _PROG[lv] = {"done": 0, "total": n}
    try:
        cover = b.get("coverart_jpg") or b.get("coverart_thumbnail")
        if cover and not (stage / "cover.jpg").exists():
            try:
                download(cover, stage / "cover.jpg", tries=2)
            except Exception as ex:  # noqa: BLE001
                print("librivox: no cover:", ex)
        for i, s in enumerate(secs):
            title = (s.get("title") or "").strip() or f"Part {i + 1}"
            ext = os.path.splitext(urllib.parse.urlparse(s["listen_url"]).path)[1].lower()
            name = f"{i + 1:03d} {safe_name(title, 60)}{ext if ext in audiobooks.AUDIO_EXT else '.mp3'}"
            meta["parts"][name] = title
            _PROG[lv] = {"done": i, "total": n}
            report(i / n, f"downloading {i + 1}/{n}")
            if not (stage / name).exists():
                download(s["listen_url"], stage / name, lambda f, _i=i: report((_i + f) / n, f"downloading {_i + 1}/{n}"))
                time.sleep(0.5)                          # polite
        _PROG[lv] = {"done": n, "total": n}
        (stage / audiobooks.SIDECAR).write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
        final = base / safe_name(f"{x['title']} - {x['author']}" if x["author"] else x["title"], 120)
        if final.exists() and audiobooks.sidecar(final).get("librivox_id") != lv:
            final = final.with_name(f"{final.name} ({lv})")
        if not final.exists():
            stage.rename(final)
        report(0.98, "adding to the library")
        ab = _rescan(final)
        res = {"ab_id": ab, "folder": final.name, "parts": n}
        if params.get("text", True) and x["language"] == "pt" and x["gutenberg"]:
            report(0.99, "importing the e-book")
            try:
                res["text_id"] = import_text(x)
            except Exception as ex:  # noqa: BLE001
                res["text_error"] = str(ex)[:200]
            if res.get("text_id") and ab:                # 📖+🎧 line them up: Whisper (Portuguese), then align
                res["sync_job"] = queue_sync(lv, ab, res["text_id"])["id"]
        return res
    finally:
        _PROG.pop(lv, None)


def _rescan(folder):
    for _ in range(120):                            # another scan may be running: wait for it, then scan again
        r = audiobooks.scan()
        if not (isinstance(r, dict) and r.get("busy")):
            break
        time.sleep(2)
    with S.db() as c:
        row = c.execute("SELECT id FROM audiobooks WHERE key=?", (str(folder),)).fetchone()
    return row["id"] if row else None


# ---------------------------------------------------------------- 📖+🎧 read-along: the audiobook ↔ the imported book

def queue_sync(lv, ab, tid, device=None):
    return jobs.enqueue(SYNC_KIND, {"id": str(lv), "ab_id": int(ab), "text_id": int(tid)}, key=f"{ab}:{tid}",
                        device_id=device, force=True)


def transcripts(ab):
    """→ (segments per part, paths, durations) from the audiobook's Whisper transcript."""
    with S.db() as c:
        parts = [dict(r) for r in c.execute("SELECT part, path, dur FROM audiobook_parts WHERE ab_id=? ORDER BY part", (ab,))]
        rows = c.execute("SELECT part, chunk, segs FROM audiobook_trans WHERE ab_id=? ORDER BY part, chunk", (ab,)).fetchall()
    segs = {p["part"]: [] for p in parts}
    for r in rows:
        segs.setdefault(r["part"], []).extend(json.loads(r["segs"] or "[]"))
    return [segs[p["part"]] for p in parts], [p["path"] for p in parts], [p["dur"] or 0 for p in parts]


def sync_job(params, report):
    ab, tid = int(params["ab_id"]), int(params["text_id"])

    def whisper_report(p=None, msg=None, eta=None):     # the transcript is ~95 % of the work
        report(None if p is None else 0.95 * p, msg, eta)
    audiobooks.transcribe_job({"id": ab, "parts": None}, whisper_report)
    report(0.96, "lining up the text with the audio")
    parts, paths, durs = transcripts(ab)
    with S.db() as c:
        timed, total = textsync.build(c, tid, S.split_sentences, parts, paths, durs)
    cov = round(100 * timed / max(1, total), 1)
    print(f"librivox: read-along for text {tid}: {timed}/{total} sentences timed ({cov}%)")
    return {"ab_id": ab, "text_id": tid, "timed": timed, "total": total, "coverage": cov}


# ---------------------------------------------------------------- the Gutenberg e-book (Portuguese only)

HEAD_RE = re.compile(r"^(cap[ií]tulo|livro|parte|canto|acto|ato|cena|pr[oó]logo|ep[ií]logo|introdu[cç][aã]o|pref[aá]cio)\b"
                     r"|^[IVXLC]+\.?$|^\d{1,3}\.?$", re.I)


def gutenberg_text(raw):
    """Project Gutenberg plain text → paragraphs one per line, headings marked for the importer; no licence text."""
    t = raw.replace("\r\n", "\n").replace("\r", "\n")
    m = re.search(r"^\*\*\* ?START OF (?:THE|THIS) PROJECT GUTENBERG.*?\*\*\*.*?$", t, re.M | re.I)
    if m:
        t = t[m.end():]
    m = re.search(r"^\*\*\* ?END OF (?:THE|THIS) PROJECT GUTENBERG", t, re.M | re.I)
    if m:
        t = t[:m.start()]
    out = []
    for block in re.split(r"\n\s*\n", t):
        lines = [ln.strip() for ln in block.split("\n") if ln.strip()]
        if not lines:
            continue
        joined = re.sub(r"(?<!\w)_([^_\n]+?)_(?!\w)", r"\1", " ".join(lines))     # _italics_ markers
        if re.match(r"^(produced by|e-?text prepared|transcriber'?s? note|this e-?book)", joined, re.I) and not out:
            continue
        if len(joined) <= 60 and (HEAD_RE.match(joined) or (len(lines) == 1 and joined.isupper() and re.search(r"[A-ZÀ-Ú]{3}", joined))):
            out.append("\x01" + joined)
        else:
            out.append(joined)
    return "\n".join(out)


def import_text(x):
    """Fetch the Gutenberg plain text and import it like an uploaded book (lang_pt takes it from there)."""
    num = GUTENBERG.search(x["url_text_source"]).group(1)
    have = text_index().get(num)
    if have:
        return have
    raw = None
    for url in (f"https://www.gutenberg.org/cache/epub/{num}/pg{num}.txt", f"https://www.gutenberg.org/ebooks/{num}.txt.utf-8"):
        try:
            raw = http_get(url, timeout=90).decode("utf-8", "replace")
            break
        except Exception:  # noqa: BLE001
            continue
    if not raw:
        raise RuntimeError("couldn't download the e-book from Project Gutenberg")
    body = gutenberg_text(raw)
    name = safe_name(x["title"].replace(" - ", " – "), 100) + ".txt"
    r = S.import_book(name, body.encode("utf-8"), f"librivox|gutenberg|{num}")
    if r.get("lang") not in (None, "pt"):
        print("librivox: the e-book didn't look Portuguese:", r)
    with S.db() as c:
        c.execute("UPDATE texts SET author=? WHERE id=? AND (author IS NULL OR author='')", (x["author"], r["id"]))
    return r["id"]


# ---------------------------------------------------------------- HTTP

def route(h, method, p, q):
    if not p.startswith("/api/librivox/"):
        return False
    dev = (getattr(h, "device", None) or {}).get("id")
    try:
        if p == "/api/librivox/search" and method == "GET":
            return h.send(200, search(q.get("q", ""), q.get("lang", "pt"), modern=q.get("modern", "1") != "0")) or True
        if p == "/api/librivox/add" and method == "POST":
            b = h.body()
            return h.send(200, add(b["id"], b.get("text", True), dev)) or True
        if p == "/api/librivox/sync" and method == "POST":         # redo the read-along (e.g. after a failure)
            b = h.body()
            return h.send(200, {"job": queue_sync(b.get("id") or "", b["ab_id"], b["text_id"], dev)}) or True
        if p == "/api/librivox/jobs" and method == "GET":
            return h.send(200, {"jobs": sorted(job_index().values(), key=lambda j: -j["job_id"])}) or True
        return h.send(404, {"error": "not found"}) or True
    except LookupError as ex:
        h.send(404, {"error": str(ex)})
    except (ValueError, KeyError, TypeError) as ex:
        h.send(400, {"error": str(ex)})
    except RuntimeError as ex:
        h.send(502, {"error": str(ex)})
    return True
