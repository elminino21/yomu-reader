"""End-to-end check of /api/sync/* and the stale-bundle refresh against a RUNNING TEST server (never the live one).

Run a test server on a copy of the database first, e.g.:
    sqlite3 reader.db ".backup /tmp/t/data/reader.db"
    YOMU_CONFIG=/tmp/t/config.json YOMU_DATA=/tmp/t/data READER_DB=/tmp/t/data/reader.db READER_PORT=8817 \\
      YOMU_TEST_REMOTE_HEADER=1 YOMU_NO_ANKI_SYNC=1 .venv/bin/python server.py
then:
    python3 tests/test_sync.py --port 8817 --tid <a small book id>

It pairs a pretend phone (X-Test-Remote), prepares the book, and checks: state/cursor/ack, activity attribution
(Mac vs phone, offline replay), the conflict signal (others_since), staleness after a read on the Mac and the
automatic offline_refresh job that reuses the old answers.
"""
import argparse
import json
import sys
import time
import urllib.request

ap = argparse.ArgumentParser()
ap.add_argument("--port", type=int, default=8817)
ap.add_argument("--tid", type=int, required=True)
ap.add_argument("--quiet", type=float, default=0, help="seconds to wait for sync.QUIET_S (server default 120)")
a = ap.parse_args()
BASE = f"http://127.0.0.1:{a.port}"
PHONE_IP = "100.101.102.103"
TOKEN = None
fails = 0


def req(method, path, body=None, phone=False):
    h = {"Content-Type": "application/json"}
    if phone:
        h["X-Test-Remote"] = PHONE_IP
        if TOKEN:
            h["Authorization"] = "Bearer " + TOKEN
    data = None if body is None else json.dumps(body).encode()
    r = urllib.request.Request(BASE + path, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(r, timeout=600) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def check(name, ok, extra=""):
    global fails
    print(("PASS " if ok else "FAIL ") + name + (f"  ({extra})" if extra and not ok else ""))
    fails += not ok


def wait_job(jid, limit=900):
    t0 = time.time()
    while time.time() - t0 < limit:
        _, j = req("GET", f"/api/jobs/{jid}")
        if j.get("state") in ("ready", "failed", "cancelled"):
            return j
        time.sleep(1)
    return j


# --- pair a pretend phone
st, r = req("POST", "/api/pair/start", {"name": "sync-test", "kind": "android"}, phone=True)
pid = r["pair_id"]
req("POST", "/api/pair/approve", {"pair_id": pid})
_, r = req("GET", f"/api/pair/status?pair_id={pid}", phone=True)
TOKEN, DEV = r["token"], r["device_id"]
check("paired", bool(TOKEN))
st, _ = req("GET", "/api/sync/state", phone=True)
check("state needs no special auth beyond the token", st == 200)
TOKEN, tok = None, TOKEN
st, _ = req("GET", "/api/sync/state", phone=True)
check("state refused without a token", st == 401)
TOKEN = tok

tid = a.tid
# --- bundle
_, r = req("POST", "/api/offline/prepare", {"tid": tid, "audio": False}, phone=True)
fresh = r["job"]["state"] != "ready"          # a bundle left over from an earlier run may already be stale
j = wait_job(r["job"]["id"])
check("bundle built", j["state"] == "ready", j.get("error"))
_, man = req("GET", f"/api/offline/book_{tid}/manifest.json", phone=True)
check("manifest has version + sigs", bool(man.get("version")) and set(man.get("sigs", {})) == {"content", "state", "anki", "ui"})

# --- first state: no cursor yet
_, s1 = req("GET", f"/api/sync/state?tids={tid}", phone=True)
b = next(x for x in s1["books"] if x["tid"] == tid)
check("book in state", b["bundle"] and b["bundle"]["version"] == man["version"], b)
if fresh:
    check("fresh bundle is not stale", b["bundle"]["stale"] is False, b["bundle"])
cur = s1["cursor"]
st, r = req("POST", "/api/sync/ack", {"cursor": cur}, phone=True)
check("ack", st == 200 and r["cursor"] == cur)

# --- phone reads online (proxy) → its own activity, not "others"
ch = b["position"]["ch"]
req("POST", f"/api/texts/{tid}/position", {"position": b["position"]["idx"] + 3, "offset": 0, "chapter": ch}, phone=True)
_, s2 = req("GET", f"/api/sync/state?tids={tid}", phone=True)
b2 = next(x for x in s2["books"] if x["tid"] == tid)
check("phone's own reading isn't a laptop read", b2["others_since"] is False and b2["mine_ts"], b2)
check("server keeps the cursor (since defaults to the ack)", abs(s2["since"] - cur) < 1e-6, s2["since"])

# --- Mac opens the book without moving: no activity
req("POST", f"/api/texts/{tid}/position", {"position": b["position"]["idx"] + 3, "offset": 0, "chapter": ch})
_, s3 = req("GET", f"/api/sync/state?tids={tid}", phone=True)
check("opening on the Mac without moving isn't reading", next(x for x in s3["books"] if x["tid"] == tid)["others_since"] is False)

# --- Mac reads → others_since
req("POST", f"/api/texts/{tid}/position", {"position": b["position"]["idx"] + 9, "offset": 0, "chapter": ch})
_, s4 = req("GET", f"/api/sync/state?tids={tid}", phone=True)
b4 = next(x for x in s4["books"] if x["tid"] == tid)
check("Mac reading shows as others_since", b4["others_since"] is True and b4["position"]["idx"] == b["position"]["idx"] + 9, b4)
st, r = req("GET", f"/api/sync/state?tids={tid}&since={time.time() + 1}", phone=True)
check("explicit since after the read: no conflict signal", next(x for x in r["books"] if x["tid"] == tid)["others_since"] is False)

# --- offline replay is attributed to the phone
ts = time.time()
_, r = req("POST", "/api/offline/sync", {"events": [{"type": "readto", "tid": tid, "ch": ch, "idx": 1, "ts": ts}]}, phone=True)
check("offline readto applied", r["applied"] == 1, r)
_, s5 = req("GET", f"/api/sync/state?tids={tid}", phone=True)
b5 = next(x for x in s5["books"] if x["tid"] == tid)
check("replayed event counted as the phone's", abs((b5["mine_ts"] or 0) - ts) < 1e-3, b5)
check("read marks make the bundle stale", b5["bundle"]["stale"] and "state" in b5["bundle"]["reasons"], b5["bundle"])
check("no refresh while the book is being read (quiet period)", "job" not in b5["bundle"] or a.quiet, b5["bundle"])

if a.quiet:
    time.sleep(a.quiet)
    _, s6 = req("GET", f"/api/sync/state?tids={tid}", phone=True)
    b6 = next(x for x in s6["books"] if x["tid"] == tid)
    _, js = req("GET", "/api/jobs?kind=offline_refresh")
    job = b6["bundle"].get("job") or next((j for j in js if (j.get("params") or {}).get("tid") == tid), None)
    check("refresh job queued after the quiet period (by the state call or the background loop)",
          bool(job) and job["kind"] == "offline_refresh", b6["bundle"])
    if job:
        j = wait_job(job["id"])
        check("refresh finished", j["state"] == "ready", j.get("error"))
        check("refresh reused the old answers", j["result"] and j["result"].get("reused"), j.get("result"))
        _, man2 = req("GET", f"/api/offline/book_{tid}/manifest.json", phone=True)
        changed = {x["path"] for x in man2["files"]} ^ {x["path"] for x in man["files"]} | \
            {x["path"] for x in man2["files"] if {"path": x["path"], "sha256": x["sha256"]} not in
             [{"path": y["path"], "sha256": y["sha256"]} for y in man["files"]]}
        print("     changed files:", sorted(changed))
        check("new version, only some files changed", man2["version"] != man["version"] and 0 < len(changed) < len(man["files"]))
        _, s7 = req("GET", f"/api/sync/state?tids={tid}", phone=True)
        b7 = next(x for x in s7["books"] if x["tid"] == tid)
        check("not stale after refresh", b7["bundle"]["stale"] is False, b7["bundle"])
        _, s8 = req("GET", f"/api/sync/state?tids={tid}", phone=True)
        check("debounced: no second refresh right away", "job" not in next(x for x in s8["books"] if x["tid"] == tid)["bundle"])

st, _ = req("POST", "/api/sync/ack", {"cursor": time.time() + 3600}, phone=True)
check("cursor from the future refused", st == 400)
print("\nOK" if not fails else f"\n{fails} FAILED")
sys.exit(1 if fails else 0)
