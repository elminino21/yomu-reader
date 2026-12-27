"""🎧 Listening log, kept apart from 📖 reading ("it is not the same").

Nothing here touches the `reads` table, so listening never adds to reading totals, the daily goal / streak,
grammar "seen" counts or the calendar's reading numbers. One row per listening event in `listens`:

  * readalong: a sentence of a Japanese text/book heard (VOICEVOX sentence audio or the audiobook narration in
    🎧 read-along) to the end or at least 70 % of it while the player ran. The page batches them and POSTs
    /api/listen {items: [...]} every ~20 s and on pause / close; each item carries a uid so a resend (offline
    outbox, sendBeacon on close, an offline-sync replay) is counted once.
  * shadow: a sentence played to the end in 🗣 Shadow mode (same endpoint).
  * audiobook: seconds listened in the 🎧 Audiobooks section, worked out here from the place updates
    (POST /api/audiobooks/<id>/position, also replayed from the phone's offline queue): forward progress since
    the same device's last update (or the newer place another device stored), divided by the speed, never more
    than the wall-clock time between the two updates; a jump of more than 2x that time (x speed) is a seek and
    counts nothing, and so does an update the page flags as a seek.

Days start at 4:00 like the reading stats.

GET /api/listen_stats -> today / this week / last week / total minutes split Japanese vs other languages
(per language), Japanese characters heard, a daily series and every day with listening (calendar overlay).
"""
import re
import time

S = None
DAY = "date(ts - 4*3600, 'unixepoch', 'localtime')"
KINDS = ("readalong", "shadow", "spotify")   # what the page / phone may post; audiobook rows are made here only
MAX_SPOTIFY_S = 3600                     # one Spotify stretch (the phone splits longer ones)
MAX_SENTENCE_S = 300                     # one sentence longer than this is a bad item
JA = "ja"
COLS = (("kind", "TEXT"), ("text_id", "INTEGER"), ("ab_id", "INTEGER"), ("chapter", "INTEGER"), ("idx", "INTEGER"),
        ("lang", "TEXT"), ("seconds", "REAL"), ("chars", "INTEGER"), ("ts", "REAL"), ("device", "TEXT"),
        ("src", "TEXT"), ("uid", "TEXT"), ("title", "TEXT"))


def setup(server_module):
    global S
    S = server_module
    with S.db() as c:
        ensure(c)


def ensure(c):
    """Create / migrate the listening tables (safe to run on every start)."""
    c.execute("CREATE TABLE IF NOT EXISTS listens(id INTEGER PRIMARY KEY, kind TEXT, text_id INTEGER, ab_id INTEGER, "
              "chapter INTEGER, idx INTEGER, lang TEXT, seconds REAL, chars INTEGER, ts REAL, device TEXT, src TEXT, uid TEXT)")
    have = {r[1] for r in c.execute("PRAGMA table_info(listens)")}
    for col, ddl in COLS:
        if col not in have:
            c.execute(f"ALTER TABLE listens ADD COLUMN {col} {ddl}")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS listens_uid ON listens(uid) WHERE uid IS NOT NULL")
    c.execute("CREATE INDEX IF NOT EXISTS listens_ts ON listens(ts)")
    # each device's last audiobook place, so the next update can tell listening from seeking
    c.execute("CREATE TABLE IF NOT EXISTS listen_ab_last(ab_id INTEGER, device TEXT, part INTEGER, t REAL, ts REAL, "
              "PRIMARY KEY(ab_id, device))")


# ---------------------------------------------------------------- recording

def _sentence_chars(c, cache, tid, ch, idx):
    key = (tid, ch)
    if key not in cache:
        try:
            cache[key] = S.chapter_sentences(c, tid, ch)
        except Exception:  # noqa: BLE001
            cache[key] = []
    sents = cache[key]
    if 0 <= idx < len(sents):
        return len(re.sub(r"\s", "", sents[idx]))      # same count as reading's 字 (sentence_size)
    return None


def _text_lang(c, cache, tid):
    """The listening language of a read-along text: Japanese, or 🇧🇷 a Portuguese book (texts.lang='pt') as pt-BR,
    the same tag Brazilian Portuguese audiobooks get, so it stays out of the Japanese minutes."""
    key = ("lang", tid)
    if key not in cache:
        try:
            r = c.execute("SELECT lang FROM texts WHERE id=?", (tid,)).fetchone()
            lang = (r[0] if r else None) or JA
        except Exception:  # noqa: BLE001  (an old database without texts.lang)
            lang = JA
        cache[key] = "pt-BR" if lang == "pt" else lang
    return cache[key]


def add_items(items, device="mac", now=None):
    """Read-along / shadow sentences from the page. -> {"added", "skipped", "errors"}."""
    now = now or time.time()
    added = skipped = 0
    errors = []
    cache = {}
    with S.db() as c:
        ensure(c)
        for k, it in enumerate(items or []):
            try:
                kind = str(it.get("kind") or "readalong")
                if kind not in KINDS:
                    raise ValueError(f"unknown kind {kind!r}")
                if kind == "spotify":
                    # 🎵 the phone app times Spotify (used only for Japanese) while it plays; counted as Japanese listening
                    secs = float(it.get("seconds") or 0)
                    if not 0 < secs <= MAX_SPOTIFY_S:
                        raise ValueError("bad seconds")
                    ts = min(float(it.get("ts") or now), time.time() + 5)
                    uid = str(it["uid"])[:80] if it.get("uid") else None
                    title = (str(it.get("title") or "")[:200]) or None
                    cur = c.execute("INSERT OR IGNORE INTO listens(kind, lang, seconds, chars, ts, device, src, uid, title) "
                                    "VALUES('spotify',?,?,0,?,?,'spotify',?,?)", (JA, round(secs, 1), ts, device, uid, title))
                    added += 1 if cur.rowcount else 0
                    skipped += 0 if cur.rowcount else 1
                    continue
                tid, ch, idx = int(it["text_id"]), int(it.get("chapter") or 0), int(it["idx"])
                secs = float(it.get("seconds") or 0)
                if not 0 < secs <= MAX_SENTENCE_S:
                    raise ValueError("bad seconds")
                ts = float(it.get("ts") or now)
                ts = min(ts, time.time() + 5)
                lang = _text_lang(c, cache, tid)
                chars = _sentence_chars(c, cache, tid, ch, idx)
                if chars is None:
                    chars = max(0, min(500, int(it.get("chars") or 0)))
                if lang != JA:
                    chars = 0                          # "characters heard" counts Japanese only
                uid = str(it["uid"])[:80] if it.get("uid") else None
                src = str(it.get("src") or "")[:16] or None
                cur = c.execute("INSERT OR IGNORE INTO listens(kind, text_id, chapter, idx, lang, seconds, chars, ts, device, src, uid) "
                                "VALUES(?,?,?,?,?,?,?,?,?,?,?)", (kind, tid, ch, idx, lang, round(secs, 2), chars, ts, device, src, uid))
                if cur.rowcount:
                    added += 1
                else:
                    skipped += 1
            except (KeyError, TypeError, ValueError) as ex:
                errors.append({"i": k, "error": str(ex)[:120]})
    return {"added": added, "skipped": skipped, "errors": errors}


def _advance(c, ab, a_part, a_t, b_part, b_t):
    """Seconds of audio from (a_part, a_t) forward to (b_part, b_t); negative = backwards."""
    if b_part == a_part:
        return b_t - a_t
    if b_part < a_part:
        return -1.0
    durs = {r[0]: r[1] or 0 for r in c.execute("SELECT part, dur FROM audiobook_parts WHERE ab_id=? AND part>=? AND part<?",
                                                (ab, a_part, b_part))}
    return max(0.0, durs.get(a_part, 0) - a_t) + sum(durs.get(p, 0) for p in range(a_part + 1, b_part)) + b_t


def ab_progress(c, ab, part, t, ts, device="mac", rate=None, seek=False):
    """Called with the audiobook place update, before it is stored. Logs the seconds listened since the last update
    (see the module docstring) and remembers this device's place. -> seconds counted."""
    ensure(c)
    device = device or "mac"
    last = c.execute("SELECT part, t, ts FROM listen_ab_last WHERE ab_id=? AND device=?", (ab, device)).fetchone()
    shared = c.execute("SELECT part, t, ts FROM audiobook_pos WHERE ab_id=?", (ab,)).fetchone()
    base = last
    # another device moved the place after this one's last update: carry on from there, not from our old place
    if shared and shared[2] is not None and shared[2] <= ts and (base is None or base[2] is None or shared[2] > base[2]):
        base = shared
    if last is None or last[2] is None or ts >= last[2]:
        c.execute("INSERT OR REPLACE INTO listen_ab_last(ab_id, device, part, t, ts) VALUES(?,?,?,?,?)", (ab, device, part, t, ts))
    if seek or base is None or base[2] is None:
        return 0.0
    elapsed = ts - base[2]
    if elapsed <= 0:
        return 0.0
    d = _advance(c, ab, int(base[0] or 0), float(base[1] or 0), part, t)
    if d <= 0:
        return 0.0
    row = c.execute("SELECT lang, rate FROM audiobooks WHERE id=?", (ab,)).fetchone()
    try:
        r = float(rate or (row[1] if row else None) or 1.0)
    except (TypeError, ValueError):
        r = 1.0
    r = max(0.5, min(3.0, r))
    if d > 2 * elapsed * max(1.0, r):
        return 0.0                       # a seek / a jump, not listening
    secs = round(min(d / r, elapsed), 1)
    if secs < 0.5:
        return 0.0
    c.execute("INSERT INTO listens(kind, ab_id, chapter, lang, seconds, chars, ts, device) VALUES('audiobook',?,?,?,?,0,?,?)",
              (ab, part, (row[0] if row else None) or "en", secs, ts, device))
    return secs


# ---------------------------------------------------------------- stats

def _day(ts):
    return time.strftime("%Y-%m-%d", time.localtime(ts - 4 * 3600))


def _bucket():
    return {"seconds": 0.0, "ja_seconds": 0.0, "other_seconds": 0.0, "chars": 0, "sentences": 0,
            "by_lang": {}, "by_kind": {}, "days": 0}


def _add(b, kind, lang, secs, chars, n):
    b["seconds"] += secs
    b["ja_seconds" if lang == JA else "other_seconds"] += secs
    b["by_lang"][lang] = b["by_lang"].get(lang, 0) + secs
    b["by_kind"][kind] = b["by_kind"].get(kind, 0) + secs
    if kind not in ("audiobook", "spotify"):
        b["chars"] += chars
        b["sentences"] += n


def _round(b):
    for k in ("seconds", "ja_seconds", "other_seconds"):
        b[k] = round(b[k])
    b["minutes"] = round(b["seconds"] / 60)
    b["by_lang"] = {k: round(v) for k, v in sorted(b["by_lang"].items(), key=lambda x: -x[1])}
    b["by_kind"] = {k: round(v) for k, v in b["by_kind"].items()}
    return b


def stats(n=30, now=None):
    now = now or time.time()
    today = _day(now)
    t0 = time.mktime(time.strptime(today, "%Y-%m-%d"))
    days_n = [time.strftime("%Y-%m-%d", time.localtime(t0 - k * 86400 + 43200)) for k in range(max(n, 14))][::-1]
    week, prev = set(days_n[-7:]), set(days_n[-14:-7])
    out = {"today": _bucket(), "week": _bucket(), "last_week": _bucket(), "total": _bucket()}
    by_day = {}
    with S.db() as c:
        ensure(c)
        rows = c.execute(f"SELECT {DAY} d, kind, COALESCE(lang, 'ja') lang, SUM(seconds) s, COALESCE(SUM(chars), 0) ch, COUNT(*) n "
                         f"FROM listens GROUP BY d, kind, lang").fetchall()
        recent = c.execute(f"""SELECT {DAY} d, l.kind, l.text_id, l.ab_id, l.chapter, COALESCE(l.lang, 'ja') lang,
                                      SUM(l.seconds) s, COALESCE(SUM(l.chars), 0) ch, COUNT(*) n, MAX(l.ts) last
                               FROM listens l WHERE l.ts >= ? GROUP BY d, l.kind, l.text_id, l.ab_id, l.chapter
                               ORDER BY d DESC, last DESC""", (t0 - 13 * 86400,)).fetchall()
        log = []
        for r in recent:
            title = ct = None
            if r["text_id"] is not None:
                t = c.execute("SELECT title, kind FROM texts WHERE id=?", (r["text_id"],)).fetchone()
                title = t["title"] if t else None
                if t and t["kind"] in getattr(S, "MULTI", ("book", "manga")):
                    x = c.execute("SELECT title FROM chapters WHERE text_id=? AND idx=?", (r["text_id"], r["chapter"])).fetchone()
                    ct = x[0] if x else None
            elif r["kind"] == "spotify":
                title = "Spotify"
            elif r["ab_id"] is not None:
                try:
                    t = c.execute("SELECT title FROM audiobooks WHERE id=?", (r["ab_id"],)).fetchone()
                except Exception:  # noqa: BLE001  (no audiobook table yet)
                    t = None
                title = t[0] if t else None
            log.append({"d": r["d"], "kind": r["kind"], "text_id": r["text_id"], "ab_id": r["ab_id"], "lang": r["lang"],
                        "title": title or "(removed)", "chapter_title": ct, "seconds": round(r["s"] or 0),
                        "chars": r["ch"] if r["kind"] not in ("audiobook", "spotify") else 0,
                        "sentences": r["n"] if r["kind"] not in ("audiobook", "spotify") else 0})
    for r in rows:
        d, kind, lang, secs, ch, cnt = r["d"], r["kind"], r["lang"], r["s"] or 0, r["ch"] or 0, r["n"]
        day = by_day.setdefault(d, {"ja": 0.0, "other": 0.0, "chars": 0})
        day["ja" if lang == JA else "other"] += secs
        if kind not in ("audiobook", "spotify"):
            day["chars"] += ch
        targets = [out["total"]] + ([out["today"]] if d == today else []) + ([out["week"]] if d in week else []) \
            + ([out["last_week"]] if d in prev else [])
        for b in targets:
            _add(b, kind, lang, secs, ch, cnt)
    out["total"]["days"] = len(by_day)
    out["week"]["days"] = sum(1 for d in by_day if d in week)
    out["last_week"]["days"] = sum(1 for d in by_day if d in prev)
    out["today"]["days"] = int(today in by_day)
    for k in ("today", "week", "last_week", "total"):
        _round(out[k])
    days = {d: {"ja": round(v["ja"]), "other": round(v["other"]), "chars": v["chars"]} for d, v in sorted(by_day.items())}
    zero = {"ja": 0, "other": 0, "chars": 0}
    try:
        import audiobooks
        langs = dict(audiobooks.LANGS)
    except Exception:  # noqa: BLE001
        langs = {}
    return {**out, "today_d": today, "series": [{"d": d, **days.get(d, zero)} for d in days_n[-n:]],
            "days": days, "log": log, "langs": langs}


# ---------------------------------------------------------------- HTTP

def route(h, method, p, q):
    if p == "/api/listen" and method == "POST":
        b = h.body()
        device = getattr(h, "sync_device", None) or (getattr(h, "device", None) or {}).get("id") or "mac"
        items = b.get("items") if isinstance(b, dict) else None
        if not isinstance(items, list):
            return h.send(400, {"error": "items: a list"}) or True
        return h.send(200, {"ok": True, **add_items(items[:2000], device)}) or True
    if p == "/api/listen_stats" and method == "GET":
        try:
            n = max(7, min(400, int(q.get("days") or 30)))
        except ValueError:
            n = 30
        return h.send(200, stats(n)) or True
    return False
