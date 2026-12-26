"""📴 文 The grammar pack: the whole grammar dictionary for the phone app, so 🔎 grammar search and the grammar cards
work without the Mac (docs/offline-api.md §11).

One bundle, same format as the book bundles (offline.py: manifest + files, sha256, `version`), served at
/api/offline/book_grammar/… with tid "grammar":

    search.json   {format, built, points: [the grammar_search_index() rows + precomputed normalised strings],
                   library: GET /api/grammar/library (all levels) for the offline 📈 Grammar page}
    points.json   {"<point>": GET /api/grammar/point?point=<point>} for EVERY point: your deck's points (explanation,
                   up to 3 deck examples, related points, library counts and examples), the Hanabira extras and the
                   Hanabira reference points (REF)

Built by job kind "grammar_pack" (jobs.py heavy queue). The deck points' notes are fetched from AnkiConnect in
bulk (notesInfo, 500 ids per call) instead of once per point. Anki closed → the job skips and the previous pack
stays. Rebuilt automatically (check() from sync.py's background loop, low priority = only when no other heavy job
waits) when the grammar deck's points or the Hanabira files change (after they've been stable for QUIET_S, at most
every MIN_GAP_S), and when only the Anki index was re-read (IX.built) at most every ANKI_EVERY_H hours (that
refreshes explanations / examples edited in Anki and the counts). /api/sync/state carries `grammar` so phones
follow automatically (laptop wins: the phone only ever mirrors this pack).
"""
import hashlib
import json
import shutil
import threading
import time
from pathlib import Path

import jobs

KIND = "grammar_pack"
TID = "grammar"
FORMAT = 1
QUIET_S = 120             # a changed deck / Hanabira list must stay unchanged this long before a rebuild
MIN_GAP_S = 600           # at most one automatic rebuild per 10 minutes
ANKI_EVERY_H = 12         # only IX.built changed (Anki re-read every 30 min): rebuild at most this often
CHUNK = 500               # note ids per notesInfo call
S = None
_LOCK = threading.Lock()
_seen_sig = {"sig": None, "since": 0.0}


def setup(server_module):
    global S
    S = server_module


def bdir():
    return Path(S.DATA) / "offline" / f"book_{TID}"


def manifest():
    try:
        return json.loads((bdir() / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _sha(x):
    return hashlib.sha1(json.dumps(x, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:16]


def sigs():
    """What the pack is built from. points = the deck's grammar points (name, level, meaning, notes), hanabira = the
    reference lists on disk, anki = when the Anki index was last read, format = this file's pack format."""
    pts = sorted((k, e.get("level"), e.get("meaning"), bool(e.get("extra")), (e.get("notes") or [])[:40])
                 for k, e in S.IX.points.items())
    files = []
    if S.EXTRA_DIR.is_dir():
        for f in sorted(S.EXTRA_DIR.glob("grammar_N*.json")):
            st = f.stat()
            files.append((f.name, st.st_size, int(st.st_mtime)))
    return {"points": _sha(pts), "hanabira": _sha(files), "anki": str(S.IX.built), "format": str(FORMAT)}


def staleness(man=None):
    man = man if man is not None else manifest()
    now = sigs()
    if not man:
        return ["missing"], now
    old = man.get("sigs") or {}
    return [k for k in ("points", "hanabira", "anki", "format") if old.get(k) != now.get(k)], now


# ---------------------------------------------------------------- build

def _kana(s):
    return S._kana(s)


def index_rows(items):
    """The search rows with every normalised string grammar_search() computes, so the phone only normalises the query."""
    out = []
    lv = {"N5": 5, "N4": 4, "N3": 3, "N2": 2, "N1": 1}
    for it in items:
        row = {k: v for k, v in it.items() if not k.startswith("_")}
        row.update({"n": _kana(it["point"]).replace("〜", "").replace("～", ""),       # name compared with a Japanese query
                    "jp": it["_jp"], "en": it["_en"], "ro": it["_ro"], "mn": it["meaning"].lower(),
                    "lv": lv.get(it["level"], 0)})
        out.append(row)
    return out


def build(params, report=lambda *a, **k: None):
    try:
        return _build(params, report)
    except BaseException:
        shutil.rmtree(bdir().parent / f".book_{TID}.building", ignore_errors=True)
        raise


def _build(params, report):
    t0 = time.time()
    try:
        S.anki("version")
    except Exception as ex:  # noqa: BLE001
        return {"skipped": f"Anki not reachable: {str(ex)[:160]}", "kept": manifest() is not None}
    if not S.IX.points:
        return {"skipped": "the Anki index is empty", "kept": manifest() is not None}
    sg = sigs()                                    # before reading anything: a change during the build makes it stale again
    report(0.02, "search index")
    items = S.grammar_search_index()               # deck points + Hanabira reference points (fills S.REF)
    rows = index_rows(items)

    # 1. every deck point's notes (first 40, like the card) in a few bulk notesInfo calls
    ids = list(dict.fromkeys(n for it in items if not it["ref"] and not it["extra"]
                             for n in ((S.IX.points.get(it["point"]) or {}).get("notes") or [])[:40]))
    info = {}
    for k in range(0, len(ids), CHUNK):
        for n in S.anki("notesInfo", notes=ids[k:k + CHUNK]):
            if isinstance(n, dict) and n.get("noteId"):
                info[n["noteId"]] = n
        report(0.05 + 0.25 * min(1, (k + CHUNK) / max(1, len(ids))), f"Anki notes {min(len(ids), k + CHUNK)}/{len(ids)}")

    # 2. every card, exactly as GET /api/grammar/point answers it
    ctx = {"seen": S.seen_counts(), "weak": S.weak_state()["points"], "hidden": S.hidden_grammar()}
    details, failed = {}, []
    t1 = time.time()
    for k, it in enumerate(items):
        try:
            d = S.grammar_detail(it["point"], info=info, ctx=ctx)
        except Exception as ex:  # noqa: BLE001
            d = None
            failed.append(f"{it['point']}: {str(ex)[:80]}")
        if d is not None:
            details[it["point"]] = d
        if k % 25 == 0:
            el = time.time() - t1
            report(0.3 + 0.6 * (k + 1) / len(items), f"grammar cards {k + 1}/{len(items)}",
                   round(el / (k + 1) * (len(items) - k - 1) + 3))
    lib = S.grammar_library(set())
    built = time.time()
    search = {"format": FORMAT, "points": rows,         # no timestamps in the files: same data → same sha256 → nothing to download
              "library": {"points": lib["points"], "scanned": lib["scanned"], "total": lib["total"]}}

    # 3. write, hash, verify, swap in
    report(0.92, "checking")
    root = bdir().parent
    root.mkdir(parents=True, exist_ok=True)
    tmp = root / f".book_{TID}.building"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    dump = lambda x: json.dumps(x, ensure_ascii=False, separators=(",", ":")).encode()  # noqa: E731
    (tmp / "search.json").write_bytes(dump(search))
    (tmp / "points.json").write_bytes(dump(details))
    import offline
    files = [{"path": f.name, "bytes": f.stat().st_size, "sha256": offline.sha256_file(f)}
             for f in sorted(tmp.iterdir()) if f.is_file()]
    for x in files:
        if offline.sha256_file(tmp / x["path"]) != x["sha256"]:
            raise RuntimeError(f"verify failed: {x['path']}")
    n_ref = sum(1 for it in items if it["ref"])
    n_extra = sum(1 for it in items if it["extra"])
    man = {"format": offline.FORMAT, "pack_format": FORMAT, "tid": TID, "kind": "grammar", "title": "文 Grammar pack",
           "built": built, "version": offline.bundle_version(files), "sigs": sg, "anki_snapshot": S.IX.built,
           "files": files, "total_bytes": sum(x["bytes"] for x in files), "routes": {}, "tables": [], "content_types": {},
           "counts": {"points": len(items), "deck": len(items) - n_ref - n_extra, "extra": n_extra, "ref": n_ref,
                      "details": len(details), "failed": len(failed), "notes": len(info), "note_ids": len(ids)},
           "seconds": round(time.time() - t0, 1), "expires": built + 3650 * 86400}
    (tmp / "manifest.json").write_text(json.dumps(man, ensure_ascii=False, indent=1), encoding="utf-8")
    with _LOCK:
        final, old = bdir(), root / f".book_{TID}.old"
        shutil.rmtree(old, ignore_errors=True)
        if final.exists():
            final.rename(old)
        tmp.rename(final)
        shutil.rmtree(old, ignore_errors=True)
    report(1.0, "ready", 0)
    return {"tid": TID, "version": man["version"], "total_bytes": man["total_bytes"], "points": len(items),
            "notes": len(info), "failed": failed[:10], "seconds": man["seconds"]}


jobs.register(KIND, build)


# ---------------------------------------------------------------- automatic refresh

def _jobs():
    return jobs.list_jobs(kind=KIND, limit=20)


def active_job():
    return next((j for j in _jobs() if j["state"] in ("queued", "processing")), None)


def enqueue(device=None, force=True, why=None):
    return jobs.enqueue(KIND, {"why": why or []}, key=TID, device_id=device, force=force)


def check(urgent=False, now=None):
    """Enqueue a rebuild when the pack is stale (debounced). urgent: a phone is asking right now, so don't wait for the
    heavy queue to be empty (it still waits its turn). -> the active job or None."""
    now = now or time.time()
    job = active_job()
    if job:
        return job
    man = manifest()
    reasons, sg = staleness(man)
    if not reasons:
        return None
    if not S.IX.points:                           # Anki never reached since start: nothing to build from
        return None
    key = (sg["points"], sg["hanabira"], sg["format"])
    if _seen_sig["sig"] != key:                   # the deck / lists just changed: wait until they settle
        _seen_sig.update(sig=key, since=now)
    structural = any(r in reasons for r in ("missing", "points", "hanabira", "format"))
    if structural and man and now - _seen_sig["since"] < QUIET_S:
        return None
    if not structural and man and now - (man.get("built") or 0) < ANKI_EVERY_H * 3600:
        return None                               # only re-read Anki: refresh twice a day at most
    last = next(iter(_jobs()), None)
    if last and now - (last.get("created") or 0) < MIN_GAP_S:
        return None
    if not urgent and _heavy_busy():
        return None
    return enqueue(why=reasons)


def _heavy_busy():
    return any(j.get("resource", "heavy") == "heavy" for st in ("queued", "processing") for j in jobs.list_jobs(state=st, limit=5))


def info(urgent=False):
    """For /api/sync/state and /api/offline/list: the pack's version, or None when there is none yet."""
    try:
        job = check(urgent=urgent)
    except Exception as ex:  # noqa: BLE001
        print("grammar pack check:", ex)
        job = active_job()
    man = manifest()
    out = None
    if man:
        reasons, _ = staleness(man)
        out = {"tid": TID, "version": man.get("version"), "built": man.get("built"), "total_bytes": man.get("total_bytes"),
               "points": (man.get("counts") or {}).get("points"), "stale": bool(reasons), "reasons": reasons}
    if job:
        out = out or {"tid": TID, "version": None}
        out["job"] = {k: job.get(k) for k in ("id", "kind", "state", "progress", "eta_s", "msg")}
    return out


def listing_row():
    man = manifest()
    job = active_job()
    if not man and not job:
        return None
    row = {"tid": TID, "title": "文 Grammar pack", "kind": "grammar", "state": "ready" if man else job["state"],
           "bytes": man and man["total_bytes"], "files": man and len(man["files"]), "built": man and man["built"],
           "audio": False, "expires": man and man.get("expires")}
    if job:
        row["job"] = {k: job.get(k) for k in ("id", "state", "progress", "eta_s", "msg", "error")}
        if man:
            row["state"] = "updating"
    return row


def estimate():
    man = manifest()
    if man:
        return {"tid": TID, "bytes": man["total_bytes"], "parts": {"text": man["total_bytes"], "dict": 0, "audio": 0},
                "ready": True, "built": man["built"]}
    n = len(S.IX.points) + 1500
    return {"tid": TID, "bytes": n * 4000, "parts": {"text": n * 4000, "dict": 0, "audio": 0}, "ready": False}
