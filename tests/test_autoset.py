"""📲 The auto-set rule (autoset.select): recency, caps per kind, 📌 keep exceptions, dropped/finished/removed.

    python3 tests/test_autoset.py            # pure, no server needed
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import autoset  # noqa: E402

fails = 0
NOW = 2_000_000_000.0
DAY = 86400


def check(name, ok, extra=""):
    global fails
    print(("ok   " if ok else "FAIL ") + name + (f"  ({extra})" if extra and not ok else ""))
    fails += 0 if ok else 1


def bk(tid, last, kind="book", **kw):
    return {"tid": str(tid), "kind": kind, "last": last, "status": kw.pop("status", "in_progress"), **kw}


def tids(items, kind=None):
    return [x["tid"] for x in items if kind is None or x["kind"] == kind]


# recency + cap per kind
books = [bk(i, NOW - i * 100) for i in range(1, 9)]                 # 1 = most recent
manga = [bk(100 + i, NOW - i * 50, "manga") for i in range(1, 8)]
abs_ = [bk(f"ab{i}", NOW - i * 10, "audiobook", status=None) for i in range(1, 6)]
items, why = autoset.select(books + manga + abs_, now=NOW)
check("5 most recent books, newest first", tids(items, "book") == ["1", "2", "3", "4", "5"], tids(items, "book"))
check("5 most recent manga", tids(items, "manga") == ["101", "102", "103", "104", "105"])
check("3 most recent audiobooks", tids(items, "audiobook") == ["ab1", "ab2", "ab3"])
check("older ones fall off", why.get("6") == "older" and why.get("106") == "older" and why.get("ab4") == "older")
check("caps are per kind (manga don't push books out)", len(tids(items, "book")) == 5)

# configurable caps
items, _ = autoset.select(books + manga, caps={"book": 2, "manga": 0}, now=NOW)
check("caps configurable (2 books, 0 manga)", tids(items) == ["1", "2"])

# dropped / finished / removed / never opened
c = [bk(1, NOW, status="dropped"), bk(2, NOW - 1, status="read"), bk(3, NOW - 2, removed=True), bk(4, None, status="unread"),
     bk(5, NOW - 3, status="unread")]
items, why = autoset.select(c, now=NOW)
check("dropped, finished, removed, never opened → off; opened but unread → on", tids(items) == ["5"], tids(items))
check("reasons", why == {"1": "dropped", "2": "finished", "3": "removed", "4": "never opened"}, why)
check("a dropped book doesn't take a slot", len(autoset.select([bk(1, NOW, status="dropped")] + books, now=NOW)[0]) == 5
      and tids(autoset.select([bk(1, NOW, status="dropped")] + books[1:], now=NOW)[0])[0] == "2")

# 📌 keep on phone
c = books + [bk(50, NOW - 99999, kept=True), bk(51, NOW, status="read", kept=True), bk(52, NOW, status="dropped", kept=True),
             bk(53, NOW, removed=True, kept=True)]
items, why = autoset.select(c, now=NOW)
got = {x["tid"]: x["reason"] for x in items}
check("kept beyond the cap stays", got.get("50") == "kept")
check("kept + finished / dropped stays", got.get("51") == "kept" and got.get("52") == "kept")
check("kept + removed from the library goes", "53" not in got and why["53"] == "removed")
check("kept ones don't use up the cap", [t for t, r in got.items() if r == "recent"] == ["1", "2", "3", "4", "5"])
check("a recent kept one counts as recent", autoset.select([bk(9, NOW, kept=True)], now=NOW)[0][0]["reason"] == "recent")

# audiobooks: finished only after the keep days
a = [bk("ab1", NOW, "audiobook", status=None, finished=NOW - 1 * DAY), bk("ab2", NOW - 5, "audiobook", status=None, finished=NOW - 3 * DAY),
     bk("ab3", NOW - 6, "audiobook", status=None, finished=NOW - 9 * DAY, kept=True)]
items, why = autoset.select(a, now=NOW, finished_keep_days=2)
check("finished audiobook stays 2 days, then goes, unless kept", tids(items) == ["ab1", "ab3"] and why.get("ab2") == "finished", (tids(items), why))

# ties are stable
items, _ = autoset.select([bk(2, NOW), bk(1, NOW)], now=NOW)
check("ties by tid", tids(items) == ["1", "2"])
check("audio flag passes through", autoset.select([bk(1, NOW, audio=True)], now=NOW)[0][0]["audio"] is True)


# 📖 next volume: past 80 % → the next one joins, outside the caps, until it's opened
ser = [bk(1, NOW, series="狼と香辛料", vol=1, progress=0.85), bk(2, None, status="unread", series="狼と香辛料", vol=2),
       bk(3, None, status="unread", series="狼と香辛料", vol=3)] + [bk(10 + i, NOW - 10 - i) for i in range(5)]
items, why = autoset.select(ser, now=NOW)
got = {x["tid"]: x["reason"] for x in items}
check("next volume joins at 85 %", got.get("2") == "next" and "3" not in got, got)
check("next volume doesn't count against the cap", len([r for r in got.values() if r == "recent"]) == 5)
ser[0]["progress"] = 0.5
check("not before 80 %", "2" not in tids(autoset.select(ser, now=NOW)[0]))
ser[0]["progress"] = 0.9
ser[1].update(last=NOW - 99999, status="in_progress")          # opened long ago: competes on recency
check("an opened next volume competes on recency", "2" not in tids(autoset.select(ser, now=NOW)[0]))
ab = [bk("ab1", NOW, "audiobook", status=None, progress=0.95, next="ab2"), bk("ab2", None, "audiobook", status=None)]
check("audiobook next by its `next`", {x["tid"]: x["reason"] for x in autoset.select(ab, now=NOW)[0]} == {"ab1": "recent", "ab2": "next"})
mg = [bk(5, NOW, "manga", series="宝石の国", vol=1, progress=0.8), bk(6, None, "manga", series="宝石の国", vol=2), bk(7, None, "manga", series="other", vol=2)]
check("manga next by series", tids(autoset.select(mg, now=NOW)[0]) == ["5", "6"])
check("travel: next volumes regardless of progress", "2" in tids(autoset.select(
    [dict(ser[0], progress=0.1), bk(2, None, status="unread", series="狼と香辛料", vol=2)], now=NOW, travel=True)[0]))

# series keys / volume numbers (index.html rawSeries / libVol)
check("series key", autoset.series_key("book", "狼と香辛料XII (電撃文庫)") == "狼と香辛料"
      and autoset.series_key("manga", "宝石の国 3") == "宝石の国", autoset.series_key("book", "狼と香辛料XII (電撃文庫)"))
check("volume numbers", autoset.vol_of("狼と香辛料XII") == 12 and autoset.vol_of("幼女戦記 2 Plus Ultra") == 2 and autoset.vol_of("Re:ゼロ") == 0)

# ✈ travel mode caps: raised while on, down one per kind per day after it's off
st = {"caps": {"book": 5, "manga": 5, "audiobook": 3}, "travel_caps": {"book": 10, "manga": 10, "audiobook": 3}}
check("travel on → travel caps", autoset.effective_caps(dict(st, travel=True), NOW) == {"book": 10, "manga": 10, "audiobook": 3})
check("travel off today → still travel caps", autoset.effective_caps(dict(st, travel=False, travel_off_at=NOW - 3600), NOW)["book"] == 10)
check("3 days later → 7", autoset.effective_caps(dict(st, travel=False, travel_off_at=NOW - 3 * DAY - 1), NOW)["book"] == 7)
check("long after → normal", autoset.effective_caps(dict(st, travel=False, travel_off_at=NOW - 30 * DAY), NOW) == st["caps"])

print("all ok" if not fails else f"{fails} failed")
sys.exit(1 if fails else 0)
