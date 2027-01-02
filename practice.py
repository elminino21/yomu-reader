"""🎯 Practice: one multiple-choice question at a time, here and there.

Questions are JSON files in <data_dir>/practice/*.json (your own workbooks — kept out of the repo). Each file is a list of
{"sec", "round", "n", "q", "opts": [4], "ans": 1-4, "why", "lv", "src"?}. A question's id is "<file stem>:<sec>:<round>:<n>".

Scheduling (Leitner-style, per question):
  missed → back in ~10 minutes, then 1 day, 4 days, 10 days, 30 days; right the first time → straight to 4 days;
  right 4 times in a row (or first time, fast) → "easy", next look in 90 days.
New questions favour the kanji sections (読み / 表記) while kanji are the focus. Practice never counts toward the reading goal.
"""
import json, random, re, time
from pathlib import Path

INTERVALS = [600, 86400, 4 * 86400, 10 * 86400, 30 * 86400, 90 * 86400]   # by box (streak of right answers)
EASY_BOX = 5
SEC_WEIGHT = {"漢字読み": 3, "表記": 3}                                       # kanji first
SEC_ORDER = ["漢字読み", "表記", "語形成", "文脈規定", "言い換え類義", "用法", "正誤", "文法形式", "並べ替え", "文章の文法"]

_BANK = {"sig": None, "qs": {}, "fam": {}}
KANJI = re.compile(r"[\u4e00-\u9fff々]")


def families(x):
    """What a question is really testing, so questions can be grouped: a grammar point, a word, the kanji in it."""
    sec, q, opts, ans = x.get("sec", ""), x.get("q", ""), x.get("opts") or [], int(x.get("ans") or 0)
    right = (opts[ans - 1] if 0 < ans <= len(opts) else "").strip()
    tgt = (re.search(r"［(.+?)］", q) or [None, ""])[1]
    out = [x["fam"]] if x.get("fam") else []          # 🤖 extra questions made for one family stay in it
    if sec in ("文法形式", "文章の文法", "並べ替え"):
        # the book's note names the point: "〜ばよかった: I should have…" → family ばよかった
        head = (x.get("why") or "").split(":")[0].split("／")[0].split(" / ")[0].strip()
        if re.search(r"[\u3040-\u30ff]", head) and len(head) <= 24:
            out.append("g:" + re.sub(r"^[〜～]+", "", head))
        elif sec != "並べ替え":
            g = re.sub(r"^[（(]?\s*|\s*[）)]?$", "", right)
            if g and not KANJI.fullmatch(g):
                out.append("g:" + g)
    elif sec == "用法":
        out.append("w:" + q.strip())
    elif sec in ("漢字読み", "表記"):
        word = tgt if KANJI.search(tgt or "") else right
        out.append("w:" + (tgt or right))
        out += ["k:" + k for k in dict.fromkeys(KANJI.findall(word or ""))]
    elif sec == "正誤":
        out.append("w:" + tgt)
    else:                                              # 文脈規定・語形成・言い換え類義: the word that fits
        if right and right not in ("正", "誤"):
            out.append("w:" + right)
        if tgt:
            out.append("w:" + tgt)
    return [f for f in dict.fromkeys(out) if len(f) > 2]


def init(c):
    c.execute("""CREATE TABLE IF NOT EXISTS practice(id INTEGER PRIMARY KEY, qid TEXT, choice INTEGER, ok INTEGER,
                 ms INTEGER, ts REAL)""")
    c.execute("CREATE INDEX IF NOT EXISTS practice_qid ON practice(qid)")
    c.execute("CREATE TABLE IF NOT EXISTS practice_flag(qid TEXT PRIMARY KEY, note TEXT, ts REAL)")
    # how sure you were: 2 sure (default), 1 guessing, 0 "I don't know" (choice 0, counts as a miss)
    if "sure" not in [r[1] for r in c.execute("PRAGMA table_info(practice)")]:
        c.execute("ALTER TABLE practice ADD COLUMN sure INTEGER DEFAULT 2")


def bank(data_dir):
    d = Path(data_dir) / "practice"
    files = sorted(d.glob("*.json")) if d.exists() else []
    sig = tuple((f.name, f.stat().st_mtime) for f in files)
    if sig != _BANK["sig"]:
        qs = {}
        for f in files:
            try:
                items = json.loads(f.read_text(encoding="utf-8"))
            except ValueError:
                continue
            for x in items:
                if not x.get("opts") or not x.get("ans") or len(x["opts"]) < 2:
                    continue
                qid = f"{f.stem}:{x.get('sec', '')}:{x.get('round', 0)}:{x.get('n', 0)}"
                qs[qid] = dict(x, id=qid, src=x.get("src") or f.stem)
                qs[qid]["fams"] = families(qs[qid])
        fam = {}
        for k, x in qs.items():
            for f in x["fams"]:
                fam.setdefault(f, []).append(k)
        _BANK.update(sig=sig, qs=qs, fam=fam)
    return _BANK["qs"]


def _history(c):
    h = {}
    for qid, ok, ms, ts, sure in c.execute("SELECT qid, ok, ms, ts, COALESCE(sure, 2) FROM practice ORDER BY id"):
        s = h.setdefault(qid, {"n": 0, "right": 0, "miss": 0, "box": 0, "last": 0, "first": None, "guess": 0})
        s["n"] += 1
        s["last"] = ts
        if ok and sure == 1:        # right, but a guess: half right, half missed, and back tomorrow (no step up)
            s["guess"] += 1
            s["box"] = max(1, min(s["box"], 1)) if s["first"] is None else max(1, s["box"])
            if s["first"] is None:
                s["first"] = False
            continue
        if s["first"] is None:
            s["first"] = bool(ok)
            s["box"] = (EASY_BOX if ms and ms < 8000 else 2) if ok else 0   # right first time: easy if fast, else 4 days
        else:
            s["box"] = min(EASY_BOX, s["box"] + 1) if ok else 0
        s["right" if ok else "miss"] += 1
    return h


def fam_stats(h, qs):
    """Per family: right / missed answers (older answers count less), and how weak it looks (0 strong … 1 weak)."""
    now, fs = time.time(), {}
    for k, s in h.items():
        x = qs.get(k)
        if not x:
            continue
        for f in x["fams"]:
            d = fs.setdefault(f, {"right": 0.0, "miss": 0.0, "n": 0, "last_bad": 0, "last": 0})
            decay = 0.5 ** ((now - s["last"]) / (30 * 86400))
            d["right"] += (s["right"] + s["guess"] / 2) * decay; d["miss"] += (s["miss"] + s["guess"] / 2) * decay; d["n"] += s["n"]   # a right guess: half each
            if s["last"] > d["last"]:
                d["last"], d["last_bad"] = s["last"], int(s["box"] == 0)
    for d in fs.values():
        d["weak"] = (d["miss"] + 0.5) / (d["right"] + d["miss"] + 1.5) + (0.2 if d["last_bad"] else 0)
    return fs


def fam_label(f):
    kind, v = f[:1], f[2:]
    return {"g": f"〜{v}", "w": v, "k": f"{v} (kanji)"}.get(kind, v)


def _public(x, s=None):
    return {"id": x["id"], "sec": x.get("sec"), "round": x.get("round"), "n": x.get("n"), "q": x["q"], "opts": x["opts"],
            "lv": x.get("lv", ""), "src": x.get("src"), "seen": (s or {}).get("n", 0), "miss": (s or {}).get("miss", 0), "guess": (s or {}).get("guess", 0),
            "fams": [{"f": f, "label": fam_label(f)} for f in x.get("fams", [])]}


def next_q(c, data_dir, skip=(), focus=None):
    """focus: a family to practise ("g:にしろ", "k:徴", …). Otherwise: missed ones first; right after a miss, an unseen
    question from the same family; new questions lean toward your weak families and away from the ones you've got."""
    qs, flags = bank(data_dir), {r[0] for r in c.execute("SELECT qid FROM practice_flag")}
    h, now = _history(c), time.time()
    live = {k: v for k, v in qs.items() if k not in flags and k not in skip}
    if not live:
        return None
    fs = fam_stats(h, qs)
    if focus:
        pool = [k for k in _BANK["fam"].get(focus, []) if k in live]
        if pool:
            unseen = [k for k in pool if k not in h]
            due_f = [k for k in pool if k in h and now >= h[k]["last"] + INTERVALS[h[k]["box"]]]
            k = random.choice(unseen or due_f or pool)
            return dict(_public(live[k], h.get(k)), why_here="focus", focus=focus)
    last = c.execute("SELECT qid, ok, COALESCE(sure, 2) FROM practice ORDER BY id DESC LIMIT 1").fetchone()
    if last and (not last[1] or last[2] < 2) and last[0] in qs:   # just missed or guessed: another one on the same point
        for f in qs[last[0]]["fams"]:
            sib = [k for k in _BANK["fam"].get(f, []) if k in live and k not in h]
            if sib:
                k = random.choice(sib)
                return dict(_public(live[k]), why_here="same point", focus=f)
    due = [(now - s["last"] - INTERVALS[s["box"]], k) for k, s in h.items() if k in live and now >= s["last"] + INTERVALS[s["box"]]]
    # missed ones first (box 0), then the most overdue
    due.sort(key=lambda t: (h[t[1]]["box"] != 0, -t[0]))
    if due and (h[due[0][1]]["box"] == 0 or random.random() < 0.6):
        k = due[0][1]
        return dict(_public(live[k], h.get(k)), why_here="missed before" if h[k]["box"] == 0 else "review")
    new = [k for k in live if k not in h]
    if new:
        def fw(k):
            ws = [fs[f] for f in live[k]["fams"] if f in fs]
            if not ws:
                return 1.0
            worst = max(d["weak"] for d in ws)
            strong = all(d["miss"] < 0.5 and d["right"] >= 3 for d in ws)
            return 0.3 if strong else 1 + 4 * worst
        w = [SEC_WEIGHT.get(live[k].get("sec"), 1) * fw(k) for k in new]
        k = random.choices(new, weights=w)[0]
        return dict(_public(live[k]), why_here="new")
    if due:
        k = due[0][1]
        return dict(_public(live[k], h.get(k)), why_here="review")
    k = min((k for k in live if k in h), key=lambda k: h[k]["last"] + INTERVALS[h[k]["box"]])   # nothing due: the soonest
    return dict(_public(live[k], h.get(k)), why_here="early")


def answer(c, data_dir, qid, choice, ms, sure=2):
    """choice 0 = "I don't know" (a miss); sure 1 = you picked it as a guess (right counts half, comes back tomorrow)."""
    x = bank(data_dir).get(qid)
    if not x:
        return {"error": "unknown question"}
    choice, sure = int(choice), 0 if int(choice) == 0 else (1 if int(sure or 2) == 1 else 2)
    ok = choice == int(x["ans"])
    c.execute("INSERT INTO practice(qid, choice, ok, ms, ts, sure) VALUES(?,?,?,?,?,?)", (qid, choice, int(ok), int(ms or 0), time.time(), sure))
    h = _history(c); s = h.get(qid, {})
    fs, qs = fam_stats(h, bank(data_dir)), bank(data_dir)
    fam = []
    for f in x["fams"]:
        d = fs.get(f, {})
        more = sum(1 for k in _BANK["fam"].get(f, []) if k not in h)
        fam.append({"f": f, "label": fam_label(f), "miss": round(d.get("miss", 0)), "right": round(d.get("right", 0)), "more": more,
                    "weak": round(d.get("weak", 0), 2)})
    return {"ok": ok, "sure": sure, "ans": x["ans"], "why": x.get("why", ""), "box": s.get("box", 0), "next_in": INTERVALS[s.get("box", 0)],
            "seen": s.get("n", 1), "miss": s.get("miss", 0), "fams": fam}


NUM = ["いち", "に", "さん", "よん", "ご", "ろく"]
SPOILS = {"漢字読み", "表記"}     # hearing the sentence gives the answer away: read only after answering


def speech(x, part="q"):
    """What the voice says. part "q": the question and its 4 options; "a": the right answer in the full sentence."""
    import re
    q, opts, ans = x["q"], x["opts"], int(x["ans"])
    plain = lambda t: re.sub(r"[［］]", "", t)
    if part == "a":
        right = opts[ans - 1]
        if x.get("sec") == "用法":
            return f"正解は{NUM[ans - 1]}ばん。{right}"
        if "（　）" in q or "（ ）" in q:
            return f"正解は{NUM[ans - 1]}ばん。" + re.sub(r"（\s*）", right, plain(q))
        if x.get("sec") == "漢字読み":
            return f"正解は{NUM[ans - 1]}ばん。" + re.sub(r"［.+?］", right, q)
        return f"正解は{NUM[ans - 1]}ばん。{right}。" + plain(q)
    if x.get("sec") == "正誤":
        return re.sub(r"[［］]", "", q) + "。　この使い方は、正しいですか。"
    if x.get("sec") == "用法":
        head = f"「{q}」の使い方が正しいのはどれですか。"
    else:
        head = re.sub(r"[＿_]+|★", "、なになに、", re.sub(r"（\s*）", "なになに", re.sub(r"［(.+?)］", r"\1", q))).rstrip("。") + "。"
        if x.get("sec") == "並べ替え":
            head += "ほしのところに入るのはどれですか。"
        if x.get("sec") == "言い換え類義":
            head += "意味が一番近いのはどれですか。"
    return head + "".join(f"　{NUM[i]}。{o}。" for i, o in enumerate(opts[:6]))


def flag(c, qid, note=""):
    if note is None:
        c.execute("DELETE FROM practice_flag WHERE qid=?", (qid,))
    else:
        c.execute("INSERT OR REPLACE INTO practice_flag(qid, note, ts) VALUES(?,?,?)", (qid, note, time.time()))
    return {"ok": True}


def stats(c, data_dir):
    qs, h = bank(data_dir), _history(c)
    flags = {r[0] for r in c.execute("SELECT qid FROM practice_flag")}
    day0 = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))
    today = c.execute("SELECT COUNT(*), COALESCE(SUM(ok AND COALESCE(sure, 2) = 2),0), COALESCE(SUM(ok AND sure = 1),0) FROM practice WHERE ts>=?",
                      (day0,)).fetchone()      # right when sure; right by guessing is counted apart
    secs = {}
    for k, x in qs.items():
        key = (x.get("lv", ""), x.get("sec", ""))
        s = secs.setdefault(key, {"lv": key[0], "sec": key[1], "total": 0, "seen": 0, "first_right": 0, "easy": 0, "trouble": 0})
        s["total"] += 1
        if k in h:
            hs = h[k]; s["seen"] += 1; s["first_right"] += hs["first"]; s["easy"] += hs["box"] >= EASY_BOX
            s["trouble"] += hs["miss"] > 0 and hs["box"] < 2
    order = {n: i for i, n in enumerate(SEC_ORDER)}
    secs = sorted(secs.values(), key=lambda s: (s["lv"], order.get(s["sec"], 99)))
    trouble = sorted((k for k, s in h.items() if (s["miss"] or s["guess"]) and k in qs),
                     key=lambda k: (-(h[k]["miss"] + h[k]["guess"] / 2 - h[k]["right"] / 2), -h[k]["last"]))[:30]
    fs = fam_stats(h, qs)
    weak = sorted((f for f, d in fs.items() if d["miss"] >= 0.5), key=lambda f: (-fs[f]["weak"], -fs[f]["miss"]))[:25]
    weakpts = [{"f": f, "label": fam_label(f), "miss": round(fs[f]["miss"]), "right": round(fs[f]["right"]),
                "more": sum(1 for k in _BANK["fam"].get(f, []) if k not in h), "total": len(_BANK["fam"].get(f, []))} for f in weak]
    return {"today": {"n": today[0], "right": today[1], "guessed": today[2]}, "sections": secs, "total": len(qs), "flagged": len(flags), "weak": weakpts,
            "trouble": [dict(_public(qs[k], h[k]), ans=qs[k]["ans"], why=qs[k].get("why", ""), box=h[k]["box"]) for k in trouble],
            "due": sum(1 for k, s in h.items() if k in qs and time.time() >= s["last"] + INTERVALS[s["box"]])}
