"""🎧 Read-along for a Japanese book whose audiobook was found in the audio folders (config "audio_dirs").

server.audio_for(title) finds the audio files (by file name, or by folder for chapter-file audiobooks). This job:
  1. transcribes every file with Whisper (audiobooks._Worker, Japanese) in 10-minute chunks, saved in book_trans,
     so a stopped job resumes at the last chunk; waits while the Mac is on battery. A file that comes with its own
     subtitles ('Book 1.m4b' + 'Book 1.srt') uses those timings instead, with no Whisper run
  2. lines the book up with the transcript (textsync.build -> book_sync / book_audio), after which the reader
     highlights each sentence as it is spoken
Jobs run on the "heavy" queue: one Whisper job at a time, after whatever is already queued.

Automatic: every 10 minutes, books whose audio appeared AFTER this module first saw the audio folders (= new
downloads) are queued by themselves. The backlog that was already there is only queued when asked
(POST /api/book_sync {"text_id": n}).
"""
import json
import math
import subprocess
import threading
import time
from pathlib import Path

import audiobooks
import jobs
import textsync

S = None
KIND = "book_sync"
CHUNK_S = audiobooks.CHUNK_S


def setup(server_module):
    global S
    S = server_module
    with S.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS book_trans(text_id INTEGER, path TEXT, chunk INTEGER, segs TEXT, ts REAL, "
                  "PRIMARY KEY(text_id, path, chunk))")
        c.execute("CREATE TABLE IF NOT EXISTS book_audio_seen(path TEXT PRIMARY KEY, first REAL)")
    jobs.register(KIND, job)
    threading.Thread(target=_auto_loop, daemon=True).start()


def on_battery():
    try:
        out = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True, timeout=5).stdout
        return "AC Power" not in out and "Battery Power" in out
    except Exception:  # noqa: BLE001
        return False


def _dur(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
                         capture_output=True, text=True, timeout=120).stdout
    return float(json.loads(out or "{}").get("format", {}).get("duration") or 0)


def sidecar_subs(path):
    """'Book 1.m4b' -> 'Book 1.srt' / 'Book 1.ja.srt' next to it (some audiobook releases ship timed text)."""
    p = Path(path)
    for name in (p.stem + ".ja.srt", p.stem + ".srt", p.stem + ".ja.vtt", p.stem + ".vtt"):
        q = p.with_name(name)
        if q.exists():
            return q
    return None


def _use_sidecar_subs(tid, files, durs, have):
    """Store a sidecar subtitle file as the transcript (same 10-minute chunks Whisper would write), so no Whisper
    run is needed for that file. Returns the (path, chunk) pairs it filled."""
    filled = set()
    for f, d in zip(files, durs):
        q = sidecar_subs(f)
        if not q:
            continue
        n = max(1, math.ceil(d / CHUNK_S))
        if all((f, k) in have for k in range(n)):
            continue
        try:
            cues = S.parse_subs(q.read_text(encoding="utf-8-sig", errors="replace"), "srt" if q.suffix == ".srt" else "vtt")
        except Exception as e:  # noqa: BLE001
            print(f"booksync: could not read {q.name}: {e}")
            continue
        segs = [{"s": round(c["t0"], 2), "e": round(c["t1"], 2), "t": c["text"].replace("\n", " ").lstrip("＊*").strip()}
                for c in cues if c.get("text")]
        if len(segs) < 20:                           # an empty or token file: let Whisper do it
            continue
        chunks = {k: [] for k in range(n)}
        for sg in segs:
            chunks[min(n - 1, int(sg["s"] // CHUNK_S))].append(sg)
        with S.db() as c:
            for k, part in chunks.items():
                c.execute("INSERT OR REPLACE INTO book_trans VALUES(?,?,?,?,?)", (tid, f, k, json.dumps(part, ensure_ascii=False), time.time()))
                filled.add((f, k))
        print(f"booksync: text {tid}: using {q.name} ({len(segs)} cues) instead of Whisper")
    return filled


def job(params, report):
    tid = int(params["text_id"])
    with S.db() as c:
        t = c.execute("SELECT title, kind FROM texts WHERE id=?", (tid,)).fetchone()
    if not t:
        raise ValueError("no such book")
    files = S.audio_for(t["title"])
    if not files:
        raise LookupError("no audiobook found for this book in the audio folders")
    durs = [_dur(f) for f in files]
    with S.db() as c:
        have = {(r[0], r[1]) for r in c.execute("SELECT path, chunk FROM book_trans WHERE text_id=?", (tid,))}
    todo = [(f, k, min(CHUNK_S, d - k * CHUNK_S)) for f, d in zip(files, durs) for k in range(max(1, math.ceil(d / CHUNK_S)))]
    total = sum(max(1.0, x[2]) for x in todo) or 1.0
    sub_done = _use_sidecar_subs(tid, files, durs, have)           # audiobooks that ship their own timed text
    have |= sub_done
    left = [x for x in todo if (x[0], x[1]) not in have]
    done_s = total - sum(max(1.0, x[2]) for x in left)
    t0, worked, w = time.time(), 0.0, None
    try:
        for f, k, dur in left:
            while on_battery():                            # never on battery: wait for the charger
                if w:
                    w.close(); w = None
                report(0.95 * done_s / total + 0.95 * worked / total, "🔌 waiting for AC power", None)
                time.sleep(60)
            if w is None:
                w = audiobooks._Worker("ja")
            label = Path(f).stem[:40]

            def prog(x, _d=dur, _label=label):
                cur = done_s + worked + x * _d
                el = time.time() - t0
                speed = (worked + x * _d) / el if el > 3 and worked + x * _d > 0 else None
                report(0.95 * cur / total, f"📝 {_label}", (total - cur) / speed if speed else None)
            prog(0)
            segs = w.run(f, k * CHUNK_S, dur, prog)
            off = k * CHUNK_S
            segs = [{"s": round(s["s"] + off, 2), "e": round(s["e"] + off, 2), "t": s["t"]} for s in segs]
            with S.db() as c:
                c.execute("INSERT OR REPLACE INTO book_trans VALUES(?,?,?,?,?)", (tid, f, k, json.dumps(segs, ensure_ascii=False), time.time()))
            worked += max(1.0, dur)
    finally:
        if w:
            w.close()
    report(0.96, "lining up the text with the audio")
    with S.db() as c:
        rows = c.execute("SELECT path, chunk, segs FROM book_trans WHERE text_id=? ORDER BY chunk", (tid,)).fetchall()
        by = {f: [] for f in files}
        for r in rows:
            if r["path"] in by:
                by[r["path"]].extend(json.loads(r["segs"] or "[]"))
        timed, total_s = textsync.build(c, tid, S.split_sentences, [by[f] for f in files], files, durs, tok=S.tokenize)
    cov = round(100 * timed / max(1, total_s), 1)
    print(f"booksync: read-along for text {tid}: {timed}/{total_s} sentences timed ({cov}%)")
    report(1.0, f"{cov}% of sentences timed", 0)
    return {"text_id": tid, "timed": timed, "total": total_s, "coverage": cov, "files": len(files)}


def queue(tid, device=None):
    return jobs.enqueue(KIND, {"text_id": int(tid)}, key=str(int(tid)), device_id=device)


def _auto_loop():
    """New downloads: a book whose audio files weren't there on the first scan gets its read-along queued."""
    time.sleep(90)
    first_run = True
    while True:
        try:
            with S.db() as c:
                seen = {r[0] for r in c.execute("SELECT path FROM book_audio_seen")}
                virgin = not seen
                synced = {r[0] for r in c.execute("SELECT DISTINCT text_id FROM book_audio")}
                books = c.execute("SELECT id, title FROM texts WHERE kind='book'").fetchall()
            new = []
            for b in books:
                files = S.audio_for(b["title"])
                fresh = [f for f in files if f not in seen]
                if not fresh:
                    continue
                with S.db() as c:
                    c.executemany("INSERT OR IGNORE INTO book_audio_seen VALUES(?,?)", [(f, time.time()) for f in fresh])
                seen |= set(fresh)
                if not virgin and b["id"] not in synced:
                    new.append(b)
            for b in new:
                queue(b["id"])
                print(f"booksync: new audiobook download for '{b['title']}': read-along queued")
            if first_run and virgin:
                print("booksync: first scan, existing audio recorded (not queued)")
        except Exception as e:  # noqa: BLE001
            print("booksync: auto scan failed:", e)
        first_run = False
        time.sleep(600)


def route(h, method, p, q):
    if p != "/api/book_sync" or method != "POST":
        return False
    dev = (getattr(h, "device", None) or {}).get("id")
    try:
        return h.send(200, {"job": queue(h.body()["text_id"], dev)}) or True
    except (ValueError, KeyError, TypeError) as ex:
        h.send(400, {"error": str(ex)})
    return True
