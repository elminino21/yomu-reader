"""End-to-end check of the 🎧 audiobook library against a RUNNING TEST server (never the live one).

Make a small fixture library (a series folder with two volumes, a Readings sub-folder, a cover and other files) and a
test Trash folder, add the fixture folder to "audiobook_dirs" in the test config, then run a test server on a copy of
the database, e.g.:
    sqlite3 reader.db ".backup /tmp/t/data/reader.db"
    YOMU_CONFIG=/tmp/t/config.json YOMU_DATA=/tmp/t/data READER_DB=/tmp/t/data/reader.db READER_PORT=8818 \\
      YOMU_TEST_REMOTE_HEADER=1 YOMU_NO_ANKI_SYNC=1 YOMU_TRASH_DIR=/tmp/t/trash .venv/bin/python server.py
then:
    python3 tests/test_audiobooks.py --port 8818 --series "Test Series" --trash /tmp/t/trash

Checks: scan + ordering (volumes, sections, natural order), Range streaming, places (newest wins), speed / language /
keep, bookmarks, the offline bundle (prepare → manifest → files), phone sync (state + replayed offline places, laptop
wins) and Delete (dry-run plan, then nothing left: files in the Trash, rows, bundle, place, bookmarks, cover).
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

ap = argparse.ArgumentParser()
ap.add_argument("--port", type=int, default=8818)
ap.add_argument("--series", default="Test Series")
ap.add_argument("--trash", required=True)
a = ap.parse_args()
BASE = f"http://127.0.0.1:{a.port}"
PHONE_IP = "100.101.102.104"
TOKEN = None
fails = 0


def req(method, path, body=None, phone=False, raw=False, headers=None):
    h = {"Content-Type": "application/json", **(headers or {})}
    if phone:
        h["X-Test-Remote"] = PHONE_IP
        if TOKEN:
            h["Authorization"] = "Bearer " + TOKEN
    data = None if body is None else json.dumps(body).encode()
    r = urllib.request.Request(BASE + path, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(r, timeout=600) as resp:
            b = resp.read()
            return (resp.status, b, dict(resp.headers)) if raw else (resp.status, json.loads(b or b"{}"))
    except urllib.error.HTTPError as e:
        b = e.read()
        return (e.code, b, dict(e.headers)) if raw else (e.code, json.loads(b or b"{}"))


def check(name, ok, extra=""):
    global fails
    print(("PASS " if ok else "FAIL ") + name + (f"  ({extra})" if extra and not ok else ""))
    fails += not ok


def wait_job(jid, limit=600):
    t0 = time.time()
    while time.time() - t0 < limit:
        _, j = req("GET", f"/api/jobs/{jid}")
        if j.get("state") in ("ready", "failed", "cancelled"):
            return j
        time.sleep(0.5)
    return j


# --- scan
req("POST", "/api/audiobooks/scan", {})
for _ in range(120):
    _, lib = req("GET", "/api/audiobooks")
    vols = [x for x in lib["items"] if x["series"] == a.series]
    if len(vols) >= 2 and not lib["scanning"]:
        break
    time.sleep(1)
check("series found with 2 volumes in order", [v["vol"] for v in vols] == [1.0, 2.0], vols)
v1, v2 = vols[0], vols[1]
check("no word / known-% fields on audiobooks", not any(k in v1 for k in ("known_pct", "sentences", "chars")))
_, d1 = req("GET", f"/api/audiobooks/{v1['id']}")
titles = [(p["title"], p["section"]) for p in d1["part_list"]]
check("parts in order, Readings after the main files", titles == [("Alpha", ""), ("Beta", ""), ("Reading 1", "Readings")], titles)
check("durations from ffprobe", all(7 < p["dur"] < 9 for p in d1["part_list"]), [p["dur"] for p in d1["part_list"]])
check("next volume linked", d1["next"] == v2["id"] and d1["prev"] is None)
check("cover from the folder", d1["cover"] is True)

# --- streaming
st, body, hd = req("GET", f"/api/audiobooks/{v1['id']}/audio/0", raw=True, headers={"Range": "bytes=10-109"})
check("Range → 206 with 100 bytes", st == 206 and len(body) == 100 and hd.get("Content-Type") == "audio/mpeg", (st, len(body), hd))
st, body, hd = req("GET", f"/api/audiobooks/{v1['id']}/cover", raw=True)
check("cover image", st == 200 and hd.get("Content-Type", "").startswith("image/"))

# --- places, settings, bookmarks
now = time.time()
_, r = req("POST", f"/api/audiobooks/{v1['id']}/position", {"part": 1, "t": 3.5})
check("place saved", r.get("result") == "applied")
_, r = req("POST", f"/api/audiobooks/{v1['id']}/position", {"part": 0, "t": 1, "ts": now - 3600})
check("older place doesn't overwrite a newer one", r.get("result") == "stale")
_, d = req("GET", f"/api/audiobooks/{v1['id']}")
check("place + progress", d["position"]["part"] == 1 and abs(d["position"]["t"] - 3.5) < 0.01 and 0.4 < d["progress"] < 0.6, d["position"])
_, d = req("POST", f"/api/audiobooks/{v1['id']}/settings", {"rate": 1.4, "lang": "fr", "kept": True})
check("speed / language / keep", d["rate"] == 1.4 and d["lang"] == "fr" and d["kept"] is True)
st, _ = req("POST", f"/api/audiobooks/{v1['id']}/settings", {"lang": "xx"})
check("unknown language refused", st == 400)
_, r = req("POST", f"/api/audiobooks/{v1['id']}/marks", {"part": 0, "t": 2.0, "note": "good bit"})
check("bookmark added", len(r["marks"]) == 1 and r["marks"][0]["note"] == "good bit")
mid = r["marks"][0]["id"]
_, r = req("POST", f"/api/audiobooks/{v1['id']}/marks", {"part": 1, "t": 1.0})
check("second bookmark", len(r["marks"]) == 2)
_, r = req("POST", f"/api/audiobooks/{v1['id']}/marks", {"delete": mid})
check("bookmark deleted", len(r["marks"]) == 1)

# --- pair a pretend phone
_, r = req("POST", "/api/pair/start", {"name": "ab-test", "kind": "android"}, phone=True)
req("POST", "/api/pair/approve", {"pair_id": r["pair_id"]})
_, r = req("GET", f"/api/pair/status?pair_id={r['pair_id']}", phone=True)
TOKEN = r["token"]
check("phone paired", bool(TOKEN))
TOKEN, tok = None, TOKEN
st, _ = req("GET", f"/api/audiobooks/{v1['id']}/audio/0", phone=True)
check("audio refused without a token", st == 401)
TOKEN = tok

# --- offline bundle
tid = f"ab{v1['id']}"
_, e = req("GET", f"/api/offline/estimate?tid={tid}", phone=True)
check("estimate", e.get("bytes", 0) > 0 and e["ready"] is False, e)
_, r = req("POST", "/api/offline/prepare", {"tid": tid, "audio": True}, phone=True)
j = wait_job(r["job"]["id"])
check("bundle built", j["state"] == "ready", j.get("error"))
_, man = req("GET", f"/api/offline/book_{tid}/manifest.json", phone=True)
rt = man.get("routes", {})
check("manifest routes: detail, audio parts, cover", f"/api/audiobooks/{v1['id']}" in rt and all(f"/api/audiobooks/{v1['id']}/audio/{k}" in rt for k in range(3))
      and f"/api/audiobooks/{v1['id']}/cover" in rt, list(rt))
a0 = rt[f"/api/audiobooks/{v1['id']}/audio/0"]
st, body, _ = req("GET", f"/api/offline/book_{tid}/{a0}", phone=True, raw=True, headers={"Range": "bytes=0-9"})
check("bundle file with Range", st == 206 and len(body) == 10)
_, lst = req("GET", "/api/offline/list", phone=True)
check("bundle listed", any(x["tid"] == tid and x["state"] == "ready" for x in lst["bundles"]))

# --- sync: state + replayed offline places (newest wins → laptop wins when it moved later)
_, s = req("GET", f"/api/sync/state?abs={tid}", phone=True)
ab = next((x for x in s.get("audiobooks", []) if x["tid"] == tid), None)
check("audiobook in sync state with place + bundle", ab and ab["position"]["part"] == 1 and ab["bundle"]["version"] == man["version"], ab)
t_old, t_new = time.time() - 600, time.time() + 1
_, r = req("POST", "/api/offline/sync", {"events": [{"type": "ab_position", "tid": tid, "part": 0, "t": 6.0, "ts": t_old}]}, phone=True)
check("older offline place skipped (Mac moved later)", r["skipped"] == 1 and r["positions"][tid]["part"] == 1, r)
_, r = req("POST", "/api/offline/sync", {"events": [{"type": "ab_position", "tid": tid, "part": 2, "t": 4.0, "ts": t_new}]}, phone=True)
check("newer offline place applied", r["applied"] == 1 and r["positions"][tid]["part"] == 2, r)
_, r = req("POST", "/api/offline/sync", {"events": [{"type": "ab_position", "tid": tid, "part": 2, "t": 4.0, "ts": t_new}]}, phone=True)
check("same event again is a no-op", r["applied"] == 0 and r["skipped"] == 1)
_, s = req("GET", f"/api/sync/state?abs={tid}", phone=True)
ab = next(x for x in s["audiobooks"] if x["tid"] == tid)
check("place now the phone's", ab["position"]["part"] == 2 and ab["position"]["device"] not in (None, "mac"), ab["position"])

# --- finished + not kept → the phone is told to drop its copy (after audiobook_finished_keep_days)
req("POST", f"/api/audiobooks/{v1['id']}/settings", {"kept": False, "finished": True})
_, s = req("GET", f"/api/sync/state?abs={tid}", phone=True)
ab = next(x for x in s["audiobooks"] if x["tid"] == tid)
check("finished: flagged, kept off", ab["finished"] and ab["kept"] is False)

# --- delete: plan, then nothing left behind
st, plan = req("POST", "/api/audiobooks/delete", {"series": a.series, "dry": True}, phone=True)
check("plan lists the series folder", st == 200 and len(plan["files"]) == 1 and plan["files"][0]["folder"] and plan["files"][0]["path"].endswith(a.series + "/"), plan.get("files"))
check("plan counts", plan["bookmarks"] == 1 and plan["positions"] == 1 and plan["offline_bundles"] == 1 and plan["covers"] >= 1, plan)
check("plan has both volumes", sorted(plan["ids"]) == sorted([v1["id"], v2["id"]]))
before = set(os.listdir(a.trash))
st, r = req("POST", "/api/audiobooks/delete", {"series": a.series, "dry": False}, phone=True)
check("deleted", st == 200 and r["deleted"] == 2, r)
new = set(os.listdir(a.trash)) - before
check("series folder is in the Trash with everything in it", any(n.startswith(a.series) for n in new)
      and {"booklet.pdf", "cover.jpg", "position.sabp.dat"} <= set(os.listdir(os.path.join(a.trash, next(n for n in new if n.startswith(a.series)), "1 - First"))), new)
_, lib = req("GET", "/api/audiobooks")
check("gone from the library", not any(x["series"] == a.series for x in lib["items"]))
st, _ = req("GET", f"/api/audiobooks/{v1['id']}")
check("detail 404", st == 404)
st, _ = req("GET", f"/api/offline/book_{tid}/manifest.json", phone=True)
check("bundle removed", st == 404)
_, s = req("GET", f"/api/sync/state?abs={tid}", phone=True)
ab = next(x for x in s["audiobooks"] if x["tid"] == tid)
check("phone told to drop its copy", ab.get("missing") and ab.get("remove_local"), ab)
st, _ = req("GET", f"/api/audiobooks/{v1['id']}/cover")
check("cover gone", st == 404)

print(f"\n{'ALL PASSED' if not fails else str(fails) + ' FAILED'}")
sys.exit(1 if fails else 0)
