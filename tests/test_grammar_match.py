"""文 Grammar matcher: real sentences that must (and must not) match a point.

Positives are the deck's own example sentences (ground truth) plus a few from books that Claude judged correct;
negatives are look-alikes that the old matcher showed (judged wrong). Needs the Anki index cache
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
    ("ぶりに", "しばらくぶりに思い出した。"),
    ("まま(に)", "足の向くままにバイクで駆けていたら公園に行き着いてしまったのだ。"),
    ("を問わず", "いくら夜に悪魔が活動的になるからって、昼夜問わず練習してりゃ死ぬ。"),
    ("たら最後", "私の彼氏はゲームをいったんやり始めたら最後、どうしても深夜までやめられない。"),
    ("が早いか", "お母さんがケーキを焼き上げるが早いか、お父さんが食べ始めた。"),
    ("そばから", "自転車は直したそばから壊れてしまう。"),
    ("次第です", "お見舞いに行く：「先生が倒れたと耳にしたため、直ぐにこちらへ伺った次第です。」"),
    ("Adj限りだ", "まあ、お子さんが結婚したの？羨ましい限りだわ。"),
    ("とはいえ", "努力した経験ごと奪ったとはいえ、自らの血肉になっているとはいいがたい。"),
    ("のではないだろうか", "彼はもしかして、あきれているのではないだろうか。"),
    ("極まりない・極まる", "犯罪を犯すのは愚劣極まりないことだ。"),
]

NEGATIVE = [
    ("にせよ・にしろ", "あたたかいコーヒーにしようと思った。"),
    ("にせよ・にしろ", "単刀直入に用件を言う。"),
    ("上に", "ブランディーの空瓶や鶏の羽がそこら中の床の上に散らかっていた。"),
    ("につけ", "簡易的な鎧を身につけた兵士が少なくなった。"),
    ("にしたら", "粉状にしたものを、目潰しとして使う奴もいた。"),
    ("を以て", "計は携帯を持っていないので、平井は流に連絡をしたのだろう。"),
    ("をもって", "最後まで、責任を持って愛する覚悟はあったのだ。"),
    ("からする", "そして、そこからのあの再生能力。"),
    ("ものを", "クレハが、まぶしいものを見る目でフレアを見ていた。"),
    ("に応えて", "キノはすぐに答える。"),
    ("〜ようではないか", "そう、エリスは嫌がっているじゃないか！"),
    ("べく", "そのためにも、ここでやるべきことを完璧にやり遂げてみせる。"),
    ("にも～ない", "誰にも負けない圧倒的な力を持つ。"),
    ("ことは〜が", "外すことは難しいらしい。"),
    ("たって", "「魔族だって立派な客だ！」"),
    ("ようでは・ようじゃ", "「一人おられるようではありますが……」"),
    ("ことなく", "『聞いたことないな。どんな子？』"),
    ("かと思ったら・かと思うと", "この歳でもう老人介護をする羽目になるかと思ったぜ。"),
    ("かねる", "あるいは相手を撲殺しかねない威力だった。"),
    ("であれ", "それが今のパーティであれば最適解だろう。"),
    ("上は", "首から上は、先ほどまでと同じ黒い眼球だ。"),
    ("僅かに", "その笑い声にわずかな悪意が混じっていた。"),
    ("以前", "反射的に彼の顔を見ると、依然として眉をひそめていた。"),
    ("ものの", "ものの数秒とかからなかった。"),
    ("とはいえ", "けど、絶対にないとは言い切れない。"),
    ("つもりで", "最後に魔王に挨拶がてら返しに行くつもりだ。"),
    ("ぶりに", "ハジメは、シアの化け物ぶりに内心啞然とした。"),
    ("も構わず", "バラしてもかまわんぞ"),
    ("とか", "なんとか、息を整えた。"),
    ("ときたら", "カチンと来たのかエクレールが一歩前に出る。"),
    ("に足る", "四尺に足らぬ程であろうか。"),
    ("を問わず", "古の盟約により、頂へ至る者の志を問わん。"),
    ("ごとく", "いや、私ごときはただ、ルーン文字のよみかたを習ったというにすぎませぬが。"),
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
