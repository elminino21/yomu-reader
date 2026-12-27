"""🎧 Audiobook library: audiobooks in any language, played in the reader (and on the phone), never tokenized.

Not Japanese reading material: no words, kanji, grammar, known-% or reading stats for these. What they get:
  * a library built from the audiobook folders (config "audiobook_dirs"): series folder → volumes in order
    (A Song of Ice and Fire/1 - …, Pimsleur French/Level 1…5), each volume's files in order (natural sort,
    lessons U01…U30, Readings after the lessons, disc/part folders), embedded m4b chapters, duration (ffprobe),
    a cover (folder image, embedded art) and a language tag (Pimsleur by folder name, others English; editable)
  * a place per audiobook (part, seconds) saved like reading positions and synced with the phone (laptop wins:
    the newest place is kept, an older offline one never overwrites it), its own speed, bookmarks with a note
  * 📝 a Whisper transcript (local mlx-whisper, jobs.py heavy queue, resumable in 10-minute chunks) for read-along
  * 🗑 Delete: everything goes (audio folder to the macOS Trash, transcripts, cover, offline bundle, place, bookmarks)
  * 📴 offline bundles for the phone (book_ab<id>: the detail JSON, audio parts, cover, transcripts), auto-removed
    after the audiobook is finished unless kept

server.py calls setup(module) at start and route(handler, method, path, query) for every request.
"""
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import jobs
import listening

S = None
AUDIO_EXT = {".mp3", ".m4a", ".m4b", ".aac", ".ogg", ".opus", ".flac", ".wav", ".mp4"}
IMG_EXT = {".jpg", ".jpeg", ".png", ".webp"}
CT = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".m4b": "audio/mp4", ".mp4": "audio/mp4", ".aac": "audio/aac",
      ".ogg": "audio/ogg", ".opus": "audio/ogg", ".flac": "audio/flac", ".wav": "audio/wav"}
# sub-folders that belong to the volume above them (sections), not volumes of their own
SECTION_DIR = re.compile(r"^(readings?|bonus|extras?|booklet|supplements?|appendix)$", re.I)
DISC_DIR = re.compile(r"^(cd|disc|disk|part|teil)\s*[-_ ]?(\d+)\b", re.I)
COURSE_RE = re.compile(r"pimsleur|michel thomas|assimil|language transfer|living language|rosetta|coffee break", re.I)
LANGS = {"en": "English", "fr": "French", "pt-BR": "Portuguese (Brazil)", "pt": "Portuguese", "es": "Spanish",
         "de": "German", "it": "Italian", "ja": "Japanese", "zh": "Chinese", "ko": "Korean", "ru": "Russian", "nl": "Dutch"}
_LANG_GUESS = [(r"portugu[eê]s.*(brazil|brasil)|brazilian", "pt-BR"), (r"portugu", "pt"), (r"french|fran[cç]ais", "fr"),
               (r"spanish|espa[nñ]ol", "es"), (r"german|deutsch", "de"), (r"italian", "it"), (r"japanese", "ja"),
               (r"mandarin|chinese", "zh"), (r"korean", "ko"), (r"russian", "ru"), (r"dutch", "nl")]
CHUNK_S = 600                     # Whisper works in 10-minute chunks: a stopped job resumes at the last one
JOB_KIND = "transcribe_audiobook"
BUNDLE_KIND = "offline_audiobook"
_scan_lock = threading.Lock()
_STATE = {"scanning": False, "scanned": 0, "error": None, "files": 0, "done": 0}


def _con():
    return S.db()


def dirs():
    v = S.CFG.get("audiobook_dirs")
    if v is None:
        v = ["~/Documents/LanguageLibrary/audiobooks"]
    return [Path(os.path.expanduser(d)) for d in (v if isinstance(v, list) else [v]) if str(d).strip()]


def setup(server_module, scan=True):
    global S
    S = server_module
    with _con() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS audiobooks(id INTEGER PRIMARY KEY, key TEXT UNIQUE, folder TEXT, series TEXT, vol REAL,
            title TEXT, author TEXT, lang TEXT, lang_set INTEGER DEFAULT 0, course INTEGER DEFAULT 0, rate REAL,
            kept INTEGER DEFAULT 0, finished REAL, added REAL, seen REAL, missing INTEGER DEFAULT 0, cover TEXT);
        CREATE TABLE IF NOT EXISTS audiobook_parts(ab_id INTEGER, part INTEGER, path TEXT, title TEXT, section TEXT,
            dur REAL, size INTEGER, mtime REAL, chapters TEXT, PRIMARY KEY(ab_id, part));
        CREATE TABLE IF NOT EXISTS audiobook_probe(path TEXT PRIMARY KEY, size INTEGER, mtime REAL, dur REAL, tags TEXT,
            chapters TEXT, art INTEGER);
        -- your place: part + seconds into it (ts = when, device = who moved it last)
        CREATE TABLE IF NOT EXISTS audiobook_pos(ab_id INTEGER PRIMARY KEY, part INTEGER, t REAL, ts REAL, device TEXT);
        CREATE TABLE IF NOT EXISTS audiobook_marks(id INTEGER PRIMARY KEY, ab_id INTEGER, part INTEGER, t REAL, note TEXT, ts REAL);
        -- Whisper transcript, per 10-minute chunk of a part: [{s, e, t}] (seconds into the part)
        CREATE TABLE IF NOT EXISTS audiobook_trans(ab_id INTEGER, part INTEGER, chunk INTEGER, segs TEXT, lang TEXT,
            model TEXT, ts REAL, PRIMARY KEY(ab_id, part, chunk));
        """)
    jobs.register(JOB_KIND, transcribe_job)
    jobs.register(BUNDLE_KIND, bundle_job)
    if scan:
        threading.Thread(target=_scan_loop, daemon=True, name="audiobooks").start()


# ---------------------------------------------------------------- scanning

def natural(s):
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", s.lower())]


def _guess_lang(*names):
    t = " ".join(names)
    for pat, code in _LANG_GUESS:
        if re.search(pat, t, re.I):
            return code
    return "en"


def _vol_title(name):
    """'1 - A Game of Thrones' → (1, 'A Game of Thrones'); 'Level 3' → (3, 'Level 3'); 'Azuran Healer 7' → (7, …)."""
    m = re.match(r"^(\d+(?:\.\d+)?)\s*[-–—.:)_]\s*(.+)$", name)
    if m:
        return float(m.group(1)), m.group(2).strip()
    m = re.match(r"^(?:level|book|volume|vol\.?|part|season|unit|band|tome|livro|livre)\s*(\d+)\b", name, re.I)
    if m:
        return float(m.group(1)), name
    m = re.search(r"(?:^|\s)(?:book|vol\.?|volume|#)?\s*(\d+(?:\.\d+)?)$", name, re.I)
    if m:
        return float(m.group(1)), name
    return None, name


def _audio_files(d):
    try:
        return sorted([f for f in d.iterdir() if f.is_file() and f.suffix.lower() in AUDIO_EXT and not f.name.startswith(".")],
                      key=lambda f: natural(f.name))
    except OSError:
        return []


def _subdirs(d):
    try:
        return sorted([x for x in d.iterdir() if x.is_dir() and not x.name.startswith(".")], key=lambda x: natural(x.name))
    except OSError:
        return []


def _has_audio(d):
    for _dp, _dn, fn in os.walk(d):
        if any(Path(f).suffix.lower() in AUDIO_EXT and not f.startswith(".") for f in fn):
            return True
    return False


SIDECAR = ".yomu-audiobook.json"   # optional, in a volume's folder: {title, author, lang, series, vol, parts: {file: title}}


def sidecar(folder):
    """The metadata a downloader (librivox.py) left next to the audio, or {}. Wins over folder names and tags."""
    try:
        d = json.loads((Path(folder) / SIDECAR).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def find_volumes(root):
    """-> [{key, folder, series, vol, title, files: [(path, section, disc)]}] for one audiobook folder root."""
    out = []

    def volume(d, series, files):
        vol, title = _vol_title(d.name)
        if series is None and vol is not None:                # 'The Primal Hunter 16': a series of one (so far)
            base = re.sub(r"\s*(?:book|vol\.?|volume|#)?\s*\d+(?:\.\d+)?$", "", d.name, flags=re.I).strip(" -–")
            series = base or None
        out.append({"key": str(d), "folder": str(d), "series": series, "vol": vol, "title": title, "files": files})

    def walk(d, series):
        own = _audio_files(d)
        subs = [s for s in _subdirs(d) if _has_audio(s)]
        sections = [s for s in subs if SECTION_DIR.match(s.name)]
        discs = [s for s in subs if DISC_DIR.match(s.name)]
        if own or (discs and len(discs) == len(subs)) or (sections and len(sections) == len(subs)):
            files = [(f, "", 0) for f in own]
            for s in discs:
                files += [(f, "", int(DISC_DIR.match(s.name).group(2))) for f in _audio_files(s)]
            for s in sections:
                files += [(f, s.name.capitalize(), 0) for f in _audio_files(s)]
                for ss in _subdirs(s):        # nested inside a section folder: same section
                    files += [(f, s.name.capitalize(), 0) for f in _audio_files(ss)]
            volume(d, series, files)
            for s in subs:                   # anything else under a volume: its own volume, same series
                if s not in sections and s not in discs:
                    walk(s, series)
            return
        for s in subs:
            walk(s, series or d.name)

    if not root.is_dir():
        return out
    for f in _audio_files(root):             # loose files at the top: one audiobook each
        vol, title = _vol_title(f.stem)
        out.append({"key": str(f), "folder": str(f.parent), "series": None, "vol": vol, "title": f.stem,
                    "files": [(f, "", 0)], "single_file": True})
    for d in _subdirs(root):
        if _has_audio(d):
            walk(d, None)
    return out


def _part_sort(files, course):
    def key(x):
        f, section, disc = x
        sec = 0 if not section else 1
        n = f.stem
        if course and not section and re.search(r"reading", n, re.I):
            sec = 1
        m = re.search(r"(?:_U|unit|lesson)[_ ]?(\d+)", n, re.I)
        return (sec, disc, int(m.group(1)) if course and m else -1, natural(n))
    return sorted(files, key=key)


def _clean_titles(stems):
    """Strip what all the file names share (and leading track numbers): 'ASOIAF - Book 1 - … - 01 - Bran I' → '01 - Bran I'."""
    s2 = [re.sub(r"^\d{1,3}[\s._-]+(?=\D)", "", s) for s in stems]
    if len(s2) > 1:
        pre = os.path.commonprefix(s2)
        cut = max(pre.rfind(" - "), pre.rfind("_"), pre.rfind(" "))
        if cut > 0 and all(len(s) > cut + 2 for s in s2):
            s2 = [s[cut:].lstrip(" -_.") for s in s2]
    s2 = [re.sub(r"^\d{1,3}\s*-\s*(?=\S)", "", s) for s in s2]          # '00 - Prologue' → 'Prologue'
    return [s.replace("_", " ").strip() or stems[i] for i, s in enumerate(s2)]


def _course_title(stem):
    m = re.search(r"_U(\d+)_Lesson", stem, re.I) or re.search(r"\bLesson[_ ]?(\d+)$", stem, re.I)
    if m and "reading" not in stem.lower():
        return f"Lesson {int(m.group(1))}"
    m = re.search(r"Unit[_ ]?(\d+)[_ ]Reading|Reading[_ ](?:Lesson[_ ])?(\d+)", stem, re.I)
    if m:
        return f"Reading {int(m.group(1) or m.group(2))}"
    return None


def probe(f):
    """ffprobe once per file (cached by size + mtime): duration, tags, chapters, embedded art."""
    st = f.stat()
    with _con() as c:
        r = c.execute("SELECT * FROM audiobook_probe WHERE path=?", (str(f),)).fetchone()
    if r and r["size"] == st.st_size and abs((r["mtime"] or 0) - st.st_mtime) < 1:
        return {"dur": r["dur"], "tags": json.loads(r["tags"] or "{}"), "chapters": json.loads(r["chapters"] or "[]"), "art": r["art"]}
    d = {"dur": None, "tags": {}, "chapters": [], "art": 0}
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_format", "-show_chapters", "-show_streams", "-of", "json", str(f)],
                             capture_output=True, text=True, timeout=60).stdout
        j = json.loads(out or "{}")
        fm = j.get("format") or {}
        d["dur"] = float(fm.get("duration") or 0) or None
        d["tags"] = {k.lower(): v for k, v in (fm.get("tags") or {}).items() if k.lower() in ("title", "artist", "album", "album_artist", "composer", "track")}
        d["chapters"] = [{"t": round(float(ch.get("start_time") or 0), 2), "title": (ch.get("tags") or {}).get("title") or f"Chapter {i + 1}"}
                         for i, ch in enumerate(j.get("chapters") or [])]
        d["art"] = int(any(s.get("codec_type") == "video" for s in j.get("streams") or []))
    except Exception as ex:  # noqa: BLE001
        print("audiobooks: ffprobe failed for", f.name, ex)
    with _con() as c:
        c.execute("INSERT OR REPLACE INTO audiobook_probe VALUES(?,?,?,?,?,?,?)",
                  (str(f), st.st_size, st.st_mtime, d["dur"], json.dumps(d["tags"]), json.dumps(d["chapters"]), d["art"]))
    return d


def scan():
    """Rescan every audiobook folder: new volumes are added, changed ones updated, vanished ones marked missing."""
    if not _scan_lock.acquire(blocking=False):
        return {"busy": True}
    _STATE.update(scanning=True, error=None)
    try:
        vols = [v for root in dirs() for v in find_volumes(root)]
        _STATE.update(files=sum(len(v["files"]) for v in vols), done=0)
        now, seen = time.time(), set()
        for v in vols:
            course = bool(COURSE_RE.search(f"{v['series'] or ''} {v['title']}"))
            files = _part_sort(v["files"], course)
            probes = []
            for f, _sec, _disc in files:
                probes.append(probe(f))
                _STATE["done"] += 1
            stems = [f.stem for f, _s, _d in files]
            tag_titles = [p["tags"].get("title") for p in probes]
            generic = list(stems)
            for sec in {x[1] for x in files}:          # what the names share, per section (Readings named apart)
                idx = [i for i, x in enumerate(files) if x[1] == sec]
                for i, t in zip(idx, _clean_titles([stems[i] for i in idx])):
                    generic[i] = t
            titles = []
            for i, (f, sec, _d) in enumerate(files):
                t = _course_title(f.stem) if course else None
                if not t and tag_titles[i] and len(set(tag_titles)) == len(tag_titles) and len(files) > 1:
                    t = generic[i] if tag_titles[i] == f.stem else tag_titles[i]
                titles.append(t or (generic[i] if len(files) > 1 else (probes[i]["tags"].get("title") or v["title"])))
            tags0 = probes[0]["tags"] if probes else {}
            author = tags0.get("album_artist") or tags0.get("artist") or tags0.get("composer") or ""
            if course and re.fullmatch(r"pimsleur", author, re.I):
                author = "Pimsleur"
            title = v["title"]
            lang = _guess_lang(v["series"] or "", v["title"]) if course else "en"
            sc = sidecar(v["folder"]) if not v.get("single_file") else {}
            if sc:                                     # a downloader said exactly what this is
                title = str(sc.get("title") or title)
                author = str(sc.get("author") or author)
                lang = sc["lang"] if sc.get("lang") in LANGS else lang
                v["series"], v["vol"] = sc.get("series") or None, sc.get("vol")
                names = sc.get("parts") or {}
                titles = [names.get(f.name) or titles[i] for i, (f, _s, _d) in enumerate(files)]
            with _con() as c:
                r = c.execute("SELECT id, lang_set FROM audiobooks WHERE key=?", (v["key"],)).fetchone()
                if r:
                    ab = r["id"]
                    c.execute("UPDATE audiobooks SET folder=?, series=?, vol=?, title=?, author=?, course=?, seen=?, missing=0"
                              + ("" if r["lang_set"] else ", lang=?") + " WHERE id=?",
                              (v["folder"], v["series"], v["vol"], title, author, int(course), now,
                               *(() if r["lang_set"] else (lang,)), ab))
                else:
                    ab = c.execute("INSERT INTO audiobooks(key, folder, series, vol, title, author, lang, course, added, seen) "
                                   "VALUES(?,?,?,?,?,?,?,?,?,?)",
                                   (v["key"], v["folder"], v["series"], v["vol"], title, author, lang, int(course), now, now)).lastrowid
                old = {r["part"]: r["path"] for r in c.execute("SELECT part, path FROM audiobook_parts WHERE ab_id=?", (ab,))}
                new = {i: str(f) for i, (f, _s, _d) in enumerate(files)}
                if old != new:        # the files changed: transcripts no longer line up with part numbers
                    moved = {p for p, path in old.items() if new.get(p) != path}
                    for p in moved:
                        c.execute("DELETE FROM audiobook_trans WHERE ab_id=? AND part=?", (ab, p))
                c.execute("DELETE FROM audiobook_parts WHERE ab_id=?", (ab,))
                for i, ((f, sec, _d), pr) in enumerate(zip(files, probes)):
                    st = f.stat()
                    chs = pr["chapters"] if len(pr["chapters"]) > 1 else []
                    sec_name = sec or ("Readings" if course and re.search(r"reading", f.stem, re.I) else "")
                    c.execute("INSERT INTO audiobook_parts VALUES(?,?,?,?,?,?,?,?,?)",
                              (ab, i, str(f), titles[i], sec_name, pr["dur"], st.st_size, st.st_mtime, json.dumps(chs, ensure_ascii=False)))
            seen.add(v["key"])
        with _con() as c:
            for r in c.execute("SELECT id, key FROM audiobooks WHERE missing=0").fetchall():
                if r["key"] not in seen:
                    c.execute("UPDATE audiobooks SET missing=1 WHERE id=?", (r["id"],))
        _STATE.update(scanned=time.time())
        return {"volumes": len(vols)}
    except Exception as ex:  # noqa: BLE001
        _STATE["error"] = str(ex)[:300]
        raise
    finally:
        _STATE["scanning"] = False
        _scan_lock.release()


def _scan_loop():
    time.sleep(3)
    while True:
        try:
            scan()
            auto_remove()
        except Exception as ex:  # noqa: BLE001
            print("audiobooks scan:", ex)
        time.sleep(600)


# ---------------------------------------------------------------- reading the library

def _parts(c, ab):
    return [dict(r) for r in c.execute("SELECT part, path, title, section, dur, size, chapters FROM audiobook_parts WHERE ab_id=? ORDER BY part", (ab,))]


def _trans_done(c, ab, parts):
    have = {}
    for r in c.execute("SELECT part, COUNT(*) FROM audiobook_trans WHERE ab_id=? GROUP BY part", (ab,)):
        have[r[0]] = r[1]
    return {p["part"] for p in parts if have.get(p["part"], 0) >= max(1, math.ceil((p["dur"] or 1) / CHUNK_S))}


def _item(c, r, parts=None):
    parts = parts if parts is not None else _parts(c, r["id"])
    pos = c.execute("SELECT part, t, ts, device FROM audiobook_pos WHERE ab_id=?", (r["id"],)).fetchone()
    total = sum(p["dur"] or 0 for p in parts)
    done = 0.0
    if pos:
        done = sum(p["dur"] or 0 for p in parts if p["part"] < pos["part"]) + (pos["t"] or 0)
    tr = _trans_done(c, r["id"], parts)
    status = "read" if r["finished"] else "in_progress" if pos and done > 5 else "unread"
    return {"id": r["id"], "kind": "audiobook", "title": r["title"], "series": r["series"], "vol": r["vol"],
            "author": r["author"] or "", "lang": r["lang"] or "en", "course": bool(r["course"]), "kept": bool(r["kept"]),
            "rate": r["rate"], "finished": r["finished"], "status": status, "parts": len(parts),
            "duration": round(total, 1), "listened": round(min(done, total), 1),
            "progress": round(min(1.0, done / total), 4) if total else 0,
            "position": {"part": pos["part"], "t": pos["t"], "ts": pos["ts"]} if pos else None,
            "updated": (pos["ts"] if pos else None) or r["added"],
            "transcript": {"parts": len(tr), "of": len(parts)}, "size": sum(p["size"] or 0 for p in parts),
            "bundle": _bundle_brief(r["id"])}


def items():
    with _con() as c:
        rows = c.execute("SELECT * FROM audiobooks WHERE missing=0").fetchall()
        out = [_item(c, r) for r in rows]
    out.sort(key=lambda x: (x["series"] or x["title"], x["vol"] if x["vol"] is not None else 1e9, natural(x["title"])))
    return {"items": out, "dirs": [str(d).replace(str(Path.home()), "~") for d in dirs()],
            "scanning": _STATE["scanning"], "scan": {k: _STATE[k] for k in ("files", "done", "error", "scanned")},
            "langs": LANGS}


def _siblings(c, r):
    if not r["series"]:
        return []
    return [{"id": x["id"], "title": x["title"], "vol": x["vol"]} for x in sorted(
        c.execute("SELECT id, title, vol FROM audiobooks WHERE series=? AND missing=0", (r["series"],)).fetchall(),
        key=lambda x: (x["vol"] if x["vol"] is not None else 1e9, natural(x["title"])))]


def detail(ab):
    with _con() as c:
        r = c.execute("SELECT * FROM audiobooks WHERE id=?", (ab,)).fetchone()
        if not r or r["missing"]:
            return None
        parts = _parts(c, ab)
        d = _item(c, r, parts)
        tr = _trans_done(c, ab, parts)
        partial = {x[0] for x in c.execute("SELECT DISTINCT part FROM audiobook_trans WHERE ab_id=?", (ab,))}
        start = 0.0
        d["part_list"] = []
        for p in parts:
            d["part_list"].append({"part": p["part"], "title": p["title"], "section": p["section"] or "", "dur": p["dur"],
                                   "start": round(start, 2), "chapters": json.loads(p["chapters"] or "[]"),
                                   "ext": Path(p["path"]).suffix.lower(), "transcript": p["part"] in tr,
                                   "transcript_partial": p["part"] in partial and p["part"] not in tr})
            start += p["dur"] or 0
        d["marks"] = [dict(m) for m in c.execute("SELECT id, part, t, note, ts FROM audiobook_marks WHERE ab_id=? ORDER BY part, t", (ab,))]
        sib = _siblings(c, r)
        d["siblings"] = sib
        i = next((k for k, x in enumerate(sib) if x["id"] == ab), None)
        d["next"] = sib[i + 1]["id"] if i is not None and i + 1 < len(sib) else None
        d["prev"] = sib[i - 1]["id"] if i else None
    d["cover"] = bool(cover_file(ab))
    d["job"] = _job_brief(ab)
    return d


def _job_brief(ab):
    for j in jobs.list_jobs(kind=JOB_KIND, limit=50):
        if int((j.get("params") or {}).get("id", -1)) == ab:
            return {k: j.get(k) for k in ("id", "state", "progress", "eta_s", "msg", "error", "params", "position")}
    return None


# ---------------------------------------------------------------- covers

def covers_dir():
    return Path(S.DATA) / "covers"


def cover_file(ab):
    """Folder image (cover/folder/EmbeddedCover first), else the art embedded in the first part; cached small in DATA/covers."""
    cd = covers_dir()
    cd.mkdir(parents=True, exist_ok=True)
    for f in cd.glob(f"ab{ab}.*"):
        return None if f.suffix == ".none" else f
    with _con() as c:
        r = c.execute("SELECT folder, key FROM audiobooks WHERE id=?", (ab,)).fetchone()
        parts = [p["path"] for p in c.execute("SELECT path FROM audiobook_parts WHERE ab_id=? ORDER BY part", (ab,))]
    if not r:
        return None
    src = None
    folder = Path(r["folder"])
    if folder.is_dir() and Path(r["key"]).is_dir():
        imgs = sorted([f for f in folder.iterdir() if f.suffix.lower() in IMG_EXT and not f.name.startswith(".")],
                      key=lambda f: (0 if re.search(r"cover|folder|front", f.stem, re.I) else 1, -f.stat().st_size))
        if imgs:
            src = imgs[0]
    out = None
    if src:
        out = cd / f"ab{ab}{src.suffix.lower()}"
        shutil.copy2(src, out)
    elif parts:
        out = cd / f"ab{ab}.jpg"
        try:
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", parts[0], "-an", "-frames:v", "1", str(out)],
                           capture_output=True, timeout=60)
        except Exception:  # noqa: BLE001
            pass
        if not out.exists() or out.stat().st_size < 100:
            out.unlink(missing_ok=True)
            out = None
    if not out:
        (cd / f"ab{ab}.none").touch()
        return None
    try:
        subprocess.run(["sips", "-Z", "600", str(out)], capture_output=True, timeout=20)
    except Exception:  # noqa: BLE001
        pass
    return out


# ---------------------------------------------------------------- places, settings, bookmarks

def set_position(ab, part, t, ts=None, device="mac", rate=None, seek=False):
    """Newest wins: an older place (an offline one replayed late) never overwrites a newer one. -> 'applied'|'stale'.
    Also logs the 🎧 listening time since this device's last update (listening.ab_progress; seek=True: the page
    jumped, nothing to count) — even for a 'stale' place, which is still time spent listening on that device."""
    ts = float(ts or time.time())
    part, t = int(part), max(0.0, float(t))
    with _con() as c:
        r = c.execute("SELECT id FROM audiobooks WHERE id=?", (ab,)).fetchone()
        if not r:
            raise LookupError("no such audiobook")
        try:
            listening.ab_progress(c, ab, part, t, ts, device, rate, seek)
        except Exception as ex:  # noqa: BLE001  (listening stats must never block saving the place)
            print("listening:", ex)
        old = c.execute("SELECT ts FROM audiobook_pos WHERE ab_id=?", (ab,)).fetchone()
        if old and old["ts"] is not None and old["ts"] > ts:
            return "stale"
        c.execute("INSERT OR REPLACE INTO audiobook_pos(ab_id, part, t, ts, device) VALUES(?,?,?,?,?)", (ab, part, t, ts, device))
        # finished: the last part, within its last 30 seconds
        last = c.execute("SELECT part, dur FROM audiobook_parts WHERE ab_id=? ORDER BY part DESC LIMIT 1", (ab,)).fetchone()
        if last and part == last["part"] and last["dur"] and t >= last["dur"] - 30:
            c.execute("UPDATE audiobooks SET finished=COALESCE(finished, ?) WHERE id=?", (ts, ab))
    return "applied"


def update_settings(ab, b):
    with _con() as c:
        if not c.execute("SELECT 1 FROM audiobooks WHERE id=?", (ab,)).fetchone():
            raise LookupError("no such audiobook")
        if "lang" in b:
            lang = str(b["lang"])
            if lang not in LANGS:
                raise ValueError("unknown language")
            c.execute("UPDATE audiobooks SET lang=?, lang_set=1 WHERE id=?", (lang, ab))
        if "kept" in b:
            c.execute("UPDATE audiobooks SET kept=? WHERE id=?", (int(bool(b["kept"])), ab))
        if "rate" in b:
            c.execute("UPDATE audiobooks SET rate=? WHERE id=?", (max(0.5, min(3.0, float(b["rate"]))), ab))
        if "finished" in b:
            c.execute("UPDATE audiobooks SET finished=? WHERE id=?", (time.time() if b["finished"] else None, ab))
    return detail(ab)


def add_mark(ab, part, t, note=""):
    with _con() as c:
        c.execute("INSERT INTO audiobook_marks(ab_id, part, t, note, ts) VALUES(?,?,?,?,?)",
                  (ab, int(part), float(t), str(note or "")[:500], time.time()))
    return detail(ab)["marks"]


def del_mark(ab, mid):
    with _con() as c:
        c.execute("DELETE FROM audiobook_marks WHERE ab_id=? AND id=?", (ab, int(mid)))
    return detail(ab)["marks"]


def transcript(ab, part):
    with _con() as c:
        rows = c.execute("SELECT chunk, segs, lang FROM audiobook_trans WHERE ab_id=? AND part=? ORDER BY chunk", (ab, part)).fetchall()
        p = c.execute("SELECT dur FROM audiobook_parts WHERE ab_id=? AND part=?", (ab, part)).fetchone()
    if not rows:
        return None
    segs = [s for r in rows for s in json.loads(r["segs"])]
    need = max(1, math.ceil(((p["dur"] if p else 0) or 1) / CHUNK_S))
    return {"part": part, "lang": rows[0]["lang"], "complete": len(rows) >= need, "segments": segs}


# ---------------------------------------------------------------- 📝 Whisper transcripts (jobs.py, one heavy job at a time)

def whisper_python():
    for p in (S.CFG.get("whisper_python"), str(Path(S.HERE) / "tools" / "whisper-venv" / "bin" / "python")):
        if p and Path(os.path.expanduser(p)).is_file():
            return os.path.expanduser(p)
    return None


def whisper_lang(tag):
    return (tag or "en").split("-")[0]


class _Worker:
    """transcribe_worker.py kept running for the whole job (the model loads once)."""

    def __init__(self, lang):
        py = whisper_python()
        if not py:
            raise RuntimeError("Whisper isn't installed: set \"whisper_python\" in config.json to a Python with mlx-whisper, "
                               "or run: python3 -m venv tools/whisper-venv && tools/whisper-venv/bin/pip install mlx-whisper")
        self.p = subprocess.Popen([py, str(Path(S.HERE) / "transcribe_worker.py"),
                                   S.CFG.get("whisper_model") or "mlx-community/whisper-large-v3-turbo", lang],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)

    def run(self, audio, start, dur, on_progress):
        self.p.stdin.write(json.dumps({"audio": audio, "start": start, "dur": dur}) + "\n")
        self.p.stdin.flush()
        while True:
            line = self.p.stdout.readline()
            if not line:
                raise RuntimeError("Whisper stopped unexpectedly")
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if "p" in m:
                on_progress(m["p"])
            elif "error" in m:
                raise RuntimeError("Whisper: " + m["error"])
            elif "segments" in m:
                return m["segments"]

    def close(self):
        try:
            self.p.kill()
        except Exception:  # noqa: BLE001
            pass


def transcribe_job(params, report):
    ab = int(params["id"])
    want = params.get("parts")
    with _con() as c:
        r = c.execute("SELECT * FROM audiobooks WHERE id=?", (ab,)).fetchone()
        if not r:
            raise ValueError("no such audiobook")
        parts = [p for p in _parts(c, ab) if want is None or p["part"] in want]
        have = {(x[0], x[1]) for x in c.execute("SELECT part, chunk FROM audiobook_trans WHERE ab_id=?", (ab,))}
    lang = whisper_lang(r["lang"])
    todo = []
    for p in parts:
        n = max(1, math.ceil((p["dur"] or 1) / CHUNK_S))
        for k in range(n):
            todo.append((p, k, min(CHUNK_S, (p["dur"] or CHUNK_S) - k * CHUNK_S)))
    total = sum(max(1.0, d) for _p, _k, d in todo) or 1.0
    left = [x for x in todo if (x[0]["part"], x[1]) not in have]
    done_s = total - sum(max(1.0, d) for _p, _k, d in left)
    if not left:
        report(1.0, "already transcribed", 0)
        return {"id": ab, "chunks": 0}
    t0, worked = time.time(), 0.0
    w = _Worker(lang)
    try:
        for p, k, dur in left:
            label = f"{p['title']}" + (f" ({k + 1}/{math.ceil((p['dur'] or 1) / CHUNK_S)})" if (p["dur"] or 0) > CHUNK_S else "")

            def prog(f, _d=dur, _label=label):
                cur = done_s + worked + f * _d
                el = time.time() - t0
                speed = (worked + f * _d) / el if el > 3 and worked + f * _d > 0 else None
                report(cur / total, f"📝 {_label}", (total - cur) / speed if speed else None)
            prog(0)
            segs = w.run(p["path"], k * CHUNK_S, dur, prog)
            off = k * CHUNK_S
            segs = [{"s": round(s["s"] + off, 2), "e": round(s["e"] + off, 2), "t": s["t"]} for s in segs]
            with _con() as c:
                c.execute("INSERT OR REPLACE INTO audiobook_trans VALUES(?,?,?,?,?,?,?)",
                          (ab, p["part"], k, json.dumps(segs, ensure_ascii=False), r["lang"],
                           S.CFG.get("whisper_model") or "whisper-large-v3-turbo", time.time()))
            worked += max(1.0, dur)
            prog(0, 0)
    finally:
        w.close()
    report(1.0, "done", 0)
    return {"id": ab, "chunks": len(left), "seconds": round(time.time() - t0, 1)}


def transcribe(ab, parts=None, device=None):
    with _con() as c:
        if not c.execute("SELECT 1 FROM audiobooks WHERE id=? AND missing=0", (ab,)).fetchone():
            raise LookupError("no such audiobook")
    parts = sorted({int(x) for x in parts}) if parts else None
    return jobs.enqueue(JOB_KIND, {"id": ab, "parts": parts}, key=f"{ab}:{parts or 'all'}", device_id=device, force=True)


# ---------------------------------------------------------------- 🗑 delete: nothing left behind

def _trash(p):
    """Move into ~/.Trash with a unique name (files on another disk are deleted)."""
    trash = Path(os.environ.get("YOMU_TRASH_DIR") or Path.home() / ".Trash")     # YOMU_TRASH_DIR: tests
    if not p.exists():
        return
    if trash.is_dir() and p.stat().st_dev == trash.stat().st_dev:
        dest = trash / p.name
        n = 1
        while dest.exists():
            dest = trash / f"{p.stem} {time.strftime('%H%M%S')}{'-' + str(n) if n > 1 else ''}{p.suffix}"
            n += 1
        shutil.move(str(p), str(dest))
    elif p.is_dir():
        shutil.rmtree(p)
    else:
        p.unlink()


def _under(root, path):
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except ValueError:
        return False


def delete_plan(ids=None, series=None):
    ids = {int(i) for i in ids or []}
    with _con() as c:
        if series:
            ids |= {r[0] for r in c.execute("SELECT id FROM audiobooks WHERE series=?", (series,))}
        rows = [c.execute("SELECT * FROM audiobooks WHERE id=?", (i,)).fetchone() for i in sorted(ids)]
        rows = [r for r in rows if r]
        roots = [Path(d).resolve() for d in dirs()]
        # what goes to the Trash: each volume's own folder (everything in it: audio, images, booklets, other apps'
        # bookmark files), or just its files when it sits loose in an audiobook folder
        targets = []
        for r in rows:
            key = Path(r["key"])
            if key.is_dir() and key.resolve() not in roots:
                targets.append(key)
            else:
                targets += [Path(p[0]) for p in c.execute("SELECT path FROM audiobook_parts WHERE ab_id=?", (r["id"],))]
        # the series folder too, when every volume in it goes
        series_dirs = set()
        for s in {r["series"] for r in rows if r["series"]}:
            folders = {Path(r["key"]).parent for r in rows if r["series"] == s and Path(r["key"]).is_dir()}
            for f in folders:
                if f.resolve() in roots or not f.is_dir():
                    continue
                others = [x for x in c.execute("SELECT id, key FROM audiobooks").fetchall() if _under(f, x["key"]) and x["id"] not in ids]
                if not others:
                    series_dirs.add(f)
        if series_dirs:
            targets = [t for t in targets if not any(_under(sd, t) for sd in series_dirs)] + sorted(series_dirs)
        # anything else that lives inside a target goes with it
        also = [x for x in c.execute("SELECT id, title, key FROM audiobooks WHERE missing=0").fetchall()
                if x["id"] not in ids and any(_under(t, x["key"]) for t in targets if t.is_dir())]
        ids |= {x["id"] for x in also}
        n_trans = c.execute(f"SELECT COUNT(DISTINCT ab_id || ':' || part) FROM audiobook_trans WHERE ab_id IN ({','.join('?' * len(ids)) or 'NULL'})",
                            tuple(ids)).fetchone()[0]
        n_marks = c.execute(f"SELECT COUNT(*) FROM audiobook_marks WHERE ab_id IN ({','.join('?' * len(ids)) or 'NULL'})", tuple(ids)).fetchone()[0]
        n_pos = c.execute(f"SELECT COUNT(*) FROM audiobook_pos WHERE ab_id IN ({','.join('?' * len(ids)) or 'NULL'})", tuple(ids)).fetchone()[0]
        titles = [((r["series"] + " · ") if r["series"] else "") + r["title"] for r in rows] + [x["title"] + " (inside the same folder)" for x in also]
    files, total = [], 0
    for t in targets:
        if t.is_dir():
            n, sz = 0, 0
            for dp, _dn, fn in os.walk(t):
                for f in fn:
                    n += 1
                    try:
                        sz += (Path(dp) / f).stat().st_size
                    except OSError:
                        pass
            files.append({"path": str(t).replace(str(Path.home()), "~") + "/", "files": n, "size": sz, "folder": True})
            total += sz
        elif t.exists():
            sz = t.stat().st_size
            files.append({"path": str(t).replace(str(Path.home()), "~"), "files": 1, "size": sz, "folder": False})
            total += sz
    covers = [f.name for i in ids for f in covers_dir().glob(f"ab{i}.*")] if covers_dir().exists() else []
    bundles = []
    for i in ids:
        b = bundle_dir(i)
        if b.exists():
            bundles.append({"id": i, "size": sum(f.stat().st_size for f in b.rglob("*") if f.is_file() and f.stat().st_nlink == 1)})
    return {"ids": sorted(ids), "titles": titles, "files": files, "total": total, "transcripts": n_trans, "bookmarks": n_marks,
            "positions": n_pos, "covers": len([c for c in covers if not c.endswith(".none")]), "offline_bundles": len(bundles),
            "_targets": [str(t) for t in targets]}


def delete(ids=None, series=None):
    plan = delete_plan(ids, series)
    for t in plan.pop("_targets"):
        _trash(Path(t))
    gone = plan["ids"]
    for i in gone:
        for j in jobs.list_jobs(kind=JOB_KIND, limit=200) + jobs.list_jobs(kind=BUNDLE_KIND, limit=200):
            if int((j.get("params") or {}).get("id", -1)) == i and j["state"] in ("queued", "processing"):
                try:
                    jobs.cancel(j["id"])
                except LookupError:
                    pass
        shutil.rmtree(bundle_dir(i), ignore_errors=True)
        for f in covers_dir().glob(f"ab{i}.*") if covers_dir().exists() else []:
            f.unlink(missing_ok=True)
    with _con() as c:
        q = ",".join("?" * len(gone)) or "NULL"
        paths = [r[0] for r in c.execute(f"SELECT path FROM audiobook_parts WHERE ab_id IN ({q})", tuple(gone))]
        for tbl, col in (("audiobook_parts", "ab_id"), ("audiobook_pos", "ab_id"), ("audiobook_marks", "ab_id"),
                         ("audiobook_trans", "ab_id"), ("audiobooks", "id")):
            c.execute(f"DELETE FROM {tbl} WHERE {col} IN ({q})", tuple(gone))
        c.executemany("DELETE FROM audiobook_probe WHERE path=?", [(p,) for p in paths])
        c.execute(f"DELETE FROM favorites WHERE key IN ({q})", tuple(f"b:{i}" for i in gone))
    return {"deleted": len(gone), **plan}


# ---------------------------------------------------------------- 📴 offline bundles (book_ab<id>, same format as books)

def bundle_dir(ab):
    return Path(S.DATA) / "offline" / f"book_ab{int(ab)}"


def manifest(ab):
    try:
        return json.loads((bundle_dir(ab) / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def bundle_sig(ab):
    """What a bundle is built from: the parts, the transcripts and the UI (the place is synced on its own)."""
    with _con() as c:
        parts = [tuple(r) for r in c.execute("SELECT part, path, title, dur, size FROM audiobook_parts WHERE ab_id=? ORDER BY part", (ab,))]
        tr = [tuple(r) for r in c.execute("SELECT part, chunk, ts FROM audiobook_trans WHERE ab_id=? ORDER BY part, chunk", (ab,))]
        r = c.execute("SELECT title, series, vol, lang, author FROM audiobooks WHERE id=?", (ab,)).fetchone()
    ui = hashlib.sha256((Path(S.HERE) / "index.html").read_bytes()).hexdigest()[:12]
    return {"content": hashlib.sha1(json.dumps([parts, tr, tuple(r) if r else None], default=str).encode()).hexdigest()[:16], "ui": ui}


def _bundle_brief(ab):
    man = manifest(ab)
    if not man:
        return None
    return {"version": man.get("version"), "built": man.get("built"), "total_bytes": man.get("total_bytes")}


def estimate(ab):
    man = manifest(ab)
    if man:
        return {"tid": f"ab{ab}", "bytes": man["total_bytes"], "parts": {"audio": man["total_bytes"]}, "ready": True, "built": man["built"]}
    with _con() as c:
        if not c.execute("SELECT 1 FROM audiobooks WHERE id=? AND missing=0", (ab,)).fetchone():
            return None
        audio = c.execute("SELECT COALESCE(SUM(size),0) FROM audiobook_parts WHERE ab_id=?", (ab,)).fetchone()[0]
    ui = (Path(S.HERE) / "index.html").stat().st_size
    return {"tid": f"ab{ab}", "bytes": audio + ui + 200_000, "parts": {"text": ui + 200_000, "dict": 0, "audio": audio}, "ready": False}


def bundle_job(params, report):
    import offline
    ab = int(params["id"])
    t0 = time.time()
    sig = bundle_sig(ab)
    d = detail(ab)
    if not d:
        raise ValueError("no such audiobook")
    root = bundle_dir(ab).parent
    root.mkdir(parents=True, exist_ok=True)
    tmp = root / f".book_ab{ab}.building"
    shutil.rmtree(tmp, ignore_errors=True)
    (tmp / "api").mkdir(parents=True)
    routes, ctypes = {}, {}
    try:
        def put(rel, data, key=None, ct=None):
            f = tmp / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(data)
            if key:
                routes[key] = rel
            if ct:
                ctypes[rel] = ct
        put(f"api/audiobook_{ab}.json", json.dumps(d, ensure_ascii=False).encode(), f"/api/audiobooks/{ab}")
        put("api/ab_list_item.json", json.dumps({k: v for k, v in d.items() if k not in ("part_list", "marks", "siblings")},
                                                ensure_ascii=False).encode())
        cf = cover_file(ab)
        if cf:
            rel = "cover" + cf.suffix.lower()
            put(rel, cf.read_bytes(), f"/api/audiobooks/{ab}/cover", {".png": "image/png", ".webp": "image/webp"}.get(cf.suffix.lower(), "image/jpeg"))
        for p in d["part_list"]:
            tj = transcript(ab, p["part"])
            if tj:
                put(f"api/transcript_{p['part']}.json", json.dumps(tj, ensure_ascii=False).encode(), f"/api/audiobooks/{ab}/transcript/{p['part']}")
        with _con() as c:
            paths = {r["part"]: r["path"] for r in c.execute("SELECT part, path FROM audiobook_parts WHERE ab_id=?", (ab,))}
        (tmp / "audio").mkdir()
        n = len(paths)
        for k, (part, path) in enumerate(sorted(paths.items())):
            src = Path(path)
            if not src.is_file():
                raise RuntimeError(f"audio part {part} missing")
            ext = src.suffix.lower()
            rel = f"audio/{part}{ext}"
            offline._link_or_copy(src, tmp / rel)
            routes[f"/api/audiobooks/{ab}/audio/{part}"] = rel
            ctypes[rel] = CT.get(ext, "audio/mpeg")
            report(0.1 + 0.4 * (k + 1) / n, f"audio {k + 1}/{n}")
        put("index.html", (Path(S.HERE) / "index.html").read_bytes())
        # sha256 of every file (hard-linked audio that was already hashed in the old bundle keeps its hash)
        old = {x["path"]: x for x in (manifest(ab) or {}).get("files", [])}
        files = []
        all_files = sorted(p for p in tmp.rglob("*") if p.is_file())
        for k, f in enumerate(all_files):
            rel = f.relative_to(tmp).as_posix()
            st, o = f.stat(), old.get(rel)
            try:
                so = (bundle_dir(ab) / rel).stat() if o else None
            except OSError:
                so = None
            if so and so.st_ino == st.st_ino and so.st_dev == st.st_dev and o["bytes"] == st.st_size:
                files.append({"path": rel, "bytes": st.st_size, "sha256": o["sha256"]})
            else:
                files.append({"path": rel, "bytes": st.st_size, "sha256": offline.sha256_file(f)})
            report(0.5 + 0.48 * (k + 1) / len(all_files), "checking")
        man = {"format": offline.FORMAT, "tid": f"ab{ab}", "ab": ab, "title": ((d["series"] + " · ") if d["series"] and d["series"] not in d["title"] else "") + d["title"],
               "kind": "audiobook", "built": time.time(), "version": offline.bundle_version(files), "sigs": sig, "audio": True,
               "index_version": sig["ui"], "files": files, "total_bytes": sum(x["bytes"] for x in files), "routes": routes,
               "tables": [], "content_types": ctypes, "expires": time.time() + 3650 * 86400}
        (tmp / "manifest.json").write_text(json.dumps(man, ensure_ascii=False, indent=1), encoding="utf-8")
        final, oldd = bundle_dir(ab), root / f".book_ab{ab}.old"
        shutil.rmtree(oldd, ignore_errors=True)
        if final.exists():
            final.rename(oldd)
        tmp.rename(final)
        shutil.rmtree(oldd, ignore_errors=True)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    report(1.0, "ready", 0)
    return {"tid": f"ab{ab}", "total_bytes": man["total_bytes"], "files": len(files), "version": man["version"],
            "seconds": round(time.time() - t0, 1)}


def prepare(ab, device=None, rebuild=False):
    with _con() as c:
        if not c.execute("SELECT 1 FROM audiobooks WHERE id=? AND missing=0", (ab,)).fetchone():
            raise LookupError("no such audiobook")
    force = rebuild or manifest(ab) is None or bool(stale(ab))
    return jobs.enqueue(BUNDLE_KIND, {"id": ab}, key=str(ab), device_id=device, force=force)


def stale(ab):
    man = manifest(ab)
    if not man:
        return []
    now = bundle_sig(ab)
    return [k for k in ("content", "ui") if (man.get("sigs") or {}).get(k) != now.get(k)]


def _active_bundle_job(ab):
    for j in jobs.list_jobs(kind=BUNDLE_KIND, limit=100):
        if int((j.get("params") or {}).get("id", -1)) == ab and j["state"] in ("queued", "processing"):
            return j
    return None


def bundle_info(ab, urgent=False):
    man = manifest(ab)
    if not man:
        return None
    reasons = stale(ab)
    job = _active_bundle_job(ab)
    if reasons and not job and urgent:
        job = jobs.enqueue(BUNDLE_KIND, {"id": ab}, key=str(ab), force=True)
    out = {"version": man.get("version"), "built": man.get("built"), "audio": True, "total_bytes": man.get("total_bytes"),
           "stale": bool(reasons), "reasons": reasons}
    if job:
        out["job"] = {k: job.get(k) for k in ("id", "kind", "state", "progress", "eta_s", "msg")}
    return out


def bundled_ids():
    root = Path(S.DATA) / "offline"
    return sorted(int(d.name[7:]) for d in root.glob("book_ab*") if d.name[7:].isdigit() and (d / "manifest.json").exists()) if root.exists() else []


def finished_keep_days():
    return float(S.CFG.get("audiobook_finished_keep_days", 2))


def auto_remove():
    """A finished audiobook's offline copy goes after a couple of days, unless 📌 kept (the phone follows on its next sync)."""
    now = time.time()
    with _con() as c:
        for ab in bundled_ids():
            r = c.execute("SELECT finished, kept FROM audiobooks WHERE id=?", (ab,)).fetchone()
            if not r or (r["finished"] and not r["kept"] and now - r["finished"] > finished_keep_days() * 86400):
                shutil.rmtree(bundle_dir(ab), ignore_errors=True)


def listing():
    out = []
    for ab in bundled_ids():
        man = manifest(ab)
        if man:
            out.append({"tid": f"ab{ab}", "title": man["title"], "state": "ready", "bytes": man["total_bytes"], "files": len(man["files"]),
                        "built": man["built"], "audio": True, "kind": "audiobook", "index_version": man.get("index_version"),
                        "expires": man.get("expires")})
    have = {x["tid"] for x in out}
    seen = set()
    for j in jobs.list_jobs(kind=BUNDLE_KIND, limit=200):
        tid = f"ab{(j.get('params') or {}).get('id')}"
        if tid in seen:
            continue
        seen.add(tid)
        row = next((x for x in out if x["tid"] == tid), None)
        if row is None and j["state"] in ("queued", "processing", "failed", "cancelled"):
            row = {"tid": tid, "title": None, "state": j["state"], "bytes": None, "built": None, "expires": None, "kind": "audiobook"}
            out.append(row)
        if row is not None:
            row["job"] = {k: j.get(k) for k in ("id", "state", "progress", "eta_s", "msg", "error")}
            if j["state"] in ("queued", "processing") and tid in have:
                row["state"] = "updating"
    return out


def sync_state(device, ids=()):
    """For /api/sync/state: every audiobook bundled on the Mac or asked for — the Mac's place, speed, finished/kept,
    and whether the phone should drop its copy (deleted, or finished and not kept)."""
    want = set(bundled_ids()) | {int(i) for i in ids}
    out = []
    with _con() as c:
        for ab in sorted(want):
            r = c.execute("SELECT * FROM audiobooks WHERE id=?", (ab,)).fetchone()
            if not r or r["missing"]:
                out.append({"tid": f"ab{ab}", "id": ab, "missing": True, "remove_local": True})
                continue
            pos = c.execute("SELECT part, t, ts, device FROM audiobook_pos WHERE ab_id=?", (ab,)).fetchone()
            drop = bool(r["finished"] and not r["kept"] and time.time() - r["finished"] > finished_keep_days() * 86400)
            out.append({"tid": f"ab{ab}", "id": ab, "title": r["title"], "kind": "audiobook",
                        "position": {"part": pos["part"], "t": pos["t"], "ts": pos["ts"], "device": pos["device"]} if pos else None,
                        "rate": r["rate"], "finished": r["finished"], "kept": bool(r["kept"]), "remove_local": drop,
                        "bundle": None if drop else bundle_info(ab, urgent=True)})
    return out


# ---------------------------------------------------------------- HTTP

def _send_file(h, f, ct):
    data = f.read_bytes()
    h.send_response(200)
    h.send_header("Content-Type", ct)
    h.send_header("Content-Length", str(len(data)))
    h.send_header("Cache-Control", "max-age=3600")
    h.end_headers()
    h.wfile.write(data)


def route(h, method, p, q):
    if not (p == "/api/audiobooks" or p.startswith("/api/audiobooks/")):
        return False
    dev = (getattr(h, "device", None) or {}).get("id")
    try:
        if p == "/api/audiobooks" and method == "GET":
            return h.send(200, items()) or True
        if p == "/api/audiobooks/scan" and method == "POST":
            threading.Thread(target=scan, daemon=True).start()
            return h.send(200, {"ok": True}) or True
        if p == "/api/audiobooks/delete" and method == "POST":
            b = h.body()
            if b.get("dry", True):
                plan = delete_plan(b.get("ids"), b.get("series"))
                plan.pop("_targets", None)
                return h.send(200, plan) or True
            return h.send(200, delete(b.get("ids"), b.get("series"))) or True
        if p == "/api/audiobooks/transcribe" and method == "POST":
            b = h.body()
            return h.send(200, {"job": transcribe(int(b["id"]), b.get("parts"), dev)}) or True
        m = re.fullmatch(r"/api/audiobooks/(\d+)(?:/(.*))?", p)
        if not m:
            return h.send(404, {"error": "not found"}) or True
        ab, sub = int(m.group(1)), m.group(2) or ""
        if sub == "" and method == "GET":
            d = detail(ab)
            return h.send(200 if d else 404, d or {"error": "not found"}) or True
        if sub == "cover" and method == "GET":
            f = cover_file(ab)
            if not f:
                return h.send(404, {"error": "no cover"}) or True
            return _send_file(h, f, {".png": "image/png", ".webp": "image/webp"}.get(f.suffix.lower(), "image/jpeg")) or True
        ma = re.fullmatch(r"audio/(\d+)", sub)
        if ma and method == "GET":
            with _con() as c:
                r = c.execute("SELECT path FROM audiobook_parts WHERE ab_id=? AND part=?", (ab, int(ma.group(1)))).fetchone()
            f = Path(r["path"]) if r else None
            if not f or not f.is_file() or f.suffix.lower() not in AUDIO_EXT:
                return h.send(404, {"error": "no such audio"}) or True
            return h.send_file_range(f, CT.get(f.suffix.lower(), "audio/mpeg")) or True
        mt = re.fullmatch(r"transcript/(\d+)", sub)
        if mt and method == "GET":
            t = transcript(ab, int(mt.group(1)))
            return h.send(200 if t else 404, t or {"error": "no transcript"}) or True
        if sub == "position" and method == "POST":
            b = h.body()
            ts = getattr(h, "offline_now", None) or b.get("ts") or time.time()
            device = getattr(h, "sync_device", None) or dev or "mac"
            res = set_position(ab, b.get("part", 0), b.get("t", 0), min(float(ts), time.time() + 5), device,
                               rate=b.get("rate"), seek=bool(b.get("seek")))
            if "rate" in b and b["rate"]:
                update_settings(ab, {"rate": b["rate"]})
            return h.send(200, {"ok": True, "result": res}) or True
        if sub == "settings" and method == "POST":
            return h.send(200, update_settings(ab, h.body())) or True
        if sub == "marks" and method == "POST":
            b = h.body()
            if b.get("delete"):
                return h.send(200, {"marks": del_mark(ab, b["delete"])}) or True
            return h.send(200, {"marks": add_mark(ab, b.get("part", 0), b.get("t", 0), b.get("note", ""))}) or True
        if sub == "prepare" and method == "POST":
            return h.send(200, {"job": prepare(ab, dev, bool(h.body().get("rebuild")))}) or True
        return h.send(404, {"error": "not found"}) or True
    except LookupError as ex:
        h.send(404, {"error": str(ex)})
    except (ValueError, KeyError, TypeError) as ex:
        h.send(400, {"error": str(ex)})
    return True
