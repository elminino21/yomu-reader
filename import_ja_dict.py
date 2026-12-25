#!/usr/bin/env python3
"""Japanese–Japanese dictionary for the reader's 日本語で説明 view.

usage: python import_ja_dict.py kty-ja-ja.zip [out.db]
The zip is the Yomitan "kty-ja-ja" dictionary (Japanese Wiktionary via kaikki.org, CC BY-SA 4.0):
https://github.com/yomidevs/kaikki-to-yomitan . Writes <data>/dict_ja.db (term, reading, pos, glosses, examples)."""
import json, sqlite3, sys, zipfile
from pathlib import Path


def texts(n, out, skip=("backlink", "details-entry-examples")):
    if isinstance(n, str):
        out.append(n)
    elif isinstance(n, list):
        for x in n:
            texts(x, out, skip)
    elif isinstance(n, dict) and (n.get("data") or {}).get("content") not in skip:
        texts(n.get("content"), out, skip)


def entry(defs):
    gl, ex = [], []
    for d in defs:
        sc = d.get("content") if isinstance(d, dict) else d
        lis = []
        def find(n):
            if isinstance(n, dict):
                if (n.get("data") or {}).get("content") == "glosses":
                    lis.extend(x for x in (n.get("content") or []) if isinstance(x, dict))
                    return
                if (n.get("data") or {}).get("content") == "example-sentence-a":
                    t = []; texts(n.get("content"), t); ex.append("".join(t))
                find(n.get("content"))
            elif isinstance(n, list):
                for x in n: find(x)
        find(sc)
        for li in lis:
            t = []; texts(li, t)
            s = "".join(t).strip()
            if s: gl.append(s)
        if not lis and isinstance(sc, str):
            gl.append(sc)
    return gl, ex[:2]


def main():
    src = Path(sys.argv[1])
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else None
    if out is None:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import server
        out = server.DATA / "dict_ja.db"
    tmp = out.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    c = sqlite3.connect(tmp)
    c.execute("CREATE TABLE term(term TEXT, reading TEXT, pos TEXT, glosses TEXT, examples TEXT)")
    z = zipfile.ZipFile(src); n = 0
    for name in sorted(x for x in z.namelist() if x.startswith("term_bank")):
        rows = []
        for e in json.loads(z.read(name)):
            gl, ex = entry(e[5])
            if gl:
                rows.append((e[0], e[1] or "", e[3] or "", json.dumps(gl, ensure_ascii=False), json.dumps(ex, ensure_ascii=False)))
        c.executemany("INSERT INTO term VALUES(?,?,?,?,?)", rows); n += len(rows)
    c.execute("CREATE INDEX term_t ON term(term)"); c.execute("CREATE INDEX term_r ON term(reading)")
    c.commit(); c.close(); tmp.replace(out)
    print(f"{n} entries -> {out}")


if __name__ == "__main__":
    main()
