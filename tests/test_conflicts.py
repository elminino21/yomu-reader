"""Phone ↔ Mac overwrite checks for offline changes, against a RUNNING TEST server (never the live one).

Same setup as tests/test_sync.py (a test server on a copy of the database, YOMU_TEST_REMOTE_HEADER=1), then:
    python3 tests/test_conflicts.py --port 8817 --tid <a book id>

Cases (an "older" phone event = something done offline before the Mac's change, replayed when the phone reconnects):
  📍 pins     an older phone pin never moves a newer Mac pin back; an older phone "mark read" doesn't remove it;
              a phone pin further ahead still advances it and counts the new sentences once
  ✓ words     the newest mark wins either way (older phone mark loses, newer one wins); a reset works
  🔁 resend   the same events sent twice change nothing the second time
  📖 places   an older phone place doesn't overwrite a newer Mac place in the same chapter
"""
import argparse
import json
import sys
import time
import urllib.request

ap = argparse.ArgumentParser()
ap.add_argument("--port", type=int, default=8817)
ap.add_argument("--tid", type=int, required=True)
a = ap.parse_args()
BASE = f"http://127.0.0.1:{a.port}"
PHONE_IP = "100.101.102.104"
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
        with urllib.request.urlopen(r, timeout=120) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def check(name, ok, extra=""):
    global fails
    print(("PASS " if ok else "FAIL ") + name + (f"  ({extra})" if extra and not ok else ""))
    fails += not ok


# pair a pretend phone
st, r = req("POST", "/api/pair/start", {"name": "conflict-test", "kind": "android"}, phone=True)
pid = r["pair_id"]
req("POST", "/api/pair/approve", {"pair_id": pid})
_, r = req("GET", f"/api/pair/status?pair_id={pid}", phone=True)
TOKEN = r.get("token")
if not TOKEN:
    sys.exit("pairing failed: " + json.dumps(r))


def phone_sync(events):
    return req("POST", "/api/offline/sync", {"events": events}, phone=True)[1]


def text(tid, ch=0):
    return req("GET", f"/api/texts/{tid}?ch={ch}")[1]


tid = a.tid
ch = n = 0
for ch in range(0, 60):                      # the first chapter with 40+ sentences and no pin yet
    tt = text(tid, ch)
    n = len(tt.get("sentences") or [])
    if n >= 40 and tt.get("pin") is None:
        break
else:
    sys.exit("pick a text with a chapter of 40+ sentences")
reads = lambda: req("GET", "/api/stats")[1]["total"]["sentences"]
now = time.time()

# 📍 1. Mac pins at 30 now; the phone had pinned at 20 an hour ago (offline) → the pin stays at 30
req("POST", f"/api/texts/{tid}/readto", {"chapter": ch, "idx": 30})
before = reads()
phone_sync([{"type": "readto", "tid": tid, "ch": ch, "idx": 20, "ts": now - 3600}])
check("older phone pin doesn't move a newer Mac pin back", text(tid, ch).get("pin") == 30, f"pin={text(tid, ch).get('pin')}")
check("…and counts nothing", reads() == before, f"{before} → {reads()}")

# 📍 2. an older phone 'mark read' doesn't remove the newer Mac pin
phone_sync([{"type": "read", "tid": tid, "ch": ch, "idx": [0, 1], "ts": now - 3500}])
check("older phone 'mark read' keeps the newer pin", text(tid, ch).get("pin") == 30, f"pin={text(tid, ch).get('pin')}")

# 📍 3. a phone pin further ahead (older, but read further) advances it and counts 31..35 once
before = reads()
phone_sync([{"type": "readto", "tid": tid, "ch": ch, "idx": 35, "ts": now - 3400}])
check("phone pin further ahead advances the pin", text(tid, ch).get("pin") == 35, f"pin={text(tid, ch).get('pin')}")
check("…counting the 5 new sentences once", reads() - before == 5, f"+{reads() - before}")

# 🔁 4. the same batch again changes nothing
before = reads()
r = phone_sync([{"type": "readto", "tid": tid, "ch": ch, "idx": 35, "ts": now - 3400}])
check("resent events are skipped", r.get("applied") == 0 and reads() == before, json.dumps(r)[:120])

# ✓ 5. words: Mac marks known now; an older phone 'unknown' loses; a newer phone 'unknown' wins; reset works
W = "テスト衝突語"
req("POST", "/api/word", {"word": W, "state": "known"})
r_old = phone_sync([{"type": "word", "word": W, "state": "unknown", "ts": now - 590}])
check("older phone word mark loses to the newer Mac mark", r_old.get("applied") == 0, json.dumps(r_old)[:120])
r_new = phone_sync([{"type": "word", "word": W, "state": "unknown", "ts": time.time() + 1}])
check("newer phone word mark wins", r_new.get("applied") == 1, json.dumps(r_new)[:120])
r_reset = phone_sync([{"type": "word", "word": W, "state": None, "ts": time.time() + 2}])
check("phone reset of a word applies", r_reset.get("applied") == 1, json.dumps(r_reset)[:120])

# 📖 6. places: Mac at sentence 30 now; an older phone place at 10 in the same chapter is stale
req("POST", f"/api/texts/{tid}/position", {"position": 30, "offset": 0, "chapter": ch})
r = phone_sync([{"type": "position", "tid": tid, "ch": ch, "idx": 10, "off": 0, "ts": now - 3000}])
check("older phone place doesn't overwrite the newer Mac place", text(tid, ch).get("position") == 30, f"pos={text(tid, ch).get('position')}")

print(f"\n{'all passed' if not fails else f'{fails} FAILED'}")
sys.exit(1 if fails else 0)
