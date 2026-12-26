"""Unit tests for the 🎧 listening log (listening.py + the audiobook place hook). No server, no real data: a throwaway
SQLite file with made-up texts and audiobooks.

    python3 -m unittest tests/test_listen.py
"""
import os
import sqlite3
import sys
import tempfile
import time
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import listening  # noqa: E402


def make_server(path):
    """A stand-in for the server module: db(), chapter_sentences(), MULTI."""
    S = types.SimpleNamespace(MULTI=("book", "manga"))

    def db():
        con = sqlite3.connect(path, timeout=10)
        con.row_factory = sqlite3.Row
        return con

    def chapter_sentences(c, tid, ch):
        r = c.execute("SELECT body FROM chapters WHERE text_id=? AND idx=?", (tid, ch)).fetchone()
        return [x for x in (r[0] if r else "").split("|") if x]

    S.db, S.chapter_sentences = db, chapter_sentences
    with db() as c:
        c.executescript("""
        CREATE TABLE texts(id INTEGER PRIMARY KEY, title TEXT, kind TEXT, body TEXT);
        CREATE TABLE chapters(text_id INTEGER, idx INTEGER, title TEXT, body TEXT, PRIMARY KEY(text_id, idx));
        CREATE TABLE reads(text_id INTEGER, chapter INTEGER, idx INTEGER, ts REAL, chars INTEGER, words INTEGER, level TEXT);
        CREATE TABLE audiobooks(id INTEGER PRIMARY KEY, key TEXT, title TEXT, lang TEXT, rate REAL, finished REAL);
        CREATE TABLE audiobook_parts(ab_id INTEGER, part INTEGER, path TEXT, dur REAL, PRIMARY KEY(ab_id, part));
        CREATE TABLE audiobook_pos(ab_id INTEGER PRIMARY KEY, part INTEGER, t REAL, ts REAL, device TEXT);
        INSERT INTO texts VALUES(1, 'Test book', 'book', '');
        INSERT INTO chapters VALUES(1, 0, 'One', 'あいう えお。|かきくけこさしすせそ。|たちつ。');
        INSERT INTO audiobooks VALUES(10, 'k10', 'English book', 'en', 1.0, NULL);
        INSERT INTO audiobooks VALUES(11, 'k11', 'French course', 'fr', 1.5, NULL);
        INSERT INTO audiobooks VALUES(12, 'k12', 'Japanese audiobook', 'ja', NULL, NULL);
        INSERT INTO audiobook_parts VALUES(10, 0, 'a', 600), (10, 1, 'b', 600), (11, 0, 'c', 1200), (12, 0, 'd', 3000);
        """)
    return S


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.S = make_server(os.path.join(self.dir.name, "t.db"))
        listening.setup(self.S)

    def tearDown(self):
        self.dir.cleanup()

    def q(self, sql, *a):
        with self.S.db() as c:
            return c.execute(sql, a).fetchall()

    def place(self, ab, part, t, ts, device="mac", rate=None, seek=False):
        """What audiobooks.set_position does: log progress, then store the place (newest wins)."""
        with self.S.db() as c:
            got = listening.ab_progress(c, ab, part, t, ts, device, rate, seek)
            old = c.execute("SELECT ts FROM audiobook_pos WHERE ab_id=?", (ab,)).fetchone()
            if not old or old[0] <= ts:
                c.execute("INSERT OR REPLACE INTO audiobook_pos VALUES(?,?,?,?,?)", (ab, part, t, ts, device))
        return got


class Schema(Base):
    def test_setup_is_idempotent_and_migrates(self):
        with self.S.db() as c:
            c.execute("DROP TABLE listens")
            c.execute("CREATE TABLE listens(id INTEGER PRIMARY KEY, kind TEXT, ts REAL)")   # an older, smaller table
            c.execute("INSERT INTO listens(kind, ts) VALUES('readalong', 1)")
        listening.setup(self.S)
        listening.setup(self.S)
        cols = {r[1] for r in self.q("PRAGMA table_info(listens)")}
        self.assertTrue({"kind", "text_id", "ab_id", "chapter", "idx", "lang", "seconds", "chars", "ts", "uid"} <= cols)
        self.assertEqual(len(self.q("SELECT * FROM listens")), 1)


class ReadAlong(Base):
    def item(self, idx, uid, **kw):
        return {"uid": uid, "kind": "readalong", "text_id": 1, "chapter": 0, "idx": idx, "seconds": 2.5, "ts": time.time(), **kw}

    def test_items_logged_with_server_side_chars(self):
        r = listening.add_items([self.item(0, "a"), self.item(1, "b", chars=999)])
        self.assertEqual(r["added"], 2)
        rows = self.q("SELECT idx, chars, lang, kind FROM listens ORDER BY idx")
        self.assertEqual([(x[0], x[1]) for x in rows], [(0, 6), (1, 11)])     # spaces don't count; client chars ignored
        self.assertTrue(all(x[2] == "ja" and x[3] == "readalong" for x in rows))

    def test_resend_counts_once(self):
        listening.add_items([self.item(0, "same")])
        r = listening.add_items([self.item(0, "same"), self.item(2, "new")])
        self.assertEqual((r["added"], r["skipped"]), (1, 1))
        self.assertEqual(len(self.q("SELECT * FROM listens")), 2)

    def test_bad_items_rejected(self):
        r = listening.add_items([self.item(0, "x", kind="audiobook"), self.item(0, "y", seconds=0),
                                 self.item(0, "z", seconds=10_000), {"uid": "w", "idx": 1}])
        self.assertEqual(r["added"], 0)
        self.assertEqual(len(r["errors"]), 4)

    def test_shadow_kind(self):
        listening.add_items([self.item(2, "s", kind="shadow")])
        self.assertEqual(self.q("SELECT kind, chars FROM listens")[0][:], ("shadow", 4))

    def test_never_touches_reading(self):
        listening.add_items([self.item(i, f"u{i}") for i in range(3)])
        self.place(10, 0, 0, 1000)
        self.place(10, 0, 10, 1010)
        self.assertEqual(self.q("SELECT COUNT(*) FROM reads")[0][0], 0)


class Audiobook(Base):
    def secs(self, ab=None):
        sql = "SELECT COALESCE(SUM(seconds), 0) FROM listens WHERE kind='audiobook'" + (f" AND ab_id={int(ab)}" if ab else "")
        return self.q(sql)[0][0]

    def test_forward_progress_counts(self):
        self.assertEqual(self.place(10, 0, 100, 1000), 0)        # first place: nothing to compare with
        self.assertEqual(self.place(10, 0, 110, 1010), 10)
        self.assertEqual(self.place(10, 0, 120, 1020), 10)
        r = self.q("SELECT lang, chapter FROM listens")[0]
        self.assertEqual((r[0], r[1]), ("en", 0))

    def test_capped_at_wall_clock(self):
        self.place(10, 0, 100, 1000)
        self.assertEqual(self.place(10, 0, 115, 1010), 10)       # 15 s of audio in 10 s (1.5x, no rate sent)

    def test_seek_jump_ignored(self):
        self.place(10, 0, 100, 1000)
        self.assertEqual(self.place(10, 0, 300, 1010), 0)        # 200 s in 10 s: a seek
        self.assertEqual(self.place(10, 0, 310, 1020), 10)       # then normal listening again from the new place

    def test_backwards_ignored(self):
        self.place(10, 0, 100, 1000)
        self.assertEqual(self.place(10, 0, 80, 1010), 0)

    def test_seek_flag(self):
        self.place(10, 0, 100, 1000)
        self.assertEqual(self.place(10, 0, 105, 1010, seek=True), 0)
        self.assertEqual(self.place(10, 0, 115, 1020), 10)

    def test_speed_turns_audio_into_listening_time(self):
        self.place(11, 0, 0, 1000)
        self.assertEqual(self.place(11, 0, 15, 1010), 10)        # stored speed 1.5: 15 s of audio = 10 s
        self.assertEqual(self.place(11, 0, 35, 1020, rate=2), 10)  # speed sent with the place wins
        self.assertEqual(self.q("SELECT DISTINCT lang FROM listens")[0][0], "fr")

    def test_across_parts(self):
        self.place(10, 0, 590, 1000)
        self.assertEqual(self.place(10, 1, 5, 1015), 15)

    def test_long_pause_counts_only_progress(self):
        self.place(10, 0, 100, 1000)
        self.assertEqual(self.place(10, 0, 130, 1000 + 3600), 30)

    def test_offline_queue_single_late_event(self):
        """The phone keeps only its newest offline place: one hour of listening arrives as one update."""
        self.place(12, 0, 0, 1000, device="phone")
        self.assertEqual(self.place(12, 0, 3000, 1000 + 3100, device="phone", rate=1), 3000)
        self.assertEqual(self.q("SELECT lang FROM listens")[0][0], "ja")

    def test_other_device_moved_the_place(self):
        """The Mac's old place is a week old; the phone listened since. Opening on the Mac at the phone's place
        must not count the phone's progress again."""
        self.place(10, 0, 100, 1000, device="mac")
        self.place(10, 0, 100, 500_000, device="phone")
        self.place(10, 0, 400, 500_300, device="phone")
        self.assertEqual(self.secs(), 300)
        self.assertEqual(self.place(10, 0, 400, 900_000, device="mac"), 0)
        self.assertEqual(self.place(10, 0, 410, 900_010, device="mac"), 10)

    def test_real_set_position_hook(self):
        import audiobooks
        old = getattr(audiobooks, "S", None)
        audiobooks.S = self.S
        try:
            audiobooks.set_position(10, 0, 50, 2000, "mac")
            audiobooks.set_position(10, 0, 60, 2010, "mac", rate=1)
            audiobooks.set_position(10, 0, 70, 2020, "mac", seek=True)
            self.assertEqual(self.secs(10), 10)
            self.assertEqual(self.q("SELECT t FROM audiobook_pos WHERE ab_id=10")[0][0], 70)
        finally:
            audiobooks.S = old


class Stats(Base):
    def test_split_and_periods(self):
        now = time.time()
        listening.add_items([{"uid": "a", "kind": "readalong", "text_id": 1, "idx": 1, "seconds": 120, "ts": now}])
        self.place(10, 0, 0, now - 20)
        self.place(10, 0, 20, now - 0.0)                              # 20 s English today
        self.place(12, 0, 0, now - 3 * 86400 - 60)
        self.place(12, 0, 60, now - 3 * 86400)                        # 60 s Japanese audiobook 3 days ago
        self.place(11, 0, 0, now - 10 * 86400 - 15)
        self.place(11, 0, 15, now - 10 * 86400, rate=1)               # 15 s French last week
        st = listening.stats(30, now=now)
        self.assertEqual(st["today"]["seconds"], 140)
        self.assertEqual(st["today"]["ja_seconds"], 120)
        self.assertEqual(st["today"]["other_seconds"], 20)
        self.assertEqual(st["week"]["seconds"], 200)
        self.assertEqual(st["week"]["ja_seconds"], 180)
        self.assertEqual(st["week"]["by_lang"], {"ja": 180, "en": 20})
        self.assertEqual(st["last_week"]["by_lang"], {"fr": 15})
        self.assertEqual(st["total"]["seconds"], 215)
        self.assertEqual(st["week"]["chars"], 11)                     # characters heard: read-along only
        self.assertEqual(st["week"]["sentences"], 1)
        self.assertEqual(st["total"]["days"], 3)
        self.assertEqual(len(st["series"]), 30)
        self.assertEqual(st["series"][-1]["ja"], 120)
        self.assertEqual(st["series"][-1]["other"], 20)
        kinds = {r["kind"] for r in st["log"]}
        self.assertEqual(kinds, {"readalong", "audiobook"})
        self.assertIn("Test book", {r["title"] for r in st["log"]})

    def test_empty(self):
        st = listening.stats(14)
        self.assertEqual(st["total"]["seconds"], 0)
        self.assertEqual(st["days"], {})


if __name__ == "__main__":
    unittest.main()
