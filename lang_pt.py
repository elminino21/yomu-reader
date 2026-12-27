"""🇧🇷 Brazilian Portuguese in the reader (texts.lang = 'pt').

Japanese stays the main language and keeps its own code path; this module is only used for texts whose language is
Portuguese:
  * sentences: split on . ! ? … (abbreviations like Sr./Dra./pág. don't end a sentence; dialogue lines are paragraphs)
  * words: spaCy pt_core_news_md (lemma, part of speech, morphology) — loaded on first use, only in the process that
    needs it
  * known words: your own marks only, stored as "pt:<lemma>" in the words table (no Japanese word can collide)
  * grammar: grammar_pt.json — the A1→B2 points of the 🇧🇷 Anki deck, each with spaCy Matcher patterns / a regex
    (tests/test_grammar_pt.py checks every rule against its own right and near-miss sentences)
  * dictionary: dict_pt.db built by import_pt_dict.py from Wiktionary (kaikki.org): Spanish glosses first,
    English when there is no Spanish one
  * speech: macOS's offline Brazilian voice (Luciana) for sentence and word audio, cached as mp3
Reading Portuguese never adds to the Japanese numbers: reads rows carry lang='pt' and the Japanese stats read the
reads_ja view.
"""
import hashlib
import json
import re
import sqlite3
import subprocess
import threading
from pathlib import Path

HERE = Path(__file__).parent
GRAMMAR_FILE = HERE / "grammar_pt.json"
MODEL = "pt_core_news_md"
VOICE = "Luciana"
LANG = "pt"
KEY = "pt:"                       # prefix of Portuguese words in the shared words table

_nlp = None
_lock = threading.Lock()
_JA = re.compile(r"[぀-ヿ一-鿿]")
_PT_HINTS = re.compile(r"\b(não|você|também|então|está|são|é|uma|para|com|mais|muito|isso|ção|ções|ões)\b|ção\b|ões\b|[ãõ]", re.I)


def nlp():
    global _nlp
    with _lock:
        if _nlp is None:
            import spacy
            _nlp = spacy.load(MODEL, exclude=["ner"])
    return _nlp


def available():
    try:
        import importlib.util
        return importlib.util.find_spec(MODEL) is not None or importlib.util.find_spec("spacy") is not None
    except Exception:  # noqa: BLE001
        return False


def looks_pt(text):
    """True for Portuguese prose (no Japanese at all, several Portuguese marks in the first lines)."""
    head = (text or "")[:4000]
    if not head.strip() or _JA.search(head):
        return False
    return len(_PT_HINTS.findall(head)) >= max(3, len(head) // 400)


# ---------------------------------------------------------------- sentences

_ABBR = {"sr", "sra", "srta", "dr", "dra", "prof", "profa", "exa", "ex", "av", "pág", "págs", "p", "pp", "vol", "cap", "fig",
         "etc", "obs", "nº", "n", "tel", "km", "min", "máx", "séc", "jr", "st", "sto", "sta", "dept", "ltda", "cia", "ed"}
_CUT = re.compile(r'([.!?…]+["”’»)\]]*)\s+(?=["“‘«(\[—–-]?\s*[A-ZÁÀÂÃÉÊÍÓÔÕÚÇ0-9¿¡])')


def split_sentences(text):
    """-> list of (paragraph_no, sentence), like server.split_sentences for Japanese."""
    out = []
    paras = [p.strip() for p in re.split(r"\n+", (text or "").replace("\r", "")) if p.strip()]
    for pno, p in enumerate(paras):
        start = 0
        for m in _CUT.finditer(p):
            before = p[start:m.start(1)]
            last = re.findall(r"(\w+)$", before)
            if m.group(1) == "." and last and (last[0].lower() in _ABBR or len(last[0]) == 1 and last[0].isupper()):
                continue                       # "Sr. Silva", "J. Amado": not the end of a sentence
            s = p[start:m.end(1)].strip()
            if s:
                out.append((pno, s))
            start = m.end()
        if p[start:].strip():
            out.append((pno, p[start:].strip()))
    return out


# ---------------------------------------------------------------- words

WORD_POS = {"NOUN", "VERB", "ADJ", "ADV", "AUX", "PRON", "DET", "ADP", "CCONJ", "SCONJ", "INTJ", "NUM"}
CONTENT = {"NOUN", "VERB", "ADJ", "ADV", "INTJ"}      # what counts toward "how much of this text you know"


def lemma_of(t):
    lem = (t.lemma_ or t.text).lower()
    if " " in lem:                                    # contractions: "no" → lemma "em o"
        lem = t.text.lower()
    return lem


def known_words(c):
    return {r[0][len(KEY):] for r in c.execute("SELECT word FROM words WHERE state='known' AND word LIKE 'pt:%'")}


def render_sentences(sents, known):
    """[sentence] -> [[token dict]] in the same shape the page uses for Japanese (s / b / e / w / d / pos / known),
    with the spaces kept as plain tokens. Proper names are shown plain (not words to learn)."""
    docs = nlp().pipe(sents, batch_size=64)
    out = []
    for doc in docs:
        toks = []
        for t in doc:
            b, e = t.idx, t.idx + len(t.text)
            if t.pos_ in ("PUNCT", "SYM", "SPACE", "X") or not re.search(r"\w", t.text) or t.like_num:
                toks.append({"s": t.text, "b": b, "e": e})
            elif t.pos_ == "PROPN":
                toks.append({"s": t.text, "b": b, "e": e, "w": KEY + t.text, "d": t.text, "pos": "PROPN", "pt": 1,
                             "name": True, "known": True, "st": "name"})
            else:
                lem = lemma_of(t)
                k = lem in known
                toks.append({"s": t.text, "b": b, "e": e, "w": KEY + lem, "d": lem, "pos": t.pos_, "pt": 1,
                             "morph": str(t.morph), "known": k, "st": "known" if k else "unknown",
                             "content": t.pos_ in CONTENT})
            if t.whitespace_:
                toks.append({"s": t.whitespace_})
        out.append(toks)
    return out


def known_pct(sents, known):
    """% of content-word tokens you know (names and function words left out)."""
    n = k = 0
    for doc in nlp().pipe(sents, batch_size=64):
        for t in doc:
            if t.pos_ in CONTENT and re.search(r"\w", t.text):
                n += 1
                k += lemma_of(t) in known
    return round(100 * k / n) if n else None


# ---------------------------------------------------------------- grammar

_gram = {"mtime": None, "points": [], "matcher": None, "rx": {}}


def grammar_points():
    try:
        mt = GRAMMAR_FILE.stat().st_mtime
    except OSError:
        return []
    if _gram["mtime"] != mt:
        from spacy.matcher import Matcher
        pts = json.loads(GRAMMAR_FILE.read_text())
        m = Matcher(nlp().vocab)
        rx = {}
        for p in pts:
            if p.get("patrones"):
                m.add(p["id"], p["patrones"])
            if p.get("regex"):
                rx[p["id"]] = re.compile(p["regex"], re.I)
        _gram.update(mtime=mt, points=pts, matcher=m, rx=rx)
    return _gram["points"]


def match_grammar(sentence, hidden=(), all_points=False):
    """-> [{"id", "point", "level", "meaning", "spans": [[b, e], …]}] for the points found in one sentence.
    Only the compact deck's points ("core": the ones that differ from Spanish) unless all_points; ids in `hidden`
    (dropped with 🙈) are left out."""
    pts = grammar_points()
    if not pts:
        return []
    by_id = {p["id"]: p for p in pts}
    doc = nlp()(sentence)
    spans = {}
    for mid, s, e in _gram["matcher"](doc):
        pid = nlp().vocab.strings[mid]
        spans.setdefault(pid, []).append([doc[s].idx, doc[e - 1].idx + len(doc[e - 1].text)])
    for pid, rx in _gram["rx"].items():
        for m in rx.finditer(sentence):
            if m.end() > m.start():
                spans.setdefault(pid, []).append([m.start(), m.end()])
    out = []
    for pid, sp in spans.items():
        p = by_id.get(pid)
        if p and p.get("no_tras_pronombre"):
            # "de ele se tornar": a reflexive se after a subject pronoun, not "if"
            sp = [x for x in sp if not re.search(r"\b(eu|ele|ela|eles|elas|nós|você|vocês|gente)\s+$", sentence[:x[0]], re.I)
                  or not re.match(r"se\b", sentence[x[0]:], re.I)]
            if not sp:
                continue
        if p and (all_points or (p.get("core") and p.get("resaltar", True))) and pid not in hidden:
            out.append({"id": pid, "point": p["punto"], "level": p["nivel"], "meaning": p.get("significado", ""),
                        "spans": sorted({tuple(x) for x in sp})})
    order = {"A1": 0, "A2": 1, "B1": 2, "B2": 3}
    return sorted(out, key=lambda x: (-order.get(x["level"], 0), x["spans"][0]))


# ---------------------------------------------------------------- dictionary

def define(db_path, lemma, surface=""):
    """dict_pt.db: {"term", "entries": [{"term", "pos", "es": [...], "en": [...]}]}; the surface form is tried too
    (a conjugated verb the tagger didn't lemmatise)."""
    out = {"term": lemma, "entries": []}
    if not Path(db_path).exists():
        out["missing"] = True
        return out
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        keys = [k for k in dict.fromkeys([(lemma or "").lower(), (surface or "").lower()]) if k]
        for k in list(keys):
            for (lem,) in con.execute("SELECT lemma FROM forms WHERE form=? LIMIT 3", (k,)):
                if lem not in keys:
                    keys.append(lem)
        for k in keys:
            rows = con.execute("SELECT word, pos, es, en FROM entry WHERE word=? ORDER BY rank", (k,)).fetchall()
            for w, pos, es, en in rows:
                es, en = json.loads(es or "[]"), json.loads(en or "[]")
                if es or en:
                    out["entries"].append({"term": w, "pos": pos, "es": es[:5], "en": en[:5]})
            if out["entries"]:
                out["term"] = k
                break
    finally:
        con.close()
    out["entries"] = out["entries"][:4]
    return out


# ---------------------------------------------------------------- speech

def tts(cache_dir, text, rate=None):
    """mp3 bytes of the text read by the Brazilian voice (cached). Raises RuntimeError when it can't."""
    text = re.sub(r"\s+", " ", text or "").strip()[:1500]
    if not text:
        raise RuntimeError("nothing to say")
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha1(f"{VOICE}|{rate}|{text}".encode()).hexdigest()
    mp3 = cache_dir / f"{key}.mp3"
    if mp3.exists():
        return mp3.read_bytes()
    aiff = cache_dir / f"{key}.aiff"
    cmd = ["say", "-v", VOICE, "-o", str(aiff)] + (["-r", str(int(rate))] if rate else []) + ["--", text]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=60)
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(aiff), "-ac", "1", "-b:a", "64k", str(mp3)],
                       check=True, capture_output=True, timeout=60)
    except (subprocess.SubprocessError, OSError) as ex:
        raise RuntimeError(f"Brazilian voice failed: {ex}") from ex
    finally:
        aiff.unlink(missing_ok=True)
    return mp3.read_bytes()
