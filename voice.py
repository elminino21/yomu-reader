"""🎙 Koe (the Android voice recorder) ↔ Mac: transcripts and tidy-ups for essay ideas.

The phone uploads a recording; the Mac transcribes it with mlx-whisper (same worker as audiobook transcripts) and,
on request, tidies the owner's own spoken idea into clearer English or Spanish. It never writes Japanese: the
owner writes his essays himself.

  POST /api/voice/upload?id=…&title=…&ts=…   raw audio body → {ok, state}
  GET  /api/voice/item?id=…                  → {id, title, state: queued|working|done|error, transcript, lang, tidy}
  POST /api/voice/tidy {id, lang: en|es}     → {text}
  POST /api/voice/library {…}                → keeps a backup copy of the phone's library (titles, tags, essays)

Files live in <data>/voice/. One transcription at a time, in a background thread.
"""
import json
import os
import queue
import re
import subprocess
import threading
import time
from pathlib import Path

S = None          # the server module, set by setup()


def setup(server_module):
    global S
    S = server_module

ID = re.compile(r"[A-Za-z0-9_-]{6,64}")
MAX_UPLOAD = 400 * 1024 * 1024
EXTS = {"audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/mpeg": ".mp3", "audio/ogg": ".ogg", "audio/opus": ".opus",
        "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/aac": ".aac", "audio/amr": ".amr", "audio/webm": ".webm",
        "audio/3gpp": ".3gp", "audio/flac": ".flac"}
_q = queue.Queue()
_lock = threading.Lock()
_started = False

TIDY_SYSTEM = """You help a man prepare to write his own Japanese essays. He records himself talking about an idea in
English or Spanish (sometimes mixed, often rambling). You get the speech-to-text transcript.

Rewrite HIS idea in clear, well-organised {lang}:
- Keep only what he actually said: his facts, stories, opinions and feelings. Never add new ideas, facts or examples.
- Fix obvious transcription mistakes and remove filler, repetition and false starts.
- Put the ideas in a logical order, in short paragraphs, in simple natural {lang}, first person, his voice.
- After the paragraphs add a line "{kp}" and 3-6 short bullet points ("- ...").
- Do NOT write any Japanese and do not translate into Japanese. Do not comment on the task. Plain text only."""


def _dir():
    d = S.DATA / "voice"
    d.mkdir(exist_ok=True)
    return d


def _meta_path(vid):
    return _dir() / f"{vid}.json"


def _load(vid):
    try:
        return json.loads(_meta_path(vid).read_text())
    except (OSError, ValueError):
        return None


def _save(m):
    p = _meta_path(m["id"])
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(m, ensure_ascii=False))
    os.replace(tmp, p)


def _audio(vid):
    for f in _dir().glob(f"{vid}.*"):
        if f.suffix not in (".json", ".tmp"):
            return f
    return None


def _ensure_worker():
    global _started
    with _lock:
        if _started:
            return
        _started = True
        for f in _dir().glob("*.json"):          # finish what was waiting when the server stopped
            m = _load(f.stem)
            if m and m.get("state") in ("queued", "working"):
                _q.put(m["id"])
        threading.Thread(target=_work, daemon=True, name="voice-transcribe").start()


def _work():
    import audiobooks
    while True:
        vid = _q.get()
        m = _load(vid)
        a = _audio(vid)
        if not m or not a:
            continue
        m["state"] = "working"; m["progress"] = 0; _save(m)
        w = None
        try:
            w = audiobooks._Worker("")             # "" = let Whisper detect English / Spanish / Japanese
            last = [0.0]

            def prog(p):
                if p - last[0] >= 0.1:
                    last[0] = p; m["progress"] = p; _save(m)
            segs = w.run(str(a), 0, 4 * 3600, prog)
            m["segments"] = segs
            m["transcript"] = "\n".join(s["t"] for s in segs).strip()
            m["state"] = "done"
            m.pop("error", None)
        except Exception as ex:  # noqa: BLE001
            m["state"] = "error"; m["error"] = str(ex)[:300]
        finally:
            if w:
                w.close()
        m["progress"] = 1; m["done_ts"] = time.time()
        _save(m)


def upload(h, q):
    vid = q.get("id") or ""
    if not ID.fullmatch(vid):
        return h.send(400, {"error": "bad id"})
    n = int(h.headers.get("Content-Length") or 0)
    if n <= 0 or n > MAX_UPLOAD:
        return h.send(413, {"error": "file too big or empty"})
    ext = EXTS.get((h.headers.get("Content-Type") or "").split(";")[0].strip().lower())
    if not ext:
        ext = os.path.splitext(q.get("name") or "")[1].lower()
        ext = ext if re.fullmatch(r"\.[a-z0-9]{2,5}", ext or "") else ".m4a"
    old = _audio(vid)
    tmp = _dir() / f"{vid}.part"
    with open(tmp, "wb") as f:
        left = n
        while left > 0:
            chunk = h.rfile.read(min(1 << 20, left))
            if not chunk:
                break
            f.write(chunk); left -= len(chunk)
    if left:
        tmp.unlink(missing_ok=True)
        return h.send(400, {"error": "upload cut short"})
    if old:
        old.unlink(missing_ok=True)
    os.replace(tmp, _dir() / f"{vid}{ext}")
    m = _load(vid) or {"id": vid, "tidy": {}}
    m.update({"title": (q.get("title") or "")[:200], "ts": float(q.get("ts") or time.time()), "state": "queued",
              "progress": 0, "uploaded": time.time()})
    m.pop("transcript", None); m.pop("error", None)
    _save(m)
    _ensure_worker()
    _q.put(vid)
    return h.send(200, {"ok": True, "state": "queued"})


def item(h, q):
    vid = q.get("id") or ""
    m = _load(vid) if ID.fullmatch(vid) else None
    if not m:
        return h.send(404, {"error": "not on the Mac yet"})
    _ensure_worker()
    return h.send(200, {k: m.get(k) for k in ("id", "title", "state", "progress", "transcript", "tidy", "error", "lang")})


def tidy(h):
    b = h.body()
    vid, lang = str(b.get("id") or ""), b.get("lang")
    if lang not in ("en", "es"):
        return h.send(400, {"error": "lang: en or es"})
    m = _load(vid) if ID.fullmatch(vid) else None
    if not m or not (m.get("transcript") or "").strip():
        return h.send(409, {"error": "no transcript yet"})
    st = S.ai_status()
    if not st["ok"]:
        return h.send(503, {"error": st["why"]})
    name = {"en": "English", "es": "Spanish"}[lang]
    wd = S.DATA / "ai_tmp"; wd.mkdir(exist_ok=True)
    cmd = [S.claude_cli(), "-p", "--model", S.CFG.get("ai_model", "sonnet"), "--output-format", "json",
           "--system-prompt", TIDY_SYSTEM.format(lang=name, kp={"en": "Key points:", "es": "Puntos clave:"}[lang]), "--tools", "", "--setting-sources", "", "--strict-mcp-config",
           "--disable-slash-commands", "--no-session-persistence"]
    env = {**os.environ, "PATH": os.environ.get("PATH", "") + ":/opt/homebrew/bin:/usr/local/bin"}
    prompt = (f"Title he gave it: {m.get('title') or '(none)'}\n\nTranscript:\n{m['transcript'][:30000]}")
    try:
        r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=240, cwd=wd, env=env)
        out = json.loads(r.stdout)
    except subprocess.TimeoutExpired:
        return h.send(504, {"error": "took too long, try again"})
    except ValueError:
        return h.send(502, {"error": "no answer from the AI"})
    if out.get("is_error"):
        return h.send(502, {"error": str(out.get("result") or "error")[:300]})
    text = (out.get("result") or "").strip()
    m.setdefault("tidy", {})[lang] = text
    _save(m)
    return h.send(200, {"text": text})


def library(h):
    n = int(h.headers.get("Content-Length") or 0)
    if n > 20 * 1024 * 1024:
        return h.send(413, {"error": "too big"})
    raw = h.rfile.read(n)
    try:
        json.loads(raw)
    except ValueError:
        return h.send(400, {"error": "not JSON"})
    p = _dir() / "library.json"
    if p.exists():
        os.replace(p, _dir() / "library.prev.json")
    p.write_bytes(raw)
    return h.send(200, {"ok": True})


def route(h, method, p, q):
    if not p.startswith("/api/voice/"):
        return False
    if p == "/api/voice/upload" and method == "POST":
        upload(h, q)
    elif p == "/api/voice/item" and method == "GET":
        item(h, q)
    elif p == "/api/voice/tidy" and method == "POST":
        tidy(h)
    elif p == "/api/voice/library" and method == "POST":
        library(h)
    else:
        h.send(404, {"error": "not found"})
    return True
