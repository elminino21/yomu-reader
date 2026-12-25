"""A small persistent job queue for slow work (video encode, OCR, preparing a book for offline reading).

    import jobs
    def build(params, report):
        for i, part in enumerate(parts):
            ...
            report((i + 1) / len(parts), f"part {i + 1}/{len(parts)}")   # may raise jobs.Cancelled
        return {"bytes": total}                                          # stored as the job's result
    jobs.register("offline_book", build)                                 # resource "heavy" by default

    jobs.enqueue("offline_book", {"tid": 12, "audio": True}, key="12:audio", device_id=...)

One worker thread per resource class; "heavy" runs ONE job at a time. Enqueueing the same (kind, key) while a
job is queued, processing or ready returns that job instead of adding another (force=True skips the ready one).
Jobs live in the jobs table, so they survive restarts: anything left "processing" goes back to "queued".
Jobs of a kind nobody has registered yet just wait in the queue.
"""
import json
import os
import sqlite3
import threading
import time
import traceback

STATES = ("queued", "processing", "ready", "failed", "cancelled")
KEEP_DAYS = 30                  # finished jobs older than this are pruned at start

_db_path = None
_registry = {}                  # kind -> (fn, resource)
_workers = {}                   # resource -> Thread
_cancel = set()                 # ids asked to stop while processing
_cond = threading.Condition()
_started = False


class Cancelled(Exception):
    """Raised inside a job's report() once someone presses Cancel."""


def _con():
    c = sqlite3.connect(str(_db_path), timeout=10)
    c.row_factory = sqlite3.Row
    return c


def setup(db_path):
    global _db_path
    _db_path = db_path
    with _con() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY, kind TEXT, key TEXT, params TEXT, state TEXT,
            progress REAL DEFAULT 0, eta_s REAL, msg TEXT, result TEXT, error TEXT, created REAL, started REAL,
            finished REAL, device_id TEXT, resource TEXT DEFAULT 'heavy');
        CREATE INDEX IF NOT EXISTS jobs_kind_key ON jobs(kind, key);
        CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state);
        """)
        c.execute("UPDATE jobs SET state='queued', started=NULL, eta_s=NULL, msg='restarted' WHERE state='processing'")
        c.execute("DELETE FROM jobs WHERE state IN ('failed','cancelled') AND finished<?", (time.time() - KEEP_DAYS * 86400,))
    for kind, (_, res) in _registry.items():
        _set_resource(kind, res)
    if os.environ.get("YOMU_TEST_JOBS"):        # tests only: a fake heavy job that just sleeps
        register("test_sleep", _test_sleep)


def _test_sleep(params, report):
    steps = int(params.get("steps", 5))
    for i in range(steps):
        time.sleep(float(params.get("step_s", 0.5)))
        report((i + 1) / steps, f"step {i + 1}/{steps}")
    if params.get("fail"):
        raise RuntimeError("asked to fail")
    return {"slept": steps}


def register(kind, fn, resource="heavy"):
    """fn(params: dict, report) -> JSON-able result. report(progress 0..1, msg=None, eta_s=None)."""
    _registry[kind] = (fn, resource)
    if _db_path:                                # may be called at import time, before setup()
        _set_resource(kind, resource)
    if _started:
        _ensure_worker(resource)
    _wake()


def _set_resource(kind, resource):
    with _con() as c:
        c.execute("UPDATE jobs SET resource=? WHERE kind=? AND state='queued'", (resource, kind))


def kinds():
    return sorted(_registry)


def _row(r):
    if not r:
        return None
    d = dict(r)
    for k in ("params", "result"):
        try:
            d[k] = json.loads(d[k]) if d[k] else None
        except ValueError:
            pass
    if d["state"] == "queued":
        d["position"] = _position(d)
    return d


def _position(d):
    with _con() as c:
        return c.execute("SELECT COUNT(*) FROM jobs WHERE state='queued' AND resource=? AND id<?",
                         (d.get("resource") or "heavy", d["id"])).fetchone()[0] + 1


def get(job_id):
    with _con() as c:
        return _row(c.execute("SELECT * FROM jobs WHERE id=?", (int(job_id),)).fetchone())


def list_jobs(device=None, kind=None, state=None, limit=100):
    sql, args = "SELECT * FROM jobs WHERE 1=1", []
    for col, v in (("device_id", device), ("kind", kind), ("state", state)):
        if v:
            sql += f" AND {col}=?"; args.append(v)
    sql += " ORDER BY id DESC LIMIT ?"; args.append(int(limit))
    with _con() as c:
        return [_row(r) for r in c.execute(sql, args)]


def enqueue(kind, params=None, key=None, device_id=None, force=False):
    if kind not in _registry:
        raise KeyError(f"unknown job kind: {kind}")
    params = params or {}
    key = str(key) if key is not None else json.dumps(params, sort_keys=True, ensure_ascii=False)
    live = ("queued", "processing") if force else ("queued", "processing", "ready")
    with _cond:                                 # dedupe check and insert as one step
        with _con() as c:
            r = c.execute(f"SELECT * FROM jobs WHERE kind=? AND key=? AND state IN ({','.join('?' * len(live))}) "
                          "ORDER BY id DESC LIMIT 1", (kind, key, *live)).fetchone()
            if r:
                return _row(r)
            jid = c.execute("INSERT INTO jobs(kind, key, params, state, progress, created, device_id, resource, msg) "
                            "VALUES(?,?,?,?,?,?,?,?,?)",
                            (kind, key, json.dumps(params, ensure_ascii=False), "queued", 0, time.time(), device_id,
                             _registry[kind][1], "waiting")).lastrowid
        _cond.notify_all()
    return get(jid)


def cancel(job_id):
    job_id = int(job_id)
    with _con() as c:
        r = c.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not r:
            raise LookupError("no such job")
        if r["state"] == "queued":
            c.execute("UPDATE jobs SET state='cancelled', finished=?, msg='cancelled' WHERE id=?", (time.time(), job_id))
        elif r["state"] == "processing":
            _cancel.add(job_id)                 # the job stops at its next report()
            c.execute("UPDATE jobs SET msg='cancelling…' WHERE id=?", (job_id,))
    return get(job_id)


def retry(job_id):
    """Run a failed / cancelled job again (same row, back to the end of the queue). A ready one is rebuilt."""
    job_id = int(job_id)
    with _cond:
        with _con() as c:
            r = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not r:
                raise LookupError("no such job")
            if r["state"] in ("queued", "processing"):
                return _row(r)
            other = c.execute("SELECT id FROM jobs WHERE kind=? AND key=? AND state IN ('queued','processing') AND id<>?",
                              (r["kind"], r["key"], job_id)).fetchone()
            if other:
                return get(other["id"])
            c.execute("UPDATE jobs SET state='queued', progress=0, eta_s=NULL, msg='waiting', error=NULL, result=NULL, "
                      "started=NULL, finished=NULL, created=? WHERE id=?", (time.time(), job_id))
        _cond.notify_all()
    return get(job_id)


def _wake():
    with _cond:
        _cond.notify_all()


# ---------------------------------------------------------------- workers

def _next(resource):
    runnable = [k for k, (_, res) in _registry.items() if res == resource]
    if not runnable:
        return None
    with _con() as c:
        r = c.execute(f"SELECT * FROM jobs WHERE state='queued' AND kind IN ({','.join('?' * len(runnable))}) "
                      "ORDER BY id LIMIT 1", runnable).fetchone()
        if r:
            n = c.execute("UPDATE jobs SET state='processing', started=?, progress=0, msg='starting' "
                          "WHERE id=? AND state='queued'", (time.time(), r["id"])).rowcount
            if not n:                           # cancelled in between
                return None
    return _row(r) if r else None


def _run(job):
    jid, t0 = job["id"], time.time()
    fn = _registry[job["kind"]][0]
    last = [0.0]

    def report(progress=None, msg=None, eta_s=None):
        if jid in _cancel:
            raise Cancelled()
        now = time.time()
        p = None if progress is None else max(0.0, min(1.0, float(progress)))
        if eta_s is None and p and p > 0.02:
            eta_s = (now - t0) * (1 - p) / p
        if now - last[0] < 0.5 and (p or 0) < 1:      # don't hammer sqlite from tight loops
            return
        last[0] = now
        sets, args = ["eta_s=?"], [None if eta_s is None else round(eta_s, 1)]
        if p is not None:
            sets.append("progress=?"); args.append(p)
        if msg is not None:
            sets.append("msg=?"); args.append(str(msg)[:300])
        with _con() as c:
            c.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE id=?", (*args, jid))

    try:
        result = fn(job["params"] or {}, report)
        state, sets = "ready", {"result": json.dumps(result, ensure_ascii=False), "progress": 1, "msg": "done", "error": None}
    except Cancelled:
        state, sets = "cancelled", {"msg": "cancelled"}
    except Exception as ex:  # noqa: BLE001
        print(f"job {jid} ({job['kind']}) failed:", ex)
        traceback.print_exc()
        state, sets = "failed", {"error": str(ex)[:1000], "msg": "failed"}
    finally:
        _cancel.discard(jid)
    with _con() as c:
        c.execute(f"UPDATE jobs SET state=?, finished=?, eta_s=NULL, {', '.join(k + '=?' for k in sets)} WHERE id=?",
                  (state, time.time(), *sets.values(), jid))


def _worker(resource):
    while True:
        try:
            job = _next(resource)
        except Exception as ex:  # noqa: BLE001
            print("job queue error:", ex)
            job = None
        if job:
            _run(job)
            continue
        with _cond:
            _cond.wait(timeout=5)


def _ensure_worker(resource):
    t = _workers.get(resource)
    if not t or not t.is_alive():
        t = threading.Thread(target=_worker, args=(resource,), daemon=True, name=f"jobs-{resource}")
        _workers[resource] = t
        t.start()


def start():
    """Start a worker for every resource class with registered kinds (and any registered later)."""
    global _started
    _started = True
    for res in {"heavy", *(r for _, r in _registry.values())}:
        _ensure_worker(res)


# ---------------------------------------------------------------- routes

def route(handler, method, p, q):
    """/api/jobs endpoints. Returns True if it handled the request."""
    if not (p == "/api/jobs" or p.startswith("/api/jobs/")):
        return False
    send = handler.send
    dev = (getattr(handler, "device", None) or {}).get("id")
    try:
        if p == "/api/jobs" and method == "GET":
            send(200, list_jobs(device=q.get("device"), kind=q.get("kind"), state=q.get("state"),
                                limit=min(500, int(q.get("limit") or 100))))
        elif p == "/api/jobs" and method == "POST":
            b = handler.body()
            send(200, enqueue(str(b.get("kind") or ""), b.get("params") or {}, key=b.get("key"),
                              device_id=dev, force=bool(b.get("force"))))
        elif p == "/api/jobs/kinds" and method == "GET":
            send(200, kinds())
        elif method == "GET" and p[len("/api/jobs/"):].isdigit():
            j = get(p[len("/api/jobs/"):])
            send(200 if j else 404, j or {"error": "no such job"})
        elif method == "POST" and p.endswith("/cancel") and p[len("/api/jobs/"):-len("/cancel")].isdigit():
            send(200, cancel(p[len("/api/jobs/"):-len("/cancel")]))
        elif method == "POST" and p.endswith("/retry") and p[len("/api/jobs/"):-len("/retry")].isdigit():
            send(200, retry(p[len("/api/jobs/"):-len("/retry")]))
        else:
            send(404, {"error": "not found"})
    except KeyError as ex:
        send(400, {"error": str(ex).strip("'\"")})
    except LookupError as ex:
        send(404, {"error": str(ex)})
    return True
