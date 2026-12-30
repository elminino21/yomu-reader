"""🧩 Pattern mining: sentence -> function-word skeleton -> pieces. Needs only Sudachi (no server, no data):
    .venv/bin/python tests/test_patterncorpus.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import patterncorpus as P  # noqa: E402
from sudachipy import Dictionary, SplitMode  # noqa: E402

TOK = Dictionary().create()


def morphs(t):
    return [(m.surface(), m.part_of_speech(), m.normalized_form(), m.dictionary_form(), m.reading_form(), m.begin(), m.end())
            for m in TOK.tokenize(t, SplitMode.A)]


def pieces(t):
    sk = P.skeleton(morphs(t))
    return {P.disp([u[0] for u in sk[a:b]]) for a, b in P.grams(sk)
            if not P.trivial([u[0] for u in sk[a:b]], [u[2] for u in sk[a:b]], [u[1] for u in sk[a:b]])}, sk


def main():
    fails = 0

    def check(ok, msg):
        nonlocal fails
        if not ok:
            fails += 1
            print("FAIL:", msg)

    must = [("彼は東京に行くことにした。", "[V-dict]ことにした"),
            ("日本語が話せるようになった。", "[V-dict]ようになった"),
            ("ちょっと手伝ってもらえないか。", "[V]てもらえないか"),
            ("あの人に限って、そんなことはしない。", "[N]にかぎって"),
            ("この問題について話し合いましょう。", "[N]について"),
            ("雨が降っても、試合は続けられるはずだ。", "[V]ても"),
            ("行かないわけにはいかなかった。", "[V]ないわけにはいかなかった"),
            ("読み始めたばかりだ。", "[V]はじめたばかり")]
    for sent, want in must:
        got, _ = pieces(sent)
        check(want in got, f"{sent}: {want} not in {sorted(got)}")
    # trivial pieces never come out
    for sent, bad in [("私の本は机の上にある。", "[N]の[N]は"), ("彼は学生だ。", "[N]は[N]だ"), ("本を読んだ。", "[N]を[V]た"),
                      ("勉強しませんでした。", "[N]しませんでした")]:
        got, _ = pieces(sent)
        check(bad not in got, f"{sent}: trivial {bad} kept")
    # content words become slots, a main verb いる/行く stays a slot, a helper いる doesn't
    _, sk = pieces("彼は学校に行く。")
    check([u[0] for u in sk if u != "B"] == ["[N]", "は", "[N]", "に", "[V-dict]", "。"], f"行く as main verb: {sk}")
    _, sk = pieces("本を読んでいる。")
    check([u[0] for u in sk if u != "B"][-3:] == ["て", "いる", "。"], f"ている: {sk}")
    # nothing across a boundary, nothing starting with a function word, nothing ending on a slot
    sk = P.skeleton(morphs("しかし、彼は来なかった。"))
    for a, b in P.grams(sk):
        check(sk[a][2] in ("S", "Q") and sk[b - 1][2] in ("F", "E") and "B" not in sk[a:b], f"bad piece {sk[a:b]}")
    # tense/politeness at the end: one pattern
    c1 = P.core(["[V-dict]", "こと", "に", "為る", "た"], ["S", "F", "F", "F", "F"])
    c2 = P.core(["[V-dict]", "こと", "に", "為る", "ます", "た", "。"], ["S", "F", "F", "F", "F", "F", "E"])
    check(c1 == c2, f"core {c1!r} != {c2!r}")
    print("ok" if not fails else f"{fails} failed")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
