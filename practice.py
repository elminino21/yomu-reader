"""🎯 Practice: one multiple-choice question at a time, here and there.

Questions are JSON files in <data_dir>/practice/*.json (your own workbooks — kept out of the repo). Each file is a list of
{"sec", "round", "n", "q", "opts": [4], "ans": 1-4, "why", "lv", "src"?}. A question's id is "<file stem>:<sec>:<round>:<n>".

Scheduling (Leitner-style, per question):
  missed → back in ~10 minutes, then 1 day, 4 days, 10 days, 30 days; right the first time → straight to 4 days;
  right 4 times in a row (or first time, fast) → "easy", next look in 90 days.
New questions favour the kanji sections (読み / 表記) while kanji are the focus. Practice never counts toward the reading goal.
"""
import json, random, time
from pathlib import Path

INTERVALS = [600, 86400, 4 * 86400, 10 * 86400, 30 * 86400, 90 * 86400]   # by box (streak of right answers)
EASY_BOX = 5
SEC_WEIGHT = {"漢字読み": 3, "表記": 3}                                       # kanji first
SEC_ORDER = ["漢字読み", "表記", "語形成", "文脈規定", "言い換え類義", "用法", "正誤", "文法形式", "並べ替え", "文章の文法"]

_BANK = {"sig": None, "qs": {}}


def init(c):
    c.execute("""CREATE TABLE IF NOT EXISTS practice(id INTEGER PRIMARY KEY, qid TEXT, choice INTEGER, ok INTEGER,
                 ms INTEGER, ts REAL)""")
    c.execute("CREATE INDEX IF NOT EXISTS practice_qid ON practice(qid)")
    c.execute("CREATE TABLE IF NOT EXISTS practice_flag(qid TEXT PRIMARY KEY, note TEXT, ts REAL)")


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
        _BANK.update(sig=sig, qs=qs)
    return _BANK["qs"]


def _history(c):
    h = {}
    for qid, ok, ms, ts in c.execute("SELECT qid, ok, ms, ts FROM practice ORDER BY id"):
        s = h.setdefault(qid, {"n": 0, "right": 0, "miss": 0, "box": 0, "last": 0, "first": None})
        s["n"] += 1
        if s["first"] is None:
            s["first"] = bool(ok)
            s["box"] = (EASY_BOX if ms and ms < 8000 else 2) if ok else 0   # right first time: easy if fast, else 4 days
        else:
            s["box"] = min(EASY_BOX, s["box"] + 1) if ok else 0
        s["right" if ok else "miss"] += 1
        s["last"] = ts
    return h


def _public(x, s=None):
    return {"id": x["id"], "sec": x.get("sec"), "round": x.get("round"), "n": x.get("n"), "q": x["q"], "opts": x["opts"],
            "lv": x.get("lv", ""), "src": x.get("src"), "seen": (s or {}).get("n", 0), "miss": (s or {}).get("miss", 0)}


def next_q(c, data_dir, skip=()):
    qs, flags = bank(data_dir), {r[0] for r in c.execute("SELECT qid FROM practice_flag")}
    h, now = _history(c), time.time()
    live = {k: v for k, v in qs.items() if k not in flags and k not in skip}
    if not live:
        return None
    due = [(now - s["last"] - INTERVALS[s["box"]], k) for k, s in h.items() if k in live and now >= s["last"] + INTERVALS[s["box"]]]
    # missed ones first (box 0), then the most overdue
    due.sort(key=lambda t: (h[t[1]]["box"] != 0, -t[0]))
    if due and (h[due[0][1]]["box"] == 0 or random.random() < 0.6):
        k = due[0][1]
        return dict(_public(live[k], h.get(k)), why_here="missed before" if h[k]["box"] == 0 else "review")
    new = [k for k in live if k not in h]
    if new:
        w = [SEC_WEIGHT.get(live[k].get("sec"), 1) for k in new]
        k = random.choices(new, weights=w)[0]
        return dict(_public(live[k]), why_here="new")
    if due:
        k = due[0][1]
        return dict(_public(live[k], h.get(k)), why_here="review")
    k = min((k for k in live if k in h), key=lambda k: h[k]["last"] + INTERVALS[h[k]["box"]])   # nothing due: the soonest
    return dict(_public(live[k], h.get(k)), why_here="early")


def answer(c, data_dir, qid, choice, ms):
    x = bank(data_dir).get(qid)
    if not x:
        return {"error": "unknown question"}
    ok = int(choice) == int(x["ans"])
    c.execute("INSERT INTO practice(qid, choice, ok, ms, ts) VALUES(?,?,?,?,?)", (qid, int(choice), int(ok), int(ms or 0), time.time()))
    s = _history(c).get(qid, {})
    return {"ok": ok, "ans": x["ans"], "why": x.get("why", ""), "box": s.get("box", 0), "next_in": INTERVALS[s.get("box", 0)],
            "seen": s.get("n", 1), "miss": s.get("miss", 0)}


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
    today = c.execute("SELECT COUNT(*), COALESCE(SUM(ok),0) FROM practice WHERE ts>=?", (day0,)).fetchone()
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
    trouble = sorted((k for k, s in h.items() if s["miss"] and k in qs), key=lambda k: (-(h[k]["miss"] - h[k]["right"] / 2), -h[k]["last"]))[:30]
    return {"today": {"n": today[0], "right": today[1]}, "sections": secs, "total": len(qs), "flagged": len(flags),
            "trouble": [dict(_public(qs[k], h[k]), ans=qs[k]["ans"], why=qs[k].get("why", ""), box=h[k]["box"]) for k in trouble],
            "due": sum(1 for k, s in h.items() if k in qs and time.time() >= s["last"] + INTERVALS[s["box"]])}
