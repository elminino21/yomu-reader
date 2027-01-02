"""🔄 Always-on sync for the phone app: the Mac is the main keeper ("laptop wins").

    GET  /api/sync/state?since=<cursor>&tids=1,2   what the phone needs to mirror the Mac (see docs/sync-api.md)
    POST /api/sync/ack {cursor}                     the phone applied that state: remember it as its last sync

Three small pieces:
  * a reading-activity log (sync_activity): who last moved the place / marked something read in each book, so the
    phone can tell "read on BOTH devices since the last sync" (a real conflict) from "read on one of them";
  * per-device sync cursors (sync_devices);
  * stale-bundle detection + automatic refresh: a prepared book whose read marks, word marks, chapters, UI or
    studied kanji changed is rebuilt in the background as an offline_refresh job (jobs.py, one heavy job at a
    time), debounced: only after the book has been quiet for QUIET_S and at most once per refresh_min minutes.

server.py calls setup(module) at start, before(h, method)/after(h, probe) around every request and route() for
/api/sync/*.
"""
import re
import threading
import time

import jobs
import offline

S = None
QUIET_S = 120                   # a book being read right now isn't rebuilt until it has been left alone this long
REFRESH_MIN = 10                # default minutes between two automatic refreshes of the same book
FULL_EVERY_H = 12               # studied-kanji changes: a full rebuild (fresh kanji/grammar answers) at most this often
LOOP_S = 60
WRITE = re.compile(r"/api/texts/(\d+)/(position|read|readto)")
_lock = threading.Lock()
_started = False


def _con():
    return S.db()


def setup(server_module, loop=True):
    global S, _started
    S = server_module
    with _con() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS sync_activity(text_id INTEGER, device TEXT, ts REAL, ch INTEGER,
                     idx INTEGER, PRIMARY KEY(text_id, device))""")
        c.execute("CREATE TABLE IF NOT EXISTS sync_devices(device TEXT PRIMARY KEY, cursor REAL, ts REAL)")
    if loop and not _started:
        _started = True
        threading.Thread(target=_loop, daemon=True, name="sync-bundles").start()


# ---------------------------------------------------------------- reading activity

def _place(tid):
    with _con() as c:
        t = c.execute("SELECT chapter FROM texts WHERE id=?", (tid,)).fetchone()
        ch = (t[0] or 0) if t else 0
        p = c.execute("SELECT idx FROM positions WHERE text_id=? AND chapter=?", (tid, ch)).fetchone()
    return ch, (p[0] if p else None)


def before(h, method):
    """Snapshot the book's place before a position/read write (None for every other request)."""
    if method != "POST" or S is None:
        return None
    m = WRITE.fullmatch(h.path.split("?", 1)[0])
    if not m:
        return None
    tid = int(m.group(1))
    try:
        return (tid, m.group(2), _place(tid))
    except Exception:  # noqa: BLE001
        return None


def after(h, probe):
    """Log the write as reading activity of the device that made it (only real changes: a position save that
    didn't move the place — just opening the book — doesn't count)."""
    if not probe or getattr(h, "_status", 200) != 200:
        return
    tid, kind, was = probe
    try:
        now = _place(tid)
        if kind == "position" and now == was:
            return
        dev = getattr(h, "sync_device", None) or (getattr(h, "device", None) or {}).get("id") or "mac"
        note(tid, dev, getattr(h, "offline_now", None) or time.time(), *now)
    except Exception as ex:  # noqa: BLE001
        print("sync activity:", ex)


def note(tid, device, ts, ch=None, idx=None):
    with _con() as c:
        old = c.execute("SELECT ts FROM sync_activity WHERE text_id=? AND device=?", (tid, device)).fetchone()
        if old and old[0] is not None and old[0] > ts:
            return
        c.execute("INSERT OR REPLACE INTO sync_activity(text_id, device, ts, ch, idx) VALUES(?,?,?,?,?)",
                  (tid, device, ts, ch, idx))


# ---------------------------------------------------------------- cursors

def cursor_of(device):
    with _con() as c:
        r = c.execute("SELECT cursor FROM sync_devices WHERE device=?", (device,)).fetchone()
    return r[0] if r else None


def ack(device, cursor):
    cursor = float(cursor)
    if cursor > time.time() + 60:
        raise ValueError("cursor from the future")
    with _con() as c:
        c.execute("INSERT OR REPLACE INTO sync_devices(device, cursor, ts) VALUES(?,?,?)", (device, cursor, time.time()))
    return {"ok": True, "cursor": cursor}


# ---------------------------------------------------------------- stale bundles

def refresh_min():
    return float(S.CFG.get("offline_refresh_min") or REFRESH_MIN)


def _active_job(tid):
    for kind in (offline.KIND, offline.REFRESH):
        for j in jobs.list_jobs(kind=kind, limit=50):
            if int((j.get("params") or {}).get("tid", -1)) == tid and j["state"] in ("queued", "processing"):
                return j
    return None


def _last_refresh(tid):
    for j in jobs.list_jobs(kind=offline.REFRESH, limit=200):
        if int((j.get("params") or {}).get("tid", -1)) == tid:
            return j
    return None


def _heavy_busy():
    return any(j.get("resource", "heavy") == "heavy" for st in ("queued", "processing") for j in jobs.list_jobs(state=st, limit=5))


def staleness(tid, man=None):
    """-> (reasons list, sigs now). Empty list = the bundle matches what the Mac has."""
    man = man or offline.manifest(tid)
    if not man:
        return [], None
    now = offline.bundle_sigs(tid)
    old = man.get("sigs") or {}
    # "sync" (read-along timings) is newer than most bundles: only compared when the bundle recorded it
    return [k for k in ("content", "state", "anki", "ui", "sync") if (k in old or k != "sync") and old.get(k) != now.get(k)], now


def bundle_info(tid, urgent=False):
    """The phone's view of a server bundle, refreshing it when stale (debounced). urgent: the phone is asking now,
    so don't wait for the heavy queue to be empty (it still waits its turn)."""
    man = offline.manifest(tid)
    if not man:
        return None
    reasons, _ = staleness(tid, man)
    job = _active_job(tid)
    out = {"version": man.get("version") or str(man.get("built")), "built": man.get("built"),
           "audio": man.get("audio", False), "total_bytes": man.get("total_bytes"), "stale": bool(reasons),
           "reasons": reasons}
    if reasons and not job:
        job = maybe_refresh(tid, man, reasons, urgent)
    if job:
        out["job"] = {k: job.get(k) for k in ("id", "kind", "state", "progress", "eta_s", "msg")}
    return out


def maybe_refresh(tid, man, reasons, urgent=False, now=None):
    now = now or time.time()
    with _con() as c:
        last_act = c.execute("SELECT MAX(ts) FROM sync_activity WHERE text_id=?", (tid,)).fetchone()[0] or 0
    if now - last_act < QUIET_S:                         # still being read: wait until it's quiet
        return None
    last = _last_refresh(tid)
    if last and now - (last.get("created") or 0) < refresh_min() * 60:
        return None
    if not urgent and _heavy_busy():                     # low priority: only when nothing else heavy is waiting
        return None
    full = "anki" in reasons and now - (man.get("full_built") or man.get("built") or 0) > FULL_EVERY_H * 3600
    return jobs.enqueue(offline.REFRESH, {"tid": tid, "audio": bool(man.get("audio", True)), "full": full,
                                          "why": reasons}, key=str(tid), force=True)


def check_all():
    try:
        import grammarpack                  # 文 the grammar pack: rebuilt when the deck / Hanabira lists change
        grammarpack.check()
    except Exception as ex:  # noqa: BLE001
        print("sync: grammar pack:", ex)
    try:
        import autoset                      # 📲 bundles for what's being read now (low priority, one at a time)
        if autoset.S is not None:
            autoset.prepare_missing()
    except Exception as ex:  # noqa: BLE001
        print("sync: auto set:", ex)
    root = offline.root()
    if not root.exists():
        return
    with _con() as c:     # books you removed from the library: their old bundle is never rebuilt (it failed every 10 min)
        gone = {r[0] for r in c.execute("SELECT id FROM texts WHERE removed IS NOT NULL AND removed <> 0")}
    for d in sorted(root.glob("book_*")):
        if d.name[5:].isdigit() and int(d.name[5:]) not in gone:
            try:
                bundle_info(int(d.name[5:]))
            except Exception as ex:  # noqa: BLE001
                print(f"sync: checking bundle {d.name}:", ex)


def _loop():
    time.sleep(20)
    while True:
        try:
            check_all()
        except Exception as ex:  # noqa: BLE001
            print("sync loop:", ex)
        time.sleep(LOOP_S)


# ---------------------------------------------------------------- state

def state(device, since=None, tids=(), abs_=(), have=None):
    now = time.time()
    if since is None:
        since = cursor_of(device)
    since = float(since or 0)
    want = {int(t) for t in tids}
    root = offline.root()
    if root.exists():
        want |= {int(d.name[5:]) for d in root.glob("book_*") if d.name[5:].isdigit() and (d / "manifest.json").exists()}
    books = []
    with _con() as c:
        for tid in sorted(want):
            t = c.execute("SELECT id, title, kind, chapter, position, updated, status, removed FROM texts WHERE id=?",
                          (tid,)).fetchone()
            if not t:
                books.append({"tid": tid, "missing": True})
                continue
            ch = t["chapter"] or 0
            p = c.execute("SELECT idx, off, ts FROM positions WHERE text_id=? AND chapter=?", (tid, ch)).fetchone()
            others = c.execute("SELECT MAX(ts) FROM sync_activity WHERE text_id=? AND device<>?", (tid, device)).fetchone()[0]
            mine = c.execute("SELECT ts FROM sync_activity WHERE text_id=? AND device=?", (tid, device)).fetchone()
            pins = {str(r[0]): {"idx": r[1], "hi": r[2]} for r in
                    c.execute("SELECT chapter, idx, hi FROM pins WHERE text_id=?", (tid,))}
            reads = c.execute("SELECT COUNT(*), MAX(ts) FROM reads WHERE text_id=?", (tid,)).fetchone()
            books.append({
                "tid": tid, "title": t["title"], "kind": t["kind"], "status": t["status"], "removed": bool(t["removed"]),
                "position": {"ch": ch, "idx": p["idx"] if p else (t["position"] or 0), "off": p["off"] if p else 0,
                             "ts": p["ts"] if p else t["updated"]},
                "others_ts": others, "others_since": bool(others and others > since),
                "mine_ts": mine[0] if mine else None,
                "pins": pins, "reads": {"n": reads[0], "last": reads[1]},
            })
        words = [dict(r) for r in c.execute("SELECT word, state, ts FROM words WHERE ts>? ORDER BY ts LIMIT 2000", (since,))]
    for b in books:
        if not b.get("missing") and not b.get("removed"):
            try:
                b["bundle"] = bundle_info(b["tid"], urgent=True)
            except Exception as ex:  # noqa: BLE001
                b["bundle_error"] = str(ex)[:200]
    import audiobooks
    import grammarpack
    return {"cursor": now, "server_time": now, "since": since, "device": device, "books": books,
            "audiobooks": audiobooks.sync_state(device, abs_),
            "grammar": grammarpack.info(urgent=True),       # 文 the grammar pack (phones keep a copy; laptop wins)
            "auto": _auto(device, have if have is not None else [str(t) for t in tids] + [f"ab{a}" for a in abs_]),
            "known": {"sig": S.known_sig(), "words": words},
            "anki": {"snapshot": S.IX.built, "kanji_note_type": S.CFG.get("kanji_note_type"),
                     "kanji_field": S.CFG.get("kanji_field")}}


def _auto(device, have):
    try:
        import autoset
        return autoset.state(device, have) if autoset.S is not None else None
    except Exception as ex:  # noqa: BLE001
        print("sync: auto set:", ex)
        return {"on": False, "error": str(ex)[:200], "items": [], "drop": []}


# ---------------------------------------------------------------- HTTP

def route(h, method, p, q):
    if not p.startswith("/api/sync/"):
        return False
    dev = (getattr(h, "device", None) or {}).get("id") or q.get("device") or "mac"
    try:
        if p == "/api/sync/state" and method == "GET":
            tids = [x for x in (q.get("tids") or "").split(",") if x.strip().isdigit()]
            abs_ = [x.strip()[2:] if x.strip().startswith("ab") else x.strip() for x in (q.get("abs") or "").split(",")]
            have = [x for x in (q.get("have") or "").split(",") if x.strip()] if "have" in q else None
            h.send(200, state(dev, q.get("since") or None, tids, [x for x in abs_ if x.isdigit()], have))
        elif p in ("/api/sync/auto", "/api/sync/keep", "/api/sync/report"):
            import autoset
            autoset.route(h, method, p, q, dev)
        elif p == "/api/sync/ack" and method == "POST":
            b = h.body()
            if not getattr(h, "device", None) and b.get("device"):
                dev = str(b["device"])               # loopback tests only; a phone is always its token's device
            h.send(200, ack(dev, b.get("cursor")))
        else:
            h.send(404, {"error": "not found"})
    except (ValueError, TypeError) as ex:
        h.send(400, {"error": str(ex)})
    return True
