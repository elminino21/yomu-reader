"""🧩 Common sentence patterns: mined from your books, plus the Hanabira JLPT lists, the hand-written frames and the
📌 patterns you saved, merged and ranked.

Mining (a background job, never on battery, in a low-priority child process):
  sentence -> Sudachi (mode A) -> a function-word skeleton: particles, auxiliaries, conjugation endings, formal nouns
  (こと/もの/わけ/はず/ところ/よう/ため/つもり…), helper verbs (いる/しまう/みる…, 言う/思う after と, compound-particle
  verbs like に限って/について) and a few correlative adverbs stay; content words become slots [N] [V] [V-dict] [A] [Na].
  2–8-unit pieces that start with a slot and end in a function unit are counted per sentence (lossy counting keeps the
  memory bounded), then exactly once more for the survivors; trivial ones ([N]の, [V]て, [N]は[N]だ…), longer ones that only
  add a slot or a basic particle, and shorter ones a longer one fully explains are dropped; forms that differ only in
  tense/politeness at the end ([V-dict]ことにした / ことにする) become one pattern. The matcher then says which grammar
  point(s) a pattern's sentences contain. Hanabira points not in the deck and 📌 saved patterns are counted with their
  token signatures in the same pass; deck points use the library counts the grammar scan already keeps.
Result: <data>/cache/pattern_mine.json (sentences of your books: never in the repo).

    python patterncorpus.py --out FILE [--books 1,2,3] [--per-book 300]      (the job runs this)
"""
import array
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
VERSION = 3                 # bump when the skeleton rules change: the cache is rebuilt
KIND = "grammar_pattern_mine"
PER_BOOK = 300              # sentences sampled per book, spread evenly
MAX_MINED = 1500
EX_CAND = 40                # example sentences kept per pattern (≤ 2 per book) for its page; the list shows 3
EX_CHECK = 8                # of those, how many the matcher checks for linked grammar points
S = None

# ---------------------------------------------------------------- skeleton rules (pure: tested in tests/test_patterncorpus.py)

def hira(s):
    return "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in s or "")


# formal nouns, by normalized form -> readings that count (None = any)
FORMAL = {"事": None, "物": {"モノ"}, "訳": None, "筈": None, "所": {"トコロ"}, "様": {"ヨウ"}, "為": None, "積もり": None,
          "儘": None, "内": {"ウチ"}, "方": {"ホウ"}, "通り": {"トオリ", "ドオリ"}, "度": {"タビ"}, "所為": None, "御陰": None,
          "お陰": None, "癖": None, "代わり": None, "序で": None, "間": {"アイダ", "マ"}, "最中": None, "限り": None, "以上": None,
          "上": {"ウエ"}, "末": {"スエ"}, "挙げ句": None, "途端": None, "際": {"サイ"}, "場合": None, "前": {"マエ"},
          "後": {"アト", "ノチ"}, "頃": None, "時": {"トキ"}, "以外": None, "外": {"ホカ"}, "他": {"ホカ"}, "振り": None,
          "風": {"フウ"}, "割": {"ワリ"}, "割り": None, "次第": None, "一方": None, "反面": None, "以来": None, "拍子": None,
          "違い": None, "仕方": None, "気": {"キ"}, "必要": None, "余り": {"アマリ"}, "点": {"テン"}, "結果": None,
          "所": None, "ところ": None, "こと": None, "もの": None, "わけ": None, "はず": None, "ため": None, "つもり": None, "まま": None,
          "うち": None, "ほう": None, "とおり": None, "たび": None, "せい": None, "おかげ": None, "くせ": None, "かわり": None,
          "ついで": None, "あいだ": None, "あげく": None, "とたん": None, "ふり": None, "わり": None}
# helper verbs that are only grammar after these units (V = a verb in 連用形, A = an i-adjective stem)
CTX_VERBS = {"言う": {"と", "って", "」", "とか", "も"}, "思う": {"と", "って", "か"},
             "取る": {"に"}, "付く": {"に"}, "就く": {"に"}, "因る": {"に"}, "依る": {"に"}, "拠る": {"に"}, "対する": {"に"}, "関する": {"に"},
             "従う": {"に"}, "沿う": {"に"}, "基づく": {"に"}, "応じる": {"に"}, "比べる": {"に", "と"}, "伴う": {"に"},
             "際する": {"に"}, "当たる": {"に"}, "渡る": {"に"}, "亘る": {"に"}, "掛ける": {"に", "V"}, "限る": {"に", "と", "の"},
             "決まる": {"に"}, "先立つ": {"に"}, "加える": {"に"}, "向ける": {"に"}, "通じる": {"を"}, "通す": {"を"},
             "巡る": {"を"}, "得る": {"を", "V"}, "構う": {"も", "て"}, "済む": {"に", "で", "て"}, "堪る": {"て", "で"},
             "始める": {"V"}, "続ける": {"V"}, "終わる": {"V"}, "出す": {"V"}, "込む": {"V"}, "切る": {"V"}, "直す": {"V"},
             "合う": {"V"}, "過ぎる": {"V", "A", "Na"}, "兼ねる": {"V"}, "掛かる": {"V"}}
for _k, _v in {"つく": "付く", "よる": "因る", "とる": "取る", "かぎる": "限る", "たいする": "対する", "かんする": "関する",
               "したがう": "従う", "わたる": "渡る", "かける": "掛ける", "おうじる": "応じる", "くらべる": "比べる",
               "ともなう": "伴う", "もとづく": "基づく", "きまる": "決まる", "すむ": "済む", "たまる": "堪る", "かまう": "構う",
               "える": "得る", "うる": "得る", "いう": "言う", "おもう": "思う", "すぎる": "過ぎる", "はじめる": "始める",
               "つづける": "続ける", "おわる": "終わる", "だす": "出す", "こむ": "込む", "きる": "切る", "なおす": "直す",
               "あう": "合う", "かねる": "兼ねる", "かかる": "掛かる", "めぐる": "巡る", "そう": "沿う"}.items():
    CTX_VERBS.setdefault(_k, CTX_VERBS[_v])
ADV_KEEP = {"決して", "全然", "必ずしも", "少しも", "ちっとも", "全く", "たとえ", "もし", "まるで", "まさか", "せっかく", "いくら",
            "どんなに", "さすが", "到底", "別に", "一体", "あまり", "なかなか", "滅多", "めったに", "必ず", "どうしても", "どうせ",
            "いかに", "果たして", "どうやら", "きっと", "多分", "恐らく", "どうか", "是非", "何故", "どうして",
            "殆ど", "単に", "一度", "なぜ", "ぜひ", "おそらく", "たぶん", "ほとんど"}
AUX_LEMMA = {"なかっ": "ない", "なく": "ない", "なけれ": "ない", "だっ": "だ", "でし": "です", "まし": "ます", "ませ": "ます",
             "たかっ": "たい", "たく": "たい"}
SUFFIX_KEEP = {"がち", "っぽい", "ぽい", "らしい", "げ", "だらけ", "づらい", "ずらい", "やすい", "にくい", "ぶり", "ふり", "きみ",
               "ずつ", "ごと", "がたい", "めく", "てき", "さ", "ちゅう", "じゅう", "かけ", "っぱなし", "おき", "ぐるみ"}
LIGHT_V = {"為る", "成る", "出来る", "する", "なる", "できる"}
BEING_V = {"居る", "有る", "在る", "行く", "来る", "いる", "ある", "いく", "くる"}
TE = {"て", "で", "ては", "ても", "でも", "ちゃ", "じゃ"}
INTERROG = {"何", "誰", "何処", "何時", "何方", "どれ", "どっち", "どちら", "どこ", "いつ"}
BASIC = {"は", "が", "を", "に", "の", "も", "で", "と", "へ", "や", "か", "ね", "よ", "な", "わ", "ぞ", "さ", "て", "た", "だ",
         "です", "ます", "ない", "ん", "う", "。", "？", "から", "まで", "より", "だっ", "でし", "まし", "ませ", "なかっ", "なく",
         "って", "けど", "し", "ば", "ら", "たら", "たり", "ながら", "の", "じゃ", "ちゃ", "れ", "られ", "せ", "させ", "れる",
         "られる", "せる", "させる", "よう", "たい", "たかっ", "ね", "かな", "なら", "でも", "ほど"}
KEEP_FUNCS = {"ても", "ては", "でも", "のに", "ので", "ないで", "なくて", "ないと", "なければ", "には", "とは", "のは", "のが",
              "たら", "なら", "ながら", "たり", "ば", "ほど", "より", "まで", "までに", "しか", "ばかり", "だけ", "ようだ",
              "ように", "ような", "たい", "たがる", "させる", "られる", "せる", "かも", "かどうか", "かな", "って", "のか",
              "のだ", "んだ", "のです", "んです", "からだ", "だから", "けど", "けれど", "けれども", "ずに"}
TRAIL = {"た", "ます", "です", "だ", "。", "？", "ね", "よ", "わ", "の", "か", "な", "ぞ", "さ", "ん", "でし", "まし", "だっ"}


def unit_of(m, prev, pprev=None):
    """m: (surface, pos6, normalized, dictionary, reading, begin, end); prev: the unit before (or None).
    -> (disp, lemma, kind) with kind S slot / F function / E sentence end / Q quote close; None = drop; "B" = boundary."""
    surf, pos, norm, dic, rd = m[0], m[1], m[2], m[3], m[4]
    p0, p1, cf = pos[0], pos[1], pos[5]
    after_v = prev is not None and prev[2] == "S" and prev[0] in ("[V]", "[V-dict]")
    if p0 == "補助記号":
        if surf in "。！？!?" or p1 == "句点":
            return ("？" if surf in "？?！!" else "。", "。", "E")
        if surf in "」』":
            return ("」", "」", "Q")
        return None if p1 == "読点" else "B"
    if p0 == "空白":
        return None
    if p0 == "助詞":
        d = surf
        if after_v and d in ("で", "でも") and p1 == "接続助詞":
            d = "て" + d[1:]
        return (d, d, "F")
    if p0 == "助動詞":
        d = surf
        if prev is not None and prev[2] == "S" and prev[0] == "[V]" and norm == "た" and d.startswith("だ"):
            d = "た" + d[1:]
        return (d, AUX_LEMMA.get(d, d), "F")
    if p0 == "動詞":
        pd = prev[0] if prev is not None and prev[2] != "S" else ""
        if norm in CTX_VERBS:
            pk = pd or ({"[V]": "V", "[A]": "A", "[Na]": "Na"}.get(prev[0], "") if prev is not None else "")
            if pk in CTX_VERBS[norm]:
                return (hira(rd), norm, "F")
        elif p1 == "非自立可能":
            if norm in LIGHT_V:
                return (hira(rd), norm, "F")
            # いる/ある/いく/くる as main verbs ("[N]がいる", "[N]にいく") aren't grammar: only after て, は/も (てはいけない,
            # こともある), or が/に right after a formal noun (ことがある, ことになる)
            if pd in TE or (norm in BEING_V and (pd in ("は", "も", "ない", "ず") or (pd in ("が", "に") and pprev is not None
                                                                                      and pprev[2] == "F" and pprev[1] in FORMAL))) \
                    or (norm not in BEING_V and pd and pd not in ("が", "を", "に", "へ", "で", "から", "まで")):
                return (hira(rd), norm, "F")
        lab = "V-dict" if cf.startswith(("終止形", "連体形")) else "V-vol" if cf.startswith("意志推量形") else \
            "V-imp" if cf.startswith("命令形") else "V"
        return (f"[{lab}]", f"[{lab}]", "S")
    if p0 == "形容詞":
        if p1 == "非自立可能":
            return (hira(rd), norm, "F")
        return ("[A]", "[A]", "S")
    if p0 == "形状詞":
        if p1 == "助動詞語幹":
            return (hira(rd), norm, "F")
        return ("[Na]", "[Na]", "S")
    if p0 == "名詞":
        if norm in FORMAL or surf in FORMAL:
            rs = FORMAL.get(norm) or FORMAL.get(surf)
            if rs is None or rd in rs:
                return (hira(rd), hira(rd), "F")
        if norm == "違い" or (norm == "限り" and prev is not None):
            return (hira(rd), hira(rd), "F")
        return ("[N]", "[N]", "S")
    if p0 == "代名詞":
        if norm in INTERROG or surf in INTERROG:
            return (hira(rd), hira(rd), "F")
        return ("[N]", "[N]", "S")
    if p0 == "接尾辞":
        h = hira(rd)
        if h in SUFFIX_KEEP or surf in SUFFIX_KEEP:
            return (h, h, "F")
        return None
    if p0 == "副詞":
        if norm in ADV_KEEP or surf in ADV_KEEP or hira(rd) in ADV_KEEP:
            return (hira(rd), hira(rd), "F")
        return None
    if p0 in ("接頭辞", "連体詞"):
        return None
    return "B"                      # 接続詞, 感動詞, symbols: a new clause starts


def skeleton(morphs):
    """-> list of units (disp, lemma, kind, begin, end, whole word) or "B" boundaries; slots in a row merge into one."""
    out, prev = [], None
    for m in morphs:
        u = unit_of(m, prev, out[-2] if len(out) > 1 and out[-2] != "B" else None)
        if u is None:
            continue
        if u == "B":
            if out and out[-1] != "B":
                out.append("B")
            prev = None
            continue
        if prev is not None and u[2] == "S" and prev[2] == "S" and prev[0] == u[0]:
            out[-1] = (prev[0], prev[1], "S", prev[3], m[6], False)
            prev = out[-1]
            continue
        cf = m[1][5]
        out.append((u[0], u[1], u[2], m[5], m[6], u[2] != "S" and (cf == "*" or cf.startswith(("終止形", "連体形")))))
        prev = out[-1]
    return out


def grams(units, nmin=2, nmax=8):
    """Valid pieces (i, j) of a skeleton: start with a slot (or 」), end with a function unit (or 。 last),
    at most 3 slots, at least one function unit, nothing across a boundary."""
    out = []
    L = len(units)
    for i in range(L):
        u = units[i]
        if u == "B" or u[2] not in ("S", "Q"):
            continue
        slots = 1 if u[2] == "S" else 0
        funcs = 0
        for j in range(i + 1, min(L, i + nmax)):
            v = units[j]
            if v == "B" or v[2] == "Q":
                break
            if v[2] == "S":
                slots += 1
                if slots > 3:
                    break
                continue
            funcs += 1
            if j + 1 - i >= nmin and not v[0].endswith("っ"):
                out.append((i, j + 1))
            if v[2] == "E":
                break
    return out


def disp(key):
    return "".join(key)


def trivial(disps, kinds, lemmas=None):
    """[N]の / [V]て / [N]は[N]だ / [V]ませんでした / [N]をする: nothing but basic particles and endings
    (a run of them that is a real pattern, like ても or のに, still counts)."""
    lemmas = lemmas or disps
    if not any(k == "F" for k in kinds):
        return True
    if not all(d in BASIC or l in BASIC or l in ("する", "為る") for d, l, k in zip(disps, lemmas, kinds) if k in ("F", "E")):
        return False
    runs, cur = [], ""
    for d, k in zip(disps, kinds):
        if k == "F":
            cur += d
        elif cur:
            runs.append(cur); cur = ""
    if cur:
        runs.append(cur)
    return not any(r in KEEP_FUNCS or any(k in r for k in KEEP_FUNCS if len(k) >= 2) for r in runs)


def core(lemmas, kinds):
    """Forms that differ only in tense/politeness at the end are one pattern."""
    ls, ks = list(lemmas), list(kinds)
    while len(ls) > 2 and ks[-1] != "S" and ls[-1] in TRAIL:
        ls.pop(); ks.pop()
    return "\x1f".join(ls)


# ---------------------------------------------------------------- mining (child process)

def _sudachi_morphs(text):
    with S.TOK_LOCK:
        return [(m.surface(), m.part_of_speech(), m.normalized_form(), m.dictionary_form(), m.reading_form(), m.begin(), m.end())
                for m in S.TOK.tokenize(text, S.SplitMode.A)]


def _gkey(m):
    return S._same_key(f"{m[2]}/{m[1][0]}")


def _gcore(s):
    s = unicodedata.normalize("NFKC", s or "")
    return re.sub(r"\(.*?\)|（.*?）|[A-Za-z~〜～・、。/\s\-…+?？!！]", "", s)


def hanabira_list():
    """Every Hanabira point N5–N1 -> {key, level, title, jp, meaning, formation, point (deck/extra point of the same name)}."""
    by_core = {}
    for name, e in S.IX.points.items():
        if e.get("extra") == "pattern":
            continue
        c = _gcore(name.split(" · ")[0])
        if len(c) >= 1:
            by_core.setdefault(c, name)
    out = []
    for lv in ("N5", "N4", "N3", "N2", "N1"):
        f = S.EXTRA_DIR / f"grammar_{lv}.json"
        if not f.exists():
            continue
        for x in json.loads(f.read_text(encoding="utf-8")):
            title = x.get("title") or ""
            jp = re.sub(r"[\(（][^)）]*[)）]", "", title).strip()
            c = _gcore(title)
            out.append({"key": f"hb:{lv}:{c or title}", "level": lv, "title": title, "jp": jp or title,
                        "meaning": (x.get("short_explanation") or "").strip(), "formation": (x.get("formation") or "").strip(),
                        "point": by_core.get(c), "examples": [e.get("jp", "") for e in (x.get("examples") or []) if e.get("jp")]})
    return out


def _hb_sig(h):
    """A token signature for a Hanabira point (same idea as merge_extra_grammar); None if it can't find its own examples."""
    t = re.sub(r"[\(（][^)）]*[)）]", " ", h["title"])
    t = re.sub(r"[A-Za-z]+|[+。、！？!?]", " ", t)
    parts = [x for x in re.split(r"[\s〜～~・…]+", t) if re.search(r"[ぁ-んァ-ヶ一-龯]", x)]
    sig = [[_gkey(m) for m in _sudachi_morphs(x) if m[1][0] != "補助記号"] for x in parts]
    sig = [x for x in sig if x]
    if not sig:
        return None
    flat = [k for x in sig for k in x if k not in ("た/助動詞", "だ/助動詞")]
    if not flat or (len(flat) == 1 and (flat[0].split("/")[1] in ("動詞", "名詞", "形容詞") or len(flat[0].split("/")[0]) < 2)):
        return None
    exs = h["examples"]
    hits = sum(bool(S.find_parts([_gkey(m) for m in _sudachi_morphs(e)], sig)) for e in exs)
    if not exs or hits * 2 < len(exs):
        return None
    return sig


def _sample(tid, per_book):
    with S.db() as c:
        sents = [(ch, i, x.strip()) for ch, b in c.execute("SELECT idx, body FROM chapters WHERE text_id=? ORDER BY idx", (tid,))
                 for i, (_p, x) in enumerate(S.split_sentences(b or ""))]
    sents = [s for s in sents if 6 <= len(s[2]) <= 120]
    step = max(1, len(sents) // per_book)
    seen, out = set(), []
    for s in sents[::step]:
        if s[2] not in seen:
            seen.add(s[2]); out.append(s)
    return out


class Power:
    def __init__(self, ignore):
        self.ignore, self.t, self.on = ignore, 0, False

    def battery(self):
        if self.ignore:
            return False
        if time.time() - self.t > 60:
            self.t = time.time()
            self.on = on_battery()
        return self.on


def on_battery():
    try:
        out = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True, timeout=5).stdout
        return "AC Power" not in out and "Battery Power" in out
    except Exception:      # noqa: BLE001
        return False


def mine(tids, per_book=PER_BOOK, report=print, power=None):
    t0 = time.time()
    vocab, vinfo = {}, [("", "", "B", False)]   # id 0 = boundary

    def vid(u):
        k = (u[0], u[1], u[2], u[5])
        i = vocab.get(k)
        if i is None:
            i = vocab[k] = len(vinfo)
            vinfo.append(k)
        return i

    # sig-counted entries: Hanabira points not in the deck + 📌 saved patterns
    sigs = []
    for h in hanabira_list():
        if not h["point"]:
            sg = _hb_sig(h)
            if sg:
                sigs.append((h["key"], sg))
    for name, e in S.IX.points.items():
        if e.get("extra") == "pattern":
            for sg in e.get("sigs") or []:
                sigs.append(("pt:" + name, sg))
    sig_first = defaultdict(list)
    for n, (k, sg) in enumerate(sigs):
        sig_first[sg[0][0]].append(n)
    sig_cnt = defaultdict(lambda: [0, -1, 0, 0])    # key -> [n, last tid, books, hits in this book]
    sig_ex = defaultdict(list)                       # key -> [(prio, tid, ch, idx, spans)]

    B = 20000
    cnt = {}                                         # gram ids -> [n, delta, last tid, books]
    S_tid, S_ch, S_idx, S_len, S_seq, S_txt = array.array("I"), array.array("I"), array.array("I"), array.array("H"), [], []
    nsent = 0
    for bi, tid in enumerate(tids):
        if power and power.battery():
            raise SystemExit(3)
        for ch, i, x in _sample(tid, per_book):
            ms = _sudachi_morphs(x)
            sk = skeleton(ms)
            ids = [0 if u == "B" else vid(u) for u in sk]
            S_tid.append(tid); S_ch.append(ch); S_idx.append(i); S_len.append(min(len(x), 65535))
            S_seq.append(array.array("I", ids).tobytes())
            S_txt.append(x)
            nsent += 1
            bucket = nsent // B + 1
            seen = set()
            for a, b in grams(sk):
                g = tuple(ids[a:b])
                if g in seen:
                    continue
                seen.add(g)
                e = cnt.get(g)
                if e is None:
                    cnt[g] = [1, bucket - 1, tid, 1]
                else:
                    e[0] += 1
                    if e[2] != tid:
                        e[2] = tid; e[3] += 1
            if nsent % B == 0:
                for g in [g for g, e in cnt.items() if e[0] + e[1] <= bucket]:
                    del cnt[g]
            if sigs:
                keys = [_gkey(m) for m in ms]
                ks = set(keys)
                done = set()
                for k0 in ks:
                    for n in sig_first.get(k0, ()):
                        key, sg = sigs[n]
                        if key in done or not all(k in ks for part in sg for k in part):
                            continue
                        sp = S.find_parts(keys, sg)
                        if not sp:
                            continue
                        done.add(key)
                        c_ = sig_cnt[key]
                        c_[0] += 1
                        if c_[1] != tid:
                            c_[1] = tid; c_[2] += 1; c_[3] = 0
                        c_[3] += 1
                        if c_[3] <= 2 and 8 <= len(x) <= 70:
                            _keep_cand(sig_ex[key], (_prio(tid, i), nsent - 1, [[ms[a][5], ms[b - 1][6]] for a, b in sp]))
        report(0.75 * (bi + 1) / len(tids), f"book {bi + 1}/{len(tids)} · {nsent} sentences · {len(cnt)} pieces")
    nb = len(tids)
    min_n = max(8, round(0.4 * nsent / 10000))
    min_b = max(3, round(0.004 * nb))
    kinds = [v[2] for v in vinfo]
    cand = {}
    for g, e in cnt.items():
        if e[0] < min_n or e[3] < min_b:
            continue
        ds = [vinfo[i][0] for i in g]
        ks = [kinds[i] for i in g]
        if trivial(ds, ks, [vinfo[i][1] for i in g]):
            continue
        cand[g] = e
    del cnt
    report(0.78, f"{len(cand)} candidates")
    # exact counts for the candidates
    ex = {g: [0, -1, 0] for g in cand}
    for n in range(nsent):
        ids = array.array("I"); ids.frombytes(S_seq[n])
        tid = S_tid[n]
        sk = [("", "", kinds[i], 0, 0, False) if i else "B" for i in ids]
        seen = set()
        for a, b in grams(sk):
            g = tuple(ids[a:b])
            e = ex.get(g)
            if e is None or g in seen:
                continue
            seen.add(g)
            e[0] += 1
            if e[1] != tid:
                e[1] = tid; e[2] += 1
    keep = {g: e for g, e in ex.items() if e[0] >= min_n and e[2] >= min_b}
    # shorter pieces a longer one fully explains go; then longer ones that only add a slot / basic particle / 。
    def subs(g):
        for a in range(len(g)):
            for b in range(a + 2, len(g) + 1):
                if (a, b) != (0, len(g)):
                    yield g[a:b], g[:a] + g[b:]
    gone = set()
    for g in sorted(keep, key=len, reverse=True):
        for s, _ in subs(g):
            if s in keep and keep[g][0] >= 0.8 * keep[s][0]:
                gone.add(s)
    for s in gone:
        keep.pop(s, None)
    gone = set()
    for g in keep:
        for s, extra in subs(g):
            if s in keep and all(kinds[i] in ("S", "E") or vinfo[i][0] in BASIC for i in extra):
                gone.add(g); break
    for g in gone:
        keep.pop(g, None)
    # forms -> one pattern per core
    groups = defaultdict(list)
    for g, e in keep.items():
        groups[core([vinfo[i][1] for i in g], [kinds[i] for i in g])].append(g)
    pats = sorted(groups.items(), key=lambda kv: -max(keep[g][2] for g in kv[1]))[:MAX_MINED]
    form_of = {g: ci for ci, (_c, gs) in enumerate(pats) for g in gs}
    report(0.82, f"{len(pats)} patterns")
    pc = [[0, -1, 0, set(), [], Counter(), 0] for _ in pats]     # n, last, books, tids, cands, form counts, hits in book
    for n in range(nsent):
        ids = array.array("I"); ids.frombytes(S_seq[n])
        tid = S_tid[n]
        sk = [("", "", kinds[i], 0, 0, False) if i else "B" for i in ids]
        hit = {}
        for a, b in grams(sk):
            g = tuple(ids[a:b])
            ci = form_of.get(g)
            if ci is not None and (ci not in hit or b - a > hit[ci][1] - hit[ci][0]):
                hit[ci] = (a, b, g)
        for ci, (a, b, g) in hit.items():
            e = pc[ci]
            e[0] += 1; e[5][g] += 1
            if e[1] != tid:
                e[1] = tid; e[2] += 1; e[3].add(tid); e[6] = 0
            e[6] += 1
            if e[6] <= 2 and 10 <= S_len[n] <= 60:
                _keep_cand(e[4], (_prio(tid, S_idx[n]), n))
    # sentence texts for the chosen candidates + the matcher's points on them
    titles = _titles(tids)
    out_m, allex = [], {}
    for ci, (ck, gs) in enumerate(pats):
        e = pc[ci]
        if not e[0]:
            continue
        # shown as its most common form that ends in a whole word (ている, not てい)
        best = next((g for g, _ in e[5].most_common() if vinfo[g[-1]][2] == "E" or vinfo[g[-1]][3]), None) \
            or (e[5].most_common(1)[0][0] if e[5] else gs[0])
        exs, pts, checked = [], Counter(), 0
        for _prio_, sn in sorted(e[4]):
            x, tid, ch, idx = S_txt[sn], S_tid[sn], S_ch[sn], S_idx[sn]
            ms = _sudachi_morphs(x)
            sk = skeleton(ms)
            want = [vinfo[i][0] for i in best]
            span = None
            for a2, b2 in grams(sk):
                if [u[0] for u in sk[a2:b2]] in (want,) or core([u[1] for u in sk[a2:b2]], [u[2] for u in sk[a2:b2]]) == ck:
                    span = (a2, b2); break
            if not span:
                continue
            fsp = [[u[3], u[4]] for u in sk[span[0]:span[1]] if u[2] == "F"]
            lo, hi = sk[span[0]][3], sk[span[1] - 1][4]
            if checked < EX_CHECK:
                checked += 1
                for mm in S.match_grammar(x, include_low=True):
                    if any(sb < hi and lo < se for sb, se in mm["spans"]) and any(sb < f[1] and f[0] < se for sb, se in mm["spans"] for f in fsp):
                        pts[mm["point"]] += 1
            exs.append({"jp": x, "spans": _merge_spans(fsp), "tid": tid, "ch": ch, "idx": idx, "title": titles.get(tid, "")})
        forms = [{"s": disp([vinfo[i][0] for i in g]), "n": n} for g, n in e[5].most_common(4)]
        allex["m:" + ck] = exs
        out_m.append({"key": "m:" + ck, "struct": disp([vinfo[i][0] for i in best]), "n": e[0], "books": e[2],
                      "tids": sorted(e[3]), "forms": forms, "examples": exs[:3],
                      "points": [[p, round(k / max(1, checked), 2)] for p, k in pts.most_common(4) if k / max(1, checked) >= 0.3]})
        if ci % 50 == 0:
            report(0.82 + 0.13 * ci / max(1, len(pats)), f"checking patterns {ci}/{len(pats)}")
    out_s = {}
    for key, c_ in sig_cnt.items():
        exs = []
        for _prio_, sn, sp in sorted(sig_ex.get(key, [])):
            exs.append({"jp": S_txt[sn], "spans": sp, "tid": S_tid[sn], "ch": S_ch[sn], "idx": S_idx[sn], "title": titles.get(S_tid[sn], "")})
        allex[key] = exs
        out_s[key] = {"n": c_[0], "books": c_[2], "examples": exs[:3]}
    report(0.96, "examples for deck points")
    out_p = _point_examples(titles)
    return {"version": VERSION, "built": time.strftime("%Y-%m-%d %H:%M"), "secs": round(time.time() - t0),
            "books": nb, "tids": list(tids), "sentences": nsent, "min_n": min_n, "min_b": min_b,
            "mined": out_m, "sig": out_s, "point_ex": out_p}, allex


def _prio(tid, idx):
    return int(hashlib.md5(f"{tid}:{idx}".encode()).hexdigest()[:8], 16)


def _keep_cand(lst, c):
    lst.append(c)
    if len(lst) > EX_CAND:
        lst.sort(key=lambda x: x[0])
        lst.pop()


def _merge_spans(sp):
    out = []
    for a, b in sorted(sp):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _titles(tids):
    with S.db() as c:
        return {r[0]: r[1] for r in c.execute("SELECT id, title FROM texts")}


def _point_examples(titles, per=6):
    """Deck/extra points: a few of the library's example sentences, highlighted by the matcher."""
    with S.db() as c:
        rows = c.execute("SELECT point, text_id, chapter, idx, sent FROM grammar_lib_ex ORDER BY rowid").fetchall()
    by = defaultdict(list)
    for r in rows:
        if len(by[r[0]]) < per * 2:
            by[r[0]].append(r)
    out = {}
    for p, rs in by.items():
        got, books = [], set()
        for r in rs:
            if len(got) >= per or r[1] in books:
                continue
            m = next((mm for mm in S.match_grammar(r[4], include_low=True) if mm["point"] == p), None)
            if m:
                books.add(r[1])
                got.append({"jp": r[4], "spans": m["spans"], "tid": r[1], "ch": r[2], "idx": r[3], "title": titles.get(r[1], "")})
        out[p] = got
    return out


def child_main(argv):
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--books", default="")
    ap.add_argument("--per-book", type=int, default=PER_BOOK)
    ap.add_argument("--ignore-battery", action="store_true")
    a = ap.parse_args(argv)
    try:
        os.nice(15)
    except OSError:
        pass
    global S
    sys.path.insert(0, str(HERE))
    import server
    S = server
    S.IX.load()
    tids = [int(x) for x in a.books.split(",") if x.strip()] or library_tids()
    rep = lambda p, msg=None: print(f"P {p:.3f} {msg or ''}", flush=True)
    d, allex = mine(tids, a.per_book, rep, Power(a.ignore_battery))
    if a.books:
        d["partial"] = True
    exf = str(Path(a.out).with_name(EX_NAME))
    for f, x in ((exf, allex), (a.out, d)):          # examples first: the main file's mtime is what readers watch
        Path(f + ".tmp").write_text(json.dumps(x, ensure_ascii=False), encoding="utf-8")
        os.replace(f + ".tmp", f)
    print("DONE", flush=True)


def library_tids():
    with S.db() as c:
        return [r[0] for r in c.execute("SELECT id FROM texts WHERE removed IS NULL AND kind IN ('book','manga') "
                                        "AND COALESCE(lang,'ja')='ja' ORDER BY id")]


# ---------------------------------------------------------------- server side: job, staleness, assembly, marks

CACHE_NAME = "pattern_mine.json"
EX_NAME = "pattern_examples.json"
_C = {"mtime": None, "data": None}
_A = {"key": None, "data": None}
_LOCK = threading.Lock()


def cache_file():
    return Path(S.DATA) / "cache" / CACHE_NAME


def setup(server_module):
    global S
    S = server_module
    with S.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS pattern_marks(key TEXT, kind TEXT, ts REAL, PRIMARY KEY(key, kind))")
    import jobs
    jobs.register(KIND, _job)
    threading.Thread(target=_loop, daemon=True, name="pattern-mine").start()


def _job(params, report):
    import jobs
    ignore = bool(os.environ.get("YOMU_PM_IGNORE_BATTERY"))
    if not ignore and on_battery():
        return {"deferred": "battery"}
    cmd = [sys.executable, "-W", "ignore", str(HERE / "patterncorpus.py"), "--out", str(cache_file())]
    if params.get("books"):
        cmd += ["--books", ",".join(map(str, params["books"]))]
    if params.get("per_book"):
        cmd += ["--per-book", str(int(params["per_book"]))]
    if ignore:
        cmd.append("--ignore-battery")
    cache_file().parent.mkdir(parents=True, exist_ok=True)
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=os.environ.copy())
    try:
        for line in p.stdout:
            if line.startswith("P "):
                pr, _, msg = line[2:].strip().partition(" ")
                try:
                    report(float(pr), msg)
                except jobs.Cancelled:
                    p.terminate(); raise
        p.wait()
    finally:
        if p.poll() is None:
            p.terminate()
    if p.returncode == 3:
        return {"deferred": "battery"}
    if p.returncode != 0:
        raise RuntimeError((p.stderr.read() or "")[-800:] or f"exit {p.returncode}")
    return {"ok": True}


def _mined():
    f = cache_file()
    try:
        mt = f.stat().st_mtime_ns
    except OSError:
        return None
    if _C["mtime"] != mt:
        try:
            _C.update(mtime=mt, data=json.loads(f.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return _C["data"]
    return _C["data"]


def stale():
    d = _mined()
    if not d or d.get("version") != VERSION:
        return True
    if d.get("partial"):
        return False
    now, old = set(library_tids()), set(d.get("tids") or [])
    return len(now ^ old) >= max(8, 0.03 * len(now))


def _active_job():
    import jobs
    for st in ("processing", "queued"):
        js = jobs.list_jobs(kind=KIND, state=st, limit=1)
        if js:
            return js[0]
    return None


def _loop():
    time.sleep(180)
    while True:
        try:
            if stale() and not _active_job() and not on_battery():
                import jobs
                jobs.enqueue(KIND, {}, key="library", force=True)
        except Exception as ex:      # noqa: BLE001
            print("pattern mine loop:", ex)
        time.sleep(900)


def status():
    j = _active_job()
    d = _mined()
    st = {"built": d.get("built") if d else None, "books": d.get("books") if d else 0,
          "sentences": d.get("sentences") if d else 0}
    if j:
        st.update(state=j["state"], progress=j.get("progress") or 0, msg=j.get("msg") or "")
    elif stale():
        st["state"] = "battery" if on_battery() else "waiting"
    else:
        st["state"] = "ready"
    return st


def _kana_core(s):
    return hira(_gcore(re.sub(r"\[[^\]]*\]", "", s or "")))


def _lib_counts():
    with S.db() as c:
        rows = c.execute("SELECT g.point, g.text_id, g.n FROM grammar_lib g JOIN texts t ON t.id=g.text_id WHERE t.removed IS NULL").fetchall()
        sampled = c.execute("SELECT COALESCE(SUM(d.sampled),0) FROM grammar_lib_done d JOIN texts t ON t.id=d.text_id "
                            "WHERE t.removed IS NULL").fetchone()[0]
    by = defaultdict(lambda: [0, []])
    for p, tid, n in rows:
        by[p][0] += n; by[p][1].append(tid)
    return by, sampled or 0


def assemble():
    """All sources merged into one list (cached until the mine cache, the index or the hand-written frames change)."""
    d = _mined() or {}
    try:
        import grammarpage
        sp = grammarpage.sentence_patterns()
    except Exception as ex:      # noqa: BLE001
        print("patterns: frames", ex); sp = {"patterns": []}
    key = (_C["mtime"], S.IX.built, id(S.IX.points), len(S.IX.points), id(sp))
    with _LOCK:
        if _A["key"] == key:
            return _A["data"]
        lib, lib_sampled = _lib_counts()
        nsent = d.get("sentences") or 0
        point_ex = d.get("point_ex") or {}
        sig = d.get("sig") or {}
        entries, by_point = [], {}

        def lvl(p):
            return (S.IX.points.get(p) or {}).get("level") or ""

        def pinfo(p):
            e = S.IX.points.get(p) or {}
            return {"point": p, "level": e.get("level") or "", "deck": bool(e.get("notes")) and not e.get("extra"),
                    "saved": e.get("extra") == "pattern"}

        def new(key, **kw):
            e = {"key": key, "aliases": [key], "struct": "", "title": "", "meaning": "", "level": "", "sources": [],
                 "n": 0, "books": 0, "per10k": 0.0, "tids": [], "forms": [], "examples": [], "points": [], "formation": ""}
            e.update(kw)
            entries.append(e)
            return e

        def from_point(e, p):
            c = lib.get(p)
            if c and c[0] and lib_sampled and not e["n"]:
                e.update(n=c[0], books=len(c[1]), per10k=c[0] / lib_sampled * 1e4, tids=c[1])
            if not e["examples"]:
                e["examples"] = point_ex.get(p) or []

        def point_entry(p):
            if p in by_point:
                return by_point[p]
            ie = S.IX.points.get(p) or {}
            e = new("pt:" + p, title=p, meaning=ie.get("meaning") or "", level=ie.get("level") or "", points=[pinfo(p)])
            by_point[p] = e
            from_point(e, p)
            return e

        # Hanabira
        for h in hanabira_list():
            if h["point"]:
                e = point_entry(h["point"])
                e["aliases"].append(h["key"])
                e["meaning"] = h["meaning"] or e["meaning"]
                e["formation"] = e["formation"] or h["formation"]
                e["level"] = e["level"] or h["level"]
                e["hb_title"] = h["title"]
            else:
                c = sig.get(h["key"]) or {}
                e = new(h["key"], title=h["jp"], meaning=h["meaning"], level=h["level"], formation=h["formation"],
                        n=c.get("n", 0), books=c.get("books", 0), examples=c.get("examples") or [], ref=True)
                e["per10k"] = e["n"] / nsent * 1e4 if nsent else 0
            if "hanabira" not in e["sources"]:
                e["sources"].append("hanabira")
        # 📌 saved patterns
        for p, ie in S.IX.points.items():
            if ie.get("extra") != "pattern":
                continue
            e = point_entry(p)
            c = sig.get("pt:" + p)
            if c and not e["n"]:
                e.update(n=c["n"], books=c["books"], per10k=c["n"] / nsent * 1e4 if nsent else 0, examples=c.get("examples") or [])
            if not e["examples"]:
                pe = (getattr(S, "PATTERNS", {}).get(p) or {}).get("examples") or []
                e["examples"] = [{"jp": x.get("jp", ""), "spans": [], "title": "", "tid": None} for x in pe[:3] if x.get("jp")]
            e["sources"].append("saved")
        # mined
        for m in d.get("mined") or []:
            dom = next((p for p, sh in m["points"] if sh >= 0.5 and p in S.IX.points), None)
            fx = _kana_core(m["struct"])
            merge = None
            if dom:
                pc = _kana_core(dom.split(" · ")[0])
                if len(pc) >= 2 and (pc in fx or fx in pc):
                    merge = dom
            per = m["n"] / nsent * 1e4 if nsent else 0
            if merge:
                e = point_entry(merge)
                e["aliases"].append(m["key"])
                if not e["struct"] or m["n"] > e.get("_mn", 0):
                    e["struct"], e["_mn"] = m["struct"], m["n"]
                e["forms"] += m["forms"]
                if "books" not in e["sources"]:
                    e["sources"].append("books")
                if m["examples"] and (not e["examples"] or e.get("ref")):
                    e["examples"] = m["examples"]
                if m["books"] > e["books"]:
                    e.update(n=m["n"], books=m["books"], per10k=per, tids=m["tids"])
            else:
                lv = next((lvl(p) for p, sh in m["points"] if sh >= 0.5 and lvl(p)), "")
                new(m["key"], struct=m["struct"], title=m["struct"], level="", lvguess=lv, sources=["books"], n=m["n"],
                    books=m["books"], per10k=per, tids=m["tids"], forms=m["forms"], examples=m["examples"],
                    points=[pinfo(p) for p, _ in m["points"] if p in S.IX.points])
        # hand-written frames
        for f in sp.get("patterns") or []:
            pts = [x["point"] for x in f.get("points") or []]
            e = by_point.get(pts[0]) if pts else None
            if e is None:
                e = new("sp:" + f["id"], title=f.get("title") or "", meaning="", level=f.get("level") or "",
                        frame_struct=f.get("structure") or "", examples=f.get("examples") or [], points=[pinfo(p) for p in pts if p in S.IX.points])
                for p in pts:
                    if p in S.IX.points:
                        from_point(e, p)
                        break
            else:
                e["aliases"].append("sp:" + f["id"])
                e["frame"] = f.get("title")
                e["frame_struct"] = f.get("structure") or ""
                for p in pts[1:]:
                    if p in S.IX.points and all(x["point"] != p for x in e["points"]):
                        e["points"].append(pinfo(p))
            e["sources"].append("curated")
            e["frame_id"], e["frame"] = f["id"], f.get("title")
        for e in entries:
            e.pop("_mn", None)
            if e.get("forms"):
                seen, fs = set(), []
                for x in sorted(e["forms"], key=lambda x: -x["n"]):
                    if x["s"] not in seen:
                        seen.add(x["s"]); fs.append(x)
                e["forms"] = fs[:5]
            e["in_deck"] = any(p["deck"] for p in e["points"])
            e["candidate"] = not e["in_deck"]
            e["per10k"] = round(e["per10k"], 2)
        ids = {}
        for e in entries:
            e["id"] = pid(e["key"])
            for k in e["aliases"]:
                ids.setdefault(pid(k), e)
        data = {"entries": entries, "ids": ids, "total_books": max(d.get("books") or 0, len(library_tids())), "sentences": nsent}
        _A.update(key=key, data=data)
        return data


LVW = {"N3": 1.0, "N2": 1.0, "N4": 0.85, "N5": 0.75, "N1": 0.7}


def score(e, total_books, recent):
    import math
    T = max(2, total_books)
    F = 0.55 * math.log1p(e["books"]) / math.log1p(T) + 0.45 * min(1.0, math.log1p(e["per10k"]) / math.log1p(50))
    if recent and e["tids"]:
        r = len(recent.intersection(e["tids"])) / len(recent)
        F *= 1 + 0.25 * min(1.0, 3 * r)
    L = LVW.get(e["level"]) or (0.72 + 0.2 * min(1.0, F / 0.6))
    return round(F * L * (1.08 if e["candidate"] else 1.0), 4)


def marks():
    with S.db() as c:
        out = defaultdict(set)
        for k, kind in c.execute("SELECT key, kind FROM pattern_marks"):
            out[kind].add(k)
    return out


def pid(key):
    """Short URL-safe id for #pattern/<id> (any of an entry's keys opens it, so ids survive merges)."""
    return hashlib.sha1(key.encode()).hexdigest()[:10]


def _hot():
    with S.db() as c:
        recent = {r[0] for r in c.execute("SELECT text_id, MAX(ts) m FROM reads_ja GROUP BY text_id ORDER BY m DESC LIMIT 30")}
        reading = {r[0] for r in c.execute("SELECT id FROM texts WHERE status='in_progress'")}
    return recent, reading


ROW_KEYS = ("id", "struct", "frame_struct", "title", "meaning", "level", "lvguess", "sources", "n", "books", "per10k", "in_deck", "candidate", "frame")


QC_LV = {"N5": 0, "N4": 1, "N3": 2, "N2": 3}


def qc_order(rows):
    """"Do you know these?": N5, N4, N3 (every one), then N2 ones found in your books; each level most frequent first.
    Sets r["qc"] = position (0-based) on those rows, None on the rest."""
    pick = [r for r in rows if r.get("level") in QC_LV and (r["level"] != "N2" or r.get("books"))]
    pick.sort(key=lambda r: (QC_LV[r["level"]], -(r.get("per10k") or 0), -(r.get("books") or 0), r["id"]))
    for r in rows:
        r["qc"] = None
    for i, r in enumerate(pick):
        r["qc"] = i
    return pick


def learn_tier(r, total_books):
    """To learn order: ✗ not yet first, then unmarked N3/N2 patterns used in many of your books, then the rest."""
    if r.get("notyet"):
        return 0
    if not r.get("known") and r.get("level") in ("N3", "N2") and (r.get("books") or 0) >= max(3, 0.02 * total_books):
        return 1
    return 2


def listing():
    a = assemble()
    recent, reading = _hot()
    mk = marks()
    out = []
    for e in a["entries"]:
        r = {k: e.get(k) for k in ROW_KEYS}
        r.update(score=score(e, a["total_books"], recent | reading), npts=len(e["points"]),
                 star=any(k in mk["star"] for k in e["aliases"]), known=any(k in mk["known"] for k in e["aliases"]),
                 notyet=any(k in mk["notyet"] for k in e["aliases"]))
        out.append(r)
    for r in out:
        r["tier"] = learn_tier(r, a["total_books"])
    out.sort(key=lambda x: (x["tier"], -x["score"]))
    qc = qc_order(out)
    return {"patterns": out, "status": status(), "total_books": a["total_books"],
            "qc": {"total": len(qc), "done": sum(1 for r in qc if r["known"] or r["notyet"])}}


def find(pid_):
    a = assemble()
    return a["ids"].get(pid_)


_EX = {"mtime": None, "data": {}}
_PEX = {}


def _all_examples():
    f = cache_file().with_name(EX_NAME)
    try:
        mt = f.stat().st_mtime_ns
    except OSError:
        return {}
    if _EX["mtime"] != mt:
        try:
            _EX.update(mtime=mt, data=json.loads(f.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
    return _EX["data"]


def _point_ex_live(p, limit=12):
    """A deck point's library example sentences (≤ 12 kept per point by the grammar scan), highlighted by the matcher."""
    key = (p, S.grammar_lib_sig())
    if key in _PEX:
        return _PEX[key]
    with S.db() as c:
        rows = c.execute("""SELECT x.text_id, x.chapter, x.idx, x.sent, t.title FROM grammar_lib_ex x JOIN texts t ON t.id=x.text_id
                            WHERE x.point=? AND t.removed IS NULL LIMIT ?""", (p, limit)).fetchall()
    out = []
    for r in rows:
        m = next((mm for mm in S.match_grammar(r[3], include_low=True) if mm["point"] == p), None)
        if m:
            out.append({"jp": r[3], "spans": m["spans"], "tid": r[0], "ch": r[1], "idx": r[2], "title": r[4]})
    _PEX[key] = out
    return out


def page(pid_, offset=0, limit=40):
    e = find(pid_)
    if not e:
        return None
    allex = _all_examples()
    exs = []
    for k in e["aliases"]:
        exs += allex.get(k) or []
    for pt in e["points"][:1]:
        exs += _point_ex_live(pt["point"])
    exs += e["examples"]
    seen, uniq = set(), []
    for x in exs:
        if x.get("jp") and x["jp"] not in seen:
            seen.add(x["jp"]); uniq.append(x)
    recent, reading = _hot()
    rank = lambda x: (0 if x.get("tid") in reading else 1 if x.get("tid") in recent else 2, x.get("title") or "", x.get("ch") or 0, x.get("idx") or 0)
    uniq.sort(key=rank)
    mk = marks()
    a = assemble()
    out = {k: v for k, v in e.items() if k not in ("tids", "examples", "aliases")}
    out.update(score=score(e, a["total_books"], recent | reading), star=any(k in mk["star"] for k in e["aliases"]),
               known=any(k in mk["known"] for k in e["aliases"]), notyet=any(k in mk["notyet"] for k in e["aliases"]),
               examples=uniq[offset:offset + limit],
               ex_total=len(uniq), offset=offset, sentences=a["sentences"], total_books=a["total_books"])
    if e.get("frame_id"):
        try:
            import grammarpage
            f = next((x for x in grammarpage.sentence_patterns()["patterns"] if x["id"] == e["frame_id"]), None)
        except Exception:      # noqa: BLE001
            f = None
        if f:
            out["frame"] = {k: f.get(k) for k in ("title", "structure", "slots", "explain", "models", "theme")}
    return out


def mark(pid_, kind, on):
    """kind: star (☆ shortlist) · known (✓) · notyet (✗ from "Do you know these?"; boosted in To learn).
    known and notyet exclude each other."""
    if kind not in ("star", "known", "notyet"):
        raise ValueError("kind")
    e = find(pid_)
    if not e:
        return {"error": "no such pattern"}
    keys = e["aliases"]
    kinds = [kind] + ([{"known": "notyet", "notyet": "known"}[kind]] if on and kind != "star" else [])
    with S.db() as c:
        c.executemany("DELETE FROM pattern_marks WHERE key=? AND kind=?", [(k, kd) for k in keys for kd in kinds])
        if on:
            c.execute("INSERT OR REPLACE INTO pattern_marks(key, kind, ts) VALUES(?,?,?)", (keys[0], kind, time.time()))
    out = {"ok": True, kind: bool(on)}
    if len(kinds) > 1:
        out[kinds[1]] = False
    return out


def route(h, method, p, q):
    if p == "/api/grammar/patterns" and method == "GET":
        return h.send(200, listing()) or True
    if p == "/api/grammar/pattern" and method == "GET":
        d = page(q.get("id") or "", int(q.get("offset") or 0), min(200, int(q.get("limit") or 40)))
        return h.send(200 if d else 404, d or {"error": "no such pattern"}) or True
    if p == "/api/grammar/patterns/mark" and method == "POST":
        b = h.body()
        try:
            return h.send(200, mark(b.get("id") or "", b.get("kind") or "", bool(b.get("on")))) or True
        except ValueError:
            return h.send(400, {"error": "unknown mark kind"}) or True
    if p == "/api/grammar/patterns/rebuild" and method == "POST":
        import jobs
        b = h.body()
        params = {k: b[k] for k in ("books", "per_book") if b.get(k)}
        j = jobs.enqueue(KIND, params, key="library", force=True)
        return h.send(200, {"job": j}) or True
    return False


if __name__ == "__main__":
    child_main(sys.argv[1:])
