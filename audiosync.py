#!/usr/bin/env python3
"""🎧 Audiobook read-along: line up an audiobook with its EPUB, sentence by sentence and word by word.

usage:
  .venv/bin/python audiosync.py BOOK.epub --audio PART1.mp3 [PART2.mp3 …] --transcripts PART1.json [PART2.json …]

The transcripts come from Whisper with word timestamps (one JSON per audio part, same order):
  {"segments": [{"s": start, "e": end, "t": text, "w": [[start, end, word], …]}, …]}

Both the book and the transcript are turned into kana readings (so 魔導師 / 魔道士 or a different kanji choice
don't matter) and matched in order, a window at a time. Each sentence gets the part + start/end where it is
spoken, and each word its own start/end (for the word-by-word highlight). Sentences the narrator skipped or
that couldn't be matched get no time; the reader just doesn't highlight those.
"""
import argparse, json, re, subprocess, sys, time
from difflib import SequenceMatcher
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import server as S  # noqa: E402

KANA = re.compile(r"[ぁ-ゖー]")


def kana_of(text):
    """-> list of (kana_char, token_begin, token_end) for the text."""
    out = []
    for surf, reading, _norm, _dic, pos, b, e in S.tokenize(text):
        if pos in ("補助記号", "空白"):
            continue
        k = S.hira(reading if reading and reading != "キゴウ" else surf)
        for ch in k:
            if KANA.match(ch):
                out.append((ch, b, e))
    return out


def book_stream(c, tid):
    """Every kana of the book in order, with where it came from (chapter, sentence, token begin/end)."""
    chars, src = [], []
    for ch in c.execute("SELECT idx, body FROM chapters WHERE text_id=? ORDER BY idx", (tid,)).fetchall():
        for si, (_p, sent) in enumerate(S.split_sentences(ch["body"])):
            for k, b, e in kana_of(sent):
                chars.append(k); src.append((ch["idx"], si, b, e))
    return "".join(chars), src


def transcript_stream(parts):
    """Every kana of the transcripts in order, with (part, time)."""
    chars, times = [], []
    for part, segs in enumerate(parts):
        for sg in segs:
            text = sg["t"]
            # a time for each character of the segment text, from Whisper's words
            ct = [None] * len(text)
            cur = 0
            for w0, w1, w in sg.get("w") or []:
                w = w.strip()
                if not w:
                    continue
                at = text.find(w, cur)
                if at < 0:
                    continue
                n = len(w)
                for j in range(n):
                    ct[at + j] = w0 + (w1 - w0) * (j / max(1, n))
                cur = at + n
            # fill gaps from the segment's start/end
            last = sg["s"]
            for j in range(len(ct)):
                if ct[j] is None:
                    ct[j] = last
                last = ct[j]
            for k, b, e in kana_of(text):
                t0 = ct[min(b, len(ct) - 1)] if ct else sg["s"]
                chars.append(k); times.append((part, t0))
    return "".join(chars), times


def align(B, T, Ttime, win=400):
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
        if done % 100 == 0:
            print(f"  {start * 100 // len(T)}%  ({time.time() - t_start:.0f}s)", flush=True)
    return got


def build(c, tid, parts_json, audio_paths):
    B, src = book_stream(c, tid)
    T, Ttime = transcript_stream([json.load(open(p))["segments"] for p in parts_json])
    print(f"book: {len(B):,} kana · audio: {len(T):,} kana")
    got = align(B, T, Ttime)
    # gather per sentence and per word
    sent, words = {}, {}
    for i, g in enumerate(got):
        if g is None:
            continue
        ch, si, b, e = src[i]
        sent.setdefault((ch, si), []).append(g)
        words.setdefault((ch, si, b, e), []).append(g)
    order = sorted({(s[0], s[1]) for s in src})
    # sentence start = its earliest matched kana (same part); keep them in order, drop ones that jump back
    t0s, last = {}, (-1, -1.0)
    for key in order:
        g = sent.get(key)
        if not g or len(g) < 2:
            continue
        part = max(set(p for p, _ in g), key=[p for p, _ in g].count)
        t = min(tt for p, tt in g if p == part)
        if (part, t) < last:
            continue
        t0s[key] = (part, t); last = (part, t)
    durs = [float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(a)],
                                 capture_output=True, text=True).stdout.strip() or 0) for a in audio_paths]
    rows, keys = [], [k for k in order if k in t0s]
    for n, key in enumerate(keys):
        part, t0 = t0s[key]
        nxt = t0s[keys[n + 1]] if n + 1 < len(keys) else None
        if nxt and nxt[0] == part:
            t1 = nxt[1]
        else:
            t1 = max([tt for p, tt in sent[key] if p == part] + [t0]) + 1.2
        t1 = min(t1, durs[part] or t1)
        marks = []
        for (ch, si, b, e), g in words.items():
            if (ch, si) != key:
                continue
            ts = [tt for p, tt in g if p == part and t0 - 0.5 <= tt <= t1 + 0.5]
            if ts:
                marks.append([b, e, round(min(ts), 2), round(max(ts) + 0.25, 2)])
        marks.sort()
        for j in range(len(marks) - 1):          # a word lasts until the next one starts
            marks[j][3] = max(marks[j][2] + 0.05, min(marks[j][3], marks[j + 1][2]))
        rows.append((tid, key[0], key[1], part, round(t0, 2), round(t1, 2), json.dumps(marks)))
    total = len(order)
    print(f"timed {len(rows):,} of {total:,} sentences ({len(rows) * 100 // max(1, total)}%)")
    c.execute("DELETE FROM book_sync WHERE text_id=?", (tid,))
    c.executemany("INSERT INTO book_sync(text_id, chapter, idx, part, t0, t1, marks) VALUES(?,?,?,?,?,?,?)", rows)
    c.execute("DELETE FROM book_audio WHERE text_id=?", (tid,))
    c.executemany("INSERT INTO book_audio(text_id, part, path, dur) VALUES(?,?,?,?)",
                  [(tid, i, str(Path(a).resolve()), durs[i]) for i, a in enumerate(audio_paths)])
    return len(rows), total


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("epub")
    ap.add_argument("--audio", nargs="+", required=True)
    ap.add_argument("--transcripts", nargs="+", required=True)
    a = ap.parse_args()
    if len(a.audio) != len(a.transcripts):
        ap.error(f"{len(a.audio)} audio files but {len(a.transcripts)} transcripts: give one transcript per audio part, same order")
    S.init_db()
    epub = Path(a.epub).expanduser()
    r = S._import_book_file(epub)
    tid = r["id"]
    print(("already in the library" if r.get("existing") else "imported") + f": #{tid} {r.get('title', '')}")
    with S.db() as c:
        c.execute("INSERT OR REPLACE INTO book_files(text_id, path) VALUES(?,?)", (tid, str(epub.resolve())))
    S.cover_file(tid)
    with S.db() as c:
        build(c, tid, a.transcripts, a.audio)
    print("done")


if __name__ == "__main__":
    main()
