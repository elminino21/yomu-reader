"""文 Grammar accuracy audit: recall on each point's own examples, precision judged by Claude on library sentences.

Run it on a TEST copy of the data (never the live folder), e.g.
    tests/grammar_audit.py --data /tmp/t/data --config /tmp/t/config.json --out /tmp/t/audit_after.json --judge
    tests/grammar_audit.py --repo ~/Code/yomu-reader ... --out audit_before.json --judge      # the old matcher

- recall: share of the point's examples it finds (deck notes via AnkiConnect, read-only; Hanabira examples for extras)
- precision: up to --per-point library sentences it matches (from a fixed sample of every book, saved as
  <data>/grammar_audit/sample.json so before/after see the same sentences), judged yes/no by Claude through the
  server's claude_json() helper, ~20 per call. Verdicts are cached in <data>/grammar_audit/verdicts.json.
"""
import argparse
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("--repo", default=str(Path(__file__).resolve().parent.parent), help="which server.py to audit")
ap.add_argument("--data", required=True, help="test data dir (YOMU_DATA)")
ap.add_argument("--config", help="test config.json (YOMU_CONFIG)")
ap.add_argument("--db", help="reader.db (default <data>/reader.db)")
ap.add_argument("--out", required=True)
ap.add_argument("--levels", default="N1,N2")
ap.add_argument("--per-book", type=int, default=40, help="sentences sampled per book")
ap.add_argument("--per-point", type=int, default=12)
ap.add_argument("--judge", action="store_true", help="ask Claude about sentences not judged yet")
ap.add_argument("--threads", type=int, default=4)
ap.add_argument("--points", help="only these points (comma separated)")
a = ap.parse_args()

os.environ["YOMU_DATA"] = a.data
os.environ["READER_DB"] = a.db or str(Path(a.data) / "reader.db")
if a.config:
    os.environ["YOMU_CONFIG"] = a.config
sys.path.insert(0, a.repo)
import server as S  # noqa: E402

S.IX.load()
S.grammar_search_index()
LEVELS = set(a.levels.split(","))
AUD = Path(a.data) / "grammar_audit"
AUD.mkdir(exist_ok=True)
HAS_LOW = "include_low" in S.match_grammar.__code__.co_varnames


def match(text):
    return S.match_grammar(text, include_low=True) if HAS_LOW else S.match_grammar(text)


# ---- examples (deck notes, cached) ----
exf = AUD / "deck_examples.json"
if exf.exists():
    EX = json.loads(exf.read_text(encoding="utf-8"))
else:
    nids = sorted({n for e in S.IX.points.values() for n in e["notes"]})
    info = {n["noteId"]: n for n in S.notes_info(nids)}
    EX = {}
    for p, e in S.IX.points.items():
        out = []
        for nid in e["notes"]:
            n = info.get(nid)
            if n:
                v = S.note_view({k: x["value"] for k, x in n["fields"].items()})
                jp, _ = S.highlighted(v["jp_html"])
                if jp:
                    out.append(jp)
        EX[p] = out
    exf.write_text(json.dumps(EX, ensure_ascii=False), encoding="utf-8")
for p, e in S.IX.points.items():
    if e.get("extra"):
        EX[p] = [x["jp"] for x in S.EXTRA.get(p, {}).get("examples", [])]

# ---- the library sample (fixed) ----
smf = AUD / "sample.json"
if smf.exists():
    SAMPLE = json.loads(smf.read_text(encoding="utf-8"))
else:
    SAMPLE = []
    with S.db() as c:
        books = c.execute("SELECT id, title FROM texts WHERE removed IS NULL AND kind IN ('book','manga') ORDER BY id").fetchall()
        for t in books:
            sents = [(ch, i, x) for ch, b in c.execute("SELECT idx, body FROM chapters WHERE text_id=? ORDER BY idx", (t[0],))
                     for i, (_p, x) in enumerate(S.split_sentences(b or "")) if 6 <= len(x) <= 120]
            step = max(1, len(sents) // a.per_book)
            SAMPLE += [[t[0], ch, i, x] for ch, i, x in sents[::step][:a.per_book]]
    smf.write_text(json.dumps(SAMPLE, ensure_ascii=False), encoding="utf-8")

points = [p for p, e in S.IX.points.items() if e["level"] in LEVELS]
if a.points:
    points = [p for p in a.points.split(",") if p in S.IX.points]
pset = set(points)
t0 = time.time()

# ---- recall ----
rec, cache = {}, {}
for p in points:
    exs = EX.get(p) or []
    hit = 0
    for x in exs:
        if x not in cache:
            cache[x] = {m["point"] for m in match(x)}
        hit += p in cache[x]
    rec[p] = (hit, len(exs))

# ---- library matches: up to per_point sentences, one per book first ----
found = {p: [] for p in points}
books_of = {p: set() for p in points}
for tid, ch, i, x in SAMPLE:
    for m in match(x):
        p = m["point"]
        if p not in pset:
            continue
        found_p = found[p]
        if len(found_p) < a.per_point * 3:
            found_p.append({"tid": tid, "ch": ch, "idx": i, "jp": x, "spans": m["spans"]})
        books_of[p].add(tid)
pick = {}
for p, xs in found.items():
    seen, first, rest = set(), [], []
    for x in xs:
        (rest if x["tid"] in seen else first).append(x)
        seen.add(x["tid"])
    pick[p] = (first + rest)[:a.per_point]


def marked(x):
    out, pos = "", 0
    for b, e in sorted(x["spans"]):
        out += x["jp"][pos:b] + "【" + x["jp"][b:e] + "】"
        pos = e
    return out + x["jp"][pos:]


def key(p, x):
    return f"{p}\t{marked(x)}"


vf = AUD / "verdicts.json"
V = json.loads(vf.read_text(encoding="utf-8")) if vf.exists() else {}
VLOCK = threading.Lock()


def judge(batch):
    items = [{"i": n + 1, "point": p, "meaning": (S.IX.points[p].get("meaning") or "")[:120], "sentence": marked(x)}
             for n, (p, x) in enumerate(batch)]
    prompt = ("You check a Japanese grammar highlighter. For each item, decide whether the part in 【】 brackets of the "
              "sentence really is the named JLPT grammar point, used with the given meaning (not a look-alike: same "
              "kana but a different word or grammar). Judge only that bracketed occurrence.\n"
              "Answer with JSON only: a list of {\"i\": number, \"ok\": true|false}.\n\n"
              + json.dumps(items, ensure_ascii=False, indent=0))
    for attempt in range(3):
        try:
            res = S.claude_json(prompt, timeout=300)
            got = {int(r["i"]): bool(r["ok"]) for r in res if isinstance(r, dict) and "i" in r}
            with VLOCK:
                for n, (p, x) in enumerate(batch):
                    if n + 1 in got:
                        V[key(p, x)] = got[n + 1]
                vf.write_text(json.dumps(V, ensure_ascii=False), encoding="utf-8")
            return
        except Exception as ex:  # noqa: BLE001
            print("judge failed:", ex, file=sys.stderr)
            time.sleep(5)


if a.judge:
    todo = [(p, x) for p in points for x in pick[p] if key(p, x) not in V]
    print(f"judging {len(todo)} sentences in {len(todo) // 20 + 1} calls…", file=sys.stderr)
    batches = [todo[k:k + 20] for k in range(0, len(todo), 20)]
    with ThreadPoolExecutor(a.threads) as pool:
        list(pool.map(judge, batches))

out = {}
for p in points:
    e = S.IX.points[p]
    js = [V[key(p, x)] for x in pick[p] if key(p, x) in V]
    h, n = rec[p]
    out[p] = {"level": e["level"], "extra": bool(e.get("extra")), "recall": round(h / n, 3) if n else None, "rec_n": n,
              "precision": round(sum(js) / len(js), 3) if js else None, "prec_n": len(js), "lib_books": len(books_of[p]),
              "low": bool(S.grammar_low(p)) if hasattr(S, "grammar_low") else False,
              "wrong": [marked(x) for x in pick[p] if V.get(key(p, x)) is False][:4]}
Path(a.out).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
R = [v for v in out.values() if v["recall"] is not None]
P = [v for v in out.values() if v["precision"] is not None]
print(f"{len(out)} points · mean recall {sum(v['recall'] for v in R) / max(1, len(R)):.3f} ({len(R)} with examples) · "
      f"mean precision {sum(v['precision'] for v in P) / max(1, len(P)):.3f} ({len(P)} with library matches) · "
      f"{time.time() - t0:.0f}s")
