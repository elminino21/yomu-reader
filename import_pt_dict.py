#!/usr/bin/env python3
"""Build dict_pt.db (🇧🇷 word pop-ups) from Wiktionary extracts by kaikki.org (CC BY-SA):
  <data>/dict_src/pt_es.jsonl  Portuguese entries of the Spanish Wiktionary  → Spanish glosses (shown first)
  <data>/dict_src/pt_en.jsonl  Portuguese entries of the English Wiktionary  → English glosses + inflected forms
usage: python import_pt_dict.py [DATA_DIR]
Tables: entry(word, pos, es, en, rank)  ·  forms(form, lemma)  (conjugated / plural forms → dictionary form)."""
import json, os, re, sqlite3, sys
from pathlib import Path

data = Path(sys.argv[1] if len(sys.argv) > 1 else os.path.expanduser("~/Documents/LanguageLibrary/reader"))
src, out = data / "dict_src", data / "dict_pt.db"
tmp = out.with_suffix(".tmp")
tmp.unlink(missing_ok=True)
con = sqlite3.connect(tmp)
con.execute("CREATE TABLE entry(word TEXT, pos TEXT, es TEXT, en TEXT, rank INTEGER)")
con.execute("CREATE TABLE forms(form TEXT, lemma TEXT)")
POS = {"noun": "sustantivo", "verb": "verbo", "adj": "adjetivo", "adv": "adverbio", "pron": "pronombre", "prep": "preposición",
       "conj": "conjunción", "intj": "interjección", "det": "determinante", "article": "artículo", "num": "numeral",
       "phrase": "expresión", "contraction": "contracción", "name": "nombre propio", "particle": "partícula"}
ents = {}   # (word, pos) -> {"es": [], "en": [], "rank": n}
n = 0


def glosses(e):
    out = []
    for s in e.get("senses") or []:
        if "form-of" in (s.get("tags") or []) or s.get("form_of"):
            continue
        g = "; ".join(x for x in (s.get("glosses") or [])[-1:] if x)
        g = re.sub(r"\s+", " ", g).strip()
        if g and g not in out:
            out.append(g)
    return out


for lang, f in (("es", src / "pt_es.jsonl"), ("en", src / "pt_en.jsonl")):
    with open(f, encoding="utf-8") as fh:
        for line in fh:
            e = json.loads(line)
            if e.get("lang_code") not in (None, "pt"):
                continue
            w = (e.get("word") or "").strip()
            if not w or " " in w and len(w) > 40:
                continue
            pos = POS.get(e.get("pos"), e.get("pos") or "")
            # inflected forms point at their lemma (English Wiktionary marks them as "form of")
            for s in e.get("senses") or []:
                for fo in s.get("form_of") or []:
                    if fo.get("word"):
                        con.execute("INSERT INTO forms VALUES(?,?)", (w.lower(), fo["word"].lower()))
            if lang == "en":
                for fm in e.get("forms") or []:
                    x = (fm.get("form") or "").strip()
                    if x and x != w and " " not in x and not set(fm.get("tags") or []) & {"table-tags", "inflection-template"}:
                        con.execute("INSERT INTO forms VALUES(?,?)", (x.lower(), w.lower()))
            g = glosses(e)
            if not g:
                continue
            k = (w.lower(), pos)
            d = ents.setdefault(k, {"es": [], "en": [], "rank": len(ents)})
            d[lang] += [x for x in g if x not in d[lang]]
            n += 1
con.executemany("INSERT INTO entry VALUES(?,?,?,?,?)",
                [(w, pos, json.dumps(d["es"][:8], ensure_ascii=False), json.dumps(d["en"][:8], ensure_ascii=False), d["rank"])
                 for (w, pos), d in ents.items()])
con.execute("CREATE INDEX entry_w ON entry(word)")
con.execute("CREATE INDEX forms_f ON forms(form)")
con.commit()
print(f"{len(ents):,} entries · {con.execute('SELECT COUNT(*) FROM forms').fetchone()[0]:,} forms")
con.close()
os.replace(tmp, out)
