"""文 Grammar matcher: real sentences that must (and must not) match a point.

Positives are mostly the deck's own example sentences (ground truth); negatives are look-alikes of the kind the
old matcher showed in real books (judged wrong by the audit), rewritten as short sentences. Needs the Anki index cache
(<data>/cache/anki_index.json): run with the data folder of a test copy, or the real one (it is only read):
    YOMU_DATA=/tmp/t/data .venv/bin/python tests/test_grammar_match.py
    YOMU_DATA=/tmp/t/data .venv/bin/python -m pytest tests/test_grammar_match.py
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("YOMU_NO_ANKI_SYNC", "1")
import server as S  # noqa: E402

S.IX.load()

POSITIVE = [
    ("にせよ・にしろ", "違いがあるにせよ、わずかな差だ。"),
    ("にせよ・にしろ", "怖いにしろ、行くしかない。"),
    ("にせよ・にしろ", "飲まないにしろ、居酒屋に行こう。"),
    ("てしまう", "財布をなくしてしまった。"),
    ("ものの", "行ってみたものの、誰もいなかった。"),
    ("ものの", "ＡとＢを組み合わせてみたものの、ほとんど味が変わらないな。"),
    ("とは言うものの", "とは言うものの、まだ不安だ。"),
    ("上に", "そのジムは安い上に、私の家から近い。"),
    ("からする", "僕には１００万円からの腕時計を買う余裕はない。"),
    ("からある", "１００匹からいるネズミをどうやって退治するのか！"),
    ("にして①", "彼はバブルがはじけたことにより一夜にして破産者となった。"),
    ("ものを", "「嫌いなものがあったなら、そう言ってくれればいいものを...」"),
    ("に応えて", "応援の声に応えて、勝利したチームが礼をした。"),
    ("〜ようではないか", "正々堂々と戦おうではないか。"),
    ("べく", "地域の高齢者の安全を守るべく、交番が設置されました。"),
    ("にも～ない", "色々と仕事のことで悩んでいるから、毎晩寝ようにも寝れない。"),
    ("ことは〜が", "パターンがあることはあるが、なかなか解読できません。"),
    ("かねる", "「役者になりたい」だなんて、賛成しかねる。"),
    ("ことなく", "何ごとも理解されることなく終わる。"),
    ("かと思ったら・かと思うと", "ミスが続いたのであきれられたかと思ったら、そうでもなかった。"),
    ("たって", "パーティーにはピザじゃなくたってかまわないよね。"),
    ("ようでは・ようじゃ", "そこまで甘やかすようでは、ろくな大人にならないですよ。"),
    ("ぐらいなら", "あの地域に引っ越すくらいなら、死んだ方がマシだ。"),
    ("ものか", "あんなひどいことを言われたんだ。平気なものか。"),
    ("ぶりに", "三年ぶりに日本へ帰った。"),
    ("まま(に)", "足の向くままにバイクで駆けていたら公園に行き着いてしまったのだ。"),
    ("を問わず", "経験の有無を問わず、誰でも参加できます。"),
    ("たら最後", "私の彼氏はゲームをいったんやり始めたら最後、どうしても深夜までやめられない。"),
    ("が早いか", "お母さんがケーキを焼き上げるが早いか、お父さんが食べ始めた。"),
    ("そばから", "自転車は直したそばから壊れてしまう。"),
    ("次第です", "お見舞いに行く：「先生が倒れたと耳にしたため、直ぐにこちらへ伺った次第です。」"),
    ("Adj限りだ", "まあ、お子さんが結婚したの？羨ましい限りだわ。"),
    ("とはいえ", "春とはいえ、まだ寒い。"),
    ("のではないだろうか", "彼はもしかして、あきれているのではないだろうか。"),
    ("極まりない・極まる", "犯罪を犯すのは愚劣極まりないことだ。"),
]

NEGATIVE = [
    ("にせよ・にしろ", "あたたかいコーヒーにしようと思った。"),
    ("にせよ・にしろ", "単刀直入に用件を言う。"),
    ("上に", "本が机の上に置いてあった。"),
    ("につけ", "新しい鎧を身につけた兵士が来た。"),
    ("にしたら", "野菜を細かく粉状にしたものを使う。"),
    ("を以て", "彼は傘を持っていない。"),
    ("をもって", "早く鏡を持ってこい。"),
    ("からする", "そこからの景色は最高だった。"),
    ("ものを", "まぶしいものを見るような目をしていた。"),
    ("に応えて", "彼はすぐに答える。"),
    ("〜ようではないか", "嫌がっているじゃないか！"),
    ("べく", "ここでやるべきことをやる。"),
    ("にも～ない", "誰にも負けない力がほしい。"),
    ("ことは〜が", "ふたを外すことは難しいらしい。"),
    ("たって", "子どもだって立派な客だ。"),
    ("ようでは・ようじゃ", "まだ一人いるようではありますが。"),
    ("ことなく", "そんな話は聞いたことないな。"),
    ("かと思ったら・かと思うと", "もう帰れないかと思ったよ。"),
    ("かねる", "このままでは事故になりかねない。"),
    ("であれ", "それが本当であれば助かる。"),
    ("上は", "首から上は日に焼けていた。"),
    ("僅かに", "声にわずかな怒りが混じっていた。"),
    ("以前", "彼は依然として黙っていた。"),
    ("ものの", "ものの数秒で終わった。"),
    ("とはいえ", "絶対にないとは言い切れない。"),
    ("つもりで", "明日返しに行くつもりだ。"),
    ("ぶりに", "その働きぶりに感心した。"),
    ("も構わず", "捨ててもかまわんぞ。"),
    ("とか", "なんとか間に合った。"),
    ("ときたら", "その一言にカチンと来た。"),
    ("に足る", "それは取るに足らない話だ。"),
    ("を問わず", "理由は問わん。"),
    ("ごとく", "私ごときにはわかりません。"),
]


def points_in(text):
    return {m["point"] for m in S.match_grammar(text, include_low=True)}


def test_positive():
    bad = [(p, t) for p, t in POSITIVE if p not in points_in(t)]
    assert not bad, f"missed: {bad}"


def test_negative():
    bad = [(p, t) for p, t in NEGATIVE if p in points_in(t)]
    assert not bad, f"wrong match: {bad}"


def test_anchors():
    assert S.grammar_anchors("にせよ・にしろ") == ["にせよ", "にしろ"]
    assert S.grammar_anchors("てしまう") == ["てしま"]
    assert S.grammar_anchors("とは言うものの") is None or S.grammar_overrides().get("とは言うものの")   # kanji: no derived anchor
    assert S.grammar_anchors("ぬ") is None


def test_low_hidden_by_default():
    low = [p for p, o in S.grammar_overrides().items() if o.get("low") and p in S.IX.points]
    assert low, "expected some low-confidence points in grammar_overrides.json"
    p = low[0]
    assert S.grammar_low(p)


if __name__ == "__main__":
    fails = 0
    for p, t in POSITIVE:
        ok = p in points_in(t)
        fails += not ok
        print("✓" if ok else "✗ MISSED", p, "|", t)
    for p, t in NEGATIVE:
        ok = p not in points_in(t)
        fails += not ok
        print("✓" if ok else "✗ WRONG ", "not", p, "|", t)
    test_anchors()
    test_low_hidden_by_default()
    print(f"{len(POSITIVE)} positive, {len(NEGATIVE)} negative, {fails} failing")
    sys.exit(1 if fails else 0)
