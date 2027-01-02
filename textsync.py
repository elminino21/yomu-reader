"""🎧 Read-along for books in alphabetic languages (🇧🇷 Portuguese): line up an audiobook with a book's sentences.

The same idea as audiosync.py (Japanese, kana by kana), with letters instead of kana: both the book and the Whisper
transcript become one stream of plain letters (lower case, accents dropped, so "não" / "nao" and "Ação" / "acao"
match), matched in order a window at a time (align(), shared with audiosync.py). Each sentence gets the part +
start/end where it is spoken and each word its own start/end. Results go to the same book_sync / book_audio tables
the reader already plays from, so the sentences light up like the Japanese read-along books.

The transcripts are the audiobook's own Whisper transcripts (audiobook_trans: segments {s, e, t} per part, no word
times): a letter's time is spread evenly over its segment. LibriVox intro / outro lines ("Esta é uma gravação
LibriVox…") are dropped before matching.
"""
import json
import re
import time
import unicodedata
from difflib import SequenceMatcher

WORD = re.compile(r"\w+", re.U)
# LibriVox's spoken boilerplate at the start / end of every section (Portuguese, French, English)
BOILER = re.compile(r"librivox|dom[ií]nio p[uú]blico|domaine public|public domain|volunt[aá]ri|b[eé]n[eé]vole|"
                    r"gravad[oa] por|gravação|lid[oa] por|enregistr|recorded by|for more information|para mais informa|"
                    r"pour plus d.informations|fim d[oae]s? cap[ií]tulo|fin du chapitre|end of (?:chapter|section)", re.I)
EDGE_S = 75            # boilerplate is only looked for this close to the start / end of a part


def fold(ch):
    """One character → its plain lower-case letters ('' for punctuation): 'Ç' → 'c', 'ã' → 'a'."""
    if not ch.isalnum():
        return ""
    return "".join(x for x in unicodedata.normalize("NFKD", ch.lower()) if not unicodedata.combining(x) and x.isalnum())


JA = re.compile(r"[ぁ-ゖァ-ヺ一-龯々]")


def letters_of(text, tok=None):
    """-> [(letter, word_begin, word_end, pos)] for a sentence (offsets are characters into the sentence; pos is where
    the letter sits, for spreading a segment's time over it). Japanese (tok = server.tokenize): each word's kana
    reading, so the book's kanji and Whisper's don't have to agree, and words are real words (there are no spaces)."""
    out = []
    if tok is not None and JA.search(text):
        for surf, reading, _n, _d, pos, b, e in tok(text):
            if pos in ("補助記号", "空白"):
                continue
            k = "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in (reading if reading and reading != "キゴウ" else surf))
            k = [c for c in k if "ぁ" <= c <= "ゖ" or c == "ー" or c.isdigit()]
            for j, c in enumerate(k):
                out.append((c, b, e, b + (e - b) * j / len(k)))
        return out
    for m in WORD.finditer(text):
        for j, ch in enumerate(m.group(0)):
            for x in fold(ch):
                out.append((x, m.start(), m.end(), m.start() + j))
    return out


def book_stream(chapters, split, tok=None):
    """chapters: [(idx, body)]; split: the reader's own sentence splitter (so the indexes match what it shows)."""
    chars, src = [], []
    for idx, body in chapters:
        for si, (_p, sent) in enumerate(split(body)):
            for k, b, e, _pos in letters_of(sent, tok):
                chars.append(k)
                src.append((idx, si, b, e))
    return "".join(chars), src


def clean_segments(segs, dur=None):
    """Drop LibriVox's spoken intro / outro near the edges of a part."""
    end = dur or max([s["e"] for s in segs] + [0])
    return [s for s in segs if not ((s["s"] < EDGE_S or s["e"] > end - EDGE_S) and BOILER.search(s["t"]))]


def transcript_stream(parts, tok=None):
    """parts: [[{s, e, t}, …] per part] → (letters, [(part, time)]), a letter's time spread over its segment."""
    chars, times = [], []
    for part, segs in enumerate(parts):
        for sg in segs:
            text = sg["t"]
            n = max(1, len(text))
            ws = sg.get("w")
            ct = None
            if ws:                                   # word times when there are any (audiosync's format)
                ct, cur = [None] * len(text), 0
                for w0, w1, w in ws:
                    w = w.strip()
                    at = text.find(w, cur) if w else -1
                    if at < 0:
                        continue
                    for j in range(len(w)):
                        ct[at + j] = w0 + (w1 - w0) * j / max(1, len(w))
                    cur = at + len(w)
                last = sg["s"]
                for j in range(len(ct)):
                    ct[j] = last if ct[j] is None else ct[j]
                    last = ct[j]
            for k, _b, _e, p in letters_of(text, tok):     # each letter its own time: where it sits in the segment
                t = ct[min(int(p), len(ct) - 1)] if ct else sg["s"] + (sg["e"] - sg["s"]) * p / n
                chars.append(k)
                times.append((part, t))
    return "".join(chars), times


def align(B, T, Ttime, win=400, log=None):
    """-> list (len(B)) of (part, time) or None, matching T onto B in order, a window at a time."""
    got = [None] * len(B)
    pos, fails, done = 0, 0, 0
    t_start = time.time()
    for start in range(0, len(T), win):
        tw = T[start:start + win]
        lo = max(0, pos - 300)
        hi = min(len(B), pos + win * 4 + 3000 * (1 + fails * 8))
        sm = SequenceMatcher(None, tw, B[lo:hi], autojunk=False)
        blocks = [m for m in sm.get_matching_blocks() if m.size >= 5]
        matched = sum(m.size for m in blocks)
        if matched < len(tw) * 0.3:
            fails += 1                     # narration not in the book (intro, credits) or lost: look wider next time
            continue
        fails = 0
        for m in blocks:
            for k in range(m.size):
                got[lo + m.b + k] = Ttime[start + m.a + k]
        pos = lo + blocks[-1].b + blocks[-1].size
        done += 1
        if log and done % 100 == 0:
            log(start / max(1, len(T)), f"  {start * 100 // len(T)}%  ({time.time() - t_start:.0f}s)")
    return got


def rows_from(got, src, durs, tid):
    """Matched letters → book_sync rows (text_id, chapter, idx, part, t0, t1, marks) and the number of sentences."""
    sent, words = {}, {}
    for i, g in enumerate(got):
        if g is None:
            continue
        ch, si, b, e = src[i]
        sent.setdefault((ch, si), []).append(g)
        words.setdefault((ch, si, b, e), []).append(g)
    order = sorted({(s[0], s[1]) for s in src})
    t0s, last = {}, (-1, -1.0)
    for key in order:                      # a sentence starts at its earliest matched letter; never jump back
        g = sent.get(key)
        if not g or len(g) < 3:
            continue
        ps = [p for p, _ in g]
        part = max(set(ps), key=ps.count)
        t = min(tt for p, tt in g if p == part)
        if (part, t) < last:
            continue
        t0s[key] = (part, t)
        last = (part, t)
    by_sent = {}
    for (ch, si, b, e), g in words.items():
        by_sent.setdefault((ch, si), []).append((b, e, g))
    rows, keys = [], [k for k in order if k in t0s]
    for n, key in enumerate(keys):
        part, t0 = t0s[key]
        nxt = t0s[keys[n + 1]] if n + 1 < len(keys) else None
        t1 = nxt[1] if nxt and nxt[0] == part else max([tt for p, tt in sent[key] if p == part] + [t0]) + 1.2
        if part < len(durs) and durs[part]:
            t1 = min(t1, durs[part])
        marks = []
        for b, e, g in by_sent.get(key, []):
            ts = [tt for p, tt in g if p == part and t0 - 0.5 <= tt <= t1 + 0.5]
            if ts:
                marks.append([b, e, round(min(ts), 2), round(max(ts) + 0.25, 2)])
        marks.sort()
        for j in range(len(marks) - 1):    # a word lasts until the next one starts
            marks[j][3] = max(marks[j][2] + 0.05, min(marks[j][3], marks[j + 1][2]))
        rows.append((tid, key[0], key[1], part, round(t0, 2), round(t1, 2), json.dumps(marks)))
    return rows, len(order)


def build(c, tid, split, parts, paths, durs, log=None, tok=None):
    """Align the book `tid` with the audio parts (transcript segments per part) and store it for the reader.
    tok: the Japanese tokenizer (booksync), for kana matching and real word boundaries. -> (sentences timed, total)."""
    chapters = [(r[0], r[1]) for r in c.execute("SELECT idx, body FROM chapters WHERE text_id=? ORDER BY idx", (tid,))]
    B, src = book_stream(chapters, split, tok)
    T, Ttime = transcript_stream([clean_segments(segs, durs[i] if i < len(durs) else None) for i, segs in enumerate(parts)], tok)
    got = align(B, T, Ttime, log=log)
    rows, total = rows_from(got, src, durs, tid)
    c.execute("DELETE FROM book_sync WHERE text_id=?", (tid,))
    c.executemany("INSERT INTO book_sync(text_id, chapter, idx, part, t0, t1, marks) VALUES(?,?,?,?,?,?,?)", rows)
    c.execute("DELETE FROM book_audio WHERE text_id=?", (tid,))
    c.executemany("INSERT INTO book_audio(text_id, part, path, dur) VALUES(?,?,?,?)",
                  [(tid, i, str(p), durs[i]) for i, p in enumerate(paths)])
    return len(rows), total
