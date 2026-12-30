"""文 The grammar point page (#grammar/<point>) and the 📅 weekly grammar check-in.

Page: everything about one point — meaning, explanation, every deck example (with the note's own audio, fetched
read-only from Anki), real sentences from your books (checked by the matcher), Anki card stats and the answer mix,
and buttons that change this point's cards in Anki (reset / review today / postpone a week; you confirm each).

Check-in: once a week, a short list of points with a recommended action already chosen:
  A  reading has it covered      -> ⏸ pause in Anki (the grammar_pause add-on suspends its cards, checks in later)
  B  rare in your books          -> keep (for information)
  C  you keep missing it         -> 🛑 weak, or ↺ reset to learning
  D  below the level you read at -> ⏸ pause
Anki performance is always judged per POINT from the mix of answers over the last ~60 days (see answer_state()):
Hard counts as a (weaker) pass and one Again on one card is noise; Agains spread over several cards are not.

Writes to Anki: forgetCards / setDueDate through AnkiConnect (only this point's review cards), pause/unpause through
<data>/anki_exchange/requests.json, which the add-on picks up (like 🛑 weak). YOMU_ANKI_DRY_WRITES=1 logs the
AnkiConnect writes to <data>/anki_dry_writes.jsonl instead of sending them (tests).
"""
import base64
import json
import os
import re
import statistics
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path

S = None
DAY = 86400

# thresholds, overridable in config.json under "grammar_checkin": {...}
DEFAULTS = {
    "mix_days": 60,              # answers looked at
    "hard_weight": 0.7,          # Hard is a pass (pressed out of habit), worth this much of a Good
    "solid_pass": 0.8,           # weighted pass share for "solid"
    "struggle_pass": 0.6,        # below this = struggling (with enough answers)
    "struggle_again_cards": 2,   # Again on this many different cards ...
    "struggle_again_pass": 0.8,  # ... and a weighted pass share under this = struggling
    "min_answers": 3,            # fewer answers than this = not enough to judge
    "seen_days": 30,             # group A: read in the last N days ...
    "seen_min": 15,              # ... at least this many times ...
    "seen_books": 3,             # ... across this many books (fewer read lately: all but one of them; at least 2)
    "solid_interval": 21,        # group A: median interval of its cards at least this (days)
    "rare_share": 0.02,          # group B: in fewer than 2% of your books
    "common_share": 0.15,        # group D: N3 points in at least 15% of your books (N4/N5: any that show up)
    "keep_weeks": 8,             # "Keep" isn't asked again for this long
    "max_rows": 20,
}


def conf():
    return {**DEFAULTS, **(S.CFG.get("grammar_checkin") or {})}


def setup(server_module):
    global S
    S = server_module
    with S.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS grammar_decisions(point TEXT PRIMARY KEY, decision TEXT, until REAL, ts REAL)")
        c.execute("CREATE TABLE IF NOT EXISTS grammar_reset_watch(point TEXT PRIMARY KEY, ts REAL)")
        c.execute("CREATE TABLE IF NOT EXISTS pause_pending(point TEXT PRIMARY KEY, op TEXT, ts REAL)")


# ---------------------------------------------------------------- Anki helpers

def _write(action, **params):
    """An AnkiConnect write (forgetCards / setDueDate). Dry-run in tests."""
    if os.environ.get("YOMU_ANKI_DRY_WRITES"):
        with open(S.DATA / "anki_dry_writes.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.time(), "action": action, "params": params}) + "\n")
        return None
    return S.anki(action, **params)


def point_cards(point):
    nids = (S.IX.points.get(point) or {}).get("notes") or []
    return S.anki("findCards", query="nid:" + ",".join(map(str, nids))) if nids else []


def cards_info(cids, chunk=500):
    out = []
    for i in range(0, len(cids), chunk):
        out += S.anki("cardsInfo", cards=cids[i:i + chunk])
    return out


def reviews(cids, chunk=500):
    out = {}
    for i in range(0, len(cids), chunk):
        out.update(S.anki("getReviewsOfCards", cards=cids[i:i + chunk]))
    return {int(k): v for k, v in out.items()}


_TODAY = {}


def today_num():
    """Anki's day number for today (review cards' "due" counts days), found from any card due today or soon."""
    key = time.strftime("%Y-%m-%d", time.localtime(time.time() - 4 * 3600))      # Anki's day starts at 4 am
    if key not in _TODAY:
        for k in range(0, 8):
            ids = S.anki("findCards", query=f"is:review -is:suspended prop:due={k}")
            if ids:
                _TODAY[key] = cards_info(ids[:1])[0]["due"] - k
                break
        else:
            _TODAY[key] = None
    return _TODAY[key]


def mix_of(revs, days):
    """Answers in the last `days` days: counts per button, the cards that got Again, Agains in the last week."""
    since = (time.time() - days * DAY) * 1000
    week = (time.time() - 7 * DAY) * 1000
    m = {"again": 0, "hard": 0, "good": 0, "easy": 0, "again_cards": 0, "again_week_cards": 0, "days": days}
    ac, aw = set(), set()
    for cid, rs in revs.items():
        for r in rs:
            e = r.get("ease", 0)
            if r["id"] < since or e not in (1, 2, 3, 4):
                continue           # manual reschedules have no answer
            m[("again", "hard", "good", "easy")[e - 1]] += 1
            if e == 1:
                ac.add(cid)
                if r["id"] >= week:
                    aw.add(cid)
    m["again_cards"], m["again_week_cards"] = len(ac), len(aw)
    return m


def answer_state(m, cf=None):
    """solid | struggling | neutral | few, from the point's answer mix (see the module doc)."""
    cf = cf or conf()
    total = m["again"] + m["hard"] + m["good"] + m["easy"]
    m["total"] = total
    if total < cf["min_answers"]:
        m["pass"] = None
        return "few"
    p = (m["good"] + m["easy"] + cf["hard_weight"] * m["hard"]) / total
    m["pass"] = round(p, 2)
    m["good_easy"] = round((m["good"] + m["easy"]) / total, 2)
    if p < cf["struggle_pass"] or (m["again_cards"] >= cf["struggle_again_cards"] and p < cf["struggle_again_pass"]):
        return "struggling"
    if m["again_cards"] <= 1 and p >= cf["solid_pass"]:
        return "solid"
    return "neutral"


def anki_stats(point, cf=None):
    """Card stats + answer mix for one point (read-only AnkiConnect)."""
    cf = cf or conf()
    cids = point_cards(point)
    if not cids:
        return {"cards": 0}
    info = cards_info(cids)
    revs = reviews(cids)
    return card_summary(info, revs, cf)


def card_summary(info, revs, cf):
    t = today_num()
    live = [c for c in info if c["queue"] != -1]
    rev = [c for c in live if c["type"] in (2, 3)]
    ivls = [c["interval"] for c in rev if c["interval"] > 0]
    eases = [c["factor"] for c in rev if c.get("factor")]
    nxt = None
    for c in live:
        if c["queue"] in (1, 3) or (c["type"] in (1, 3) and c["queue"] != 2):
            d = 0                          # learning: today
        elif c["queue"] == 2 and t is not None:
            d = c["due"] - t
        else:
            continue
        nxt = d if nxt is None else min(nxt, d)
    m = mix_of(revs, cf["mix_days"])
    st = answer_state(m, cf)
    last = max((r["id"] for rs in revs.values() for r in rs), default=0)
    return {"cards": len(info), "new": sum(c["type"] == 0 for c in info), "suspended": len(info) - len(live),
            "reviewed": sum(c["type"] != 0 for c in info), "learning": sum(c["type"] in (1, 3) for c in live),
            "next_due_days": max(nxt, 0) if nxt is not None else None,
            "next_due": time.strftime("%Y-%m-%d", time.localtime(time.time() + max(nxt, 0) * DAY)) if nxt is not None else None,
            "interval_median": int(statistics.median(ivls)) if ivls else None,
            "ease_avg": round(sum(eases) / len(eases) / 10) if eases else None,
            "lapses": sum(c.get("lapses", 0) for c in info),
            "last_review": time.strftime("%Y-%m-%d", time.localtime(last / 1000)) if last else None,
            "per_day": round(sum(1 / max(c["interval"], 1) for c in rev) + sum(1 for c in live if c["type"] in (1, 3)), 2),
            "mix": m, "state": st}


def cards_op(point, op):
    """↺ reset / 📅 today / ⏩ postpone on THIS point's cards only. Suspended (paused) and new cards are left alone."""
    if op not in ("reset", "today", "postpone"):
        raise ValueError("op must be reset, today or postpone")
    if point not in S.IX.points:
        raise ValueError("unknown point")
    info = cards_info(point_cards(point))
    ids = [c["cardId"] for c in info if c["queue"] != -1 and c["type"] != 0]
    if not ids:
        return {"ok": True, "cards": 0}
    if op == "reset":
        _write("forgetCards", cards=ids)
    else:
        _write("setDueDate", cards=ids, days="0" if op == "today" else "7")
    return {"ok": True, "cards": len(ids), "op": op, "dry": bool(os.environ.get("YOMU_ANKI_DRY_WRITES"))}


# ---------------------------------------------------------------- the note's audio, read-only from Anki

_MEDIA_OK = re.compile(r"[^/\\\x00]+")
MEDIA_TYPES = {".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg", ".m4a": "audio/mp4", ".opus": "audio/ogg",
               ".flac": "audio/flac", ".webm": "audio/webm", ".jpg": "image/jpeg", ".png": "image/png"}


def anki_media(name):
    """-> (bytes, content type) or None. Cached in <data>/cache/anki_media."""
    if not _MEDIA_OK.fullmatch(name or "") or name.startswith(".") or Path(name).suffix.lower() not in MEDIA_TYPES:
        return None
    d = S.CACHE / "anki_media"
    d.mkdir(parents=True, exist_ok=True)
    f = d / name
    if not f.exists():
        b64 = S.anki("retrieveMediaFile", filename=name)
        if not b64:
            return None
        tmp = f.with_suffix(f.suffix + ".tmp")
        tmp.write_bytes(base64.b64decode(b64))
        os.replace(tmp, f)
    return f.read_bytes(), MEDIA_TYPES[f.suffix.lower()]


# ---------------------------------------------------------------- the page

_HANA = {"key": None, "by_core": {}}


def hanabira(point):
    """Hanabira's entry (explanation, formation, examples) for a point, matched on its core name."""
    if _HANA["key"] is None:
        by = {}
        for lv in ("N5", "N4", "N3", "N2", "N1"):
            f = S.EXTRA_DIR / f"grammar_{lv}.json"
            if f.exists():
                for x in json.loads(f.read_text(encoding="utf-8")):
                    by.setdefault(S._gcore(x.get("title") or ""), x)
        _HANA.update(key=1, by_core=by)
    core = S._gcore(point.split(" · ")[0])
    return _HANA["by_core"].get(core) if len(core) >= 2 else None


SOUND = re.compile(r"\[sound:([^\]]+)\]")


def deck_examples(point):
    nids = (S.IX.points.get(point) or {}).get("notes") or []
    out = []
    for n in S.notes_info(nids[:200]):
        f = {k: x["value"] for k, x in n["fields"].items()}
        v = S.note_view(f)
        jp, spans = S.highlighted(v["jp_html"])
        if jp:
            sounds = list(dict.fromkeys(s for val in f.values() for s in SOUND.findall(val or "")))
            en, en_spans = S.highlighted(v["en"] or "")      # the card's bold part of the English (e.g. "like this")
            out.append({"jp": jp, "spans": spans, "en": en or S.plain(v["en"]), "en_spans": en_spans if en else [],
                        "nid": n["noteId"], "sounds": sounds})
    return out


_STOP = {"something", "someone", "doing", "with", "that", "this", "when", "what", "even", "from", "have", "been", "being",
         "about", "which", "only", "also", "more", "than", "like", "into", "they", "their", "there", "then", "will"}


def similar_meaning(point, meaning, level, limit=6):
    """Related points when the names share nothing: deck points whose meaning shares a word (Although ~ Even though)."""
    words = {w for w in re.findall(r"[a-z]{4,}", meaning.lower()) if w not in _STOP}
    if not words:
        return []
    near = {"N1": ("N1", "N2"), "N2": ("N1", "N2", "N3"), "N3": ("N2", "N3", "N4")}.get(level)
    out = []
    for q, e in S.IX.points.items():
        if q == point or (near and e["level"] not in near):
            continue
        n = len(words & set(re.findall(r"[a-z]{4,}", (e.get("meaning") or "").lower())))
        if n:
            out.append((-n, -len(e.get("notes") or []), q))
    out.sort()
    return [{"point": q, "level": S.IX.points[q]["level"], "meaning": S.IX.points[q]["meaning"]} for *_, q in out[:limit]]


def book_examples(point, limit=12):
    """Sentences from your books, re-checked with the current matcher (the stored ones may predate a fix)."""
    with S.db() as c:
        rows = c.execute("""SELECT x.text_id, x.chapter, x.idx, x.sent, t.title FROM grammar_lib_ex x JOIN texts t ON t.id=x.text_id
                            WHERE x.point=? AND t.removed IS NULL LIMIT 40""", (point,)).fetchall()
    out = []
    for r in rows:
        m = next((mm for mm in S.match_grammar(r["sent"], include_low=True) if mm["point"] == point), None)
        if m:
            out.append({"jp": r["sent"], "spans": m["spans"], "title": r["title"], "tid": r["text_id"], "ch": r["chapter"], "idx": r["idx"]})
        if len(out) >= limit:
            break
    return out


def page(point):
    d = S.grammar_detail(point)
    if not d:
        return None
    e = S.IX.points.get(point) or {}
    cf = conf()
    d["low"] = bool(S.grammar_low(point)) if e else False
    d["book_examples"] = book_examples(point) if e else []
    d["all_examples"] = deck_examples(point) if e and not e.get("extra") else [dict(x, sounds=[]) for x in d.get("examples", [])]
    hb = hanabira(point)
    if not S.plain(d.get("explain") or "") and hb:
        d["explain"] = (f"<p>{S.html.escape(hb.get('long_explanation') or '')}</p>" if hb.get("long_explanation") else "") + \
                       (f"<p><b>Formation:</b> {S.html.escape(hb['formation'])}</p>" if hb.get("formation") else "")
        d["explain_source"] = "Hanabira (hanabira.org, CC BY 4.0)"
    if not d.get("meaning") and hb:
        d["meaning"] = (hb.get("short_explanation") or "").strip()
    # at least three examples: deck → Hanabira → checked book sentences
    if len(d["all_examples"]) < 3 and hb:
        have = {x["jp"] for x in d["all_examples"]}
        d["all_examples"] += [{"jp": x["jp"], "spans": [], "en": x.get("en", ""), "nid": None, "sounds": [], "src": "Hanabira"}
                              for x in (hb.get("examples") or []) if x.get("jp") and x["jp"] not in have][:3 - len(d["all_examples"])]
    # the note's own "🔗 Related Grammar" pairs (A ⇄ B) first, then look-alike names, then similar meanings
    have = {r["point"] for r in d.get("related") or []}
    pairs = []
    for a_, b_ in re.findall(r"<b>([^<]*?)\s*⇄\s*([^<]*?)</b>", d.get("explain") or ""):
        for q in (a_.strip(), b_.strip()):
            if q != point and q in S.IX.points and q not in have:
                have.add(q)
                pairs.append({"point": q, "level": S.IX.points[q]["level"], "meaning": S.IX.points[q]["meaning"]})
    d["related"] = pairs + (d.get("related") or [])
    if not d["related"]:
        d["related"] = S.related_points(point) or similar_meaning(point, d.get("meaning") or "", d.get("level") or "")
    # furigana the reader's way (known words without, your readings): the page renders these tokens
    mw, mr = S.manual_words(), S.manual_readings()
    for x in d["all_examples"] + d["book_examples"]:
        try:
            x["toks"] = S.render_sentence(x["jp"], mw, mr)
        except Exception:  # noqa: BLE001
            pass
    seen_n, seen_books = 0, 0
    with S.db() as c:
        r = c.execute("SELECT COUNT(*), COUNT(DISTINCT text_id) FROM grammar_seen WHERE point=?", (point,)).fetchone()
        seen_n, seen_books = r[0], r[1]
        total = c.execute("SELECT COUNT(*) FROM texts WHERE removed IS NULL AND kind IN ('book','manga')").fetchone()[0]
    d["seen_books"], d["library_total"] = seen_books, total
    d["paused"] = point in paused_state()["points"]
    with S.db() as c:
        dec = c.execute("SELECT decision, until FROM grammar_decisions WHERE point=?", (point,)).fetchone()
        d["reset_watch"] = bool(c.execute("SELECT 1 FROM grammar_reset_watch WHERE point=?", (point,)).fetchone())
    d["decision"] = {"decision": dec[0], "until": dec[1]} if dec else None
    d["anki"] = None
    if e and not e.get("extra"):
        try:
            d["anki"] = anki_stats(point, cf)
        except Exception as ex:  # noqa: BLE001  Anki closed: the page still works
            d["anki"] = {"error": str(ex)}
    return d


# ---------------------------------------------------------------- ⏸ pause through the add-on

def paused_state():
    """{point: "paused" | "pausing" | "unpausing"}: what the add-on reported plus requests it hasn't picked up yet."""
    out, exported, cards = {}, 0, None
    f = S.EXCHANGE / "weak_points.json"
    if f.exists():
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            exported = d.get("ts", 0)
            out = {p: "paused" for p in d.get("paused", [])}
            cards = d.get("paused_cards")
        except (json.JSONDecodeError, OSError):
            pass
    for p in list(out):
        out.setdefault(p.split(" · ")[0], "paused")
    with S.db() as c:
        for r in c.execute("SELECT point, op, ts FROM pause_pending").fetchall():
            if r["ts"] < exported:
                c.execute("DELETE FROM pause_pending WHERE point=?", (r["point"],))
            elif r["op"] == "pause":
                out[r["point"]] = out.get(r["point"]) or "pausing"
            else:
                out[r["point"]] = "unpausing"
    return {"points": out, "anki_seen": exported, "paused_cards": cards}


def request_pause(point, op):
    if op not in ("pause", "unpause"):
        raise ValueError("op must be pause or unpause")
    S.EXCHANGE.mkdir(exist_ok=True)
    f = S.EXCHANGE / "requests.json"
    with _REQ_LOCK:
        try:
            reqs = json.loads(f.read_text(encoding="utf-8")) if f.exists() else []
        except (json.JSONDecodeError, OSError):
            reqs = []
        reqs.append({"op": op, "point": point, "ts": time.time()})
        tmp = S.EXCHANGE / "requests.json.tmp"
        tmp.write_text(json.dumps(reqs, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, f)
    with S.db() as c:
        c.execute("INSERT OR REPLACE INTO pause_pending(point, op, ts) VALUES(?,?,?)", (point, op, time.time()))


_REQ_LOCK = threading.Lock()


# ---------------------------------------------------------------- 📅 the weekly check-in

_CK = {"t": 0, "data": None}


def _sentences_for(points, per=2):
    """Two real sentences from your books per point (checked by the matcher)."""
    out = defaultdict(list)
    if not points:
        return out
    with S.db() as c:
        q = ",".join("?" * len(points))
        rows = c.execute(f"""SELECT x.point, x.text_id, x.chapter, x.idx, x.sent, t.title FROM grammar_lib_ex x JOIN texts t
                             ON t.id=x.text_id WHERE t.removed IS NULL AND x.point IN ({q})""", list(points)).fetchall()
    for r in rows:
        if len(out[r["point"]]) >= per:
            continue
        m = next((mm for mm in S.match_grammar(r["sent"], include_low=True) if mm["point"] == r["point"]), None)
        if m:
            out[r["point"]].append({"jp": r["sent"], "spans": m["spans"], "title": r["title"], "tid": r["text_id"],
                                    "ch": r["chapter"], "idx": r["idx"]})
    return out


def checkin(fresh=False):
    if not fresh and _CK["data"] and time.time() - _CK["t"] < 1800:
        return _CK["data"]
    cf = conf()
    now = time.time()
    weak = S.weak_state()["points"]
    paused = paused_state()
    hidden = S.hidden_grammar()
    with S.db() as c:
        seen = {r[0]: (r[1], r[2]) for r in c.execute(
            "SELECT point, COUNT(*), COUNT(DISTINCT text_id) FROM grammar_seen WHERE ts>? GROUP BY point", (now - cf["seen_days"] * DAY,))}
        seen_all = {r[0]: r[1] for r in c.execute("SELECT point, COUNT(*) FROM grammar_seen GROUP BY point")}
        lib = {r[0]: r[1] for r in c.execute(
            "SELECT g.point, COUNT(*) FROM grammar_lib g JOIN texts t ON t.id=g.text_id WHERE t.removed IS NULL GROUP BY g.point")}
        scanned = c.execute("SELECT COUNT(*) FROM grammar_lib_done d JOIN texts t ON t.id=d.text_id WHERE t.removed IS NULL").fetchone()[0]
        kept = {r[0] for r in c.execute("SELECT point FROM grammar_decisions WHERE decision='keep' AND until>?", (now,))}
        watch = {r[0] for r in c.execute("SELECT point FROM grammar_reset_watch")}
        read_books = c.execute("SELECT COUNT(DISTINCT text_id) FROM reads_ja WHERE ts>?", (now - cf["seen_days"] * DAY,)).fetchone()[0]
        cur = c.execute("SELECT id, title FROM texts WHERE removed IS NULL AND kind IN ('book','manga') AND status='in_progress' "
                        "ORDER BY updated DESC LIMIT 1").fetchone()
        cur_pts = [r[0] for r in c.execute("SELECT point FROM grammar_lib WHERE text_id=?", (cur[0],))] if cur else []
    books = max(1, scanned)
    deck = {p: e for p, e in S.IX.points.items() if e.get("notes") and not e.get("extra")}
    # one pass over Anki for every card of every deck point (read-only)
    nid_pts = defaultdict(list)
    for p, e in deck.items():
        for n in e["notes"]:
            nid_pts[n].append(p)
    stats = {}
    try:
        scope = S.CFG.get("sentence_scope")       # one search for the whole sentence deck, then keep the deck points' cards
        allc = S.anki("findCards", query=scope) if scope else []
        info = [ci for ci in cards_info(allc) if ci["note"] in nid_pts]
        allc = [ci["cardId"] for ci in info]
        revs = reviews(allc)
        by_pt = defaultdict(list)
        for ci in info:
            for p in nid_pts.get(ci["note"], []):
                by_pt[p].append(ci)
        for p, cs in by_pt.items():
            stats[p] = card_summary(cs, {c["cardId"]: revs.get(c["cardId"], []) for c in cs}, cf)
        anki_err = None
    except Exception as ex:  # noqa: BLE001
        anki_err = str(ex)

    def row(p, group, action, reason):
        e = S.IX.points[p]
        st = stats.get(p) or {}
        return {"point": p, "level": e["level"], "meaning": e["meaning"], "group": group, "action": action, "reason": reason,
                "seen30": seen.get(p, (0, 0))[0], "books30": seen.get(p, (0, 0))[1], "seen": seen_all.get(p, 0),
                "lib_books": lib.get(p, 0), "anki": {k: st.get(k) for k in ("cards", "reviewed", "suspended", "interval_median",
                                                                          "next_due", "per_day", "mix", "state")},
                "weak": weak.get(p), "paused": paused["points"].get(p), "watch": p in watch}

    def mixtxt(st):
        m = st.get("mix") or {}
        if not m.get("total"):
            return "no answers lately"
        return f"Good/Easy {round(100 * m['good_easy'])}% (Again {m['again']} · Hard {m['hard']} · Good {m['good']} · Easy {m['easy']})"

    def active(p):
        return p not in paused["points"] and p not in hidden

    A, B, C, D = [], [], [], []
    for p, e in deck.items():
        st = stats.get(p)
        if not st or not active(p):
            continue
        s30, b30 = seen.get(p, (0, 0))
        live = st["cards"] - st["suspended"]
        state = st["state"]
        if state == "struggling" and (lib.get(p) or seen_all.get(p)) and p not in kept:
            again_week = (st["mix"] or {}).get("again_week_cards", 0)
            act = "reset" if (p in watch and again_week >= 2) or (weak.get(p) == "weak") else "weak"
            why = f"{mixtxt(st)}; Again on {st['mix']['again_cards']} different cards"
            if p in watch and again_week >= 2:
                why += f" · {again_week} cards missed this week (you asked to reset on lapses)"
            C.append(row(p, "C", act, why))
            continue
        if p in kept or weak.get(p) or not live:
            continue
        # across seen_books books, or (early on, having read only a few) all but one of the books read lately; never fewer than 2
        if (s30 >= cf["seen_min"] and b30 >= max(2, min(cf["seen_books"], read_books - 1)) and not S.grammar_low(p) and state == "solid"
                and st["learning"] == 0 and (st["interval_median"] or 0) >= cf["solid_interval"]):
            A.append(row(p, "A", "pause", f"seen {s30}× in {b30} books in {cf['seen_days']} days · {mixtxt(st)} · "
                                          f"cards every ~{st['interval_median']} days"))
            continue
        share = lib.get(p, 0) / books
        if e["level"] in ("N5", "N4", "N3") and state in ("solid", "neutral") and st["reviewed"] and (
                (e["level"] in ("N5", "N4") and lib.get(p, 0) >= 3) or share >= cf["common_share"]):
            D.append(row(p, "D", "pause", f"{e['level']}, below the N2–N1 books you read · in {lib.get(p, 0)} of your books · {mixtxt(st)}"))
            continue
        # 0 books is more likely the matcher missing it than a rare point, so those aren't listed
        if e["level"] in ("N1", "N2") and lib.get(p, 0) >= 1 and share < cf["rare_share"] and st["reviewed"] and not S.grammar_low(p):
            B.append(row(p, "B", "keep", f"only in {lib.get(p, 0)} of {books} books · Anki is where you'll meet it"))
    A.sort(key=lambda r: -r["seen30"])
    C.sort(key=lambda r: -((r["anki"]["mix"] or {}).get("again", 0)))
    D.sort(key=lambda r: ({"N5": 0, "N4": 1, "N3": 2}[r["level"]], -r["lib_books"]))
    B.sort(key=lambda r: r["lib_books"])
    cap = cf["max_rows"]
    A, C = A[:8], C[:5]
    D = D[:max(0, min(8, cap - len(A) - len(C) - 3))]
    B = B[:max(0, min(4, cap - len(A) - len(C) - len(D)))]
    rows = A + C + D + B
    ex = _sentences_for([r["point"] for r in rows])
    for r in rows:
        r["examples"] = ex.get(r["point"], [])
    save = round(sum((stats.get(r["point"]) or {}).get("per_day", 0) for r in rows if r["action"] == "pause"), 1)
    studied = [p for p in cur_pts if p in S.IX.points and (S.IX.points[p].get("reviewed") or seen_all.get(p, 0) >= cf["seen_min"])]
    # the Anki add-on's reader bridge only handles ⏸ pause after Anki was restarted with the new version: its export then has "paused"
    try:
        _wp = json.loads((S.EXCHANGE / "weak_points.json").read_text(encoding="utf-8"))
        bridge_ok = "paused" in _wp
    except (OSError, json.JSONDecodeError):
        bridge_ok = False
    d = {"bridge_ok": bridge_ok, "rows": rows, "save_per_day": save, "paused_total": sum(v == "paused" for v in paused["points"].values()),
         "paused_cards": paused["paused_cards"], "anki_error": anki_err, "anki_seen": paused["anki_seen"],
         "book": {"id": cur[0], "title": cur[1], "points": len(cur_pts), "covered": len(studied),
                  "seen_pct": round(100 * sum(seen_all.get(p, 0) >= cf["seen_min"] for p in cur_pts) / len(cur_pts)) if cur_pts else None,
                  "pct": round(100 * len(studied) / len(cur_pts)) if cur_pts else None} if cur else None,
         "monday": time.localtime().tm_wday == 0, "rules": {k: cf[k] for k in DEFAULTS}, "ts": now}
    _CK.update(t=now, data=d)
    return d


def decide(point, decision):
    """keep (not asked again for keep_weeks) / pause / unpause / weak / unweak / reset / watch / unwatch."""
    cf = conf()
    now = time.time()
    if decision == "keep":
        with S.db() as c:
            c.execute("INSERT OR REPLACE INTO grammar_decisions(point, decision, until, ts) VALUES(?,?,?,?)",
                      (point, "keep", now + cf["keep_weeks"] * 7 * DAY, now))
    elif decision in ("pause", "unpause"):
        request_pause(point, decision)
        with S.db() as c:
            c.execute("DELETE FROM grammar_decisions WHERE point=?", (point,))
    elif decision in ("weak", "unweak"):
        S.request_weak(point, decision)
    elif decision == "reset":
        r = cards_op(point, "reset")
        _CK["data"] = None
        return r
    elif decision in ("watch", "unwatch"):
        with S.db() as c:
            if decision == "watch":
                c.execute("INSERT OR REPLACE INTO grammar_reset_watch(point, ts) VALUES(?,?)", (point, now))
            else:
                c.execute("DELETE FROM grammar_reset_watch WHERE point=?", (point,))
    else:
        raise ValueError("unknown decision")
    _CK["data"] = None
    return {"ok": True, "decision": decision}


# ---------------------------------------------------------------- routes

# ---------------------------------------------------------------- 🧩 sentence patterns (文型)
# data/sentence_patterns.json: how a sentence is laid out (role slots, rules, models). Real examples come from the
# library's example sentences (grammar_lib_ex): first the linked grammar points (checked by the matcher, optional
# 'filter' regex), then the pattern's own 'regex' over those same sentences. Books you read lately come first.
# Cached in memory + on disk until the file, the matcher or the example table changes.

SP_FILE = Path(__file__).resolve().parent / "data" / "sentence_patterns.json"
SP_PER = 3
_SP = {"key": None, "data": None}
_SP_LOCK = threading.Lock()


def _sp_examples(pats):
    with S.db() as c:
        recent = [r[0] for r in c.execute("SELECT text_id, MAX(ts) m FROM reads_ja GROUP BY text_id ORDER BY m DESC LIMIT 30")]
        reading = {r[0] for r in c.execute("SELECT id FROM texts WHERE status='in_progress'")}
        rows = c.execute("""SELECT x.point, x.text_id, x.chapter, x.idx, x.sent, t.title FROM grammar_lib_ex x JOIN texts t
                            ON t.id=x.text_id WHERE t.removed IS NULL AND COALESCE(t.lang,'ja')='ja'""").fetchall()
    rank = {tid: n for n, tid in enumerate(recent)}
    pri = lambda r: (0 if r["text_id"] in reading else 1, rank.get(r["text_id"], 999), abs(len(r["sent"]) - 32), r["sent"])
    rows = sorted(rows, key=pri)
    by_pt = defaultdict(list)
    for r in rows:
        by_pt[r["point"]].append(r)
    uniq, seen = [], set()
    for r in rows:
        if r["sent"] not in seen:
            seen.add(r["sent"]); uniq.append(r)
    out, more = {}, None
    for p in pats:
        got, used = [], set()

        def take(r, spans, rx):
            if r["sent"] in used or len(got) >= SP_PER:
                return
            used.add(r["sent"])
            got.append({"jp": r["sent"], "spans": spans, "title": r["title"], "tid": r["text_id"], "ch": r["chapter"],
                        "idx": r["idx"], "search": rx})

        flt = re.compile(p["filter"]) if p.get("filter") else None
        for pt in p["points"]:
            tried = 0
            for r in by_pt.get(pt, []):
                if len(got) >= SP_PER or tried >= 6:
                    break
                if r["sent"] in used or (flt and not flt.search(r["sent"])) or any(g["tid"] == r["text_id"] for g in got):
                    continue
                tried += 1
                m = next((mm for mm in S.match_grammar(r["sent"], include_low=True) if mm["point"] == pt), None)
                if m:
                    take(r, m["spans"], False)
        if len(got) < SP_PER and p.get("regex"):
            rx = re.compile(p["regex"])
            for strict, pool in ((True, uniq), (False, uniq), (True, "more"), (False, "more")):
                if pool == "more":       # too few in the example table: also search the books you're reading lately
                    if len(got) >= SP_PER:
                        break
                    if more is None:
                        more = _sp_more(recent, reading)
                    pool = more
                for r in pool:
                    if len(got) >= SP_PER:
                        break
                    if len(r["sent"]) > 70 or (strict and any(g["tid"] == r["text_id"] for g in got)):
                        continue
                    m = rx.search(r["sent"])
                    if m:
                        gs = [list(m.span(k)) for k in sorted(rx.groupindex) if re.fullmatch(r"g\d*", k) and m.group(k)]
                        take(r, sorted(gs) or [list(m.span())], True)
        out[p["id"]] = got
    return out


def _sp_more(recent, reading, books=8, cap=40000):
    """Sentences of the books you've read most recently (books in progress first), for the text search."""
    tids = list(dict.fromkeys([t for t in recent if t in reading] + recent))[:books]
    out = []
    with S.db() as c:
        for tid in tids:
            t = c.execute("SELECT title, kind, COALESCE(lang,'ja') FROM texts WHERE id=? AND removed IS NULL", (tid,)).fetchone()
            if not t or t[1] not in ("book", "manga") or t[2] != "ja":
                continue
            for ch, body in c.execute("SELECT idx, body FROM chapters WHERE text_id=? ORDER BY idx", (tid,)):
                for i, (_p, x) in enumerate(S.split_sentences(body or "")):
                    x = x.strip()
                    if 6 <= len(x) <= 70:
                        out.append({"text_id": tid, "chapter": ch, "idx": i, "sent": x, "title": t[0]})
            if len(out) >= cap:
                break
    return out


def sentence_patterns():
    st = SP_FILE.stat()
    with S.db() as c:
        n_ex = c.execute("SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM grammar_lib_ex").fetchone()
    key = f"{st.st_mtime_ns}:{st.st_size}:{S.grammar_lib_sig()}:{n_ex[0]}:{n_ex[1]}"
    with _SP_LOCK:
        if _SP["key"] == key:
            return _SP["data"]
        cache = Path(S.DATA) / "cache" / "sentence_patterns.json"
        try:
            d = json.loads(cache.read_text(encoding="utf-8"))
            if d.get("key") == key:
                _SP.update(key=key, data=d["data"])
                return d["data"]
        except (OSError, ValueError):
            pass
        src = json.loads(SP_FILE.read_text(encoding="utf-8"))
        pats = src["patterns"]
        for p in pats:      # only names that really are grammar points (renamed in the deck → just dropped)
            p["points"] = [{"point": x, "level": S.IX.points[x]["level"]} for x in p.get("points", []) if x in S.IX.points]
        ex = _sp_examples([{**p, "points": [x["point"] for x in p["points"]]} for p in pats])
        for p in pats:
            p["examples"] = ex.get(p["id"], [])
            p.pop("regex", None); p.pop("filter", None)
        data = {"themes": src["themes"], "patterns": pats}
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps({"key": key, "data": data}, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
        _SP.update(key=key, data=data)
        return data


def route(h, method, p, q):
    if p == "/api/grammar/page" and method == "GET":
        d = page(q.get("point") or "")
        return h.send(200 if d else 404, d or {"error": "unknown point"}) or True
    if p == "/api/grammar/cards" and method == "POST":
        b = h.body()
        try:
            return h.send(200, cards_op(b.get("point") or "", b.get("op"))) or True
        except ValueError as ex:
            return h.send(400, {"error": str(ex)}) or True
        except Exception as ex:  # noqa: BLE001
            return h.send(502, {"error": f"Anki: {ex}"}) or True
    m = re.fullmatch(r"/api/anki_media/(.+)", p)
    if m and method == "GET":
        try:
            r = anki_media(S.urllib.parse.unquote(m.group(1)))
        except Exception as ex:  # noqa: BLE001
            return h.send(502, {"error": f"Anki: {ex}"}) or True
        if not r:
            return h.send(404, {"error": "no such media"}) or True
        data, ct = r
        h.send_response(200)
        h.send_header("Content-Type", ct)
        h.send_header("Content-Length", str(len(data)))
        h.send_header("Cache-Control", "max-age=604800")
        h.end_headers()
        h.wfile.write(data)
        return True
    if p == "/api/grammar/checkin" and method == "GET":
        return h.send(200, checkin(fresh=q.get("fresh") == "1")) or True
    if p == "/api/grammar/checkin" and method == "POST":
        b = h.body()
        items = b.get("items") or [{"point": b.get("point"), "decision": b.get("decision")}]
        out = []
        for it in items:
            if not it.get("point") or it["point"] not in S.IX.points:
                out.append({"point": it.get("point"), "error": "unknown point"})
                continue
            try:
                out.append({"point": it["point"], **decide(it["point"], it.get("decision"))})
            except Exception as ex:  # noqa: BLE001
                out.append({"point": it["point"], "error": str(ex)})
        return h.send(200, {"results": out}) or True
    if p == "/api/grammar/sentence_patterns" and method == "GET":
        return h.send(200, sentence_patterns()) or True
    if p == "/api/grammar/paused" and method == "GET":
        return h.send(200, paused_state()) or True
    return False
