"""文 The grammar pack (grammarpack.py).

    python3 tests/test_grammarpack.py                 # unit part only: debounce / skip rules with a fake server module
    python3 tests/test_grammarpack.py --port 8819     # + end-to-end against a RUNNING TEST server (never the live one)

For the end-to-end part run a test server on a copy of the database (see tests/test_sync.py) with the live Anki open
(the build only reads from AnkiConnect). It builds the pack (POST /api/offline/prepare {tid:"grammar", rebuild:true}),
then checks the manifest + sha256 of every file, /api/sync/state's `grammar`, that points.json holds exactly what
/api/grammar/point answers for a sample of deck / extra / reference points, and that search.json covers every point.
"""
import argparse
import hashlib
import json
import random
import sys
import tempfile
import time
import types
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import jobs  # noqa: E402
import grammarpack  # noqa: E402

fails = 0


def check(name, ok, extra=""):
    global fails
    print(("ok   " if ok else "FAIL ") + name + (f"  ({extra})" if extra and not ok else ""))
    fails += 0 if ok else 1


def unit():
    tmp = Path(tempfile.mkdtemp())
    jobs.setup(tmp / "jobs.db")             # the queue only (no worker started: jobs stay queued)
    hb = tmp / "hanabira"
    hb.mkdir()
    (hb / "grammar_N2.json").write_text("[]")
    ix = types.SimpleNamespace(points={"ものの": {"level": "N2", "meaning": "although", "notes": [1, 2]}}, built="t1")
    down = {"anki": False}

    def anki(action, **_):
        if down["anki"]:
            raise OSError("connection refused")
        return 6
    S = types.SimpleNamespace(DATA=tmp, IX=ix, EXTRA_DIR=hb, anki=anki)
    grammarpack.setup(S)
    # Anki closed: the job skips and keeps what was there
    down["anki"] = True
    r = grammarpack.build({})
    check("Anki closed → skipped, nothing built", "skipped" in r and grammarpack.manifest() is None, r)
    down["anki"] = False
    # no pack yet → enqueued right away (urgent or idle queue). Job "created" times are real, so `now` is near them.
    T0 = time.time()
    j = grammarpack.check(now=T0)
    check("missing pack → job", j and j["kind"] == grammarpack.KIND)
    check("one job at a time", grammarpack.check(now=T0 + 1)["id"] == j["id"])
    jobs.cancel(j["id"])
    # a pack built from the current state → not stale
    bd = grammarpack.bdir()
    bd.mkdir(parents=True)

    def write_man(built):
        (bd / "manifest.json").write_text(json.dumps({"built": built, "sigs": grammarpack.sigs(), "version": "v1",
                                                      "files": [], "total_bytes": 0}))
    write_man(T0 - 3600)
    check("fresh pack → nothing to do", grammarpack.staleness()[0] == [] and grammarpack.check(now=T0 + 700) is None)
    # only the Anki index was re-read: wait ANKI_EVERY_H after the last build
    ix.built = "t2"
    check("anki-only → stale reason anki", grammarpack.staleness()[0] == ["anki"])
    check("anki-only within 12 h → wait", grammarpack.check(now=T0 + 700) is None)
    m = json.loads((bd / "manifest.json").read_text())
    m["built"] = T0 - 13 * 3600
    (bd / "manifest.json").write_text(json.dumps(m))
    j2 = grammarpack.check(now=T0 + 700)
    check("anki-only after 12 h → rebuild", j2 is not None)
    jobs.cancel(j2["id"])
    # a new grammar point: debounced (stable for QUIET_S) and at most one job per MIN_GAP_S
    ix.points["とはいえ"] = {"level": "N1", "meaning": "though", "notes": [3]}
    check("new point → wait until it settles", grammarpack.check(now=T0 - 1000) is None)
    check("still settling", grammarpack.check(now=T0 - 1000 + 60) is None)
    j3 = grammarpack.check(now=T0 + 700)
    check("settled → rebuild", j3 is not None and "points" in j3["params"]["why"], j3 and j3["params"])
    jobs.cancel(j3["id"])
    check("min gap between automatic rebuilds", grammarpack.check(now=time.time() + 100) is None)
    (hb / "grammar_N1.json").write_text("[]")
    check("Hanabira files are part of the signature", "hanabira" in grammarpack.staleness()[0])


def e2e(port):
    base = f"http://127.0.0.1:{port}"
    assert port != 8790, "never the live server"

    def get(path, raw=False):
        with urllib.request.urlopen(base + path, timeout=600) as r:
            b = r.read()
        return b if raw else json.loads(b)

    def post(path, body):
        rq = urllib.request.Request(base + path, json.dumps(body).encode(), {"Content-Type": "application/json"})
        with urllib.request.urlopen(rq, timeout=60) as r:
            return json.loads(r.read())

    t0 = time.time()
    j = post("/api/offline/prepare", {"tid": "grammar", "rebuild": True})["job"]
    while j["state"] in ("queued", "processing"):
        time.sleep(3)
        j = get(f"/api/jobs/{j['id']}")
    check("build finished", j["state"] == "ready" and not (j["result"] or {}).get("skipped"), j.get("error") or j.get("result"))
    print(f"     built in {time.time() - t0:.0f} s: {j['result']}")
    man = get("/api/offline/book_grammar/manifest.json")
    for f in man["files"]:
        b = get("/api/offline/book_grammar/" + f["path"], raw=True)
        check(f"sha256 {f['path']} ({len(b) / 1e6:.1f} MB)", hashlib.sha256(b).hexdigest() == f["sha256"] and len(b) == f["bytes"])
    st = get("/api/sync/state")
    check("sync state carries the pack", (st.get("grammar") or {}).get("version") == man["version"], st.get("grammar"))
    search = json.loads(get("/api/offline/book_grammar/search.json", raw=True))
    pts = json.loads(get("/api/offline/book_grammar/points.json", raw=True))
    names = [r["point"] for r in search["points"]]
    check("a card for every searchable point", set(names) == set(pts), len(set(names) ^ set(pts)))
    random.seed(7)
    sample = random.sample([r["point"] for r in search["points"] if not r["ref"] and not r["extra"]], 12) + \
        [r["point"] for r in search["points"] if r["ref"]][:4] + [r["point"] for r in search["points"] if r["extra"]][:4]
    bad = [p for p in sample if get("/api/grammar/point?point=" + urllib.parse.quote(p, safe="-_.!~*'()")) != pts[p]]
    check(f"cards identical to /api/grammar/point ({len(sample)} sampled)", not bad, bad[:3])


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int)
    a = ap.parse_args()
    unit()
    if a.port:
        e2e(a.port)
    print("all ok" if not fails else f"{fails} failed")
    sys.exit(1 if fails else 0)
