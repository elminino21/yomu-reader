"""📲 The automatic phone library: whatever you're reading on the Mac is on the phone without asking.

The Mac decides the set ("auto set", the same rule for every paired phone), the phone obeys it (SyncWorker):

  * a book or manga counts as active from the moment you open it (a saved place), read in it (read marks) or a
    device reads it (sync_activity); an audiobook from its first saved place;
  * per kind, the most recently active ones up to the caps stay on the phone (config phone_books / phone_manga /
    phone_audiobooks, default 5 / 5 / 3) — anything older falls off, so adding or dropping a lot never fills it;
  * dropped, finished (status "read"; an audiobook finished more than audiobook_finished_keep_days ago) or removed
    → off the phone, unless 📌 "Keep on phone" (phone_keep table; for audiobooks also their own 📌 kept flag).
    A kept item stays even beyond the caps; only removing it from the library takes it off;
  * books with read-along audio come with their audio; manga with the page images of the current volume and the
    next phone_manga_vols - 1 ones (text for all).

Bundles for the set are prepared on the Mac as low-priority jobs (one heavy job at a time) as soon as an item becomes
active: sync.py's 60 s loop calls prepare_missing(); a phone asking via /api/sync/state enqueues them right away.

/api/sync/state carries `auto: {on, caps, audio_mobile, items: [...], drop: [tids]}` (state()); the phone reports
what it holds with POST /api/sync/report so ⚙ Settings → Devices can show it. Endpoints (route()):

    GET  /api/sync/auto                 settings, the current set (with reasons) and each phone's last report
    POST /api/sync/auto {phone_*: …}    change the settings (Mac only, like the other device settings)
    POST /api/sync/keep {tid, keep}     📌 keep on phone (tid "12" for a book, "ab3" for an audiobook)
    POST /api/sync/report {bundles: [{tid, title, bytes, state, version, auto}], used_bytes, free_bytes}
"""
import json
import re
import time
import unicodedata

import jobs

S = None
KINDS = ("book", "manga", "audiobook")
DEFAULT_CAPS = {"book": 5, "manga": 5, "audiobook": 3}


def setup(server_module):
    global S
    S = server_module
    with S.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS phone_keep(tid TEXT PRIMARY KEY, ts REAL)")
        c.execute("CREATE TABLE IF NOT EXISTS sync_reports(device TEXT PRIMARY KEY, ts REAL, body TEXT)")


def _on(v):
    return str(v if v is not None else "on").strip().lower() not in ("off", "no", "0", "false", "")


def settings():
    cfg = S.CFG
    travel = _on(cfg.get("phone_travel", "off"))
    caps = {"book": int(cfg.get("phone_books", 5)), "manga": int(cfg.get("phone_manga", 5)),
            "audiobook": int(cfg.get("phone_audiobooks", 3))}
    tcaps = {"book": int(cfg.get("phone_travel_books", 10)), "manga": int(cfg.get("phone_travel_manga", 10)),
             "audiobook": caps["audiobook"]}
    return {"on": _on(cfg.get("phone_auto", "on")), "caps": caps, "travel": travel, "travel_caps": tcaps,
            "travel_off_at": float(cfg.get("phone_travel_off_at") or 0) or None,
            "manga_vols": max(1, int(cfg.get("phone_manga_vols", 3))),
            "audio_mobile": _on(cfg.get("phone_audio_mobile", "on")),
            "storage_gb": float(cfg.get("phone_storage_gb", 15) or 15),
            "next_at": float(cfg.get("phone_next_at", 0.8) or 0.8)}


def effective_caps(st, now=None):
    """Travel mode raises the caps; after it's switched off they come down one item per kind per day (oldest first)."""
    now = now or time.time()
    caps, tcaps = st["caps"], st.get("travel_caps") or st["caps"]
    if st.get("travel"):
        return {k: max(caps[k], tcaps.get(k, caps[k])) for k in caps}
    off = st.get("travel_off_at")
    if off:
        days = int(max(0, now - off) // 86400)
        return {k: max(caps[k], tcaps.get(k, caps[k]) - days) for k in caps}
    return dict(caps)


# ---------------------------------------------------------------- series (same rules as the Library's stacks, index.html)

def raw_series(title):
    """index.html rawSeries(): a first guess at a book's series from its title alone."""
    t = re.sub(r"^([【\[][^】\]]*[】\]]\s*)+", "", unicodedata.normalize("NFKC", title or ""))
    br = re.search(r"[「『]([^」』]{2,})[」』]シリーズ", t)
    if br:
        return br.group(1)
    t = re.sub(r"([\s　]*[(（【\[][^)）】\]]*[)）】\]])+\s*$", "", t)
    r = re.match(r"^(.*?[^\x00-\x7F])[IVXL]+(?=$|[^A-Za-z])", t)
    k = (r.group(1) if r else re.split(r"[\s　]*[0-9(（【\[]", t)[0] or "").strip()
    m = re.match(r"^(.{4,}?)[\s　〜～~「『第:]", k)
    return re.sub(r"[\s　:：\-‐~〜～!！]+$", "", m.group(1) if m else k).strip() or k or t.strip()


def series_keys(titles):
    """Every book series name in the library, shortest first (a longer one that starts with it joins it)."""
    br = {m.group(1) for t in titles for m in [re.search(r"[「『]([^」』]{3,})[」』]シリーズ", unicodedata.normalize("NFKC", t or ""))] if m}
    return sorted({k for k in br | {raw_series(t) for t in titles} if len(k) >= 4}, key=len)


def series_key(kind, title, keys=()):
    if kind == "manga":
        t = re.sub(r"[【\[(（][^】\])）]*[】\])）]", "", unicodedata.normalize("NFKC", title or ""))
        return re.sub(r"[\s　]*[:：]?\s*第?\d+巻?$", "", t).strip()
    if kind != "book":
        return ""
    k = raw_series(title)
    for b in keys:
        if b != k and k.startswith(b):
            return b
    return k


_ROMAN = {"I": 1, "V": 5, "X": 10, "L": 50}


def vol_of(title):
    """index.html libVol(): the last number in the title, else a Roman numeral after a non-ASCII character."""
    t = unicodedata.normalize("NFKC", title or "")
    m = re.search(r"(\d+)(?!.*\d)", t)
    if m:
        return int(m.group(1))
    r = re.search(r"[^\x00-\x7F]([IVXL]+)(?=$|[^A-Za-z])", t)
    if not r:
        return 0
    s, n = r.group(1), 0
    for i, ch in enumerate(s):
        v = _ROMAN[ch]
        n += -v if i + 1 < len(s) and v < _ROMAN[s[i + 1]] else v
    return n


# ---------------------------------------------------------------- the rule (pure, tests/test_autoset.py)

def _done(c, kind, now, finished_keep_days):
    return c.get("status") in ("dropped", "read") or (kind == "audiobook" and c.get("finished")
                                                      and now - c["finished"] > finished_keep_days * 86400)


def next_volumes(items, cands, next_at=0.8, travel=False):
    """The next volume of every item in the set that is past next_at (travel: of every item), same kind and series.
    Audiobooks may name it directly (`next`); books / manga by series + volume number. -> [cand]"""
    by_tid = {c["tid"]: c for c in cands}
    out = []
    for it in items:
        c = by_tid.get(it["tid"])
        if not c or not (travel or (c.get("progress") or 0) >= next_at):
            continue
        nxt = by_tid.get(str(c.get("next"))) if c.get("next") else None
        if nxt is None and c.get("series") and c.get("vol"):
            later = [x for x in cands if x["kind"] == c["kind"] and x.get("series") == c["series"] and (x.get("vol") or 0) > c["vol"]
                     and not x.get("removed")]
            nxt = min(later, key=lambda x: (x["vol"], not x.get("audio"), str(x["tid"]))) if later else None
        if nxt is not None:
            out.append(nxt)
    return out


def select(cands, caps=None, now=None, finished_keep_days=2.0, next_at=0.8, travel=False):
    """cands: [{tid, kind: book|manga|audiobook, last: ts|None, status, removed, kept, finished: ts|None, audio,
                progress: 0..1, series, vol, next}]
    -> (items in the set [{tid, kind, last, reason: recent|kept|next, audio, title}], {tid: why} for every one left out).
    Per kind: the most recent first (up to the cap), then kept items beyond the cap / already finished; then the next
    volume of anything past next_at (not counted in the caps while it hasn't been opened; once opened it competes on
    recency like any other)."""
    caps = {**DEFAULT_CAPS, **(caps or {})}
    now = now or time.time()
    out, why = [], {}
    for kind in KINDS:
        mine = [c for c in cands if c.get("kind") == kind]
        live = []
        for c in mine:
            if c.get("removed"):
                why[c["tid"]] = "removed"
            elif c.get("kept"):
                live.append(c)
            elif c.get("status") == "dropped":
                why[c["tid"]] = "dropped"
            elif _done(c, kind, now, finished_keep_days):
                why[c["tid"]] = "finished"
            elif not c.get("last"):
                why[c["tid"]] = "never opened"
            else:
                live.append(c)
        live.sort(key=lambda c: (-(c.get("last") or 0), str(c["tid"])))
        recent, n = [], 0
        for c in live:
            if c.get("last") and not _done(c, kind, now, finished_keep_days) and n < caps.get(kind, 0):
                n += 1
                recent.append(dict(c, reason="recent"))
            elif c.get("kept"):
                recent.append(dict(c, reason="kept"))
            else:
                why[c["tid"]] = "older"
        out += recent
    have = {c["tid"] for c in out}
    for c in next_volumes(out, cands, next_at, travel):
        if c["tid"] in have or c.get("removed") or _done(c, c["kind"], now, finished_keep_days):
            continue
        if c.get("last") and why.get(c["tid"]) == "older":
            continue                         # opened already: it competes on recency (and lost)
        have.add(c["tid"])
        why.pop(c["tid"], None)
        out.append(dict(c, reason="next"))
    keys = ("tid", "kind", "last", "reason", "audio", "title")
    return [{k: c.get(k) for k in keys} for c in out], why


# ---------------------------------------------------------------- candidates from the database

def candidates():
    with S.db() as c:
        keep = {r[0] for r in c.execute("SELECT tid FROM phone_keep")}
        rows = c.execute("""SELECT t.id, t.kind, t.status, t.removed, t.title, t.chapter,
              (SELECT MAX(ts) FROM positions WHERE text_id=t.id) p,
              (SELECT MAX(ts) FROM reads WHERE text_id=t.id) r,
              (SELECT MAX(ts) FROM sync_activity WHERE text_id=t.id) a,
              (SELECT COUNT(*) FROM chapters WHERE text_id=t.id) nch,
              (SELECT COALESCE(SUM(n_sent),0) FROM chapters WHERE text_id=t.id) nsent,
              EXISTS(SELECT 1 FROM book_audio WHERE text_id=t.id) au
              FROM texts t WHERE t.kind IN ('book','manga') AND (t.removed IS NULL OR t.id IN (SELECT CAST(tid AS INTEGER) FROM phone_keep))""").fetchall()
        keys = series_keys([r["title"] for r in rows if r["kind"] == "book"])
        out = []
        for r in rows:
            last = max([x for x in (r["p"], r["r"], r["a"]) if x] or [0]) or None
            prog = 0.0
            if last:                         # only opened ones need it (next volume)
                uniq = c.execute("SELECT COUNT(DISTINCT chapter || ':' || idx) FROM reads WHERE text_id=?", (r["id"],)).fetchone()[0]
                by_read = uniq / r["nsent"] if r["nsent"] else 0
                by_place = ((r["chapter"] or 0) + 1) / r["nch"] if r["nch"] and r["kind"] == "book" and r["nch"] > 1 else 0
                prog = max(by_read, by_place if r["kind"] == "book" else 0)
                if r["kind"] == "manga" and r["nch"]:      # a manga text: its last volume read through
                    prog = max(prog, ((r["chapter"] or 0) + 1) / r["nch"] if r["nch"] > 1 else by_read)
            out.append({"tid": str(r["id"]), "kind": r["kind"], "status": r["status"], "removed": bool(r["removed"]),
                        "title": r["title"], "last": last, "kept": str(r["id"]) in keep,
                        "audio": bool(r["au"]) and r["kind"] == "book", "progress": round(min(1.0, prog), 3),
                        "series": series_key(r["kind"], r["title"], keys), "vol": vol_of(r["title"])})
        try:
            abs_ = c.execute("""SELECT a.id, a.title, a.series, a.vol, a.kept, a.finished, a.missing, p.ts, p.part, p.t,
                                (SELECT COALESCE(SUM(dur),0) FROM audiobook_parts WHERE ab_id=a.id) dur,
                                (SELECT COALESCE(SUM(dur),0) FROM audiobook_parts x WHERE x.ab_id=a.id AND x.part < COALESCE(p.part,0)) before
                                FROM audiobooks a LEFT JOIN audiobook_pos p ON p.ab_id=a.id""").fetchall()
        except Exception:  # noqa: BLE001  (no audiobooks table yet)
            abs_ = []
        for r in abs_:
            prog = ((r["before"] or 0) + (r["t"] or 0)) / r["dur"] if r["dur"] and r["ts"] else 0
            out.append({"tid": f"ab{r['id']}", "kind": "audiobook", "status": None, "removed": bool(r["missing"]),
                        "title": r["title"], "last": r["ts"], "finished": r["finished"],
                        "kept": bool(r["kept"]) or f"ab{r['id']}" in keep, "audio": True, "progress": round(min(1.0, prog), 3),
                        "series": r["series"] or "", "vol": r["vol"] or 0})
    return out


def current(cands=None, now=None):
    st = settings()
    if not st["on"]:
        return [], {}
    return select(cands if cands is not None else candidates(), effective_caps(st, now), now=now,
                  finished_keep_days=float(S.CFG.get("audiobook_finished_keep_days", 2)), next_at=st["next_at"],
                  travel=st["travel"])


# ---------------------------------------------------------------- preparing bundles on the Mac

def _bundle(tid):
    import audiobooks
    import offline
    if tid.startswith("ab"):
        return audiobooks.manifest(int(tid[2:]))
    return offline.manifest(int(tid))


def _active_job(tid):
    import audiobooks
    import offline
    if tid.startswith("ab"):
        return audiobooks._active_bundle_job(int(tid[2:]))
    for kind in (offline.KIND, offline.REFRESH):
        for j in jobs.list_jobs(kind=kind, limit=100):
            if str((j.get("params") or {}).get("tid")) == tid and j["state"] in ("queued", "processing"):
                return j
    return None


def _heavy_busy():
    return any(j.get("resource", "heavy") == "heavy" for st in ("queued", "processing") for j in jobs.list_jobs(state=st, limit=5))


def _recently_failed(tid, within=3600):
    import audiobooks
    import offline
    kinds = (audiobooks.BUNDLE_KIND,) if tid.startswith("ab") else (offline.KIND,)
    for k in kinds:
        for j in jobs.list_jobs(kind=k, limit=100):
            p = j.get("params") or {}
            if str(p.get("id") if tid.startswith("ab") else p.get("tid")) == (tid[2:] if tid.startswith("ab") else tid):
                return j["state"] == "failed" and time.time() - (j.get("finished") or 0) < within
    return False


def prepare(item):
    import audiobooks
    import offline
    tid = item["tid"]
    if tid.startswith("ab"):
        return audiobooks.prepare(int(tid[2:]), "auto")
    audio = bool(item.get("audio"))
    return jobs.enqueue(offline.KIND, {"tid": int(tid), "audio": audio, "auto": True}, key=f"{tid}:{int(audio)}",
                        device_id="auto", force=True)


def prepare_missing(urgent=False, items=None):
    """Enqueue a build for every item of the set that has no bundle on the Mac yet (most recent first). Low priority:
    unless urgent, only when no other heavy job is queued or running, and one at a time."""
    if items is None:
        items, _ = current()
    started = []
    for it in sorted(items, key=lambda x: -(x.get("last") or 0)):
        if _bundle(it["tid"]) or _active_job(it["tid"]) or _recently_failed(it["tid"]):
            continue
        if not urgent and (started or _heavy_busy()):
            break
        try:
            started.append(prepare(it))
        except Exception as ex:  # noqa: BLE001
            print(f"auto set: preparing {it['tid']}:", ex)
    return started


# ---------------------------------------------------------------- what the phone gets

def state(device, have=()):
    """For /api/sync/state: the set with each item's bundle, and which of the phone's books (`have`) must go."""
    import audiobooks
    import sync
    st = settings()
    cands = candidates()
    items, why = current(cands)
    try:
        prepare_missing(urgent=True, items=items)
    except Exception as ex:  # noqa: BLE001
        print("auto set: prepare:", ex)
    for it in items:
        tid = it["tid"]
        try:
            it["bundle"] = audiobooks.bundle_info(int(tid[2:]), urgent=True) if tid.startswith("ab") else sync.bundle_info(int(tid), urgent=True)
        except Exception as ex:  # noqa: BLE001
            it["bundle"] = None
            it["bundle_error"] = str(ex)[:200]
        if not it["bundle"]:
            j = _active_job(tid)
            if j:
                it["job"] = {k: j.get(k) for k in ("id", "kind", "state", "progress", "eta_s", "msg")}
    wanted = {it["tid"] for it in items}
    known = {c["tid"]: c for c in cands}
    drop = []
    if st["on"]:
        for tid in have:
            tid = str(tid)
            if tid in wanted or tid == "grammar":
                continue
            if tid in known:
                if why.get(tid) in ("removed", "dropped", "finished", "older"):
                    drop.append({"tid": tid, "why": why[tid]})
            elif _gone(tid):                     # not a book / manga / audiobook we track: only when it's gone
                drop.append({"tid": tid, "why": "removed"})
    return {**st, "items": items, "drop": drop}


def _gone(tid):
    with S.db() as c:
        if tid.startswith("ab") and tid[2:].isdigit():
            r = c.execute("SELECT missing FROM audiobooks WHERE id=?", (int(tid[2:]),)).fetchone()
            return not r or bool(r[0])
        if tid.isdigit():
            r = c.execute("SELECT removed FROM texts WHERE id=?", (int(tid),)).fetchone()
            return not r or bool(r[0])
    return False


def report(device, body):
    body = {k: body.get(k) for k in ("bundles", "used_bytes", "free_bytes", "auto_on")}
    with S.db() as c:
        c.execute("INSERT OR REPLACE INTO sync_reports(device, ts, body) VALUES(?,?,?)",
                  (device, time.time(), json.dumps(body, ensure_ascii=False)))
    return {"ok": True}


def reports():
    with S.db() as c:
        rows = c.execute("SELECT device, ts, body FROM sync_reports ORDER BY ts DESC").fetchall()
    out = []
    for r in rows:
        try:
            b = json.loads(r["body"] or "{}")
        except ValueError:
            b = {}
        out.append({"device": r["device"], "ts": r["ts"], **b})
    return out


def set_keep(tid, keep):
    tid = str(tid).strip()
    if not (tid.isdigit() or (tid.startswith("ab") and tid[2:].isdigit())):
        raise ValueError("bad tid")
    with S.db() as c:
        if keep:
            c.execute("INSERT OR REPLACE INTO phone_keep(tid, ts) VALUES(?,?)", (tid, time.time()))
        else:
            c.execute("DELETE FROM phone_keep WHERE tid=?", (tid,))
    return {"tid": tid, "keep": bool(keep)}


def overview():
    """⚙ Settings → Devices: the settings, the set (with titles + sizes on the Mac) and each phone's report."""
    items, why = current()
    for it in items:
        man = _bundle(it["tid"])
        it["bytes"] = man and man.get("total_bytes")
        j = None if man else _active_job(it["tid"])
        it["job"] = j and {k: j.get(k) for k in ("id", "state", "progress", "msg")}
    with S.db() as c:
        keep = [r[0] for r in c.execute("SELECT tid FROM phone_keep")]
    return {"settings": settings(), "items": items, "kept": keep, "reports": reports()}


PHONE_KEYS = {"phone_storage_gb", "phone_travel"}       # what the phone app may change itself (Offline screen)


def change(b, phone=False):
    """Save phone_* settings. From a phone only the space limit and travel mode. Travel off: remember when (the
    extra items then fall off one per kind per day); travel on: prepare everything now."""
    new = {k: v for k, v in b.items() if k.startswith("phone_") and k != "phone_travel_off_at" and (not phone or k in PHONE_KEYS)}
    was = settings()["travel"]
    if "phone_travel" in new:
        new["phone_travel"] = "on" if _on(new["phone_travel"]) and str(new["phone_travel"]) != "" else "off"
        if was and new["phone_travel"] == "off":
            new["phone_travel_off_at"] = str(time.time())
        elif new["phone_travel"] == "on":
            new["phone_travel_off_at"] = ""
    if new:
        S.save_settings(new)
    prepare_missing(urgent=settings()["travel"])
    return overview()


def route(h, method, p, q, dev):
    """/api/sync/auto|keep|report. Returns True if handled."""
    if p == "/api/sync/auto" and method == "GET":
        h.send(200, overview())
    elif p == "/api/sync/auto" and method == "POST":
        b = h.body()
        h.send(200, change(b, phone=bool(getattr(h, "device", None))))
    elif p == "/api/sync/keep" and method == "POST":
        b = h.body()
        h.send(200, set_keep(b.get("tid"), bool(b.get("keep"))))
    elif p == "/api/sync/report" and method == "POST":
        h.send(200, report(dev, h.body()))
    else:
        return False
    return True
