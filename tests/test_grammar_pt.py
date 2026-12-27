"""🇧🇷 Every Portuguese grammar rule (grammar_pt.json) against its own test sentences: it must find the point in its
3 examples and 5 "pruebas_si", and must NOT fire on its 5 near-miss "pruebas_no". Points without a rule are listed.
Run: .venv/bin/python tests/test_grammar_pt.py"""
import json, re, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
import lang_pt  # noqa: E402

pts = lang_pt.grammar_points()
fails, ruled = [], 0
for p in pts:
    if not p.get("patrones") and not p.get("regex"):
        continue
    ruled += 1
    hit = lambda s: any(m["id"] == p["id"] for m in lang_pt.match_grammar(s, all_points=True))  # noqa: E731
    for s in p["pruebas_si"] + [e["pt"] for e in p["ejemplos"]]:
        if not hit(s):
            fails.append(f"MISSED {p['id']}: {s}")
    for s in p["pruebas_no"]:
        if hit(s):
            fails.append(f"FALSE {p['id']}: {s}")
print("\n".join(fails))
print(f"{len(pts)} points ({sum(1 for p in pts if p.get('core'))} in the compact deck), {ruled} with rules, {len(fails)} failing")
sys.exit(1 if fails else 0)
