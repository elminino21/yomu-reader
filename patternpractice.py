"""🗣 Try it: practise a 🧩 sentence pattern by making your own sentences, checked by Claude on the Mac.

    GET  /api/grammar/pattern/practice?id=<pid>     -> {state: ready|generating|error, prompts, error?, attempts}
         prompts are written by Claude the first time a pattern is opened, then cached (<data>/cache/pattern_prompts.json)
    POST /api/grammar/pattern/prompts/refresh {id}  -> other prompts (different from the current ones)
    POST /api/grammar/pattern/check {uid, id, prompt, answer, spoken?, ts?} -> {attempt}
         stored at once (state pending), checked in the background, one at a time; poll /practice for the verdict.
         uid comes from the page (its localStorage outbox), so a resend never makes a second attempt.
    POST /api/grammar/pattern/recheck {uid}         -> a failed check is tried again
    POST /api/grammar/pattern/check_audio?uid=&id=&prompt=&ts=   raw audio body (≤ 30 s) -> {attempt}
         saved as <data>/practice_audio/<uid>.<ext>, transcribed by mlx-whisper (ja), then checked as a spoken answer
    GET  /api/grammar/pattern/audio?uid=            -> the recording
    GET  /api/grammar/pattern/unseen                -> {n, last}: checked attempts you haven't looked at yet
    POST /api/grammar/pattern/seen {uids}           -> mark them looked at (pattern page / #practice)
    GET  /api/grammar/practice?show=all|unseen|bad&offset=&limit= -> {attempts (+ pattern head), total, unseen}
    GET  /api/grammar/pattern/samples?id=           -> {state, samples: [{jp, en, hl, toks}]} 10 by Claude, cached in
         <data>/cache/pattern_samples.json; POST /api/grammar/pattern/samples/more {id} appends 8 more
    POST /api/grammar/ruby {texts}                  -> {toks}: furigana tokens (the reader's tokenizer + reading fixes)

Table pattern_attempts(uid, pattern, pkey, prompt, answer, spoken, state, verdict JSON, error, ts, checked, seen,
audio, transcript). state: transcribing (a recording) -> pending -> done | failed.
Verdict: {ok: true | false | "partial", used_pattern, corrected, natural, note, pron_hint}.
"""
import json
import os
import threading
import time
from pathlib import Path

S = None
PROMPTS_NAME = "pattern_prompts.json"
SAMPLES_NAME = "pattern_samples.json"
PROMPTS_V = 2                   # 2: prompts carry "vocab" chips; older cached prompts are rewritten on the next open
_PL = threading.Lock()          # the cache files
_GEN = {}                       # key ("s:" + key for samples) -> "generating" | error text (in flight / last failure)
_FAIL = {}                      # key -> when writing its prompts last failed
_WAKE = threading.Event()
N_PROMPTS = 4
N_SAMPLES = 10


def prompts_file(name=PROMPTS_NAME):
    return Path(S.DATA) / "cache" / name


def _load(name=PROMPTS_NAME):
    f = prompts_file(name)
    try:
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    except (OSError, ValueError):
        return {}


def _save(key, val, name=PROMPTS_NAME):
    with _PL:
        allv = _load(name)
        allv[key] = val
        f = prompts_file(name)
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(allv, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, f)


def setup(server_module):
    global S
    S = server_module
    with S.db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS pattern_attempts(id INTEGER PRIMARY KEY, uid TEXT UNIQUE, pattern TEXT, pkey TEXT,
                     prompt TEXT, answer TEXT, spoken INTEGER DEFAULT 0, state TEXT, verdict TEXT, error TEXT, ts REAL, checked REAL)""")
        c.execute("CREATE INDEX IF NOT EXISTS pattern_attempts_p ON pattern_attempts(pattern, ts)")
        have = {r[1] for r in c.execute("PRAGMA table_info(pattern_attempts)")}
        for col, typ in (("seen", "REAL"), ("audio", "TEXT"), ("transcript", "TEXT")):
            if col not in have:
                c.execute(f"ALTER TABLE pattern_attempts ADD COLUMN {col} {typ}")
    threading.Thread(target=_worker, daemon=True, name="pattern-check").start()
    if not os.environ.get("YOMU_NO_PATTERN_PREFETCH"):
        threading.Thread(target=_prefetch_loop, daemon=True, name="pattern-prompts").start()


# ---------------------------------------------------------------- the pattern, as Claude sees it

def _entry(pid_):
    import patterncorpus
    return patterncorpus.find(pid_)


def _describe(e, pid_, n_ex=3):
    import patterncorpus
    head = e.get("struct") or e.get("frame_struct") or e.get("title") or ""
    lines = [f"Pattern: {head}"]
    if e.get("title") and e["title"] != head:
        lines.append(f"Also written: {e['title']}")
    if e.get("meaning"):
        lines.append(f"Meaning: {e['meaning']}")
    if e.get("frame"):
        lines.append(f"Frame: {e['frame']}")
    if e.get("formation"):
        lines.append(f"Formation: {e['formation']}")
    lines.append(f"JLPT level: {e.get('level') or e.get('lvguess') or 'unknown'}")
    exs = []
    try:
        pg = patterncorpus.page(pid_, 0, n_ex) or {}
        exs = [x["jp"] for x in pg.get("examples") or [] if x.get("jp")]
        fr = pg.get("frame") if isinstance(pg.get("frame"), dict) else None
        if fr:
            exs = [m["jp"] for m in fr.get("models") or [] if m.get("jp")] + exs
    except Exception as ex:      # noqa: BLE001
        print("practice: examples", ex)
    if exs:
        lines.append("Example sentences:\n" + "\n".join(f"- {x[:160]}" for x in exs[:n_ex]))
    return "\n".join(lines)


# ---------------------------------------------------------------- prompts (ideas to express with the pattern)

def gen_prompt(desc, avoid=()):
    p = f"""You help a Japanese learner (JLPT N3, preparing for N2) practise ONE grammar pattern by making their own sentences
while walking, in their head or typed on a phone.

{desc}

Write {N_PROMPTS} short English prompts: ideas or everyday situations the learner can naturally express in Japanese WITH this
pattern (daily life, work, friends, family, shopping, travel, food, weather, plans, feelings). Each prompt is ONE short
English sentence saying what to express, concrete and natural, answerable with N3-level vocabulary in one Japanese sentence.
Vary the situations and, where the pattern allows, the form (past, negative, casual/polite). Do not include the Japanese.
For each, also give "vocab": 3-8 Japanese words they could use for it (the content words of a good answer, dictionary
form, N4-N2 level, not the pattern itself), each {{"jp": "宝くじ", "reading": "たからくじ", "en": "lottery"}}, and "model":
one natural Japanese answer using the pattern (shown only after they try).
"""
    if avoid:
        p += "\nUse different situations from these earlier prompts:\n" + "\n".join(f"- {a}" for a in avoid) + "\n"
    p += '\nAnswer with JSON only: {"prompts": [{"en": "...", "vocab": [{"jp": "...", "reading": "...", "en": "..."}], "model": "..."}]}'
    return p


def _s(v, cap):
    return v.strip()[:cap] if isinstance(v, str) else ""


def validate_prompts(d):
    """Claude's answer -> [{en, words, model}] (2-6 prompts) or ValueError."""
    ps = d.get("prompts") if isinstance(d, dict) else d
    if not isinstance(ps, list):
        raise ValueError("no prompts list")
    out = []
    for p in ps:
        if isinstance(p, str):
            p = {"en": p}
        if not isinstance(p, dict):
            continue
        en = _s(p.get("en") or p.get("prompt"), 240)
        if len(en) < 4:
            continue
        words = [_s(w, 80) for w in (p.get("words") or []) if isinstance(w, str) and w.strip()][:3]
        vocab = []
        for v in p.get("vocab") or []:
            if isinstance(v, dict) and _s(v.get("jp"), 30):
                vocab.append({"jp": _s(v.get("jp"), 30), "reading": _s(v.get("reading"), 40), "en": _s(v.get("en"), 80)})
        out.append({"en": en, "words": words, "vocab": vocab[:8], "model": _s(p.get("model"), 200)})
    if len(out) < 2:
        raise ValueError("too few prompts")
    return out[:6]


def _generate(key, pid_, avoid=()):
    try:
        e = _entry(pid_)
        if not e:
            raise ValueError("no such pattern")
        d = S.claude_json(gen_prompt(_describe(e, pid_), avoid), timeout=150)
        ps = validate_prompts(d)
        old = _load().get(key) or {}
        _save(key, {"prompts": ps, "v": PROMPTS_V, "ts": time.time(), "n": (old.get("n") or 0) + 1,
                    "seen": (old.get("seen") or [])[-12:] + [p["en"] for p in old.get("prompts") or []]})
        _GEN.pop(key, None)
    except Exception as ex:      # noqa: BLE001
        _GEN[key] = f"{ex}"[:200] or "failed"
        _FAIL[key] = time.time()
        print("practice: prompts", key, ex)


def generate(pid_, refresh=False, wait=0):
    """Start writing prompts for a pattern (once at a time per pattern); wait up to `wait` seconds for them."""
    e = _entry(pid_)
    if not e:
        return None
    key = e["key"]
    have = _load().get(key)
    if have and have.get("v") == PROMPTS_V and not refresh:
        return key
    if _GEN.get(key) == "generating":
        return key
    if have and not refresh and time.time() - _FAIL.get(key, 0) < 900:
        return key                # the upgrade failed lately: keep the old prompts for now
    avoid = [] if not have or have.get("v") != PROMPTS_V else (have.get("seen") or [])[-8:] + [p["en"] for p in have.get("prompts") or []]
    _GEN[key] = "generating"
    t = threading.Thread(target=_generate, args=(key, pid_, avoid), daemon=True)
    t.start()
    if wait:
        t.join(wait)
    return key


def practice(pid_):
    e = _entry(pid_)
    if not e:
        return None
    key = generate(pid_)
    have = _load().get(key) or {}
    st = _GEN.get(key)
    out = {"id": pid_, "attempts": attempts(e)}
    if st == "generating" and not have.get("prompts"):
        out["state"] = "generating"
    elif have.get("prompts"):
        if st == "generating":
            out["updating"] = True
        out["state"] = "ready"
    else:
        out.update(state="error", error=st or "no prompts")
        _GEN.pop(key, None)       # the next open tries again
    out["prompts"] = have.get("prompts") or []
    return out


# ---------------------------------------------------------------- sample sentences (10 by Claude, more on request)

def gen_samples_prompt(desc, n, avoid=()):
    p = f"""Write {n} example sentences for a Japanese learner (JLPT N3, preparing for N2) that use this pattern.

{desc}

Natural, everyday Japanese (daily life, work, friends, family, shopping, travel, school, feelings), mostly N4-N3 vocabulary,
one sentence each, varied situations and forms (casual and polite, past, negative where the pattern allows), each sentence
clearly showing the pattern. For each give "jp", a natural English translation "en", and "hl": the exact substring(s)
of "jp" that are the pattern itself (copied character for character)."""
    if avoid:
        p += "\nDon't repeat these:\n" + "\n".join(f"- {a}" for a in avoid[-30:])
    p += '\nAnswer with JSON only: {"samples": [{"jp": "...", "en": "...", "hl": ["..."]}]}'
    return p


def validate_samples(d, have=()):
    ss = d.get("samples") if isinstance(d, dict) else d
    if not isinstance(ss, list):
        raise ValueError("no samples list")
    out, seen = [], set(have)
    for x in ss:
        if not isinstance(x, dict):
            continue
        jp, en = _s(x.get("jp"), 160), _s(x.get("en"), 240)
        if len(jp) < 4 or not en or jp in seen:
            continue
        seen.add(jp)
        hl = [h.strip() for h in (x.get("hl") if isinstance(x.get("hl"), list) else [x.get("hl")]) if isinstance(h, str) and h.strip() and h.strip() in jp]
        out.append({"jp": jp, "en": en, "hl": hl[:3]})
    if len(out) < 2:
        raise ValueError("too few samples")
    return out


def _gen_samples(key, pid_, n):
    gk = "s:" + key
    try:
        e = _entry(pid_)
        if not e:
            raise ValueError("no such pattern")
        old = (_load(SAMPLES_NAME).get(key) or {}).get("samples") or []
        d = S.claude_json(gen_samples_prompt(_describe(e, pid_), n, [x["jp"] for x in old]), timeout=150)
        new = validate_samples(d, [x["jp"] for x in old])
        _save(key, {"samples": old + new, "ts": time.time()}, SAMPLES_NAME)
        _GEN.pop(gk, None)
    except Exception as ex:      # noqa: BLE001
        _GEN[gk] = f"{ex}"[:200] or "failed"
        print("practice: samples", key, ex)


def gen_samples(pid_, more=False, wait=0):
    e = _entry(pid_)
    if not e:
        return None
    key = e["key"]
    have = _load(SAMPLES_NAME).get(key)
    if (have and not more) or _GEN.get("s:" + key) == "generating":
        return key
    _GEN["s:" + key] = "generating"
    t = threading.Thread(target=_gen_samples, args=(key, pid_, 8 if have else N_SAMPLES), daemon=True)
    t.start()
    if wait:
        t.join(wait)
    return key


_RUBY = {}


def ruby(texts):
    """Japanese -> tokens for ruby: [{s, r (kana reading, kanji words only), d (dictionary form), ruby: [[base, rt|null]]}]."""
    out, todo = [], [t for t in texts if t not in _RUBY]
    if todo:
        mw, mr = S.manual_words(), S.manual_readings()
        for t in todo:
            toks = []
            for x in S.render_sentence(t, mw, mr):
                k = {"s": x["s"], "b": x["b"], "e": x["e"]}
                if x.get("d"):
                    k.update(d=x["d"], r=x.get("r") or "")
                if x.get("ruby") and S.has_kanji(x["s"]):
                    k["ruby"] = x["ruby"]
                toks.append(k)
            if len(_RUBY) > 3000:
                _RUBY.clear()
            _RUBY[t] = toks
    for t in texts:
        out.append(_RUBY.get(t) or [{"s": t, "b": 0, "e": len(t)}])
    return out


def samples(pid_):
    e = _entry(pid_)
    if not e:
        return None
    key = gen_samples(pid_)
    have = (_load(SAMPLES_NAME).get(key) or {}).get("samples") or []
    st = _GEN.get("s:" + key)
    out = {"id": pid_, "samples": [{**x, "toks": t} for x, t in zip(have, ruby([x["jp"] for x in have]))]}
    if st == "generating":
        out["state"] = "generating"
    elif have:
        out["state"] = "ready"
        if st:
            out["error"] = st; _GEN.pop("s:" + key, None)
    else:
        out.update(state="error", error=st or "no samples")
        _GEN.pop("s:" + key, None)
    return out


# ---------------------------------------------------------------- checking an answer

def check_prompt(desc, task, answer, spoken):
    p = f"""You are checking a sentence written by a Japanese learner (JLPT N3, preparing for N2) who is practising one pattern.
Be honest but kind; judge what a native speaker would accept in everyday Japanese.

{desc}

Task (the idea to express): {task or "Free: any sentence of their own using the pattern."}
Learner's answer: 「{answer}」
"""
    if spoken:
        p += """
IMPORTANT: the answer is a speech-recognition transcript of the learner speaking, and their pronunciation is weak.
When an odd word or kanji is most likely a MISHEARING (a homophone, similar sounds, a wrong long vowel, a missing or extra
っ / ん / small ゃゅょ) rather than a grammar mistake, judge the sentence they most likely meant and do NOT count it as a
grammar error; explain it in "pron_hint" instead, e.g. "Sounded like びよういん (beauty salon); you probably meant
びょういん (hospital): say the small ょ". Ignore missing punctuation and odd spacing.
"""
    p += """
Answer with JSON only:
{"ok": "yes" | "partial" | "no",
 "used_pattern": true | false,
 "corrected": "their sentence with the smallest fixes (the same sentence if nothing is wrong)",
 "natural": "how a native speaker would naturally say it, using the pattern",
 "note": "1-2 short sentences in simple English, quoting the key Japanese bits",
 "pron_hint": "" }
"ok": "yes" = the pattern is used correctly and the sentence is grammatical, natural and fits the task;
"partial" = understandable, but the pattern is misused or awkward, there are small mistakes, or it misses the task;
"no" = the pattern is not used, or the sentence doesn't work."""
    if not spoken:
        p += '\nLeave "pron_hint" empty.'
    return p


OK_MAP = {True: True, "yes": True, "ok": True, "correct": True, "true": True,
          "partial": "partial", "almost": "partial", "mostly": "partial",
          False: False, "no": False, "wrong": False, "incorrect": False, "false": False}


def validate_verdict(d, spoken=False):
    """Claude's answer -> {ok: True | False | "partial", used_pattern, corrected, natural, note, pron_hint} or ValueError."""
    if not isinstance(d, dict):
        raise ValueError("verdict is not an object")
    raw = d.get("ok")
    ok = OK_MAP.get(raw.strip().lower() if isinstance(raw, str) else raw, None) if isinstance(raw, (str, bool)) else None
    if ok is None:
        raise ValueError(f"bad ok value: {raw!r}")
    note = _s(d.get("note"), 600)
    if not note and ok is not True:
        raise ValueError("no note")
    up = d.get("used_pattern")
    up = up if isinstance(up, bool) else str(up).strip().lower() in ("true", "yes", "1")
    return {"ok": ok, "used_pattern": up, "corrected": _s(d.get("corrected"), 400), "natural": _s(d.get("natural"), 400),
            "note": note, "pron_hint": _s(d.get("pron_hint"), 300) if spoken else ""}


def _row(r):
    v = None
    if r["verdict"]:
        try:
            v = json.loads(r["verdict"])
        except ValueError:
            v = None
    return {"uid": r["uid"], "id": r["pattern"], "prompt": r["prompt"], "answer": r["answer"], "spoken": bool(r["spoken"]),
            "state": r["state"], "verdict": v, "error": r["error"], "ts": r["ts"], "checked": r["checked"],
            "seen": r["seen"], "audio": bool(r["audio"]), "transcript": r["transcript"]}


def attempts(e, limit=8):
    import patterncorpus
    ids = sorted({patterncorpus.pid(k) for k in e["aliases"]})
    with S.db() as c:
        rows = c.execute(f"SELECT * FROM pattern_attempts WHERE pattern IN ({','.join('?' * len(ids))}) ORDER BY ts DESC LIMIT ?",
                         (*ids, limit)).fetchall()
    return [_row(r) for r in rows]


def get_attempt(uid):
    with S.db() as c:
        r = c.execute("SELECT * FROM pattern_attempts WHERE uid=?", (uid,)).fetchone()
    return _row(r) if r else None


def submit(b):
    uid = str(b.get("uid") or "").strip()[:64]
    pid_ = str(b.get("id") or "")
    answer = str(b.get("answer") or "").strip()
    if not uid or not answer:
        raise ValueError("uid and answer are needed")
    if len(answer) > 400:
        raise ValueError("answer too long")
    e = _entry(pid_)
    if not e:
        raise LookupError("no such pattern")
    ts = float(b.get("ts") or time.time())
    with S.db() as c:
        c.execute("""INSERT OR IGNORE INTO pattern_attempts(uid, pattern, pkey, prompt, answer, spoken, state, ts)
                     VALUES(?,?,?,?,?,?, 'pending', ?)""",
                  (uid, pid_, e["key"], str(b.get("prompt") or "")[:300], answer, 1 if b.get("spoken") else 0, ts))
    _WAKE.set()
    return get_attempt(uid)


def recheck(uid):
    with S.db() as c:
        c.execute("""UPDATE pattern_attempts SET state=CASE WHEN answer='' AND audio IS NOT NULL THEN 'transcribing' ELSE 'pending' END,
                     error=NULL, seen=NULL WHERE uid=? AND state='failed'""", (uid,))
    _WAKE.set()
    return get_attempt(uid)


def _check_one(r):
    e = _entry(r["pattern"])
    if not e:
        raise LookupError("the pattern is gone")
    prompt = check_prompt(_describe(e, r["pattern"], 2), r["prompt"], r["answer"], bool(r["spoken"]))
    last = None
    for attempt in range(2):
        try:
            return validate_verdict(S.claude_json(prompt, timeout=120), bool(r["spoken"]))
        except Exception as ex:      # noqa: BLE001
            last = ex
            time.sleep(3)
    raise last


def _worker():
    while True:
        try:
            with S.db() as c:
                r = c.execute("SELECT * FROM pattern_attempts WHERE state IN ('transcribing','pending') "
                              "ORDER BY state='pending', ts LIMIT 1").fetchone()
            if not r:
                _WAKE.wait(300); _WAKE.clear()
                continue
            if r["state"] == "transcribing":
                _transcribe(r)
                continue
            st = S.ai_status()
            try:
                if not st["ok"]:
                    raise RuntimeError(st["why"])
                v = _check_one(r)
                with S.db() as c:
                    c.execute("UPDATE pattern_attempts SET state='done', verdict=?, error=NULL, checked=? WHERE uid=?",
                              (json.dumps(v, ensure_ascii=False), time.time(), r["uid"]))
            except Exception as ex:      # noqa: BLE001
                with S.db() as c:
                    c.execute("UPDATE pattern_attempts SET state='failed', error=?, checked=? WHERE uid=?",
                              (f"{ex}"[:300] or "failed", time.time(), r["uid"]))
        except Exception as ex:      # noqa: BLE001
            print("practice worker:", ex)
            time.sleep(30)


# ---------------------------------------------------------------- recordings: upload, Whisper, playback

AUDIO_MAX_S = 30
AUDIO_MAX_BYTES = 4 * 1024 * 1024
AUDIO_EXT = {"audio/webm": ".webm", "audio/ogg": ".ogg", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/aac": ".aac",
             "audio/mpeg": ".mp3", "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/3gpp": ".3gp"}
AUDIO_CT = {v: k for k, v in AUDIO_EXT.items()}
AUDIO_CT[".m4a"] = "audio/mp4"
UID_OK = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")


def audio_dir():
    d = Path(S.DATA) / "practice_audio"
    d.mkdir(parents=True, exist_ok=True)
    return d


def submit_audio(h, q):
    uid, pid_ = (q.get("uid") or "")[:64], q.get("id") or ""
    if not uid or set(uid) - UID_OK:
        raise ValueError("bad uid")
    old = get_attempt(uid)
    n = int(h.headers.get("Content-Length") or 0)
    if old:                                      # a resend from the outbox: already here
        h.rfile.read(n)
        return old
    if n <= 0 or n > AUDIO_MAX_BYTES:
        raise ValueError("recording empty or too long")
    e = _entry(pid_)
    if not e:
        h.rfile.read(n)
        raise LookupError("no such pattern")
    ext = AUDIO_EXT.get((h.headers.get("Content-Type") or "").split(";")[0].strip().lower(), ".webm")
    raw, left = bytearray(), n
    while left > 0:
        chunk = h.rfile.read(min(1 << 20, left))
        if not chunk:
            raise ValueError("upload cut short")
        raw += chunk; left -= len(chunk)
    name = uid + ext
    tmp = audio_dir() / (name + ".part")
    tmp.write_bytes(raw)
    os.replace(tmp, audio_dir() / name)
    with S.db() as c:
        c.execute("""INSERT OR IGNORE INTO pattern_attempts(uid, pattern, pkey, prompt, answer, spoken, state, ts, audio)
                     VALUES(?,?,?,?, '', 1, 'transcribing', ?, ?)""",
                  (uid, pid_, e["key"], (q.get("prompt") or "")[:300], float(q.get("ts") or time.time()), name))
    _WAKE.set()
    return get_attempt(uid)


def transcribe(path):
    """A short Japanese clip -> text, with the same mlx-whisper worker as the audiobook transcripts."""
    import audiobooks
    w = audiobooks._Worker("ja")
    try:
        segs = w.run(str(path), 0, AUDIO_MAX_S + 5, lambda p: None)
    finally:
        w.close()
    return "".join(x["t"].strip() for x in segs).strip()


# what Whisper "hears" in silence or noise (from video subtitles it was trained on)
GHOSTS = ("ご視聴ありがとうございました", "ご視聴ありがとうございます", "チャンネル登録", "最後までご覧いただき",
          "字幕")


def hallucination(text):
    t = "".join(ch for ch in text if ch not in "。、！？!?.,… 　")
    return any(t == g or (g in t and len(t) <= len(g) + 6) for g in GHOSTS)


def _transcribe(r):
    try:
        f = audio_dir() / (r["audio"] or "")
        if not r["audio"] or not f.is_file():
            raise RuntimeError("the recording is missing")
        text = transcribe(f)[:400]
        if not text or hallucination(text):
            raise RuntimeError("nothing was heard in the recording")
        with S.db() as c:
            c.execute("UPDATE pattern_attempts SET state='pending', answer=?, transcript=?, spoken=1 WHERE uid=?", (text, text, r["uid"]))
    except Exception as ex:      # noqa: BLE001
        with S.db() as c:
            c.execute("UPDATE pattern_attempts SET state='failed', error=?, checked=? WHERE uid=?",
                      (f"{ex}"[:300] or "transcription failed", time.time(), r["uid"]))


def send_audio(h, uid):
    with S.db() as c:
        r = c.execute("SELECT audio FROM pattern_attempts WHERE uid=?", (uid,)).fetchone()
    f = audio_dir() / r["audio"] if r and r["audio"] else None
    if not f or not f.is_file():
        return h.send(404, {"error": "no recording"})
    return h.send_file_range(f, AUDIO_CT.get(f.suffix, "application/octet-stream"))


# ---------------------------------------------------------------- results you haven't seen yet + the #practice list

FINISHED = "state IN ('done','failed')"


def unseen():
    with S.db() as c:
        n, last = c.execute(f"SELECT COUNT(*), MAX(checked) FROM pattern_attempts WHERE {FINISHED} AND seen IS NULL").fetchone()
    return {"n": n or 0, "last": last}


def mark_seen(uids):
    uids = [str(u) for u in (uids or [])][:500]
    if uids:
        with S.db() as c:
            c.executemany(f"UPDATE pattern_attempts SET seen=? WHERE uid=? AND seen IS NULL AND {FINISHED}",
                          [(time.time(), u) for u in uids])
    return unseen()


def review(show="all", offset=0, limit=50):
    import patterncorpus
    where = {"unseen": f"{FINISHED} AND seen IS NULL", "bad": "state='done' AND json_extract(verdict, '$.ok') = 0"}.get(show, "1")
    with S.db() as c:
        total = c.execute(f"SELECT COUNT(*) FROM pattern_attempts WHERE {where}").fetchone()[0]
        rows = c.execute(f"SELECT * FROM pattern_attempts WHERE {where} ORDER BY ts DESC LIMIT ? OFFSET ?", (limit, offset)).fetchall()
    out = []
    for r in rows:
        a = _row(r)
        e = patterncorpus.find(r["pattern"])
        if e:
            a.update(head=e.get("struct") or e.get("frame_struct") or e.get("title") or "", title=e.get("title") or "",
                     level=e.get("level") or "", meaning=e.get("meaning") or "")
        out.append(a)
    return {"attempts": out, "total": total, "unseen": unseen()["n"]}


# ---------------------------------------------------------------- prefetch: prompts for the next ~30 patterns, on AC only

def _prefetch_targets(n=30):
    import patterncorpus
    rows = patterncorpus.listing()["patterns"]
    qc = sorted((r for r in rows if r.get("qc") is not None and not r["known"] and not r["notyet"]), key=lambda r: r["qc"])
    learn = [r for r in rows if not r["known"]]
    out, seen = [], set()
    for r in qc[:n // 2] + learn:
        if r["id"] not in seen:
            seen.add(r["id"]); out.append(r["id"])
        if len(out) >= n:
            break
    return out


def _prefetch_loop():
    import patterncorpus
    time.sleep(900)
    while True:
        try:
            have, hs = _load(), _load(SAMPLES_NAME)
            for pid_ in _prefetch_targets():
                if patterncorpus.on_battery() or not S.ai_status()["ok"]:
                    break
                e = _entry(pid_)
                if not e:
                    continue
                for todo, fn in (((have.get(e["key"]) or {}).get("v") != PROMPTS_V, generate), (e["key"] not in hs, gen_samples)):
                    if not todo:
                        continue
                    with S.db() as c:
                        if c.execute("SELECT 1 FROM pattern_attempts WHERE state IN ('pending','transcribing') LIMIT 1").fetchone():
                            raise StopIteration   # checks first
                    fn(pid_, wait=200)
                    time.sleep(60)
        except StopIteration:
            pass
        except Exception as ex:      # noqa: BLE001
            print("practice prefetch:", ex)
        time.sleep(3600)


# ---------------------------------------------------------------- HTTP

def route(h, method, p, q):
    if p == "/api/grammar/pattern/practice" and method == "GET":
        d = practice(q.get("id") or "")
        return h.send(200 if d else 404, d or {"error": "no such pattern"}) or True
    if p == "/api/grammar/pattern/samples" and method == "GET":
        d = samples(q.get("id") or "")
        return h.send(200 if d else 404, d or {"error": "no such pattern"}) or True
    if p == "/api/grammar/pattern/samples/more" and method == "POST":
        key = gen_samples(h.body().get("id") or "", more=True)
        return h.send(200 if key else 404, {"ok": bool(key)} if key else {"error": "no such pattern"}) or True
    if p == "/api/grammar/ruby" and method == "POST":
        texts = [str(t)[:300] for t in (h.body().get("texts") or [])][:60]
        return h.send(200, {"toks": ruby(texts)}) or True
    if p == "/api/grammar/pattern/prompts/refresh" and method == "POST":
        b = h.body()
        key = generate(b.get("id") or "", refresh=True)
        return h.send(200 if key else 404, {"ok": bool(key)} if key else {"error": "no such pattern"}) or True
    if p == "/api/grammar/pattern/check" and method == "POST":
        try:
            return h.send(200, {"attempt": submit(h.body())}) or True
        except LookupError as ex:
            return h.send(404, {"error": str(ex)}) or True
        except ValueError as ex:
            return h.send(400, {"error": str(ex)}) or True
    if p == "/api/grammar/pattern/check_audio" and method == "POST":
        try:
            return h.send(200, {"attempt": submit_audio(h, q)}) or True
        except LookupError as ex:
            return h.send(404, {"error": str(ex)}) or True
        except ValueError as ex:
            return h.send(400, {"error": str(ex)}) or True
    if p == "/api/grammar/pattern/audio" and method == "GET":
        return send_audio(h, q.get("uid") or "") or True
    if p == "/api/grammar/pattern/unseen" and method == "GET":
        return h.send(200, unseen()) or True
    if p == "/api/grammar/pattern/seen" and method == "POST":
        return h.send(200, mark_seen(h.body().get("uids"))) or True
    if p == "/api/grammar/practice" and method == "GET":
        return h.send(200, review(q.get("show") or "all", int(q.get("offset") or 0), min(200, int(q.get("limit") or 50)))) or True
    if p == "/api/grammar/pattern/recheck" and method == "POST":
        a = recheck(str(h.body().get("uid") or ""))
        return h.send(200 if a else 404, {"attempt": a} if a else {"error": "no such attempt"}) or True
    return False
