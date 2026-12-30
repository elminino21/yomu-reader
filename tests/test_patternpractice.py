"""🗣 Try it: Claude's JSON for prompts and verdicts is validated before it is stored (no server, no Claude needed):
    .venv/bin/python tests/test_patternpractice.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import patternpractice as P  # noqa: E402
import patterncorpus as C  # noqa: E402


def main():
    fails = 0

    def check(ok, msg):
        nonlocal fails
        if not ok:
            fails += 1
            print("FAIL:", msg)

    def raises(fn, msg):
        try:
            fn()
        except ValueError:
            return
        check(False, msg)

    v = P.validate_verdict({"ok": "yes", "used_pattern": True, "corrected": " 行きたい ", "natural": "行きたいです", "note": "Fine.",
                            "pron_hint": "sounded like 生きたい"}, spoken=True)
    check(v["ok"] is True and v["corrected"] == "行きたい" and v["pron_hint"], f"yes verdict {v}")
    v = P.validate_verdict({"ok": "Partial", "used_pattern": "true", "note": "Use だとしたら after a noun.", "pron_hint": "x"})
    check(v["ok"] == "partial" and v["used_pattern"] is True and v["pron_hint"] == "", f"partial, typed: pron_hint dropped {v}")
    v = P.validate_verdict({"ok": False, "used_pattern": False, "note": "The pattern isn't used."})
    check(v["ok"] is False and v["corrected"] == "", f"false verdict {v}")
    raises(lambda: P.validate_verdict({"ok": "maybe", "note": "?"}), "unknown ok value accepted")
    raises(lambda: P.validate_verdict({"ok": "no"}), "a wrong verdict without a note accepted")
    raises(lambda: P.validate_verdict(["ok"]), "a list accepted as verdict")
    check(len(P.validate_verdict({"ok": "yes", "note": "a" * 5000})["note"]) <= 600, "note not capped")

    ps = P.validate_prompts({"prompts": [{"en": "Say you'd travel if you won the lottery.", "words": ["宝くじ = lottery", 3], "model": "…"},
                                         "Suppose it rains tomorrow.", {"en": ""}, {"nope": 1}]})
    check(len(ps) == 2 and ps[0]["words"] == ["宝くじ = lottery"] and ps[1]["en"].startswith("Suppose"), f"prompts {ps}")
    raises(lambda: P.validate_prompts({"prompts": [{"en": "Only one prompt here."}]}), "a single prompt accepted")
    raises(lambda: P.validate_prompts({"x": 1}), "no prompts list accepted")

    # the prompt texts are f-strings full of JSON braces: they must render
    gp = P.gen_prompt("Pattern: [V]としたら", ["old prompt"])
    check('"vocab"' in gp and "old prompt" in gp and '{"jp": "宝くじ"' in gp, "prompt-writing prompt broken")
    check("Don't repeat" in P.gen_samples_prompt("Pattern: x", 10, ["前の文"]), "samples prompt broken")
    ps = P.validate_prompts({"prompts": [{"en": "Say what you'd do if it rained.", "vocab": [{"jp": "雨", "reading": "あめ", "en": "rain"}, {"x": 1}, "bad"]},
                                         {"en": "Say where you'd live if you could."}]})
    check(ps[0]["vocab"] == [{"jp": "雨", "reading": "あめ", "en": "rain"}] and ps[1]["vocab"] == [], f"vocab {ps}")
    ss = P.validate_samples({"samples": [{"jp": "雨が降るとしたら、行かない。", "en": "If it rains, I won't go.", "hl": ["降るとしたら", "nope"]},
                                         {"jp": "雨が降るとしたら、行かない。", "en": "dup"}, {"jp": "彼だとしたら驚く。", "en": "If it's him I'd be surprised.", "hl": "だとしたら"},
                                         {"jp": "前の文です。", "en": "seen"}]}, have=["前の文です。"])
    check(len(ss) == 2 and ss[0]["hl"] == ["降るとしたら"] and ss[1]["hl"] == ["だとしたら"], f"samples {ss}")

    check("speech-recognition" in P.check_prompt("Pattern: [V]としたら", "task", "答え", True), "spoken note missing")
    check("speech-recognition" not in P.check_prompt("Pattern: [V]としたら", "task", "答え", False), "spoken note in a typed check")

    # Whisper's ghost lines in silence/noise count as "nothing heard"; real answers don't
    check(P.hallucination("ご視聴ありがとうございました。") and P.hallucination("チャンネル登録よろしくね"), "ghost line not caught")
    check(not P.hallucination("もし宝くじが当たったとしたら、世界一周旅行に行きたいです。"), "real answer taken as a ghost")

    # "Do you know these?" order and the To learn tiers
    rows = [{"id": "a", "level": "N3", "books": 50, "per10k": 9}, {"id": "b", "level": "N5", "books": 2, "per10k": 1},
            {"id": "c", "level": "N2", "books": 0, "per10k": 0}, {"id": "d", "level": "N2", "books": 80, "per10k": 20},
            {"id": "e", "level": "N1", "books": 90, "per10k": 30}, {"id": "f", "level": "N5", "books": 9, "per10k": 5}]
    order = [r["id"] for r in C.qc_order(rows)]
    check(order == ["f", "b", "a", "d"], f"quick check order {order}")
    check(C.learn_tier({"notyet": True}, 100) == 0 and C.learn_tier({"level": "N2", "books": 10}, 100) == 1
          and C.learn_tier({"level": "N2", "books": 10, "known": True}, 100) == 2 and C.learn_tier({"level": "N4", "books": 99}, 100) == 2,
          "learn tiers")
    print("ok" if not fails else f"{fails} failed")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
