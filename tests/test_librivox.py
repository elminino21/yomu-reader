"""Unit tests for ＋ LibriVox (librivox.py). No network: the LibriVox API, archive.org and Gutenberg are faked, and
everything is written to a throwaway folder (database, audiobook folder).

    python3 tests/test_librivox.py        (or: python3 -m unittest tests/test_librivox.py)
"""
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import types
import unittest
import urllib.error
import urllib.parse
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import audiobooks  # noqa: E402
import jobs  # noqa: E402
import librivox  # noqa: E402


def book(i, title, lang, last="Autor", first="Um", secs=3600, n=2, src=""):
    return {"id": str(i), "title": title, "language": lang, "totaltime": "1:00:00", "totaltimesecs": secs,
            "num_sections": str(n), "authors": [{"first_name": first, "last_name": last}], "url_text_source": src,
            "url_zip_file": f"https://archive.org/compress/b{i}.zip", "url_librivox": f"https://librivox.org/b{i}/"}


CATALOG = [book(1, "Pride and Prejudice", "English"),
           book(2, "Memórias Póstumas de Brás Cubas", "Portuguese", "Assis", "Machado de", src="https://www.gutenberg.org/ebooks/54829"),
           book(3, "Le Petit Chose", "French", "Daudet", "Alphonse"),
           book(4, "Dom Casmurro", "Portuguese", "Assis", "Machado de"),
           book(5, "Don Quijote", "Spanish"),
           book(6, "Multilingual Poetry 12", "Multilingual")]
AUDIO = {f"https://archive.org/download/b/part{i}_64kb.mp3": bytes([i]) * (3000 + i) for i in (1, 2)}
GUTENBERG_TXT = """﻿The Project Gutenberg eBook of Memórias Póstumas
This eBook is for the use of anyone anywhere.
*** START OF THE PROJECT GUTENBERG EBOOK MEMÓRIAS PÓSTUMAS ***

Produced by someone

CAPÍTULO I

Óbito do autor

Algum tempo hesitei se devia abrir estas memórias pelo princípio ou pelo
fim, isto é, se poria em primeiro lugar o meu nascimento ou a minha morte.

CAPÍTULO II

O emplasto

Com efeito, um dia de manhã, estando a passear na chácara, pendurou-se-me
uma ideia no trapézio que eu tinha no cérebro.

*** END OF THE PROJECT GUTENBERG EBOOK MEMÓRIAS PÓSTUMAS ***
Licence text that must not be imported.
"""


class FakeResp(io.BytesIO):
    def __init__(self, data, status=200, length=None):
        super().__init__(data)
        self.status = status
        self.headers = {"Content-Length": str(len(data) if length is None else length)}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class Net:
    """Stands in for urllib.request.urlopen: answers API, audio (with Range), cover and Gutenberg requests."""
    def __init__(self):
        self.calls = []
        self.extended = {}

    def __call__(self, req, timeout=None):
        url = req.full_url
        self.calls.append(url)
        assert "yomu-reader" in req.get_header("User-agent")
        if url.startswith(librivox.API):
            q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).items()}
            if "id" in q:
                if q["id"] not in self.extended:
                    raise urllib.error.HTTPError(url, 404, "nope", {}, None)
                return FakeResp(json.dumps({"books": [self.extended[q["id"]]]}).encode())
            books = CATALOG
            if "title" in q:
                books = [b for b in books if b["title"].lower().startswith(q["title"].lstrip("^").lower())]
            if "author" in q:
                books = [b for b in books if q["author"].lower() in b["authors"][0]["last_name"].lower()]
            off, lim = int(q.get("offset", 0)), int(q.get("limit", 50))
            page = books[off:off + lim]
            if not page:
                raise urllib.error.HTTPError(url, 404, "no audiobooks", {}, None)
            return FakeResp(json.dumps({"books": page}).encode())
        if url in AUDIO:
            data = AUDIO[url]
            rng = req.get_header("Range")
            if rng:
                start = int(rng.split("=")[1].rstrip("-"))
                return FakeResp(data[start:], 206)
            return FakeResp(data)
        if url.endswith("cover.jpg"):
            return FakeResp(b"\xff\xd8jpeg")
        if "gutenberg.org/cache/epub/54829/" in url:
            return FakeResp(GUTENBERG_TXT.encode("utf-8"))
        raise urllib.error.URLError("unexpected url " + url)


def extended(i, title, lang, src=""):
    b = book(i, title, lang, "Assis", "Machado de", src=src)
    b["coverart_jpg"] = "https://archive.org/download/covers/cover.jpg"
    b["sections"] = [{"section_number": str(k), "title": f"Capítulo {k}", "listen_url": f"https://archive.org/download/b/part{k}_64kb.mp3",
                      "language": "English"} for k in (1, 2)]
    return b


class LibriVoxTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="yomu-librivox-test-"))
        self.lib = self.tmp / "audiobooks"
        self.lib.mkdir()
        db_path = self.tmp / "reader.db"
        self.imported = []

        def db():
            con = sqlite3.connect(str(db_path), timeout=10)
            con.row_factory = sqlite3.Row
            return con

        def import_book(name, data, source):
            self.imported.append((name, data.decode("utf-8"), source))
            with db() as c:
                tid = c.execute("INSERT INTO texts(title, source, lang) VALUES(?,?,?)", (name[:-4], source, "pt")).lastrowid
            return {"id": tid, "title": name[:-4], "lang": "pt"}

        self.S = types.SimpleNamespace(DATA=self.tmp / "data", CFG={"audiobook_dirs": [str(self.lib)]}, db=db,
                                       import_book=import_book, HERE=self.tmp)
        self.S.DATA.mkdir()
        with db() as c:
            c.execute("CREATE TABLE texts(id INTEGER PRIMARY KEY, title TEXT, source TEXT, author TEXT, lang TEXT, removed REAL)")
        jobs.setup(db_path)
        audiobooks.setup(self.S, scan=False)
        librivox.setup(self.S)
        self.net = Net()
        librivox._urlopen = self.net
        librivox.time.sleep = lambda s: None          # no polite pauses / retry waits in tests
        librivox.PAGE = 2                               # several catalog pages from the six fake books
        librivox._CAT.update(building=False, error=None)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---- search
    def test_catalog_keeps_only_pt_and_fr(self):
        librivox.build_catalog(pause=0)
        cat = librivox.catalog()
        self.assertEqual(sorted(b["id"] for b in cat["books"]), ["2", "3", "4"])
        self.assertEqual(cat["seen"], 6)
        pt = librivox.search("", "pt")
        self.assertEqual([b["id"] for b in pt["results"]], ["4", "2"])          # browse: newest first
        self.assertTrue(all(b["language"] == "pt" for b in pt["results"]))
        fr = librivox.search("", "fr")
        self.assertEqual([b["title"] for b in fr["results"]], ["Le Petit Chose"])
        self.assertEqual(fr["results"][0]["author"], "Alphonse Daudet")
        # accent-insensitive, title or author, several words
        self.assertEqual([b["id"] for b in librivox.search("memorias bras", "pt")["results"]], ["2"])
        self.assertEqual(len(librivox.search("assis", "pt")["results"]), 2)
        self.assertEqual(librivox.search("quijote", "pt")["results"], [])        # Spanish never shows up
        r = librivox.search("memorias", "pt")["results"][0]
        for k in ("id", "title", "author", "language", "totaltime", "sections", "url_text_source", "url_zip_file", "url_librivox"):
            self.assertIn(k, r)
        self.assertTrue(r["gutenberg"])
        self.assertIsNone(r["in_library"])

    def test_live_search_before_the_catalog_exists(self):
        librivox.CATALOG_MAX_AGE = 1e12               # don't start building in the background here
        try:
            orig = librivox._ensure_catalog
            librivox._ensure_catalog = lambda cat: None
            res = librivox.search("Dom", "pt")
            self.assertEqual(res["source"], "live")
            self.assertEqual([b["id"] for b in res["results"]], ["4"])
            self.assertEqual(librivox.search("Pride", "pt")["results"], [])       # English title: filtered out
            self.assertTrue(any("title=%5EDom" in u or "title=^Dom" in u for u in self.net.calls))
        finally:
            librivox._ensure_catalog = orig

    # ---- queueing
    def test_add_is_idempotent(self):
        a = librivox.add("2")["job"]
        b = librivox.add(2)["job"]
        self.assertEqual(a["job_id"], b["job_id"])
        self.assertEqual(a["state"], "queued")
        self.assertEqual(len(jobs.list_jobs(kind=librivox.JOB_KIND)), 1)
        self.assertIn("2", librivox.job_index())
        with self.assertRaises(ValueError):
            librivox.add("abc")

    # ---- downloading
    def run_job(self, lv, text=True):
        seen = []
        res = librivox.download_job({"id": lv, "text": text}, lambda p=None, m=None, e=None: seen.append((p, m)))
        return res, seen

    def test_download_pt_writes_folder_sidecar_and_library_row(self):
        self.net.extended["2"] = extended(2, "Memórias Póstumas de Brás Cubas", "Portuguese", "https://www.gutenberg.org/ebooks/54829")
        res, seen = self.run_job("2")
        folder = self.lib / "Memórias Póstumas de Brás Cubas - Machado de Assis"
        self.assertTrue(folder.is_dir())
        self.assertFalse(any(p.name.startswith(".librivox-") for p in self.lib.iterdir()))   # staging folder renamed
        names = sorted(f.name for f in folder.iterdir())
        self.assertEqual(names, [".yomu-audiobook.json", "001 Capítulo 1.mp3", "002 Capítulo 2.mp3", "cover.jpg"])
        self.assertEqual((folder / "002 Capítulo 2.mp3").read_bytes(), AUDIO["https://archive.org/download/b/part2_64kb.mp3"])
        sc = json.loads((folder / ".yomu-audiobook.json").read_text(encoding="utf-8"))
        self.assertEqual((sc["title"], sc["author"], sc["lang"], sc["librivox_id"]),
                         ("Memórias Póstumas de Brás Cubas", "Machado de Assis", "pt-BR", "2"))
        self.assertEqual(sc["parts"]["001 Capítulo 1.mp3"], "Capítulo 1")
        self.assertTrue(any(m == "downloading 2/2" for _p, m in seen))
        # the audiobook scanner picked it up with the sidecar's title / author / language
        with self.S.db() as c:
            r = c.execute("SELECT * FROM audiobooks WHERE id=?", (res["ab_id"],)).fetchone()
            parts = c.execute("SELECT title FROM audiobook_parts WHERE ab_id=? ORDER BY part", (res["ab_id"],)).fetchall()
        self.assertEqual((r["title"], r["author"], r["lang"], r["series"]), ("Memórias Póstumas de Brás Cubas", "Machado de Assis", "pt-BR", None))
        self.assertEqual([p["title"] for p in parts], ["Capítulo 1", "Capítulo 2"])
        # the Gutenberg e-book: licence gone, paragraphs unwrapped, headings marked
        self.assertEqual(len(self.imported), 1)
        name, body, source = self.imported[0]
        self.assertEqual(source, "librivox|gutenberg|54829")
        self.assertNotIn("Licence", body)
        self.assertNotIn("Produced by", body)
        self.assertIn("\x01CAPÍTULO I\n", body)
        self.assertIn("pelo princípio ou pelo fim, isto é", body)
        self.assertEqual(res["text_id"], 1)
        with self.S.db() as c:
            self.assertEqual(c.execute("SELECT author FROM texts WHERE id=1").fetchone()[0], "Machado de Assis")
        # now it's in the library: search says so, add doesn't queue again
        librivox.build_catalog(pause=0)
        hit = librivox.search("memorias", "pt")["results"][0]
        self.assertEqual(hit["in_library"], res["ab_id"])
        self.assertEqual(hit["text_id"], 1)
        self.assertEqual(librivox.add("2"), {"in_library": res["ab_id"]})

    def test_download_fr_is_audio_only(self):
        self.net.extended["3"] = extended(3, "Le Petit Chose", "French", "https://www.gutenberg.org/ebooks/54829")
        res, _ = self.run_job("3")
        folder = self.lib / "Le Petit Chose - Machado de Assis"
        self.assertEqual(json.loads((folder / ".yomu-audiobook.json").read_text())["lang"], "fr")
        self.assertNotIn("text_id", res)
        self.assertEqual(self.imported, [])
        with self.S.db() as c:
            self.assertEqual(c.execute("SELECT lang FROM audiobooks WHERE id=?", (res["ab_id"],)).fetchone()[0], "fr")

    def test_other_languages_are_refused(self):
        self.net.extended["1"] = extended(1, "Pride and Prejudice", "English")
        with self.assertRaises(ValueError):
            self.run_job("1")
        self.assertEqual(list(self.lib.iterdir()), [])

    def test_download_resumes_a_partial_file(self):
        url = "https://archive.org/download/b/part1_64kb.mp3"
        dest = self.tmp / "x.mp3"
        Path(str(dest) + ".part").write_bytes(AUDIO[url][:1000])
        librivox.download(url, dest)
        self.assertEqual(dest.read_bytes(), AUDIO[url])
        self.assertFalse(Path(str(dest) + ".part").exists())

    def test_resume_after_a_failed_job(self):
        self.net.extended["4"] = extended(4, "Dom Casmurro", "Portuguese")
        real = self.net.__call__
        broken = {"n": 0}

        def flaky(req, timeout=None):
            if req.full_url.endswith("part2_64kb.mp3"):
                broken["n"] += 1
                raise urllib.error.URLError("connection reset")
            return real(req, timeout)
        librivox._urlopen = flaky
        with self.assertRaises(RuntimeError):
            self.run_job("4")
        stage = self.lib / ".librivox-4"
        self.assertTrue((stage / "001 Capítulo 1.mp3").exists())    # kept for next time
        librivox._urlopen = self.net
        n_before = len(self.net.calls)
        self.run_job("4")
        got = [u for u in self.net.calls[n_before:] if u.endswith(".mp3")]
        self.assertEqual(got, ["https://archive.org/download/b/part2_64kb.mp3"])   # part 1 not downloaded again
        self.assertTrue((self.lib / "Dom Casmurro - Machado de Assis" / "002 Capítulo 2.mp3").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
