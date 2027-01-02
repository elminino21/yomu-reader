"""Japanese reader helper. Local only (127.0.0.1).

Serves the reader page and a small JSON API:
  - splits text into sentences and words (Sudachi), adds furigana
  - reads Anki through AnkiConnect, READ-ONLY (see ANKI_ALLOWED)
  - plays sentences through the local VOICEVOX engine (cached)
  - keeps texts, progress and your "known" marks in reader.db (SQLite)

Run:  ./run.sh   (then open http://127.0.0.1:8790)

Your own data (database, audio cache, imported manga/books) lives in ./userdata unless
YOMU_DATA or "data_dir" in config.json points somewhere else.
"""
import hashlib
import os
import html
from html.parser import HTMLParser
import itertools
import json
import re
import shlex
import shutil
import subprocess
import sys
import sqlite3
import threading
import unicodedata
import time
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from sudachipy import Dictionary, SplitMode

import auth   # device pairing + tokens + extra listeners (mobile)
import jobs   # persistent queue for slow work (mobile)
import offline  # offline book bundles for the phone app + /api/offline/sync (mobile)
import sync     # always-on phone sync: /api/sync/*, reading-activity log, stale-bundle refresh (mobile)
import audiobooks  # 🎧 audiobook library (any language, not tokenized): /api/audiobooks/*
import autoset  # 📲 automatic phone library: what you read here is on the phone (the "auto set")
import grammarpack  # 文 the grammar pack: grammar search + cards for the phone app offline
import ankisync  # push the Mac's Anki collection to AnkiWeb (so AnkiDroid on the phone stays current)
import grammarpage  # 文 the grammar point page (#grammar/<point>) + 📅 weekly grammar check-in
import patterncorpus  # 🧩 common sentence patterns: mined from your books + Hanabira + frames + 📌, ranked (/api/grammar/patterns*)
import patternpractice  # 🗣 Try it: prompts for a pattern + your sentences checked by Claude (/api/grammar/pattern/practice|check)
import voice      # 🎙 Koe voice recorder: transcripts + English/Spanish tidy-ups: /api/voice/*
import booksync   # 🎧 read-along for Japanese books whose audiobook is in the audio folders (Whisper + textsync)
import librivox   # ＋ LibriVox: public-domain Portuguese / French audiobooks into the audiobook library
import lang_pt     # 🇧🇷 Brazilian Portuguese texts (texts.lang='pt'): sentences, words, grammar, dictionary, voice
import practice   # 🎯 one multiple-choice question at a time (your workbooks in <data_dir>/practice): /api/practice*
import listening  # 🎧 listening log (read-along, shadowing, audiobooks), kept apart from reading: /api/listen*

HERE = Path(__file__).resolve().parent
# READER_DB / READER_PORT let tests run on a copy without touching your data
CONFIG_FILE = Path(os.environ.get("YOMU_CONFIG") or HERE / "config.json")   # YOMU_CONFIG: a test copy
_user_cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8")) if CONFIG_FILE.exists() else {}
DATA = Path(os.path.expanduser(os.environ.get("YOMU_DATA") or _user_cfg.get("data_dir") or str(HERE / "userdata")))
DATA.mkdir(parents=True, exist_ok=True)
DB_PATH = Path(os.environ.get("READER_DB") or DATA / "reader.db")
CACHE = DATA / "cache"
AUDIO_CACHE = CACHE / "audio"
INDEX_FILE = CACHE / "anki_index.json"
# Optional offline dictionary: a Yomitan-style SQLite index with a Jitendex source
# (YomiLens' copy is found automatically). Set "dictionary_db" in config.json to use another.
_YOMILENS = Path.home() / "Library/Application Support/Anki2/User 1/YomiLens/yomi_index.db"
DICT_DB = Path(os.path.expanduser(_user_cfg.get("dictionary_db") or str(_YOMILENS)))

DEFAULT_CONFIG = {
    "port": 8790,
    "listen_lan": "off",        # mobile: also listen on the home network address (paired devices only)
    "listen_tailscale": "off",  # mobile: also listen on the Tailscale address (paired devices only)
    "ai_backend": "claude-cli",
    "ai_model": "sonnet",
    "drop_stale_days": 365,
    "scan_new_books": "on",
    "media_dirs": [],
    "media_remote": [],
    "audio_dirs": [],
    "audiobook_dirs": ["~/Documents/LanguageLibrary/audiobooks"],   # 🎧 Audiobooks library (any language)
    "whisper_python": "",        # a Python with mlx-whisper for 📝 transcripts; empty = tools/whisper-venv/bin/python
    "whisper_model": "mlx-community/whisper-large-v3-turbo",
    "phone_auto": "on", "phone_books": 5, "phone_manga": 5, "phone_audiobooks": 3, "phone_manga_vols": 3,
    "phone_audio_mobile": "on", "phone_storage_gb": 15, "phone_travel": "off", "phone_travel_books": 10,
    "phone_travel_manga": 10, "phone_travel_off_at": "", "phone_word_audio": 400, "phone_word_audio_mb": 20,
    "audiobook_finished_keep_days": 2,
    "media_finished_keep_days": 7,       # a series you marked finished (not 📌 kept): its video files are deleted after this   # a finished audiobook's offline copy is removed after this (unless 📌 kept)
    "media_idle_minutes": 30,
    "anki_url": "http://127.0.0.1:8765",
    "voicevox_url": "http://127.0.0.1:50021",
    "speaker": 14,               # 冥鳴ひまり
    "dialogue_speaker": 14,      # set to 11 (玄野武宏) to voice 「…」 lines differently
    "kanji_note_type": "Japanese Kanji",
    "kanji_deck": "",            # deck where new kanji cards go (＋ Add to kanji deck); empty = off
    # ＋ Anki on a sentence: where the card goes and which fields of the note type get what
    "sentence_deck": "",         # empty = off
    "sentence_note_type": "Japanese to English",
    "sentence_field_text": "Expression",     # the sentence (grammar part in red)
    "sentence_field_reading": "Reading",     # Anki furigana: 宿題[しゅくだい]
    "sentence_field_meaning": "English",
    "sentence_tags": ["reader"],
    "sentence_audio_field": "Expression",    # VOICEVOX audio goes on the end of this field; empty = no audio
    "kanji_field": "Kanji",
    "kanji_card": "1",            # which card of the kanji note the reader schedules (1 = Recognition); the others (Recall) are left alone
    # Anki search for your sentence cards (grammar notes are read from here), e.g. "deck:Japanese"
    "sentence_scope": "",
    # known = a single kanji studied in the kanji deck, or a word you marked known in the reader.
    # The Vocab field is used only to correct readings, never to assume a word is known.
    "kanji_vocab_field": "Vocab",
    # grammar levels matched in the reader (N5/N4 particles match almost everything)
    "grammar_levels": ["N1", "N2", "N3", "N4"],
    # a matched form shared by this many points or more is too generic to show (ない, の, から)
    "grammar_max_shared": 4,
    # a word whose kanji you've all studied becomes known after this many "I know it" clicks,
    # each at least confirm_gap_days after the previous one that counted
    "confirm_needed": 3,
    "confirm_gap_days": 6,
    # links (NHK, web) you've finished reading leave the library this many days later; stats stay
    "link_keep_days": 10,
    # tags on sentence notes that are not grammar point names
    "not_grammar_tags": ["bunpro", "audio", "grammar", "Transitive", "Intransitive", "Verbs",
                         "duplicate", "leech", "marked"],
    # where the drop folder lives (files dropped there are imported on their own); empty = <data>/drop
    "drop_folder": "",
    # mokuro command for manga OCR; empty = look it up on PATH
    "mokuro": "",
    "dictionary_db": "",         # empty = YomiLens' copy if it exists
    # 🔊 in the word pop-up: "online" = native recordings from JapanesePod101 (like Yomitan),
    # falling back to VOICEVOX; "voicevox" = offline voice only
    "word_audio": "online",
    "data_dir": "",              # empty = ./userdata
    "manga_dir": "",             # where imported manga pages are kept; empty = <data>/manga
    "books_dir": "",             # safe copies of imported book files; empty = <data>/books
    "backup_dir": "",            # daily copies of reader.db; empty = <data>/backups
    "backup_keep": 30,           # how many daily backups to keep
}

# AnkiConnect actions this helper may call. Reading only, except the three used by the
# "＋ Add to kanji deck / today's reviews" buttons (you confirm each click).
ANKI_ALLOWED = {"version", "findNotes", "findCards", "notesInfo", "cardsInfo", "guiBrowse",
                "setDueDate", "unsuspend", "addNote", "getReviewsOfCards",
                "retrieveMediaFile",   # read-only: a note's [sound:…] file for the grammar page
                "forgetCards",         # "↺ Reset (learn again)" on the grammar page and the kanji pop-up: only those cards, you confirm
                "cardsToNotes", "addTags",   # ✓ I know it: tag the kanji note reader-known
                "deckNames",           # read-only: the sentence deck's level subdecks (::N1 … ::N5, ::Other)
                "cardReviews",         # read-only: 🃏 Anki sentence cards reviewed per day (exam plan, shown as extra)
                "sync"}       # sync = AnkiWeb sync (ankisync.py); changes nothing in the collection itself

# Readings the tokenizer gets wrong in everyday text (surface -> hiragana).
READING_FIXES = {"私": "わたし", "一杯": "いっぱい", "一人": "ひとり", "二人": "ふたり",
                 "店": "みせ", "一緒": "いっしょ", "大人": "おとな", "今朝": "けさ", "昨日": "きのう",
                 "明日": "あした", "今年": "ことし", "上手": "じょうず", "下手": "へた", "部屋": "へや",
                 # found by checking the whole library against Jitendex (2026-12-23)
                 "亜人": "あじん", "一列": "いちれつ", "数人": "すうにん", "数歩": "すうほ", "五男": "ごなん",
                 "兎耳": "うさみみ", "一回": "いっかい", "世話係": "せわがかり", "間近": "まぢか", "棒きれ": "ぼうきれ",
                 "悪鬼": "あっき", "甘えん坊": "あまえんぼう", "陣取り": "じんとり", "神子": "みこ", "名代": "みょうだい",
                 "悪神": "あくじん", "二十八": "にじゅうはち", "余": "よ", "改": "かい", "縮地": "しゅくち",
                 # 無職転生 names
                 "人神": "ひとがみ", "海人": "かいじん", "七星": "ななほし"}
# numbers never get furigana (四十, 二〇二六, 三千五百)
NUMERALS = set("〇零一二三四五六七八九十百千万億兆0123456789０１２３４５６７８９")
# number + counter (二人, 一度, 三日, 二十歳) is a count, not a vocabulary word.
# Real words that only look like one stay words:
NOT_COUNTERS = {"一番", "一部", "一体", "一方", "一生", "一面", "一時", "一応", "一流", "一般", "一緒", "一同",
                "一人前", "何等", "一言", "一気", "一斉", "一致", "一種", "一層", "一旦", "一切", "一向", "一段", "一見",
                "十分", "二重", "一瞬", "万一", "一律", "一味", "一行", "一家", "一目", "一心", "一年生"}
COUNTERS = set("人つ個本枚冊台匹頭羽杯回度階歳才日月年時分秒週円倍番件軒着足通名組点位等歩")
# 何 before these is なに, otherwise the tokenizer's choice stands
NANI_NEXT = set("がをもかにへやと") | {"より", "から", "まで"}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        cfg.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
    else:
        CONFIG_FILE.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2), encoding="utf-8")
    return cfg


CFG = load_config()

# Settings shown on the ⚙ Settings page: (key, group, label, type, hint, needs restart)
SETTINGS = [
    ("anki_url", "Anki", "AnkiConnect address", "text", "Anki must be open with the AnkiConnect add-on", False),
    ("kanji_note_type", "Anki", "Kanji note type", "text", "Note type of your kanji cards", False),
    ("kanji_field", "Anki", "Kanji field", "text", "Field that holds the single kanji", False),
    ("kanji_vocab_field", "Anki", "Vocab field (optional)", "text", "Used only to correct readings", False),
    ("kanji_deck", "Anki", "Deck for new kanji cards", "text", "Empty turns off ＋ Add to kanji deck", False),
    ("sentence_scope", "Anki", "Sentence cards search", "text", 'Anki search, e.g. "deck:Japanese::Sentences". Grammar points come from here', False),
    ("grammar_levels", "Anki", "Grammar levels to match", "list", "Comma-separated, e.g. N1, N2, N3", False),
    ("sentence_deck", "Anki", "Deck for new sentence cards", "text", "＋ Anki on a sentence adds a card here. Empty turns it off", False),
    ("sentence_note_type", "Anki", "Sentence note type", "text", "", False),
    ("sentence_field_text", "Anki", "Field: sentence", "text", "Gets the sentence, with the grammar part in red", False),
    ("sentence_field_reading", "Anki", "Field: reading (optional)", "text", "Gets the sentence with Anki furigana: 宿題[しゅくだい]", False),
    ("sentence_field_meaning", "Anki", "Field: meaning", "text", "Gets the English", False),
    ("sentence_tags", "Anki", "Tags for new sentence cards", "list", "Comma-separated. The grammar point and its level are added too", False),
    ("sentence_audio_field", "Anki", "Field for the sentence audio", "text", "VOICEVOX reads the sentence and the sound goes at the end of this field. Empty = no audio", False),
    ("confirm_needed", "Known words", "Checks before a word counts as learned", "int", "For words whose kanji you've all studied", False),
    ("confirm_gap_days", "Known words", "Days between checks", "int", "", False),
    ("drop_stale_days", "Library", "Dropped books become \"No longer interested\" after (days)", "int", "They stay in the list, just grouped apart", False),
    ("ai_backend", "AI tutor", "AI tutor", "text", "claude-cli = the Claude Code command on this Mac (your account) · off = hide Ask AI", False),
    ("ai_model", "AI tutor", "Model", "text", "sonnet (good and quick) · opus (best, slower) · haiku (fastest)", False),
    ("link_keep_days", "Library", "Remove read articles after (days)", "int", "Stats stay. 📌 Keep stops removal", False),
    ("voicevox_url", "Audio", "VOICEVOX address", "text", "Optional local text-to-speech engine", False),
    ("speaker", "Audio", "Voice id", "int", "VOICEVOX speaker id (14 = 冥鳴ひまり)", False),
    ("dialogue_speaker", "Audio", "Voice id for 「…」 lines", "int", "Same as above for one voice", False),
    ("word_audio", "Audio", "Word pronunciation (🔊)", "text", "online = native recordings from JapanesePod101, like Yomitan (VOICEVOX if none) · voicevox = offline only", False),
    ("scan_new_books", "Files", "Look for new books", "text", "on = import what lands in the drop folder and list new e-books in Downloads · off = only what you add yourself (Import file…)", False),
    ("media_dirs", "Watch", "Video folders", "list", "Comma-separated folders with anime, dramas and movies (e.g. ~/Movies/Japanese). Played where they are, nothing is copied", False),
    ("audio_dirs", "Books", "Audiobook folders", "list", "Where your audiobooks are (MP3/M4B). A book with a matching audiobook shows 🎧 audio in the Library, ready to be lined up for read-along", False),
    ("audiobook_dirs", "Audiobooks", "Audiobook library folders", "list", "Comma-separated. Each folder: a series folder with its volumes (1 - …, Level 1…), or a book folder with its files. Shown under 🎧 Audiobooks in the Library", False),
    ("whisper_python", "Audiobooks", "Python with mlx-whisper (📝 Transcribe)", "text", "Empty = tools/whisper-venv/bin/python inside the reader folder", False),
    ("audiobook_finished_keep_days", "Audiobooks", "Remove a finished audiobook from the phone after (days)", "int", "Unless 📌 Keep on phone is on", False),
    ("media_finished_keep_days", "Anime", "Delete a finished series' files after (days)", "int", "Only series you marked ✓ Finished without 📌 Keep; watch history stays", False),
    ("media_remote", "Watch", "Folders on other computers", "list", "host:/folder over SSH (e.g. mypi:/srv/anime). An episode is copied to a temporary cache when you play it, the next one while you watch", False),
    ("media_idle_minutes", "Watch", "Clean up unpacked episodes after (minutes idle)", "int", "Episodes inside ZIP/RAR/7z are unpacked to a temporary copy to play; it's removed after this long without watching", False),
    ("drop_folder", "Files", "Drop folder", "text", "Files dropped here are imported automatically. Empty = inside the data folder", True),
    ("dictionary_db", "Files", "Offline dictionary (SQLite)", "text", "Optional Yomitan-style index with Jitendex", True),
    ("mokuro", "Files", "mokuro command (manga OCR)", "text", "Empty = find it on PATH", True),
    ("data_dir", "Files", "Data folder", "text", "Database, audio cache, manga and books. Empty = ./userdata", True),
    ("manga_dir", "Files", "Manga folder", "text", "Where imported manga pages are kept. Empty = inside the data folder", True),
    ("books_dir", "Files", "Books folder", "text", "Safe copies of imported book files. Empty = inside the data folder", True),
    ("backup_dir", "Files", "Backup folder", "text", "A copy of your reading data every day. Empty = inside the data folder", True),
    ("backup_keep", "Files", "Daily backups to keep", "int", "", False),
    ("port", "Files", "Port", "int", "", True),
    # mobile: shown as toggles in ⚙ Settings → Devices (not in the generic form)
    ("listen_lan", "Devices", "Home network", "text", "on = paired phones on the same Wi-Fi can reach the reader", False),
    ("listen_tailscale", "Devices", "Tailscale (private VPN)", "text", "on = paired phones on your tailnet can reach the reader", False),
    # 📲 automatic phone library (autoset.py): what you read here is on the phone without asking
    ("phone_auto", "Devices", "Automatic phone library", "text", "on = the books, manga and audiobooks you're reading here are kept on the phone", False),
    ("phone_books", "Devices", "Books on the phone", "int", "The most recently read books kept on the phone", False),
    ("phone_manga", "Devices", "Manga on the phone", "int", "The most recently read manga kept on the phone", False),
    ("phone_audiobooks", "Devices", "Audiobooks on the phone", "int", "The most recently played audiobooks kept on the phone", False),
    ("phone_manga_vols", "Devices", "Manga volumes with pages", "int", "Page images for the current volume and the next ones (text for all)", False),
    ("phone_audio_mobile", "Devices", "Audio over mobile data", "text", "on = read-along audio and audiobooks also download on mobile data (off = Wi-Fi only)", False),
    ("phone_storage_gb", "Devices", "Space for yomu on the phone (GB)", "int", "Near the limit the oldest automatic downloads go first (never 📌 kept ones)", False),
    ("phone_travel", "Devices", "Travel mode", "text", "on = more on the phone (travel caps) and the next volumes, downloaded right away", False),
    ("phone_travel_books", "Devices", "Books in travel mode", "int", "", False),
    ("phone_travel_manga", "Devices", "Manga in travel mode", "int", "", False),
    ("phone_travel_off_at", "Devices", "Travel mode switched off at", "text", "(set by the reader) extras fall off one per day after this", False),
    ("phone_word_audio", "Devices", "Word recordings per book", "int", "🔊 for the words you don't know yet, most frequent first, so it works offline", False),
    ("phone_word_audio_mb", "Devices", "Word recordings per book (MB)", "int", "", False),
]


def settings_payload():
    vals = {k: CFG.get(k, DEFAULT_CONFIG.get(k, "")) for k, *_ in SETTINGS}
    return {"fields": [{"key": k, "group": g, "label": l, "type": t, "hint": h, "restart": r,
                        "value": vals[k], "default": DEFAULT_CONFIG.get(k, "")} for k, g, l, t, h, r in SETTINGS],
            "config_file": str(CONFIG_FILE)}


def save_settings(new):
    types = {k: t for k, _, _, t, _, _ in SETTINGS}
    cur = json.loads(CONFIG_FILE.read_text(encoding="utf-8")) if CONFIG_FILE.exists() else {}
    for k, v in new.items():
        if k not in types:
            continue
        t = types[k]
        if t == "int":
            v = int(v)
            if v < 0:
                raise ValueError(f"{k} can't be negative")
        elif t == "list":
            v = [x.strip() for x in (v.split(",") if isinstance(v, str) else v) if str(x).strip()]
        else:
            v = str(v).strip()
        cur[k] = v
        CFG[k] = v
    CONFIG_FILE.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    return settings_payload()

# JLPT word lists (open-anki-jlpt-decks, based on Jonathan Waller's tanos.co.uk lists, CC BY)
JLPT_DIR = HERE / "data" / "jlpt_words"   # MIT / CC BY, see data/jlpt_words/SOURCE.md
LV_ORDER = {"N5": 5, "N4": 4, "N3": 3, "N2": 2, "N1": 1}


def load_jlpt():
    import csv
    words, kana = {}, {}
    for n in (5, 4, 3, 2, 1):            # easiest level wins when a word is listed twice
        f = JLPT_DIR / f"n{n}.csv"
        if not f.exists():
            continue
        for row in csv.DictReader(open(f, encoding="utf-8")):
            for e in re.split(r"[、;/・，,（）()]", row["expression"]):
                e = e.strip().replace("〜", "").replace("～", "")
                if e:
                    words.setdefault(e, f"N{n}")
            r = row["reading"].strip()
            if r and not re.search(r"[\u4e00-\u9fff]", row["expression"]):
                kana.setdefault(r, f"N{n}")
    return words, kana


JLPT_WORDS, JLPT_KANA = load_jlpt()
TOK = Dictionary(dict="core").create()
TOK_LOCK = threading.Lock()


def load_jlpt_norm():
    """{normalized form: level}: やはり / やっぱり / 矢張り are one word (矢張り), whichever way the list or the book spells it."""
    import csv
    out = {}
    for n in (5, 4, 3, 2, 1):
        f = JLPT_DIR / f"n{n}.csv"
        if not f.exists():
            continue
        for row in csv.DictReader(open(f, encoding="utf-8")):
            forms = [e.strip().replace("〜", "").replace("～", "") for e in re.split(r"[、;/・，,（）()]", row["expression"])]
            if not re.search(r"[\u4e00-\u9fff]", row["expression"]):
                forms.append(row["reading"].strip())
            for e in filter(None, forms):
                ms = list(TOK.tokenize(e, SplitMode.B))
                if len(ms) == 1:
                    out.setdefault(ms[0].normalized_form(), f"N{n}")
    return out


JLPT_NORM = load_jlpt_norm()


def jlpt_of(*keys):
    """JLPT level of a word, by any of its spellings (written form, dictionary form, normalized form)."""
    for k in keys:
        if k and k in JLPT_WORDS:
            return JLPT_WORDS[k]
    for k in keys:
        if k and k in JLPT_NORM:
            return JLPT_NORM[k]
    return None


def kana_word(s, pos0):
    """A word written in hiragana that counts like any other word (とにかく, やはり, いきなり): content word, 2+ kana,
    no kanji, not katakana (loanwords aren't counted). Its key is the normalized form, so とにかく and 兎に角 are one word."""
    return pos0 in CONTENT_POS and len(s) >= 2 and not has_kanji(s) and bool(re.search(r"[ぁ-ゖ]", s)) \
        and not re.search(r"[ァ-ヺ]", s)


# ---------------------------------------------------------------- text helpers

def is_kanji(c):
    return "一" <= c <= "鿿" or c in "々〆ヶ"


def has_kanji(s):
    return any(is_kanji(c) for c in s)


def hira(s):
    return "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in s)


def tokenize(text, mode=SplitMode.B):
    with TOK_LOCK:
        return [(m.surface(), m.reading_form(), m.normalized_form(), m.dictionary_form(),
                 m.part_of_speech()[0], m.begin(), m.end()) for m in TOK.tokenize(text, mode)]


_OPEN, _CLOSE = "「『（(【", "」』）)】"
_END = "。！？!?"


def split_sentences(text):
    """-> list of (paragraph_no, sentence). A quote 「…」 stays with the words around it,
    so 「行こう。」と言った。 is one sentence; a quote on its own line is its own sentence.
    🇧🇷 Portuguese prose (no Japanese in it) is split by lang_pt instead."""
    if lang_pt.looks_pt(text):
        return lang_pt.split_sentences(text)
    out = []
    paras = [p.strip() for p in re.split(r"\n+", text.replace("\r", "")) if p.strip()]
    for pno, p in enumerate(paras):
        depth, buf, i = 0, "", 0
        while i < len(p):
            c = p[i]
            buf += c
            if c in _OPEN:
                depth += 1
            elif c in _CLOSE and depth:
                depth -= 1
                nxt = p[i + 1] if i + 1 < len(p) else ""
                if depth == 0 and (nxt == "" or nxt in _OPEN):
                    out.append((pno, buf.strip())); buf = ""
            elif c in _END and depth == 0:
                while i + 1 < len(p) and (p[i + 1] in _END or p[i + 1] in _CLOSE):
                    i += 1; buf += p[i]
                out.append((pno, buf.strip())); buf = ""
            i += 1
        if buf.strip():
            out.append((pno, buf.strip()))
    return out


def ruby_parts(surface, reading):
    """Align a reading with its surface: 閉め+しめ -> [('閉','し'),('め',None)]."""
    reading = hira(reading)
    runs = re.findall(r"[一-鿿々〆ヶ]+|[^一-鿿々〆ヶ]+", surface)
    pat = "".join("(.+?)" if has_kanji(r) else "(" + re.escape(hira(r)) + ")" for r in runs)
    m = re.fullmatch(pat, reading)
    if not m:
        return [(surface, reading)]
    return [(r, g if has_kanji(r) else None) for r, g in zip(runs, m.groups())]


_TIME_NEXT = ("後", "前", "間", "ほど", "程", "くらい", "ぐらい", "位", "以内", "以上", "おき", "ごと", "毎", "待", "経", "たっ",
              "遅", "早", "近く", "前後", "弱", "強", "足らず", "かかる", "かかっ", "掛")
_TIME_PREV = ("あと", "後", "約", "およそ", "毎", "各", "ほんの", "たった", "わずか", "僅か", "残り")


def jippun(toks, i):
    """十分 as "10 minutes" (十分後 / あと十分 / 十分待つ) rather than "enough" (もう十分だ / 十分な)."""
    nxt = toks[i + 1][0] if i + 1 < len(toks) else ""
    prv = toks[i - 1][0] if i > 0 else ""
    return nxt.startswith(_TIME_NEXT) or prv in _TIME_PREV or prv.endswith(("時", "時間"))


def apply_reading_fixes(toks, manual):
    """Merge tokens like 一+杯 when the pair has a fixed reading; fix 私/何/店 etc."""
    out, i = [], 0
    while i < len(toks):
        t = list(toks[i])
        for n in (3, 2):
            if i + n - 1 < len(toks):
                joined = "".join(x[0] for x in toks[i:i + n])
                if joined in READING_FIXES or joined in manual:
                    last = toks[i + n - 1]
                    t = [joined, "", joined, joined, "名詞", t[5], last[6]]
                    i += n - 1
                    break
        s = t[0]
        if s in manual:
            t[1] = manual[s]
        elif s.startswith("行っ") and t[3] == "行う" and not any(x[0] == "を" for x in toks[max(0, i - 4):i]):
            t[1] = "イッ" + t[1][len("オコナッ"):] if t[1].startswith("オコナッ") else t[1]   # 二人で行った = いった; 会議を行った stays
        elif s == "十分":
            t[1] = "じっぷん" if jippun(toks, i) else "じゅうぶん"
        elif s == "分" and out and out[-1][0] and all(ch in NUMERALS for ch in out[-1][0]):
            t[1] = "ぷん" if out[-1][0][-1] in "一三四六八十百千万" else "ふん"     # 三分 さんぷん, 五分 ごふん
        elif s == "宛" and out and (out[-1][0][-1:] in NUMERALS or out[-1][0][-1:] in COUNTERS or out[-1][0] in ("一人", "二人")):
            t[1] = "ずつ"        # ２回宛 / 一人宛 = ずつ "each" (old spelling); 田中様宛 stays あて
        elif s in READING_FIXES:
            t[1] = READING_FIXES[s]
        elif s in IX.vocab and len(s) > 1:
            # words from your kanji cards fix readings of compounds; a lone kanji keeps the reading from its
            # sentence (the cards list 人=じん, 来=らい, which is wrong in あの人 / 来ます)
            t[1] = IX.vocab[s]["r"]
        elif s == "人" and i + 1 < len(toks) and toks[i + 1][0] in ("の", "が", "は", "を", "に", "も", "と", "で", "へ") \
                and not (out and (out[-1][0][-1:] in NUMERALS or out[-1][4] == "名詞")):
            t[1] = "ひと"        # 人の世界 / 人が: on its own it's ひと (not 三人 / 外国人)
        elif s == "許" and i + 1 < len(toks) and toks[i + 1][0][:1] in "さしすせそ":
            t[1] = "ゆる"        # 許さん / 許して: the tokenizer splits off 許 and reads it きょ
        elif s == "何":
            nxt = toks[i + 1][0] if i + 1 < len(toks) else ""
            if nxt in NANI_NEXT or nxt[:1] in NANI_NEXT:
                t[1] = "なに"
        out.append(t)
        i += 1
    return out


def plain(s):
    s = re.sub(r"\[sound:[^\]]*\]", "", s or "")
    s = re.sub(r"<br\s*/?>", " ", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    return html.unescape(s).replace("\xa0", " ").strip()


def safe_html(s):
    s = re.sub(r"\[sound:[^\]]*\]", "", s or "")
    s = re.sub(r"<(script|style|iframe)[^>]*>.*?</\1>", "", s, flags=re.S | re.I)
    s = re.sub(r"\son\w+\s*=\s*(\"[^\"]*\"|'[^']*'|\S+)", "", s, flags=re.I)
    return s.strip()


# ---------------------------------------------------------------- Anki (read-only)

def anki(action, _timeout=60, **params):
    if action not in ANKI_ALLOWED:
        raise PermissionError(f"AnkiConnect action not allowed (read-only): {action}")
    req = urllib.request.Request(CFG["anki_url"], json.dumps(
        {"action": action, "version": 6, "params": params}).encode())
    r = json.load(urllib.request.urlopen(req, timeout=_timeout))
    if r.get("error"):
        raise RuntimeError(f"{action}: {r['error']}")
    ankisync.changed(action)        # a write → AnkiWeb sync shortly after (no-op for reads)
    return r["result"]


def notes_info(ids, chunk=500):
    out = []
    for i in range(0, len(ids), chunk):
        out += anki("notesInfo", notes=ids[i:i + chunk])
    return out


_SUMMARY = re.compile(r"<summary>\s*📖\s*(.+?)\s+—\s*(.*?)</summary>", re.S)
LEVELS = ("N1", "N2", "N3", "N4", "N5")


def note_points(fields, tags, skip):
    """Same rule as the grammar_pause add-on: Bunpro Grammar field, else tags, else 📖 summary."""
    g = fields.get("Grammar")
    if g is not None and plain(g):
        return [plain(g)]
    pts = [t.replace("_", " ") for t in tags if t not in LEVELS and t.lower() not in skip and "::" not in t]
    if pts:
        return list(dict.fromkeys(pts))
    found = [plain(m[0]) for v in fields.values() for m in _SUMMARY.findall(v or "")]
    return list(dict.fromkeys(x for x in found if x))


def note_view(f):
    """Sentence, translation, meaning and explanation from either sentence note type."""
    if "Sentence" in f:
        return {"jp": plain(f["Sentence"]), "jp_html": f["Sentence"], "en": safe_html(f.get("Translation", "")),
                "meaning": plain(f.get("GramMeaning", "")), "explain": safe_html(f.get("GrammarExplanation", ""))}
    full = f.get("English", "")
    en = full.split('<div class="bunpro-info"')[0]
    m = _SUMMARY.search(full)
    body = re.search(r'<div class="body">(.*)</div>\s*</details>', full, re.S)
    return {"jp": plain(f.get("Expression", "")), "jp_html": f.get("Expression", ""), "en": safe_html(en),
            "meaning": plain(m.group(2)) if m else "", "explain": safe_html(body.group(1)) if body else ""}


def _plain_keep(s):
    s = re.sub(r"\[sound:[^\]]*\]", "", s or "")
    s = re.sub(r"<br\s*/?>", " ", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    return html.unescape(s).replace("\xa0", " ")


def highlighted(jp_html):
    """The grammar the note marks inside its sentence: <span class="grammar-point">…</span> or <b>…</b>."""
    s = re.sub(r"\[sound:[^\]]*\]", "", jp_html or "")
    s = re.sub(r"<rt>.*?</rt>", "", s, flags=re.S)
    spans = []
    for m in re.finditer(r'<span class="grammar-point">(.*?)</span>|<b>(.*?)</b>', s, re.S):
        # count without trimming, so a space before the bold part ("Tatami like this") isn't lost
        before = _plain_keep(s[:m.start()]).lstrip()
        raw = _plain_keep(m.group(1) or m.group(2) or "")
        inner = raw.strip()
        if inner:
            b0 = len(before) + (len(raw) - len(raw.lstrip()))
            spans.append((b0, b0 + len(inner)))
    return plain(s), spans


# Sudachi already normalizes わけ→訳, ため→為, ところ→所, もの→物, はず→筈, とき→時, but not こと/事 or よう/様
# ない after a verb is an auxiliary, on its own (ではない, がない) an adjective: one key, so both fit a pattern
_KEY_SAME = {"こと/名詞": "事/名詞", "様/形状詞": "よう/形状詞", "無い/形容詞": "ない/助動詞", "内/名詞": "うち/名詞"}


def _same_key(k):
    return _KEY_SAME.get(k, k)


def grammar_key(tok):
    """Token key for grammar matching: normalized form, so 得/得る, 訳/わけ and 事/こと line up."""
    return _same_key(f"{tok[2]}/{tok[4]}")


class AnkiIndex:
    """Everything the reader needs from Anki, built once and cached to cache/anki_index.json."""

    def __init__(self):
        self.kanji = {}          # kanji -> "studied" | "new" | "suspended"
        self.vocab = {}          # example word -> {"r": reading, "src": [kanji whose card lists it]}
        self.points = {}         # point -> {"level", "meaning", "notes": [nid], "sigs": [[keys]]}
        self.built = None
        self.kanji_first = {}    # studied kanji -> first review (unix time), for the "words known" chart
        self.error = None

    def load(self):
        if INDEX_FILE.exists():
            d = json.loads(INDEX_FILE.read_text(encoding="utf-8"))
            self.kanji, self.vocab, self.points, self.built = d["kanji"], d.get("vocab", {}), d["points"], d["built"]
            self.kanji_first = d.get("kanji_first", {})
            merge_extra_grammar(self.points)
            merge_patterns(self.points)
            return True
        return False

    def build(self):
        t0 = time.time()
        kf = CFG["kanji_field"]
        kanji, vocab = {}, {}
        all_k = anki("findNotes", query=f'"note:{CFG["kanji_note_type"]}"')
        studied = set(anki("findNotes", query=f'"note:{CFG["kanji_note_type"]}" -is:new -is:suspended'))
        susp = set(anki("findNotes", query=f'"note:{CFG["kanji_note_type"]}" is:suspended -is:new'))
        card_k = {}
        for n in notes_info(all_k):
            k = plain(n["fields"][kf]["value"])
            if not k:
                continue
            nid = n["noteId"]
            st = "studied" if nid in studied else ("suspended" if nid in susp else "new")
            # the same kanji on two notes: the one you've studied wins
            if {"studied": 2, "suspended": 1, "new": 0}[st] >= {"studied": 2, "suspended": 1, "new": 0}.get(kanji.get(k), -1):
                kanji[k] = st
            if nid in studied:
                card_k.update({cid: k for cid in n.get("cards", [])})
            try:
                for row in json.loads(n["fields"].get(CFG["kanji_vocab_field"], {}).get("value") or "[]"):
                    w, r = plain(row[0]), plain(row[1])
                    if w and r:
                        e = vocab.setdefault(w, {"r": hira(r), "src": []})
                        e["src"].append(k)
            except (json.JSONDecodeError, IndexError, TypeError):
                pass

        scope = CFG["sentence_scope"]
        sent_ids = anki("findNotes", query=scope) if scope else []   # no scope set = no grammar from Anki
        reviewed = set(anki("findNotes", query=scope + " -is:new")) if scope else set()
        skip = {t.lower() for t in CFG["not_grammar_tags"]}
        points = {}
        sigs = defaultdict(Counter)
        examples = defaultdict(list)      # each point's sentences: checks the patterns made from its name
        for n in notes_info(sent_ids):
            f = {k: v["value"] for k, v in n["fields"].items()}
            if "Sentence" not in f and "Expression" not in f:
                continue
            v = note_view(f)
            text, spans = highlighted(v["jp_html"])
            if not text:
                continue
            pts = note_points(f, n["tags"], skip)
            if not pts:
                continue
            level = next((t for t in n["tags"] if t in LEVELS), "")
            toksA = tokenize(text, SplitMode.A)
            for p in pts:
                if len(examples[p]) < 40:
                    examples[p].append(text)
                e = points.setdefault(p, {"level": level, "meaning": v["meaning"], "notes": [], "reviewed": 0})
                e["notes"].append(n["noteId"])
                e["reviewed"] += n["noteId"] in reviewed
                if not e["meaning"]:
                    e["meaning"] = v["meaning"]
                if len(pts) == 1 and spans:
                    # several marked spans (決して … ない) become one pattern with gaps between parts
                    sig = tuple(tuple(grammar_key(t) for t in toksA if t[5] < b and t[6] > a) for a, b in spans)
                    # せざるを得ない -> ざるを得ない: a verb/noun the note marked in front isn't the pattern
                    first = list(sig[0]) if sig and sig[0] else []
                    while len(first) > 2 and first[0].split("/")[1] == "動詞":
                        first.pop(0)
                    if sig and sig[0]:
                        sig = (tuple(first),) + sig[1:]
                    if all(sig):
                        sigs[p][sig] += 1
        owners = defaultdict(set)
        for p, c in sigs.items():
            for sg in c:
                owners[sg].add(p)
        for p, e in points.items():
            c = sigs.get(p, Counter())
            ok = []
            for sg, k in c.most_common():
                if len(owners[sg]) >= CFG["grammar_max_shared"]:
                    continue  # too generic: ない, ように, の …
                toks = [x for part in sg for x in part]
                if len(toks) == 1 and toks[0].split("/")[1] in ("動詞", "名詞", "形容詞"):
                    continue  # a plain content word (始める, 続ける) is vocabulary, not grammar
                if len(toks) == 1 and len(toks[0].split("/")[0]) < 2:
                    continue  # one tiny function word (は, が, て)
                ok.append((sg, k))
            # keep forms seen twice or more; a point with one example keeps its best one
            keep = [sg for sg, k in ok if k >= 2] or [sg for sg, _ in ok[:2]]
            e["sigs"] = [[list(part) for part in sg] for sg in keep[:12]]
            e["shared"] = sorted({q for sg in keep for q in owners[sg] if q != p})
            if not e["sigs"]:     # the notes mark no words (most N3–N5 cards): the point's own name, checked on its examples
                e["sigs"] = derive_sigs(p, examples.get(p, []))
                e["auto"] = bool(e["sigs"])
        # when each studied kanji was first reviewed (read-only), so the chart can show growth over time
        first = {}
        try:
            ids = list(card_k)
            for i in range(0, len(ids), 500):
                for cid, revs in anki("getReviewsOfCards", cards=ids[i:i + 500]).items():
                    k = card_k.get(int(cid))
                    if k and revs:
                        t = min(r["id"] for r in revs) / 1000
                        first[k] = min(first.get(k, t), t)
        except Exception as e:      # older AnkiConnect: the chart just starts from today
            print("kanji history unavailable:", e)
        self.kanji, self.vocab, self.points, self.kanji_first = kanji, vocab, points, first
        self.built = time.strftime("%Y-%m-%d %H:%M")
        CACHE.mkdir(exist_ok=True)
        INDEX_FILE.write_text(json.dumps({"kanji": kanji, "points": points, "kanji_first": first,
                                          "vocab": vocab, "built": self.built}, ensure_ascii=False), encoding="utf-8")
        merge_extra_grammar(self.points)       # after saving: the extras never go into the Anki cache
        merge_patterns(self.points)
        return {"seconds": round(time.time() - t0, 1), **self.summary()}

    def vocab_known(self, word):
        e = self.vocab.get(word)
        if not e:
            return None
        ks = [c for c in word if is_kanji(c) and c not in "々〆ヶ"]
        if ks and all(self.kanji.get(c) == "studied" for c in ks):
            return e
        return None

    def summary(self):
        return {"built": self.built, "error": self.error,
                "kanji_studied": sum(v == "studied" for v in self.kanji.values()),
                "known_words": len(manual_words_known()),
                "learned": confirm_summary()[0], "growing": confirm_summary()[1],
                "confirm_needed": CFG["confirm_needed"], "confirm_gap_days": CFG["confirm_gap_days"],
                "points": len(self.points)}


IX = AnkiIndex()


# ---------------------------------------------------------------- storage

def db():
    con = sqlite3.connect(DB_PATH, timeout=15)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with db() as c:
        c.execute("PRAGMA journal_mode=WAL")     # the server and its background worker process share the file
        c.executescript("""
        CREATE TABLE IF NOT EXISTS texts(id INTEGER PRIMARY KEY, title TEXT, body TEXT, source TEXT,
            created REAL, updated REAL, position INTEGER DEFAULT 0, status TEXT DEFAULT 'unread');
        CREATE TABLE IF NOT EXISTS reads(text_id INTEGER, idx INTEGER, ts REAL);
        CREATE INDEX IF NOT EXISTS reads_t ON reads(text_id, idx);
        CREATE TABLE IF NOT EXISTS words(word TEXT PRIMARY KEY, state TEXT, ts REAL);  -- known | unknown
        CREATE TABLE IF NOT EXISTS confirms(word TEXT, ts REAL);  -- "I know it" clicks
        CREATE INDEX IF NOT EXISTS confirms_w ON confirms(word);
        CREATE TABLE IF NOT EXISTS readings(surface TEXT PRIMARY KEY, reading TEXT, ts REAL);
        CREATE TABLE IF NOT EXISTS chapters(text_id INTEGER, idx INTEGER, title TEXT, body TEXT, n_sent INTEGER,
            chars INTEGER, PRIMARY KEY(text_id, idx));
        CREATE TABLE IF NOT EXISTS book_readings(text_id INTEGER, surface TEXT, reading TEXT,
            PRIMARY KEY(text_id, surface));
        -- people's names you set (is_name=1) or "not a name" overrides (0); text_id 0 = every book
        CREATE TABLE IF NOT EXISTS names(surface TEXT, text_id INTEGER DEFAULT 0, is_name INTEGER, ts REAL,
            PRIMARY KEY(surface, text_id));
        -- names whose reading you know: no furigana on them (names show their reading by default)
        CREATE TABLE IF NOT EXISTS name_nofuri(surface TEXT PRIMARY KEY, ts REAL);
        """)
        cols = {r[1] for r in c.execute("PRAGMA table_info(texts)")}
        for col, ddl in (("kind", "TEXT DEFAULT 'text'"), ("chapter", "INTEGER DEFAULT 0"), ("author", "TEXT"), ("level", "TEXT"),
                         ("removed", "REAL"), ("kept", "INTEGER DEFAULT 0"), ("dropped", "REAL"), ("reread_from", "REAL"),
                         ("lang", "TEXT DEFAULT 'ja'")):
            if col not in cols:
                c.execute(f"ALTER TABLE texts ADD COLUMN {col} {ddl}")
        rcols = {r[1] for r in c.execute("PRAGMA table_info(reads)")}
        if "chapter" not in rcols:
            c.execute("ALTER TABLE reads ADD COLUMN chapter INTEGER DEFAULT 0")
        for col in ("chars", "words"):
            if col not in rcols:
                c.execute(f"ALTER TABLE reads ADD COLUMN {col} INTEGER")
        if "level" not in rcols:
            c.execute("ALTER TABLE reads ADD COLUMN level TEXT")
        if "lang" not in rcols:
            c.execute("ALTER TABLE reads ADD COLUMN lang TEXT")       # NULL = Japanese (everything before 🇧🇷)
        # the Japanese reading numbers (stats, goal, streak, calendar) read this view, so Portuguese never mixes in
        c.execute("CREATE VIEW IF NOT EXISTS reads_ja AS SELECT * FROM reads WHERE lang IS NULL OR lang='ja'")
        if "level" not in {r[1] for r in c.execute("PRAGMA table_info(chapters)")}:
            c.execute("ALTER TABLE chapters ADD COLUMN level TEXT")
        c.execute("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)")
        c.execute("""CREATE TABLE IF NOT EXISTS saved(id INTEGER PRIMARY KEY, text_id INTEGER, chapter INTEGER, idx INTEGER,
                     text TEXT, reason TEXT, note TEXT, points TEXT, ts REAL)""")
        c.execute("CREATE TABLE IF NOT EXISTS grammar_seen(point TEXT, text_id INTEGER, chapter INTEGER, idx INTEGER, ts REAL)")
        # 📈 grammar across the whole library (sampled per book) and a few real sentences per point
        c.execute("CREATE TABLE IF NOT EXISTS grammar_lib(text_id INTEGER, point TEXT, n INTEGER, PRIMARY KEY(text_id, point))")
        c.execute("CREATE TABLE IF NOT EXISTS grammar_lib_done(text_id INTEGER PRIMARY KEY, sig TEXT, sampled INTEGER, ts REAL)")
        c.execute("""CREATE TABLE IF NOT EXISTS grammar_lib_ex(point TEXT, text_id INTEGER, chapter INTEGER, idx INTEGER, sent TEXT,
                     PRIMARY KEY(point, text_id))""")
        c.execute("CREATE INDEX IF NOT EXISTS grammar_seen_p ON grammar_seen(point)")
        c.execute("CREATE TABLE IF NOT EXISTS weak_pending(point TEXT PRIMARY KEY, op TEXT, ts REAL)")
        c.execute("CREATE TABLE IF NOT EXISTS hidden_grammar(point TEXT PRIMARY KEY, ts REAL)")
        # a grammar match you said is wrong in one sentence
        c.execute("CREATE TABLE IF NOT EXISTS grammar_wrong(point TEXT, sent TEXT, ts REAL, PRIMARY KEY(point, sent))")
        c.execute("CREATE TABLE IF NOT EXISTS grammar_known(point TEXT PRIMARY KEY, ts REAL)")   # N1/N2 points no longer highlighted
        c.execute("CREATE TABLE IF NOT EXISTS vocab_skip(word TEXT PRIMARY KEY, ts REAL)")   # 📝 words page: taken off the list (Q/A/X)
        # 📌 patterns: common chains not in your deck (てはいるが…), mined from your library or saved from Ask AI; never in Anki
        c.execute("""CREATE TABLE IF NOT EXISTS grammar_patterns(point TEXT PRIMARY KEY, meaning TEXT, formation TEXT, explain TEXT,
                     contrast TEXT, examples TEXT, sig TEXT, source TEXT, created REAL)""")
        # words you clicked while reading (the ones you keep looking up are worth a card)
        c.execute("CREATE TABLE IF NOT EXISTS lookups(word TEXT, surface TEXT, reading TEXT, text_id INTEGER, chapter INTEGER, "
                  "idx INTEGER, sentence TEXT, ts REAL)")
        c.execute("CREATE INDEX IF NOT EXISTS lookups_word ON lookups(word)")
        # your place in each chapter (books) or text; texts.chapter says which chapter you're on
        c.execute("CREATE TABLE IF NOT EXISTS positions(text_id INTEGER, chapter INTEGER, idx INTEGER, off REAL DEFAULT 0, ts REAL, "
                  "PRIMARY KEY(text_id, chapter))")
        # 📍 "read up to here": the last sentence counted in a chapter/text you haven't finished
        # idx = where the 📍 sits; hi = the furthest sentence already counted (moving the pin back never recounts)
        c.execute("CREATE TABLE IF NOT EXISTS manga_pages(text_id INTEGER, vol INTEGER, page INTEGER, img TEXT, w INTEGER, h INTEGER, "
                  "PRIMARY KEY(text_id, vol, page))")
        c.execute("CREATE TABLE IF NOT EXISTS manga_blocks(text_id INTEGER, vol INTEGER, k INTEGER, page INTEGER, x1 REAL, y1 REAL, "
                  "x2 REAL, y2 REAL, vertical INTEGER, fs REAL, lines TEXT, PRIMARY KEY(text_id, vol, k))")
        c.execute("CREATE TABLE IF NOT EXISTS pins(text_id INTEGER, chapter INTEGER, idx INTEGER, hi INTEGER, ts REAL, PRIMARY KEY(text_id, chapter))")
        practice.init(c)
        # an article or a book chapter read to the end (for the calendar)
        fresh = not c.execute("SELECT name FROM sqlite_master WHERE name='finished'").fetchone()
        c.execute("CREATE TABLE IF NOT EXISTS finished(text_id INTEGER, chapter INTEGER, kind TEXT, ts REAL)")
        if fresh:   # once: every text/chapter already fully read, dated by its last read
            c.execute("""INSERT INTO finished(text_id, chapter, kind, ts)
                         SELECT r.text_id, r.chapter, t.kind, MAX(r.ts) FROM reads r JOIN texts t ON t.id=r.text_id
                         LEFT JOIN chapters ch ON ch.text_id=r.text_id AND ch.idx=r.chapter
                         GROUP BY r.text_id, r.chapter
                         HAVING COUNT(DISTINCT r.idx) >= COALESCE(MAX(ch.n_sent), 1e9) OR (t.kind != 'book' AND t.status='read')""")
        c.execute("INSERT OR IGNORE INTO positions(text_id, chapter, idx, ts) "
                  "SELECT id, COALESCE(chapter, 0), position, updated FROM texts WHERE position > 0")
    listening.setup(sys.modules[__name__])   # 🎧 the listens table (never part of the reading numbers)
    backfill_read_sizes()
    threading.Thread(target=ensure_levels, daemon=True).start()
    if not BG_IN_WORKER:
        threading.Thread(target=backfill_grammar_seen, daemon=True).start()
    threading.Thread(target=drop_watcher, daemon=True).start()
    media_db_init()
    sync_db_init()
    threading.Thread(target=media_cleanup_loop, daemon=True).start()
    if not BG_IN_WORKER:
        threading.Thread(target=known_pct_loop, daemon=True).start()
        threading.Thread(target=grammar_lib_loop, daemon=True).start()


# ---- the CPU-heavy library scans (grammar counts, known-% per book, grammar seen backfill) run in a separate,
# low-priority process, so the reader stays quick while they work (Python threads would share one CPU core with it)
BG_IN_WORKER = "--bg-worker" in sys.argv or not os.environ.get("YOMU_BG_THREADS")


def bg_worker_main():
    try:
        os.nice(10)
    except OSError:
        pass
    init_db()
    IX.load()
    for f in (backfill_grammar_seen, known_pct_loop, grammar_lib_loop, gmarks_warm_loop, audio_prepare_loop):
        threading.Thread(target=f, daemon=True).start()
    print("yomu background worker running (grammar library, known %, grammar seen, chapter audio)", flush=True)
    parent = os.getppid()
    def orphan_watch():          # the server was killed (launchctl kickstart -k, a crash): don't linger as an orphan
        while True:
            time.sleep(5)
            if os.getppid() != parent:
                os._exit(0)
    threading.Thread(target=orphan_watch, daemon=True).start()
    while True:
        time.sleep(600)
        try:
            IX.load()          # pick up the server's refreshed Anki index
        except Exception as ex:   # noqa: BLE001
            print("worker: index reload:", ex)


def start_bg_worker():
    if "--bg-worker" in sys.argv or os.environ.get("YOMU_BG_THREADS"):
        return
    def run():
        while True:
            p = subprocess.Popen([sys.executable, "-W", "ignore", os.path.abspath(__file__), "--bg-worker"], env=os.environ.copy())
            import atexit
            atexit.register(lambda: p.poll() is None and p.terminate())
            p.wait()
            print("background worker stopped (code", p.returncode, "); restarting in 30 s", flush=True)
            time.sleep(30)
    threading.Thread(target=run, daemon=True, name="bg-worker").start()


def sentence_size(text):
    """(characters without spaces, words without punctuation) for reading totals."""
    if not lang_pt._JA.search(text or ""):
        return len(re.sub(r"\s", "", text or "")), len(re.findall(r"\w+", text or ""))
    words = sum(1 for t in tokenize(text) if t[4] not in ("補助記号", "空白"))
    return len(re.sub(r"\s", "", text)), words


MULTI = ("book", "manga")      # texts made of chapters (manga: a chapter is a volume)
MOKURO = os.path.expanduser(CFG.get("mokuro") or "") or shutil.which("mokuro") or str(HERE / "tools" / "mokuro-venv" / "bin" / "mokuro")
MANGA_DIR = Path(os.path.expanduser(CFG.get("manga_dir") or str(DATA / "manga")))
MANGA_DIR.mkdir(parents=True, exist_ok=True)
IMG_EXT = {".jpg", ".jpeg", ".png", ".webp"}


def manga_pages(c, tid, vol):
    """Pages of one volume with their text bubbles; bubble k is paragraph k of the volume's body."""
    pages = {r["page"]: {"page": r["page"], "w": r["w"], "h": r["h"], "img": f"/manga/{tid}/{vol}/{r['page']}", "blocks": []}
             for r in c.execute("SELECT page, w, h FROM manga_pages WHERE text_id=? AND vol=? ORDER BY page", (tid, vol))}
    for r in c.execute("SELECT * FROM manga_blocks WHERE text_id=? AND vol=? ORDER BY k", (tid, vol)):
        if r["page"] in pages:
            pages[r["page"]]["blocks"].append({"k": r["k"], "box": [r["x1"], r["y1"], r["x2"], r["y2"]],
                                               "v": bool(r["vertical"]), "fs": r["fs"], "lines": json.loads(r["lines"])})
    return list(pages.values())


def _clean_block(lines):
    t = "".join(x.strip() for x in lines)
    t = t.replace("．．．", "…").replace("...", "…").replace("．．", "‥").replace("：：", "…").replace("::", "…")
    return re.sub(r"\s+", "", t)


def import_manga(folder, title=None):
    """folder: a series folder with one subfolder per volume (or a single volume folder). Each volume needs
    a .mokuro file next to it (made by run_mokuro). Images stay where they are; the reader serves them."""
    folder = Path(folder)
    vols = sorted([d for d in folder.iterdir() if d.is_dir() and (folder / (d.name + ".mokuro")).exists()],
                  key=lambda d: d.name) or ([folder] if (folder.parent / (folder.name + ".mokuro")).exists() else [])
    if not vols:
        raise ValueError("no .mokuro files yet: run the text recognition first")
    title = title or folder.name
    now = time.time()
    with db() as c:
        old = c.execute("SELECT id FROM texts WHERE source=? AND removed IS NULL", (str(folder),)).fetchone()
        if old:
            return {"id": old["id"], "existing": True, "title": title}
        tid = c.execute("INSERT INTO texts(title, body, source, created, updated, kind) VALUES(?,?,?,?,?,?)",
                        (title, "", str(folder), now, now, "manga")).lastrowid
        for vi, vd in enumerate(vols):
            data = json.loads((vd.parent / (vd.name + ".mokuro")).read_text(encoding="utf-8"))
            texts, k = [], 0
            for pi, pg in enumerate(data["pages"]):
                c.execute("INSERT INTO manga_pages(text_id, vol, page, img, w, h) VALUES(?,?,?,?,?,?)",
                          (tid, vi, pi, str(vd / pg["img_path"]) if not Path(pg["img_path"]).is_absolute() else pg["img_path"],
                           pg["img_width"], pg["img_height"]))
                for bl in pg["blocks"]:
                    t = _clean_block(bl["lines"])
                    if not re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", t):
                        continue          # sound effects in latin, page numbers…
                    x1, y1, x2, y2 = bl["box"]
                    c.execute("INSERT INTO manga_blocks(text_id, vol, k, page, x1, y1, x2, y2, vertical, fs, lines) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                              (tid, vi, k, pi, x1, y1, x2, y2, 1 if bl.get("vertical", True) else 0, bl.get("font_size", 20),
                               json.dumps(bl["lines"], ensure_ascii=False)))
                    texts.append(t); k += 1
            body = "\n".join(texts)
            m = re.search(r"v(?:ol)?\.?\s*0*(\d+)", vd.name, re.I)
            vt = f"Vol. {m.group(1)}" if m else vd.name
            n = len(split_sentences(body))
            c.execute("INSERT INTO chapters(text_id, idx, title, body, n_sent, chars) VALUES(?,?,?,?,?,?)",
                      (tid, vi, vt, body, n, len(body)))
    threading.Thread(target=ensure_levels, daemon=True).start()
    return {"id": tid, "title": title, "volumes": len(vols)}


MOKURO_JOBS = {}     # folder -> {"state": running|done|error, "msg": …}


def run_mokuro(folder, title=None):
    """Text recognition (Mokuro, on this Mac) for every volume folder that has no .mokuro yet, then import."""
    folder = Path(folder)
    job = MOKURO_JOBS[str(folder)] = {"state": "running", "msg": "starting", "started": time.time()}
    try:
        vols = sorted([d for d in folder.iterdir() if d.is_dir() and any(f.suffix.lower() in IMG_EXT for f in d.iterdir())])
        for i, vd in enumerate(vols):
            if (folder / (vd.name + ".mokuro")).exists():
                continue
            job["msg"] = f"reading the text in {vd.name} ({i + 1}/{len(vols)})"
            import subprocess
            subprocess.run(["caffeinate", "-i", str(MOKURO), str(vd), "--disable_confirmation=true"], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        job.update(state="done", msg="imported", result=import_manga(folder, title))
    except Exception as ex:  # noqa: BLE001
        job.update(state="error", msg=str(ex))


# ------------------------------------------------------------ drop folder (Desktop): files are handled on their own
DROP_DIR = Path(os.path.expanduser(os.environ.get("READER_DROP") or CFG.get("drop_folder") or str(DATA / "drop")))
BOOKS_DIR = Path(os.path.expanduser(CFG.get("books_dir") or str(DATA / "books")))          # safe copies of imported book files
ARCHIVE_EXT = {".zip", ".cbz", ".rar", ".cbr", ".7z"}
EBOOK_EXT = {".epub", ".txt", ".mobi", ".azw", ".azw3"}
DROP = {"current": None, "recent": []}     # shown in the sidebar
SEVENZIP = shutil.which("7zz") or shutil.which("7z") or next((p for p in ("/opt/homebrew/bin/7zz", "/opt/homebrew/bin/7z", "/usr/local/bin/7zz") if Path(p).exists()), None)
DROP_README = """Drop Japanese reading files here; the reader (http://127.0.0.1:8790) picks them up on its own.

  Books:  .epub  .txt  .mobi  .azw3  .pdf with text      -> Library (a safe copy goes to <data>/books)
  Manga:  .rar  .zip  .cbz  .cbr  .7z  .pdf with page images  or a folder of page images
          -> the text in the pages is read on this Mac (a few minutes per volume), then 📚 Manga
          -> the pages are kept in <data>/manga, so Downloads clean-ups can't touch them

Finished files move to done/ (delete them whenever you like). Anything that couldn't be handled goes to
failed/ with a note saying why.
"""


def _series_name(stem):
    """'Manga-Zip.APP-Cue Bi Chotsunejiken Taisaku Ka vol 01-03' -> 'Cue Bi Chotsunejiken Taisaku Ka'"""
    s = re.sub(r"^(\[[^\]]*\]\s*)+", "", stem)
    s = re.sub(r"^[\w.-]*\.(app|li|com|net|org|to|me|info|tv)[-_ ]", "", s, flags=re.I)
    s = re.sub(r"[\s_-]*(vol(ume)?\.?|v|第)\s*\d+([\s_-]*[-~～]\s*\d+)?\s*(巻)?\s*$", "", s, flags=re.I)
    s = re.sub(r"[\s_-]*\(\d{4}\)$|[\s_]+$", "", s).replace("_", " ").strip()
    return s or stem


def _natural(p):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", str(p))]


def _image_dirs(root):
    """Folders that directly hold page images, in reading order."""
    out = [d for d in [root, *root.rglob("*")] if d.is_dir() and not d.name.startswith((".", "_", "__MACOSX"))
           and sum(1 for f in d.iterdir() if f.suffix.lower() in IMG_EXT) >= 5]
    return sorted(out, key=_natural)


def _manga_from_image_dirs(dirs, series):
    """Copy each page folder in as v01, v02… under <data>/manga/<series>, then OCR + import."""
    import shutil
    target = MANGA_DIR / series
    k = 2
    while target.exists() and any(target.iterdir()):
        target = MANGA_DIR / f"{series} ({k})"; k += 1
    target.mkdir(parents=True, exist_ok=True)
    # a re-scan next to the original ("v01" and "v01 fix"): keep only the fixed one
    names = {d.name.lower() for d in dirs}
    dirs = [d for d in dirs if not any(f"{d.name.lower()}{sfx}" in names for sfx in (" fix", "_fix", "-fix", "fix"))]
    for i, d in enumerate(dirs, 1):
        dst = target / f"v{i:02d}"
        dst.mkdir()
        for f in sorted((f for f in d.iterdir() if f.suffix.lower() in IMG_EXT), key=_natural):
            shutil.copy2(f, dst / f.name)
    DROP["current"]["msg"] = f"reading the text in the pages ({len(dirs)} volume{'s' if len(dirs) > 1 else ''})"
    run_mokuro(target, series)
    job = MOKURO_JOBS.get(str(target), {})
    if job.get("state") != "done":
        raise RuntimeError(job.get("msg") or "text recognition failed")
    return job["result"]


def _import_book_file(path, title=None):
    import shutil
    BOOKS_DIR.mkdir(parents=True, exist_ok=True)
    safe = BOOKS_DIR / path.name
    if not safe.exists():
        shutil.copy2(path, safe)
    r = import_book(path.name if not title else title + path.suffix, safe.read_bytes(), "file:" + str(safe))
    return r


def _handle_pdf(path):
    import pymupdf
    doc = pymupdf.open(str(path))
    sample = "".join(doc[i].get_text() for i in range(min(len(doc), 12)))
    if len(re.findall(r"[぀-ヿ一-鿿]", sample)) >= 300:      # a text PDF: read it as a book
        text = "\n\n".join(p.get_text() for p in doc)
        BOOKS_DIR.mkdir(parents=True, exist_ok=True)
        txt = BOOKS_DIR / (path.stem + ".txt")
        txt.write_text(text, encoding="utf-8")
        return import_book(txt.name, txt.read_bytes(), "file:" + str(txt)) | {"as": "book"}
    # page images (manga): render each page, then OCR
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="reader-pdf-", dir=str(MANGA_DIR)))
    vol = tmp / "v01"; vol.mkdir()
    DROP["current"]["msg"] = f"taking out {len(doc)} page images"
    for i, page in enumerate(doc):
        zoom = 1600 / max(1, page.rect.height)
        page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom)).save(str(vol / f"{i + 1:04d}.jpg"), jpg_quality=88)
    try:
        return _manga_from_image_dirs([vol], _series_name(path.stem)) | {"as": "manga"}
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def _handle_archive(path):
    import shutil, subprocess, tempfile
    if not SEVENZIP:
        raise RuntimeError("7-Zip isn't installed (brew install sevenzip)")
    tmp = Path(tempfile.mkdtemp(prefix="reader-unpack-", dir=str(MANGA_DIR)))
    try:
        DROP["current"]["msg"] = "unpacking"
        subprocess.run([SEVENZIP, "x", "-y", f"-o{tmp}", str(path)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        books = [f for f in tmp.rglob("*") if f.suffix.lower() in EBOOK_EXT | {".pdf"}]
        dirs = _image_dirs(tmp)
        if dirs:
            return _manga_from_image_dirs(dirs, _series_name(path.stem)) | {"as": "manga"}
        if books:
            return _handle_file(books[0])
        raise RuntimeError("no page images or books inside")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _handle_mobi(path):
    import mobi, shutil
    tmp, out = mobi.extract(str(path))
    try:
        out = Path(out)
        if out.suffix.lower() == ".epub":
            BOOKS_DIR.mkdir(parents=True, exist_ok=True)
            safe = BOOKS_DIR / (path.stem + ".epub")
            shutil.copy2(out, safe)
            return import_book(safe.name, safe.read_bytes(), "file:" + str(safe))
        found = {}
        paras = html_paragraphs(out.read_text(encoding="utf-8", errors="replace"), found)
        BOOKS_DIR.mkdir(parents=True, exist_ok=True)
        txt = BOOKS_DIR / (path.stem + ".txt")
        txt.write_text("\n".join(paras), encoding="utf-8")
        return import_book(txt.name, txt.read_bytes(), "file:" + str(txt))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _handle_file(path):
    ext = path.suffix.lower()
    if path.is_dir():
        dirs = _image_dirs(path)
        if not dirs:
            raise RuntimeError("no page images in this folder")
        return _manga_from_image_dirs(dirs, _series_name(path.name)) | {"as": "manga"}
    if ext in (".epub", ".txt"):
        return _import_book_file(path) | {"as": "book"}
    if ext in (".mobi", ".azw", ".azw3"):
        return _handle_mobi(path) | {"as": "book"}
    if ext == ".pdf":
        return _handle_pdf(path)
    if ext in ARCHIVE_EXT:
        return _handle_archive(path)
    raise RuntimeError(f"don't know what to do with {ext or 'this'} files")


def _settled(p):
    """Still being copied/downloaded? (size or time changed in the last 15 s)"""
    try:
        st = p.stat()
        if p.is_dir():
            st = max((f.stat() for f in p.rglob("*")), key=lambda s: s.st_mtime, default=st)
        return time.time() - st.st_mtime > 15
    except OSError:
        return False


def drop_watcher():
    import shutil
    try:
        DROP_DIR.mkdir(parents=True, exist_ok=True)
        for sub in ("done", "failed"):
            (DROP_DIR / sub).mkdir(exist_ok=True)
        readme = DROP_DIR / "READ ME.txt"
        if not readme.exists():
            readme.write_text(DROP_README, encoding="utf-8")
    except OSError:
        return
    while True:
        if str(CFG.get("scan_new_books", "on")).lower() in ("off", "no", "0", "false"):
            DROP["paused"] = True; time.sleep(5); continue      # paused in ⚙ Settings: files wait in the folder
        DROP["paused"] = False
        try:
            items = sorted(p for p in DROP_DIR.iterdir() if not p.name.startswith(".") and p.name not in ("done", "failed", "READ ME.txt")
                           and not p.name.endswith((".part", ".crdownload", ".download", ".torrent")))
            for p in items:
                if not _settled(p):
                    continue
                DROP["current"] = {"name": p.name, "msg": "starting", "started": time.time()}
                try:
                    r = _handle_file(p)
                    entry = {"name": p.name, "ok": True, "id": r.get("id"), "title": r.get("title"), "as": r.get("as"),
                             "existing": r.get("existing", False), "ts": time.time()}
                    dest = DROP_DIR / "done"
                except Exception as ex:  # noqa: BLE001
                    entry = {"name": p.name, "ok": False, "error": str(ex), "ts": time.time()}
                    dest = DROP_DIR / "failed"
                    try:
                        (dest / (p.name + " — why.txt")).write_text(f"Couldn't add {p.name}:\n{ex}\n", encoding="utf-8")
                    except OSError:
                        pass
                target = dest / p.name
                k = 2
                while target.exists():
                    target = dest / f"{p.stem} ({k}){p.suffix}"; k += 1
                try:
                    shutil.move(str(p), str(target))
                except OSError:
                    pass
                DROP["recent"] = ([entry] + DROP["recent"])[:8]
                DROP["current"] = None
        except Exception:  # noqa: BLE001
            DROP["current"] = None
        time.sleep(20)


def chapter_sentences(c, tid, ch):
    t = c.execute("SELECT kind, body FROM texts WHERE id=?", (tid,)).fetchone()
    if not t:
        return []
    if t["kind"] in MULTI:
        r = c.execute("SELECT body FROM chapters WHERE text_id=? AND idx=?", (tid, ch)).fetchone()
        body = r["body"] if r else ""
    else:
        body = t["body"]
    return [x for _, x in split_sentences(body)]


_LEVEL_LOCK = threading.Lock()


def ensure_levels():
    """Work out ≈levels for texts/chapters that don't have one yet (runs in the background)."""
    with _LEVEL_LOCK, db() as c:
        for r in c.execute("SELECT id, body FROM texts WHERE kind NOT IN ('book','manga') AND level IS NULL").fetchall():
            c.execute("UPDATE texts SET level=? WHERE id=?", (estimate_level([x for _, x in split_sentences(r["body"])]) or "-", r["id"]))
        for r in c.execute("SELECT text_id, idx, body FROM chapters WHERE level IS NULL").fetchall():
            c.execute("UPDATE chapters SET level=? WHERE text_id=? AND idx=?",
                      (estimate_level([x for _, x in split_sentences(r["body"])]) or "-", r["text_id"], r["idx"]))
        c.execute("UPDATE texts SET level=NULL WHERE kind='manga' AND level='-'")   # set too early by an older version
        for r in c.execute("SELECT id FROM texts WHERE kind IN ('book','manga') AND level IS NULL").fetchall():
            lv = [x[0] for x in c.execute("SELECT level FROM chapters WHERE text_id=?", (r["id"],)) if x[0] not in (None, "-")]
            if lv:
                rank = sorted(lv, key=lambda v: -LV_ORDER.get(v, 0))
                c.execute("UPDATE texts SET level=? WHERE id=?", (rank[len(rank) // 2], r["id"]))
        c.execute("""UPDATE reads SET level=(SELECT CASE WHEN t.kind IN ('book','manga') THEN
                       (SELECT ch.level FROM chapters ch WHERE ch.text_id=reads.text_id AND ch.idx=reads.chapter)
                     ELSE t.level END FROM texts t WHERE t.id=reads.text_id) WHERE level IS NULL""")


def backfill_read_sizes():
    with db() as c:
        todo = c.execute("SELECT DISTINCT text_id, chapter FROM reads WHERE chars IS NULL").fetchall()
        for tid, ch in todo:
            sents = chapter_sentences(c, tid, ch or 0)
            for i, x in enumerate(sents):
                n, w = sentence_size(x)
                c.execute("UPDATE reads SET chars=?, words=? WHERE text_id=? AND chapter=? AND idx=? AND chars IS NULL",
                          (n, w, tid, ch or 0, i))


# ----- weak grammar: requests go to the grammar_pause add-on through files -----
EXCHANGE = Path(os.environ.get("READER_EXCHANGE") or DATA / "anki_exchange")   # tests use their own folder


def weak_state():
    """{point: "weak" | "adding" | "removing"}: Anki's list plus requests it hasn't picked up yet."""
    out, exported = {}, 0
    f = EXCHANGE / "weak_points.json"
    if f.exists():
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            exported = d.get("ts", 0)
            out = {p: "weak" for p in d.get("points", [])}
        except (json.JSONDecodeError, OSError):
            pass
    # the add-on stores split points as 'で · With, By'; the reader shows base names
    for p in list(out):
        out.setdefault(p.split(" · ")[0], "weak")
    with db() as c:
        for r in c.execute("SELECT point, op, ts FROM weak_pending").fetchall():
            if r["ts"] < exported:
                c.execute("DELETE FROM weak_pending WHERE point=?", (r["point"],))
            elif r["op"] == "weak":
                out[r["point"]] = out.get(r["point"]) or "adding"
            else:
                out[r["point"]] = "removing"
    return {"points": out, "anki_seen": exported}


def request_weak(point, op):
    EXCHANGE.mkdir(exist_ok=True)
    f = EXCHANGE / "requests.json"
    try:
        reqs = json.loads(f.read_text(encoding="utf-8")) if f.exists() else []
    except (json.JSONDecodeError, OSError):
        reqs = []
    reqs.append({"op": op, "point": point, "ts": time.time()})
    tmp = EXCHANGE / "requests.json.tmp"
    tmp.write_text(json.dumps(reqs, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, f)
    with db() as c:
        c.execute("INSERT OR REPLACE INTO weak_pending(point, op, ts) VALUES(?,?,?)", (point, op, time.time()))


# ----- grammar spotted in what you've read -----
_SEEN_LOCK = threading.Lock()


def video_read_title(c, tid):
    """🎬 the label for subtitle lines read while watching (reads.text_id = -media id)."""
    m = c.execute("SELECT series, title FROM media WHERE id=?", (-tid,)).fetchone()
    if not m:
        return "🎬 (video)"
    parts = [m["series"]] + ([m["title"]] if m["title"] and m["title"] != m["series"] else [])
    return "🎬 " + " · ".join(p for p in parts if p)


def record_grammar_seen(items):
    """items: [(text_id, chapter, idx, sentence, ts)] -> grammar_seen rows (one per point per sentence read)."""
    rows = []
    for tid, ch, idx, text, ts in items:
        for m in {x["point"] for x in match_grammar(text)}:
            rows.append((m, tid, ch, idx, ts))
    with _SEEN_LOCK, db() as c:
        c.executemany("INSERT INTO grammar_seen(point, text_id, chapter, idx, ts) VALUES(?,?,?,?,?)", rows)


GRAMMAR_MATCHER = "4"     # bump when match_grammar changes: "seen" is recounted from what you've read


def backfill_grammar_seen():
    with db() as c:
        r = c.execute("SELECT value FROM settings WHERE key='grammar_seen_done'").fetchone()
        if r and r[0] == GRAMMAR_MATCHER:
            return
        c.execute("DELETE FROM grammar_seen")       # counted by an older, looser matcher
        reads = c.execute("SELECT text_id, chapter, idx, MIN(ts) ts FROM reads_ja GROUP BY text_id, chapter, idx").fetchall()
        cache, items = {}, []
        for r in reads:
            key = (r["text_id"], r["chapter"] or 0)
            if key not in cache:
                cache[key] = chapter_sentences(c, *key)
            sents = cache[key]
            if 0 <= r["idx"] < len(sents):
                items.append((r["text_id"], r["chapter"] or 0, r["idx"], sents[r["idx"]], r["ts"]))
    record_grammar_seen(items)
    with db() as c:
        c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('grammar_seen_done', ?)", (GRAMMAR_MATCHER,))


def seen_counts(since=0):
    with db() as c:
        return {r[0]: r[1] for r in c.execute("SELECT point, COUNT(*) FROM grammar_seen WHERE ts > ? GROUP BY point", (since,))}


def lookups_summary(min_times=2):
    """Words you looked up at least min_times (each counted once per 10 minutes), most looked-up first."""
    manual = manual_words()
    with db() as c:
        rows = c.execute("SELECT word, COUNT(*) n, MAX(ts) last FROM lookups GROUP BY word HAVING n >= ? ORDER BY n DESC, last DESC LIMIT 200",
                         (min_times,)).fetchall()
        out = []
        for r in rows:
            e = c.execute("SELECT surface, reading, text_id, chapter, idx, sentence FROM lookups WHERE word=? ORDER BY ts DESC LIMIT 1", (r["word"],)).fetchone()
            t = c.execute("SELECT title FROM texts WHERE id=?", (e["text_id"],)).fetchone() if e["text_id"] else None
            out.append({"word": r["word"], "n": r["n"], "last": r["last"], "surface": e["surface"], "reading": e["reading"],
                        "sentence": e["sentence"], "text_id": e["text_id"], "chapter": e["chapter"], "idx": e["idx"],
                        "title": t["title"] if t else "", "known": manual.get(r["word"]) == "known", "lv": JLPT_WORDS.get(r["word"])})
        total = c.execute("SELECT COUNT(*), COUNT(DISTINCT word) FROM lookups").fetchone()
    return {"words": out, "lookups": total[0], "distinct": total[1]}


def known_history(days=365):
    """Words known at the end of each day: studied kanji (first review), words you marked known,
    and words learned through the checks (the day of the last check that counted)."""
    need = CFG["confirm_needed"]
    now = time.time()
    ev = defaultdict(lambda: [0, 0])          # day -> [kanji, words]
    day = lambda ts: time.strftime("%Y-%m-%d", time.localtime(ts))
    for k, st in IX.kanji.items():
        if st == "studied" and jlpt_of(k):        # only kanji that are words on their own (same rule as the totals)
            ev[day(IX.kanji_first.get(k, now))][0] += 1
    with db() as c:
        marked = {r[0]: r[1] for r in c.execute("SELECT word, ts FROM words WHERE state='known' AND word NOT LIKE 'pt:%'")}
    for w, ts in marked.items():
        if not (IX.kanji.get(w) == "studied" and jlpt_of(w)):          # a studied kanji is counted once
            ev[day(ts or now)][1] += 1
    for w, ts in confirms_map().items():
        cc = counted_confirms(ts)
        if w not in marked and len(cc) >= need:
            ev[day(sorted(cc)[need - 1])][1] += 1
    if not ev:
        return {"days": []}
    start = max(min(ev), day(now - days * 86400))
    k = sum(v[0] for d, v in ev.items() if d < start)
    w = sum(v[1] for d, v in ev.items() if d < start)
    out, t = [], time.mktime(time.strptime(start, "%Y-%m-%d")) + 43200
    while day(t) <= day(now):
        d = day(t); k += ev[d][0]; w += ev[d][1]
        out.append({"d": d, "kanji": k, "words": w, "known": k + w})
        t += 86400
    return {"days": out, "has_kanji_dates": bool(IX.kanji_first)}


def known_words_stats():
    """Words you know: marked known, or learned through the 3 weekly checks; plus ones in progress."""
    need = CFG["confirm_needed"]
    with db() as c:
        marked = {r[0]: r[1] for r in c.execute("SELECT word, ts FROM words WHERE state='known' AND word NOT LIKE 'pt:%'")}
    learned, growing = {}, {}
    for w, ts in confirms_map().items():
        n = len(counted_confirms(ts))
        (learned if n >= need else growing)[w] = max(ts)
    # kanji you've studied in the 🈁 deck count too (as single-kanji words)
    # (only the ones that are words on their own, 雨 / 朝; a kanji like 呼 isn't a word you can say you know)
    kanji_all = {k for k, st in IX.kanji.items() if st == "studied"}
    kanji = {k: 0 for k in kanji_all if jlpt_of(k)}
    known = {**kanji, **learned, **marked}
    sizes = Counter(JLPT_WORDS.values())
    by_level = {lv: {"known": 0, "list": sizes.get(lv, 0)} for lv in ("N5", "N4", "N3", "N2", "N1")}
    off_list = 0
    for w in known:
        lv = jlpt_of(w)
        if lv:
            by_level[lv]["known"] += 1
        else:
            off_list += 1
    recent = sorted(((w, t) for w, t in known.items() if w in marked or w in learned), key=lambda x: -x[1])[:30]
    return {"known": len(known), "marked": len(marked), "learned": len(learned), "in_progress": len(growing),
            "from_kanji": len(kanji), "kanji_as_jlpt_words": len(kanji), "kanji_not_words": len(kanji_all) - len(kanji),
            "by_level": by_level, "off_list": off_list,
            "upto_n2": {"known": sum(by_level[l]["known"] for l in ("N5", "N4", "N3", "N2")),
                        "list": sum(by_level[l]["list"] for l in ("N5", "N4", "N3", "N2"))},
            "recent": [{"w": w, "lv": jlpt_of(w), "how": "marked" if w in marked else "learned"} for w, _ in recent],
            "kanji_studied": sum(v == "studied" for v in IX.kanji.values())}


def summary():
    """This week vs last week, a 14-day reading log, grammar seen and saved sentences."""
    now = time.time()
    t_today = time.mktime(time.strptime(time.strftime("%Y-%m-%d", time.localtime(now - 4 * 3600)), "%Y-%m-%d")) + 4 * 3600
    wk0, wk1 = t_today - 6 * 86400, t_today - 13 * 86400

    def period(a, b):
        with db() as c:
            r = c.execute("SELECT COUNT(*), COALESCE(SUM(words),0), COALESCE(SUM(chars),0) FROM reads_ja WHERE ts>=? AND ts<?", (a, b)).fetchone()
            mix = {x[0]: x[1] for x in c.execute("SELECT COALESCE(level,'-'), COUNT(*) FROM reads_ja WHERE ts>=? AND ts<? GROUP BY 1", (a, b))}
            known = c.execute("SELECT COUNT(*) FROM words WHERE state='known' AND word NOT LIKE 'pt:%' AND ts>=? AND ts<?", (a, b)).fetchone()[0]
            conf = c.execute("SELECT COUNT(*) FROM confirms WHERE ts>=? AND ts<?", (a, b)).fetchone()[0]
            pts = c.execute("SELECT COUNT(DISTINCT point) FROM grammar_seen WHERE ts>=? AND ts<?", (a, b)).fetchone()[0]
            days = c.execute("SELECT COUNT(DISTINCT date(ts - 4*3600, 'unixepoch', 'localtime')) FROM reads_ja WHERE ts>=? AND ts<?", (a, b)).fetchone()[0]
        mix.pop("-", None)
        return {"sentences": r[0], "words": r[1], "chars": r[2], "level_mix": mix, "marked_known": known,
                "confirms": conf, "grammar_points": pts, "days": days}
    with db() as c:
        log = []
        for r in c.execute("""SELECT date(r.ts - 4*3600, 'unixepoch', 'localtime') d, r.text_id, r.chapter, t.title, t.kind, t.removed,
                                     COUNT(*) n, COALESCE(SUM(r.chars),0) ch, MAX(r.level) lv
                              FROM reads_ja r LEFT JOIN texts t ON t.id = r.text_id WHERE r.ts >= ? AND (t.id IS NOT NULL OR r.text_id < 0)
                              GROUP BY d, r.text_id, r.chapter ORDER BY d DESC, MAX(r.ts) DESC""", (t_today - 13 * 86400,)):
            if r["text_id"] < 0:          # 🎬 subtitles read while watching
                log.append({"d": r["d"], "text_id": r["text_id"], "chapter": 0, "title": video_read_title(c, r["text_id"]), "removed": True,
                            "chapter_title": None, "sentences": r["n"], "chars": r["ch"], "level": r["lv"]})
                continue
            ct = None
            if r["kind"] in MULTI:
                x = c.execute("SELECT title FROM chapters WHERE text_id=? AND idx=?", (r["text_id"], r["chapter"])).fetchone()
                ct = x[0] if x else None
            log.append({"d": r["d"], "text_id": r["text_id"], "chapter": r["chapter"], "title": r["title"], "removed": bool(r["removed"]),
                        "chapter_title": ct, "sentences": r["n"], "chars": r["ch"], "level": r["lv"]})
        saved_n = c.execute("SELECT COUNT(*) FROM saved").fetchone()[0]
    weak = weak_state()["points"]
    seen30 = seen_counts(now - 30 * 86400)
    top = sorted(seen30.items(), key=lambda x: -x[1])[:20]
    return {"this_week": period(wk0, now + 1), "last_week": period(wk1, wk0), "log": log, "saved": saved_n,
            "words": known_words_stats(),
            "grammar_top": [{"point": p, "n": n, "level": IX.points.get(p, {}).get("level", ""), "weak": p in weak} for p, n in top],
            "weak_seen": [{"point": p, "n": seen30.get(p, 0)} for p, st in weak.items() if st != "removing" and " · " not in p]}


def get_goal():
    with db() as c:
        r = c.execute("SELECT value FROM settings WHERE key='goal'").fetchone()
    return json.loads(r["value"]) if r else {"unit": "sentences", "target": 100}


EXAM_DEFAULT = {"level": "N2", "date": "2027-07-04", "start": "2026-12-26", "sentences": 250, "listen_min": 60}


def sentence_decks(deck):
    """The sentence deck and its subdecks (::N1 … ::N5, ::Other: reviews come N1 first)."""
    try:
        return [n for n in anki("deckNames", _timeout=20) if n == deck or n.startswith(deck + "::")] or [deck]
    except Exception:  # noqa: BLE001
        return [deck]


def sentence_subdeck(deck, lv):
    """A new sentence card goes to its level's subdeck when the deck is split by level (else ::Other, else the deck)."""
    names = sentence_decks(deck)
    for sub in ([f"{deck}::{lv}"] if lv else []) + [f"{deck}::Other"]:
        if sub in names:
            return sub
    return deck


_anki_sent = {"at": 0}


def anki_sentence_days():
    """🃏 Sentence cards reviewed per day ({day: n}, each card once a day; days start at 4:00), from the sentence
    deck. Kept in settings so the numbers survive Anki being closed. Answers straight from the stored numbers and
    refreshes from AnkiConnect in the background (at most once a minute): when macOS has Anki napping, a call can
    take a minute or more per subdeck, and the Stats page must not wait for that."""
    with db() as c:
        r = c.execute("SELECT value FROM settings WHERE key='anki_sent'").fetchone()
    st = json.loads(r["value"]) if r else {"last": int(time.mktime(time.strptime(EXAM_DEFAULT["start"], "%Y-%m-%d")) + 4 * 3600) * 1000,
                                           "days": {}, "day": "", "ids": []}
    deck = CFG.get("sentence_deck")
    if deck and time.time() - _anki_sent["at"] > 60 and not _anki_sent.get("busy"):
        _anki_sent["at"] = time.time(); _anki_sent["busy"] = True
        threading.Thread(target=_anki_sent_refresh, args=(deck, st), daemon=True).start()
    return st["days"]


def _anki_sent_refresh(deck, st):
    try:
        try:
            revs = sorted(r for d in sentence_decks(deck) for r in anki("cardReviews", _timeout=20, deck=d, startID=st["last"] + 1))
        except Exception:  # noqa: BLE001 — Anki closed / asleep: keep the stored numbers
            revs = []
        if revs:
            seen = set(st["ids"])
            for rv in revs:
                d = time.strftime("%Y-%m-%d", time.localtime(rv[0] / 1000 - 4 * 3600))
                if d != st["day"]:
                    st["day"], seen = d, set()
                if rv[1] not in seen:
                    seen.add(rv[1]); st["days"][d] = st["days"].get(d, 0) + 1
            st["last"], st["ids"] = revs[-1][0], sorted(seen)
            with db() as c:
                c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('anki_sent', ?)", (json.dumps(st),))
    finally:
        _anki_sent["busy"] = False


def exam_plan():
    """🎯 The exam plan: reading (sentences) and Japanese listening (minutes) since the plan started, against the
    daily pace that reaches the totals by exam day. Days start at 4:00 like the rest of the stats."""
    with db() as c:
        r = c.execute("SELECT value FROM settings WHERE key='exam'").fetchone()
        plan = {**EXAM_DEFAULT, **(json.loads(r["value"]) if r else {})}
        day0 = lambda ds: time.mktime(time.strptime(ds, "%Y-%m-%d")) + 4 * 3600
        t0, t1 = day0(plan["start"]), day0(plan["date"])
        rd = c.execute("SELECT COUNT(*) s, COALESCE(SUM(chars),0) ch FROM reads_ja WHERE ts >= ?", (t0,)).fetchone()
        ls = c.execute("SELECT COALESCE(SUM(seconds),0) FROM listens WHERE ts >= ? AND (lang IS NULL OR lang='ja')",
                       (t0,)).fetchone()[0]
        allr = c.execute("SELECT COUNT(*), COALESCE(SUM(chars),0) FROM reads_ja").fetchone()
        today0 = time.mktime(time.strptime(time.strftime("%Y-%m-%d", time.localtime(time.time() - 4 * 3600)), "%Y-%m-%d")) + 4 * 3600
        books = [dict(x) for x in c.execute(
            "SELECT r.text_id, t.title, t.kind, COUNT(*) total, SUM(r.ts >= ?) today, MAX(r.ts) last "
            "FROM reads_ja r JOIN texts t ON t.id = r.text_id WHERE r.ts >= ? GROUP BY r.text_id ORDER BY last DESC LIMIT 12",
            (today0, t0))]
    now = time.time()
    total_days = max(1, round((t1 - t0) / 86400))
    elapsed = min(total_days, max(1, int((now - t0) // 86400) + 1))       # today counts as a plan day
    left = max(0, total_days - elapsed + 1)                                # days still to read, today included
    goal_s, goal_m = plan["sentences"] * total_days, plan["listen_min"] * total_days
    done_s, done_m = rd["s"], ls / 60
    cps = allr[1] / allr[0] if allr[0] >= 200 else 13                     # your usual characters per sentence
    months, y, m = [], *map(int, plan["start"][:7].split("-"))
    while True:                                                            # where the plan should be at each month end
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        end = min(t1, time.mktime((y, m, 1, 4, 0, 0, 0, 0, -1)))
        d = max(0, round((end - t0) / 86400))
        months.append({"label": time.strftime("%Y-%m", time.localtime(end - 86400)), "days": d,
                       "sentences": plan["sentences"] * d, "listen_min": plan["listen_min"] * d,
                       "chars": round(plan["sentences"] * d * cps)})
        if end >= t1:
            break
    return {"plan": plan, "total_days": total_days, "elapsed": elapsed, "days_left": max(0, round((t1 - now) / 86400)),
            "reading": {"done": done_s, "chars": rd["ch"], "goal": goal_s, "expected": plan["sentences"] * elapsed,
                        "need_per_day": max(0, round((goal_s - done_s) / left)) if left else 0},
            "listening": {"done_min": round(done_m), "goal_min": goal_m, "expected_min": plan["listen_min"] * elapsed,
                          "need_per_day": max(0, round((goal_m - done_m) / left)) if left else 0},
            "anki": anki_extra(plan["start"]), "books": books,
            "chars_per_sentence": round(cps, 1), "months": months}


def anki_extra(start):
    """🃏 Extra: Anki sentence cards since the plan started — shown beside reading, never counted toward it."""
    days = anki_sentence_days()
    today = time.strftime("%Y-%m-%d", time.localtime(time.time() - 4 * 3600))
    return {"deck": CFG.get("sentence_deck") or "", "today": days.get(today, 0),
            "total": sum(v for d, v in days.items() if d >= start)}


def daily_series(n=90):
    """Sentences / words / characters read per day for the last n days (days start at 4:00)."""
    day = "date(ts - 4*3600, 'unixepoch', 'localtime')"
    with db() as c:
        rows = c.execute(f"SELECT {day} d, COUNT(*) s, COALESCE(SUM(words),0) w, COALESCE(SUM(chars),0) ch "
                         f"FROM reads_ja WHERE ts > ? GROUP BY d", (time.time() - (n + 2) * 86400,)).fetchall()
    by = {r["d"]: {"sentences": r["s"], "words": r["w"], "chars": r["ch"]} for r in rows}
    today = time.strftime("%Y-%m-%d", time.localtime(time.time() - 4 * 3600))
    t0 = time.mktime(time.strptime(today, "%Y-%m-%d"))
    days = [time.strftime("%Y-%m-%d", time.localtime(t0 - k * 86400 + 43200)) for k in range(n)][::-1]
    zero = {"sentences": 0, "words": 0, "chars": 0}
    return {"days": [{"d": d, **by.get(d, zero)} for d in days], "goal": get_goal()}


_KANJI_MEET = {"key": None, "data": None, "libsig": None, "lib": None, "per": None}
_KJ_RE = re.compile(r"[\u4e00-\u9fff]")


def _kanji_lib(c):
    """Kanji counts of everything in the library. Counting 240M+ characters takes ~10-20 s, so each text's counts are
    kept on disk (cache/kanji_counts.json) and only texts that are new (or got new chapters) are counted again.
    Reading, places and the Anki index don't change these numbers, so they don't invalidate anything."""
    rows = c.execute("""SELECT t.id, t.kind, (SELECT COUNT(*) FROM chapters ch WHERE ch.text_id=t.id) n
                        FROM texts t WHERE t.removed IS NULL""").fetchall()
    sig = tuple((r[0], r[2]) for r in rows)
    if _KANJI_MEET["libsig"] == sig and _KANJI_MEET["lib"] is not None:
        return _KANJI_MEET["lib"]
    f = DATA / "cache" / "kanji_counts.json"
    per = _KANJI_MEET["per"]
    if per is None:
        try:
            per = json.loads(f.read_text())
        except (OSError, ValueError):
            per = {}
    changed = False
    for tid, kind, n in rows:
        e = per.get(str(tid))
        if e and e.get("n") == n:
            continue
        if kind in ("book", "manga") or n:
            bodies = [r[0] or "" for r in c.execute("SELECT body FROM chapters WHERE text_id=?", (tid,))]
        else:
            bodies = [(c.execute("SELECT body FROM texts WHERE id=?", (tid,)).fetchone() or [""])[0] or ""]
        cnt = Counter()
        for b in bodies:
            cnt.update(_KJ_RE.findall(b))
        per[str(tid)] = {"n": n, "k": dict(cnt)}
        changed = True
    live = {str(r[0]) for r in rows}
    if any(k not in live for k in per):
        per = {k: v for k, v in per.items() if k in live}; changed = True
    lib = Counter()
    for k in live:
        lib.update(per[k]["k"])
    if changed:
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            tmp = f.with_suffix(".tmp"); tmp.write_text(json.dumps(per, ensure_ascii=False)); tmp.replace(f)
        except OSError as ex:
            print("kanji counts cache:", ex)
    _KANJI_MEET.update(libsig=sig, lib=lib, per=per)
    return lib


def book_kanji(tid, limit=20, ch=0):
    """🈁 Kanji worth learning before starting a book: the unstudied kanji that appear most in it,
    and how much of the book's kanji you'd recognise after adding them."""
    with db() as c:
        bodies = [r[0] for r in c.execute("SELECT body FROM chapters WHERE text_id=? AND idx>=?", (tid, ch))]
        if not bodies:
            r = c.execute("SELECT body FROM texts WHERE id=?", (tid,)).fetchone()
            bodies = [r[0]] if r else []
    cnt = Counter(ch for b in bodies for ch in (b or "") if "\u4e00" <= ch <= "\u9fff")
    total = sum(cnt.values()) or 1
    studied = {k for k, st in IX.kanji.items() if st == "studied"} | marked_known_kanji()
    known = sum(n for k, n in cnt.items() if k in studied)
    todo = [(k, n) for k, n in cnt.most_common() if k not in studied][:limit]
    out, run = [], known
    for k, n in todo:
        run += n
        d = dict_kanji(k)
        out.append({"k": k, "n": n, "status": IX.kanji.get(k, "missing"),
                    "meaning": ", ".join(list(dict.fromkeys(m.strip().lower() for x in (d.get("meanings") or []) for m in str(x).split(",") if m.strip()))[:3]), "coverage_after": round(run * 100 / total, 1)})
    return {"tid": tid, "distinct": len(cnt), "known_pct": round(known * 100 / total, 1), "kanji": out}


# ---------------------------------------------------------------- 📝 the words a book uses most that you don't know yet
# Counted once per book (whole text, cached until the book changes); "known" is decided at request time by the reader's
# own rules, so a word you mark disappears at once. The 📝 Words page (#words) runs through them fast, across several
# books at once: no spacing, no grading (that's Anki's job), just exposure; Q/A/X takes a word off the list.
BW_DIR = CACHE / "bookwords"


def media_episode_lines(mid):
    """🎬 An episode's Japanese subtitle lines (the track you picked, else the first Japanese one), for its word list."""
    with db() as c:
        r = media_row(c, mid)
        sub = c.execute("SELECT src FROM media_sub WHERE id=?", (mid,)).fetchone()
    if not r:
        return None, "no such episode"
    f = media_file(r)
    srcs = media_sub_sources(r, f, media_probe(f) if f else {})
    pick = next((x for x in srcs if sub and x["key"] == sub[0]), None) or next((x for x in srcs if x["ja"]), None)
    if not pick:
        return None, "no Japanese subtitles for this episode"
    cues, err = media_load_sub(r, f, pick["key"])
    if err:
        return None, err
    return [x["text"].replace("\n", " ") for x in cues or []], None


def _book_word_counts(tid):
    if isinstance(tid, str) and tid.startswith("m"):       # 🎬 an episode: its subtitle lines
        lines, _err = media_episode_lines(int(tid[1:]))
        bodies = ["\n".join(lines or [])]
    else:
        with db() as c:
            bodies = [r[0] or "" for r in c.execute("SELECT body FROM chapters WHERE text_id=? ORDER BY idx", (tid,))]
    h = hashlib.sha1("\x00".join(bodies).encode()).hexdigest()[:12]
    f = BW_DIR / f"{tid}.json"
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
        if d.get("h") == h and d.get("v") == 4:
            return d
    except (OSError, ValueError):
        pass
    # keyed by the normalized form (the same key your marks use): とにかく and 兎に角 are one word
    cnt, surf, ex = Counter(), defaultdict(Counter), {}
    for b in bodies:
        for _p, x in split_sentences(b):
            with TOK_LOCK:
                ms = [(m.surface(), m.normalized_form(), m.dictionary_form(), m.part_of_speech()) for m in TOK.tokenize(x, SplitMode.B)]
            for s, norm, dform, pos in ms:
                if pos[0] not in CONTENT_POS or pos[1] == "固有名詞" or not (has_kanji(s) or kana_word(s, pos[0])) \
                        or all(ch in NUMERALS for ch in s) or is_counter(s) \
                        or pos[0] == "感動詞" or (not has_kanji(s) and re.search(r"[っッーぁぃぅぇぉ〜]$", s)):
                    continue      # ああ / うん / うっ…: interjections and cut-off sounds aren't words to learn
                cnt[norm] += 1; surf[norm][dform] += 1
                if norm not in ex and 8 <= len(x) <= 60:
                    ex[norm] = x
    kj = Counter(ch for b in bodies for ch in _KJ_RE.findall(b))
    d = {"h": h, "v": 4, "total": sum(cnt.values()), "kanji": dict(kj),
         "words": [[w, n, surf[w].most_common(1)[0][0], ex.get(w, "")] for w, n in cnt.most_common()]}
    BW_DIR.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    return d


def vocab_books():
    """Japanese books the words page can draw from: the ones you're reading first, then the most recently touched."""
    with db() as c:
        rows = c.execute("""SELECT id, title, status, updated FROM texts WHERE removed IS NULL AND kind='book' AND COALESCE(lang,'ja')='ja'
                            ORDER BY (status='in_progress') DESC, updated DESC""").fetchall()
    return [{"id": r["id"], "title": r["title"], "reading": r["status"] == "in_progress"} for r in rows]


def vocab_deck(tids, limit=50):
    """The most used words you don't know yet across [tids] (counts added up), skipping words taken off the list."""
    manual, confirms = manual_words(), confirms_map()
    with db() as c:
        skip = {r[0] for r in c.execute("SELECT word FROM vocab_skip")}
        bids = [t for t in tids if isinstance(t, int)]
        titles = {r[0]: r[1] for r in c.execute(f"SELECT id, title FROM texts WHERE id IN ({','.join('?' * len(bids))})", bids)} if bids else {}
        for t in tids:
            if isinstance(t, str):
                r = media_row(c, int(t[1:]))
                if r:
                    titles[t] = f"{r['series']} · E{r['episode']:g}" if r["episode"] is not None else (r["title"] or r["series"])
    cnt, surf, ex, inb = Counter(), {}, {}, defaultdict(list)
    total, kj = 0, Counter()
    for t in tids:
        d = _book_word_counts(t)
        total += d["total"]; kj.update(d.get("kanji") or {})
        for w, n, sf, x in d["words"]:
            cnt[w] += n; surf.setdefault(w, sf); inb[w].append(t)
            if x and w not in ex:
                ex[w] = x
    known_n, out, run, unknown = 0, [], 0, 0
    for w, n in cnt.most_common():
        if word_state(w, surf[w], manual, confirms).get("known"):
            known_n += n
            continue
        unknown += 1
        if w in skip or len(out) >= limit:
            continue
        try:
            e = (define([w, surf[w]], "").get("entries") or [None])[0]
        except Exception:      # noqa: BLE001
            e = None
        if not e or not e.get("senses"):
            continue                  # not in the dictionary: a name (五郎) or a typo, not a word to learn
        out.append({"w": w, "s": surf[w], "d": surf[w], "n": n, "r": e.get("reading", ""),
                    "m": "; ".join((e.get("senses") or [])[:3])[:160], "ex": ex.get(w, ""), "learning": manual.get(w) == "learning",
                    "books": [titles.get(t, "") for t in inb[w]][:3]})
    studied = {k for k, st in IX.kanji.items() if st == "studied"} | marked_known_kanji()
    kt = sum(kj.values())
    return {"known_pct": round(known_n * 100 / (total or 1), 1) if total else None,
            "kanji_pct": round(sum(n for k, n in kj.items() if k in studied) * 100 / kt, 1) if kt else None,
            "titles": {str(k): v for k, v in titles.items()},
            "unknown": unknown, "skipped": len(skip), "words": out}


_KANA_ROWS = None


def _kana_rows():
    """[(level, key, hiragana form, meaning)] of the JLPT words you'd normally see in hiragana: the ones the list writes
    in kana, plus the ones it writes in kanji that the dictionary marks 'usually written in kana' (沢山, 中々, 折角)."""
    global _KANA_ROWS
    if _KANA_ROWS is not None:
        return _KANA_ROWS
    import csv
    try:
        con = dict_con()
        src = con.execute("SELECT id FROM source WHERE title LIKE 'Jitendex%' LIMIT 1").fetchone()
    except Exception:      # noqa: BLE001
        con, src = None, None

    def usually_kana(term, rd):
        if not con or not src:
            return False
        for (g,) in con.execute("SELECT gloss FROM term WHERE term=? AND reading=? AND +source_id=?", (term, rd, src[0])):
            if "usually written using kana" in (g or "") or 'data-sc-code="uk"' in (g or ""):
                return True
        return False

    out, seen = [], set()
    for n in (5, 4, 3, 2, 1):
        f = JLPT_DIR / f"n{n}.csv"
        if not f.exists():
            continue
        for row in csv.DictReader(open(f, encoding="utf-8")):
            ex, rd = row["expression"].strip(), hira(row["reading"].strip())
            first = re.split(r"[、;/・，,（）()]", ex)[0].strip().replace("〜", "").replace("～", "")
            if re.search(r"[ァ-ヺ]", first) or not first:
                continue
            if has_kanji(first):
                rd1 = re.split(r"[、;/・，,（）()]", rd)[0].strip().replace("〜", "")
                if not re.fullmatch(r"[ぁ-ゖー]{2,}", rd1) or not usually_kana(first, rd1):
                    continue
                shown = rd1
            else:
                if len(first) < 2 or not re.search(r"[ぁ-ゖ]", first):
                    continue
                shown = first
            with TOK_LOCK:
                ms = list(TOK.tokenize(first, SplitMode.B))
            key = ms[0].normalized_form() if len(ms) == 1 else first
            if key in seen:
                continue
            seen.add(key)
            out.append((f"N{n}", key, shown, row.get("meaning", "")[:60]))
    _KANA_ROWS = out
    return out


def kana_word_list():
    """The JLPT words you'd see in hiragana (とにかく, やはり, たくさん), N5 first, for ticking the ones you know.
    Each is keyed by its normalized form, the same key the reader uses, so a tick counts for every spelling."""
    manual, confirms = manual_words(), confirms_map()
    out = []
    for lv, key, first, meaning in _kana_rows():
        stt = word_state(key, first, manual, confirms)
        out.append({"w": key, "s": first, "lv": lv, "m": meaning, "known": bool(stt.get("known")), "st": stt.get("st")})
    return {"words": out}


def vocab_skip(word, undo=False):
    with db() as c:
        if undo and word == "*":
            c.execute("DELETE FROM vocab_skip")          # put every word back
        elif undo:
            c.execute("DELETE FROM vocab_skip WHERE word=?", (word,))
        else:
            c.execute("INSERT OR REPLACE INTO vocab_skip(word, ts) VALUES(?,?)", (word, time.time()))
    return {"ok": True}


def marked_known_kanji():
    """Single kanji you marked ✓ known (you know them, even if your kanji deck hasn't reached them)."""
    with db() as c:
        return {r[0] for r in c.execute("SELECT word FROM words WHERE state='known' AND length(word)=1")
                if "\u4e00" <= r[0] <= "\u9fff"}


def kanji_meet(limit=150):
    """Kanji in your library that you haven't studied yet, most frequent first: how often they appear
    in everything you've imported and in what you've already read."""
    with db() as c:
        lib = _kanji_lib(c)
        key = tuple(c.execute("SELECT COUNT(*), MAX(ts) FROM reads_ja").fetchone())     # only reading changes "read"
        if _KANJI_MEET["key"] != key:
            read = Counter()
            # what you've read: sentences marked read (once each)
            for tid, chap in c.execute("SELECT DISTINCT text_id, chapter FROM reads_ja").fetchall():
                t = c.execute("SELECT kind, body FROM texts WHERE id=?", (tid,)).fetchone()
                if not t:
                    continue
                body = t["body"] if t["kind"] not in MULTI else (c.execute(
                    "SELECT body FROM chapters WHERE text_id=? AND idx=?", (tid, chap or 0)).fetchone() or [""])[0]
                sents = split_sentences(body or "")
                for (idx,) in c.execute("SELECT DISTINCT idx FROM reads_ja WHERE text_id=? AND chapter IS ?", (tid, chap)):
                    if 0 <= idx < len(sents):
                        read.update(ch for ch in sents[idx][1] if "\u4e00" <= ch <= "\u9fff")
            _KANJI_MEET.update(key=key, data=read)
    read = _KANJI_MEET["data"]
    studied = {k for k, st in IX.kanji.items() if st == "studied"}
    known_marks = marked_known_kanji()          # ✓ "I know it" on a kanji you never studied in the deck
    todo = [(k, n) for k, n in lib.most_common() if k not in studied and k not in known_marks]
    out = []
    for k, n in todo[:limit]:
        try:
            d = dict_kanji(k)
        except Exception:      # noqa: BLE001  (no dictionary)
            d = {"keyword": "", "on": "", "kun": ""}
        out.append({"k": k, "n": n, "read": read.get(k, 0), "status": IX.kanji.get(k, "missing"),
                    "keyword": d.get("keyword", ""), "on": d.get("on", ""), "kun": d.get("kun", "")})
    covered = sum(n for k, n in lib.items() if k in studied)
    total = sum(lib.values())
    return {"kanji": out, "unstudied_kinds": len(todo), "studied_kinds_seen": len(set(lib) & studied),
            "coverage": round(covered / total * 100, 1) if total else 0, "total": total,
            # how much of the kanji you'd recognize if you learned the top 50 / 100 / 250 next
            "if_learned": {str(m): round((covered + sum(n for _, n in todo[:m])) / total * 100, 1) if total else 0
                           for m in (50, 100, 250, 500)},
            "by_level": kanji_by_level(studied)}


_KLV = {}


def kanji_by_level(studied):
    """Studied kanji per JLPT level (levels from the offline kanji dictionary) out of each level's list."""
    if not _KLV:
        try:
            for ch, st in dict_con().execute("SELECT character, stats FROM kanji"):
                try:
                    lv = json.loads(st or "{}").get("jlpt")
                except json.JSONDecodeError:
                    lv = None
                if lv in ("N5", "N4", "N3", "N2", "N1"):
                    _KLV.setdefault(ch, lv)
        except sqlite3.Error:
            return {}
    out = {lv: {"known": 0, "list": 0} for lv in ("N5", "N4", "N3", "N2", "N1")}
    for ch, lv in _KLV.items():
        out[lv]["list"] += 1
        if ch in studied:
            out[lv]["known"] += 1
    out["off_list"] = sum(1 for k in studied if k not in _KLV)
    return out


def reading_stats():
    """Today / this week / all time, a 14-day history and the goal streak (days start at 4:00)."""
    goal = get_goal()
    unit = {"sentences": "COUNT(*)", "words": "COALESCE(SUM(words),0)", "chars": "COALESCE(SUM(chars),0)"}
    day = "date(ts - 4*3600, 'unixepoch', 'localtime')"
    with db() as c:
        rows = c.execute(f"SELECT {day} d, COUNT(*) s, COALESCE(SUM(words),0) w, COALESCE(SUM(chars),0) ch "
                         f"FROM reads_ja GROUP BY d ORDER BY d").fetchall()
    by = {r["d"]: {"sentences": r["s"], "words": r["w"], "chars": r["ch"]} for r in rows}
    today = time.strftime("%Y-%m-%d", time.localtime(time.time() - 4 * 3600))
    t0 = time.mktime(time.strptime(today, "%Y-%m-%d"))
    days = [time.strftime("%Y-%m-%d", time.localtime(t0 - k * 86400 + 43200)) for k in range(14)][::-1]
    zero = {"sentences": 0, "words": 0, "chars": 0}
    hist = [{"d": d, **by.get(d, zero)} for d in days]
    week = {k: sum(h[k] for h in hist[-7:]) for k in zero}
    total = {k: sum(v[k] for v in by.values()) for k in zero}
    streak, k = 0, 0
    while True:
        d = time.strftime("%Y-%m-%d", time.localtime(t0 - k * 86400 + 43200))
        if by.get(d, zero)[goal["unit"]] >= goal["target"]:
            streak += 1
        elif k > 0:
            break
        k += 1
        if k > 3650:
            break
    with db() as c:
        mix = {r[0]: r[1] for r in c.execute(
            "SELECT COALESCE(level,'-'), COUNT(*) FROM reads_ja WHERE ts > ? GROUP BY 1", (time.time() - 30 * 86400,))}
    mix.pop("-", None)
    consistent = None
    if sum(mix.values()) >= 50:
        # the hardest level that makes up at least a quarter of the last 30 days' reading
        for lv in ("N1+", "N1", "N2", "N3", "N4", "N5"):
            if mix.get(lv, 0) / sum(mix.values()) >= 0.25:
                consistent = lv
                break
    return {"goal": goal, "today": by.get(today, zero), "week": week, "total": total, "history": hist,
            "level_mix_30d": mix, "consistent_level": consistent, "words_known": known_words_stats()["known"],
            "streak": streak, "days_read": len(by)}


def _streaks(days):
    """days: set of 'YYYY-MM-DD' with reading -> (current, longest)."""
    import datetime as dt
    ds = sorted(dt.date.fromisoformat(d) for d in days)
    longest = run = 0
    prev = None
    for d in ds:
        run = run + 1 if prev and (d - prev).days == 1 else 1
        longest = max(longest, run)
        prev = d
    today = dt.date.fromisoformat(time.strftime("%Y-%m-%d", time.localtime(time.time() - 4 * 3600)))
    cur, d = 0, today if today.isoformat() in days else today - dt.timedelta(days=1)
    while d.isoformat() in days:
        cur += 1
        d -= dt.timedelta(days=1)
    return cur, longest


def calendar_month(month=None):
    """One month of reading, day by day (days start at 4:00), with totals vs the month before and all time."""
    import calendar as cal
    import datetime as dt
    today = time.strftime("%Y-%m-%d", time.localtime(time.time() - 4 * 3600))
    y, m = map(int, (month or today[:7]).split("-"))
    first = dt.date(y, m, 1)
    nxt = dt.date(y + (m == 12), m % 12 + 1, 1)
    prv = (first - dt.timedelta(days=1)).replace(day=1)
    day = "date(ts - 4*3600, 'unixepoch', 'localtime')"
    def totals(c, a, b):
        r = c.execute(f"SELECT COUNT(*), COALESCE(SUM(words),0), COALESCE(SUM(chars),0), COUNT(DISTINCT {day}) "
                      f"FROM reads_ja WHERE {day} >= ? AND {day} < ?", (a, b)).fetchone()
        f = dict(c.execute(f"SELECT CASE WHEN kind IN ('book','manga') THEN 'chapters' ELSE 'articles' END, COUNT(*) FROM finished "
                           f"WHERE {day} >= ? AND {day} < ? GROUP BY 1", (a, b)).fetchall())
        return {"sentences": r[0], "words": r[1], "chars": r[2], "days": r[3],
                "articles": f.get("articles", 0), "chapters": f.get("chapters", 0)}
    with db() as c:
        days = {}
        for r in c.execute(f"""SELECT {day} d, r.text_id, r.chapter, t.title, t.kind, t.removed, COUNT(*) n,
                                      COALESCE(SUM(r.words),0) w, COALESCE(SUM(r.chars),0) ch, MAX(r.level) lv
                               FROM reads_ja r LEFT JOIN texts t ON t.id=r.text_id
                               WHERE {day} >= ? AND {day} < ? GROUP BY d, r.text_id, r.chapter ORDER BY MIN(r.ts)""",
                           (first.isoformat(), nxt.isoformat())):
            dd = days.setdefault(r["d"], {"sentences": 0, "words": 0, "chars": 0, "items": [], "articles": 0, "chapters": 0})
            if r["text_id"] < 0:          # 🎬 subtitles read while watching
                dd["sentences"] += r["n"]; dd["words"] += r["w"]; dd["chars"] += r["ch"]
                dd["items"].append({"text_id": r["text_id"], "chapter": 0, "title": video_read_title(c, r["text_id"]), "chapter_title": None,
                                    "kind": "video", "removed": True, "sentences": r["n"], "words": r["w"], "level": r["lv"]})
                continue
            ct = None
            if r["kind"] in MULTI:
                x = c.execute("SELECT title FROM chapters WHERE text_id=? AND idx=?", (r["text_id"], r["chapter"])).fetchone()
                ct = x[0] if x else None
            dd["sentences"] += r["n"]; dd["words"] += r["w"]; dd["chars"] += r["ch"]
            dd["items"].append({"text_id": r["text_id"], "chapter": r["chapter"], "title": r["title"] or "(removed)",
                                "chapter_title": ct, "kind": r["kind"], "removed": bool(r["removed"]) or r["title"] is None,
                                "sentences": r["n"], "words": r["w"], "level": r["lv"]})
        for r in c.execute(f"SELECT {day} d, kind, COUNT(*) FROM finished WHERE {day} >= ? AND {day} < ? GROUP BY 1, 2",
                           (first.isoformat(), nxt.isoformat())):
            if r[0] in days:
                days[r[0]]["chapters" if r[1] in MULTI else "articles"] += r[2]
        this, before = totals(c, first.isoformat(), nxt.isoformat()), totals(c, prv.isoformat(), first.isoformat())
        alltime = totals(c, "0000", "9999")
        all_days = {r[0] for r in c.execute(f"SELECT DISTINCT {day} FROM reads_ja")}
        first_day = c.execute(f"SELECT MIN({day}) FROM reads_ja").fetchone()[0]
    cur_streak, longest = _streaks(all_days)
    return {"month": f"{y:04d}-{m:02d}", "title": first.strftime("%B %Y"), "today": today,
            "prev": prv.strftime("%Y-%m"), "next": nxt.strftime("%Y-%m") if nxt.isoformat() <= today else None,
            "first_day": first_day, "weekday0": first.weekday(), "n_days": cal.monthrange(y, m)[1],
            "days": days, "totals": this, "before": before, "all": alltime,
            "streak": cur_streak, "longest": longest, "goal": get_goal()}


def manual_words():
    with db() as c:
        return {r["word"]: r["state"] for r in c.execute("SELECT word, state FROM words")}


def confirms_map():
    out = defaultdict(list)
    with db() as c:
        for r in c.execute("SELECT word, ts FROM confirms ORDER BY ts"):
            out[r["word"]].append(r["ts"])
    return out


def counted_confirms(ts_list):
    """Clicks that count: the first, then each one at least confirm_gap_days after the last counted."""
    gap = CFG["confirm_gap_days"] * 86400
    counted = []
    for t in sorted(ts_list):
        if not counted or t - counted[-1] >= gap:
            counted.append(t)
    return counted


def confirm_summary():
    learned = growing = 0
    for w, ts in confirms_map().items():
        if len(counted_confirms(ts)) >= CFG["confirm_needed"]:
            learned += 1
        else:
            growing += 1
    return learned, growing


def manual_words_known():
    try:
        return [w for w, st in manual_words().items() if st == "known" and not w.startswith(lang_pt.KEY)]
    except sqlite3.Error:
        return []


def manual_readings():
    with db() as c:
        return {r["surface"]: r["reading"] for r in c.execute("SELECT surface, reading FROM readings")}


def is_link(source):
    return (source or "").startswith("http")


def last_read(c, tid):
    return c.execute("SELECT MAX(ts) FROM reads WHERE text_id=?", (tid,)).fetchone()[0]


def remove_text(c, tid):
    """Take a text out of the library but keep what you did with it: reads (sentences, words, 字, level),
    grammar seen, saved sentences and the title for the reading log stay. Only the text itself goes."""
    c.execute("UPDATE texts SET removed=?, body='', position=0 WHERE id=?", (time.time(), tid))
    c.execute("UPDATE chapters SET body='' WHERE text_id=?", (tid,))
    c.execute("DELETE FROM book_readings WHERE text_id=?", (tid,))
    c.execute("DELETE FROM positions WHERE text_id=?", (tid,))


def cleanup_links(c):
    """Links (NHK, web articles) you've finished leave the list link_keep_days after you last read them.
    Unread or half-read links stay as long as needed."""
    cutoff = time.time() - CFG["link_keep_days"] * 86400
    for r in c.execute("""SELECT t.id FROM texts t WHERE t.removed IS NULL AND t.status='read' AND t.source LIKE 'http%'
                          AND COALESCE(t.kept, 0) = 0
                          AND (SELECT MAX(ts) FROM reads WHERE text_id=t.id) < ?""", (cutoff,)).fetchall():
        remove_text(c, r[0])


def text_stats(c, tid, n_sent, chapter=None):
    """Sentences read in the whole text, or in one chapter of a book. Rereads count in total only."""
    where, args = ("text_id=?", (tid,)) if chapter is None else ("text_id=? AND chapter=?", (tid, chapter))
    unique = c.execute(f"SELECT COUNT(DISTINCT chapter || ':' || idx) FROM reads WHERE {where}", args).fetchone()[0]
    total = c.execute(f"SELECT COUNT(*) FROM reads WHERE {where}", args).fetchone()[0]
    return {"sentences": n_sent, "read_unique": unique, "read_total": total}


def book_sentences(c, tid):
    return c.execute("SELECT COALESCE(SUM(n_sent), 0) FROM chapters WHERE text_id=?", (tid,)).fetchone()[0]


def book_readings(tid):
    with db() as c:
        return {r["surface"]: r["reading"] for r in c.execute(
            "SELECT surface, reading FROM book_readings WHERE text_id=?", (tid,))}


# ---------------------------------------------------------------- rendering

def is_counter(surface):
    """二人, 一度, 三日間, 二十歳… : numerals followed by a counter."""
    if surface in NOT_COUNTERS:
        return False
    k = 1 if surface[:1] == "何" else 0   # 何人, 何回, 何度, 何十 … ask "how many": same as a number
    while k < len(surface) and surface[k] in NUMERALS:
        k += 1
    rest = surface[k:]
    if surface[:1] == "何" and k > 1 and not rest:
        return True   # 何十, 何百
    if not k or not rest:
        return False
    if rest[0] in COUNTERS and len(rest) <= 2 and (len(rest) == 1 or rest[1] in "間目ずつ"):
        return True
    with TOK_LOCK:
        ms = list(TOK.tokenize(rest, SplitMode.A))
    return len(ms) == 1 and "助数詞" in ms[0].part_of_speech()[2]


def word_state(word, surface, manual, confirms):
    """-> dict(known: furigana hidden?, st, why, conf, next).
    st: known | candidate (all kanji studied, not confirmed) | growing (confirmed, not due) |
        check (confirmed, a new week: still know it?) | unknown"""
    if all(c in NUMERALS for c in surface):
        return {"known": True, "st": "known", "why": "number"}
    m = manual.get(word) or manual.get(surface)
    if not m and is_counter(surface):
        ks = [c for c in surface if is_kanji(c) and c not in NUMERALS]
        if all(IX.kanji.get(c) == "studied" for c in ks):
            return {"known": True, "st": "known", "why": "number + counter (not counted as a word)", "counter": True}
        return {"known": False, "st": "unknown", "why": "number + counter: counter kanji not studied yet", "counter": True}
    if m == "known":
        return {"known": True, "st": "known", "why": "marked known"}
    if m == "unknown":
        return {"known": False, "st": "unknown", "why": "furigana kept on (your choice)"}
    if m == "learning":       # 🎯 you're learning it: no furigana, so you recall it each time (not counted as known)
        return {"known": False, "st": "learning", "why": "🎯 learning: recall it, then tap to check"}
    ks = [c for c in surface if is_kanji(c) and c not in "々〆ヶ"]
    if len(ks) == 1 and IX.kanji.get(ks[0]) == "studied":
        return {"known": True, "st": "known", "why": f"kanji {ks[0]} studied"}
    counted = counted_confirms(confirms.get(word, []))
    need, gap = CFG["confirm_needed"], CFG["confirm_gap_days"] * 86400
    if counted:
        n = len(counted)
        if n >= need:
            return {"known": True, "st": "known", "conf": n, "why": f"learned: confirmed {n}× over {round((counted[-1] - counted[0]) / 86400)} days"}
        nxt = counted[-1] + gap
        due = time.time() >= nxt
        return {"known": True, "st": "check" if due else "growing", "conf": n, "need": need, "next": nxt,
                "why": f"confirmed {n}/{need}" + (" · still know it?" if due else
                       f" · next check from {time.strftime('%b %-d', time.localtime(nxt))}")}
    if len(ks) > 1 and all(IX.kanji.get(c) == "studied" for c in ks):
        return {"known": False, "st": "candidate", "conf": 0, "need": need,
                "why": "you've studied all its kanji (" + "・".join(ks) + ")"}
    return {"known": False, "st": "unknown", "why": "not studied in your kanji deck"}


def word_level(d, w, s, kana_only):
    lv = jlpt_of(d, s, w)
    if lv:
        return lv
    if kana_only:
        for k in (d, s):
            if k and hira(k) in JLPT_KANA:
                return JLPT_KANA[hira(k)]
    return None


def estimate_level(texts, min_words=15):
    """≈ level of a text: the easiest level that covers 85% of its content words.
    Words beyond the lists (rare kanji words) count as harder than N1; katakana and numbers are skipped."""
    counts = Counter()
    for text in texts:
        with TOK_LOCK:
            ms = [(m.surface(), m.normalized_form(), m.dictionary_form(), m.part_of_speech()) for m in TOK.tokenize(text, SplitMode.B)]
        for s, norm, dform, pos in ms:
            if pos[0] not in CONTENT_POS or pos[1] == "固有名詞" or not re.search(r"[ぁ-ゖ\u4e00-\u9fff]", s) \
                    or all(c in NUMERALS for c in s) or is_counter(s):
                continue   # names/places, katakana loanwords and numbers don't say much about level
            lv = word_level(dform, norm, s, not has_kanji(s))
            if lv:
                counts[lv] += 1
            elif has_kanji(s):
                counts["N1"] += 1   # not on the lists: treat as N1 vocabulary
    total = sum(counts.values())
    if total < min_words:
        return None
    acc = 0
    for lv in ("N5", "N4", "N3", "N2", "N1"):
        acc += counts[lv]
        if acc / total >= 0.85:
            return lv
    return "N1"


def names_for(tid):
    """{surface: True/False} for this text: your own names, then 'every book' ones."""
    with db() as c:
        rows = c.execute("SELECT surface, text_id, is_name FROM names WHERE text_id IN (0, ?) ORDER BY text_id", (tid or 0,)).fetchall()
    return {r["surface"]: bool(r["is_name"]) for r in rows}      # this book's choice comes last and wins


def _name_chars(text):
    """Character positions the tokenizer tags as a person's name (清川 / 二美子 / ハリー)."""
    with TOK_LOCK:
        ms = list(TOK.tokenize(text, SplitMode.B))
    return {i for m in ms if m.part_of_speech()[1:3] == ("固有名詞", "人名") for i in range(m.begin(), m.end())}


def render_sentence(text, manual, mreadings, confirms=None, names=None):
    confirms = confirms_map() if confirms is None else confirms
    names = names or {}
    toks = apply_reading_fixes(tokenize(text), mreadings)
    auto = _name_chars(text)
    out = []
    for s, rd, norm, dform, pos, b, e in toks:
        item = {"s": s, "b": b, "e": e}
        is_name = names.get(s)
        if is_name is None and auto and all(i in auto for i in range(b, e)) and re.search(r"[一-鿿ァ-ヺ]", s):
            is_name = "auto"
        if is_name:
            # a person's name: not a word to learn, not counted, no furigana in the text
            item.update({"w": s, "d": s, "pos": "名前", "r": hira(rd), "ruby": ruby_parts(s, rd) if has_kanji(s) else [[s, None]],
                         "name": True, "name_auto": is_name == "auto", "known": True, "st": "name", "lv": None,
                         "why": "a name (found automatically)" if is_name == "auto" else "a name (you set it)",
                         "k": {c: IX.kanji.get(c, "missing") for c in s if is_kanji(c) and c not in "々〆ヶ"}})
            out.append(item)
            continue
        if has_kanji(s):
            item.update(word_state(norm, s, manual, confirms))
            prev = out[-1]["s"] if out else ""
            if (s == "十分" and hira(rd) == "じっぷん") or (len(s) <= 2 and all(c in COUNTERS for c in s) and prev and all(c in NUMERALS or (j == 0 and c == "何") for j, c in enumerate(prev))):
                # 10 minutes / 五 + 分 split by the tokenizer: a number + counter, not a word
                ok = all(IX.kanji.get(c) == "studied" for c in s if c not in NUMERALS)
                item.update({"known": ok, "st": "known" if ok else "unknown", "counter": True,
                             "why": "number + counter (not counted as a word)" if ok else "number + counter: counter kanji not studied yet"})
            item["lv"] = None if item.get("counter") else word_level(dform, norm, s, False)
            item.update({"w": norm, "d": dform, "pos": pos,
                         "r": hira(rd), "ruby": ruby_parts(s, rd),
                         "k": {c: IX.kanji.get(c, "missing") for c in s if is_kanji(c) and c not in "々〆ヶ"}})
        elif kana_word(s, pos):
            # a hiragana word: tracked like any word (circles, known, learning), keyed by its normalized form
            item.update(word_state(norm, s, manual, confirms))
            item.update({"w": norm, "d": dform, "pos": pos, "r": hira(rd), "kana": True, "track": True,
                         "lv": word_level(dform, norm, s, True)})
        elif pos in CONTENT_POS and re.search(r"[ぁ-ゖァ-ヺ]", s):
            item.update({"w": norm, "d": dform, "pos": pos, "r": hira(rd), "kana": True,
                         "lv": word_level(dform, norm, s, True)})
        out.append(item)
    return out


CONTENT_POS = {"名詞", "動詞", "形容詞", "副詞", "形状詞", "連体詞", "感動詞", "接続詞"}
_dict_local = threading.local()


def dict_con():
    """One read-only connection per thread. Sharing one across threads crashed the helper
    (macOS's SQLite is built for one thread per connection at a time)."""
    con = getattr(_dict_local, "con", None)
    if con is None:
        con = _dict_local.con = sqlite3.connect(f"file:{DICT_DB}?mode=ro", uri=True)
    return con


class _GlossHTML(HTMLParser):
    """Jitendex as structured HTML (YomiLens' newer index): part-of-speech/misc tags, one sense per glossary list,
    the first example sentence (furigana dropped)."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags, self.senses, self.ex = [], [], None
        self.stack, self.mode, self.buf, self.ja, self.en = [], None, "", None, None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        sc = a.get("data-sc-content", "")
        self.stack.append((tag, self.mode))
        if sc in ("part-of-speech-info", "misc-info"):
            self.mode, self.buf = "tag", ""
        elif sc == "glossary":
            self.senses.append([]); self.mode = "gloss"
        elif tag == "li" and self.mode == "gloss":
            self.mode, self.buf = "gli", ""
        elif sc == "example-sentence-a" and self.ex is None and self.ja is None:
            self.mode, self.buf = "exa", ""
        elif sc == "example-sentence-b" and self.ex is None and self.ja is not None:
            self.mode, self.buf = "exb", ""
        elif tag == "rt":
            self.mode = "rt"                 # furigana in the example: left out
        elif sc in ("forms", "attribution", "attribution-footnote"):
            self.mode = "skip"

    def handle_endtag(self, tag):
        if not self.stack:
            return
        while self.stack:
            t, prev = self.stack.pop()
            if t == tag:
                break
        m, self.mode = self.mode, prev
        txt = self.buf.strip()
        if m == "tag" and prev != "tag" and txt and txt not in self.tags:
            self.tags.append(txt)
        elif m == "gli" and prev == "gloss" and txt and self.senses:
            self.senses[-1].append(txt)
        elif m == "exa" and prev != "exa":
            self.ja = txt
        elif m == "exb" and prev != "exb":
            self.ex = {"ja": self.ja or "", "en": txt}
        if m in ("tag", "gli", "exa", "exb") and prev != m:
            self.buf = ""

    def handle_data(self, d):
        if self.mode in ("tag", "gli", "exa", "exb"):
            self.buf += d


def parse_gloss(g):
    tags, senses, ex, prio = [], [], None, False
    for line in (g or "").split("\n"):
        parts = line.split("\t")
        k, rest = parts[0], [x for x in parts[1:] if x]
        if k == "@@html" and rest:
            p = _GlossHTML()
            try:
                p.feed("\t".join(rest)); p.close()
            except Exception:      # noqa: BLE001
                pass
            tags += [t for t in p.tags if t not in tags]
            senses += [x for x in p.senses if x]
            if ex is None and p.ex:
                ex = p.ex if p.ex["ja"] else None
        elif k == "@@entrymeta":
            prio = prio or any("★" in x for x in rest)
        elif k == "@@tags":
            tags += rest
        elif k == "@@sense":
            senses.append([rest[-1]] if rest else [])
        elif k == "@@sense-cont" and senses:
            senses[-1] += rest
        elif k == "@@example-ja" and ex is None and rest:
            ex = {"ja": rest[0], "en": ""}
        elif k == "@@example-en" and ex is not None and not ex["en"] and rest:
            ex["en"] = rest[0]
    return tags, ["; ".join(x) for x in senses if x], ex, prio


def define(keys, reading):
    """Jitendex entries for the first key found; the entry whose reading fits the token comes first."""
    con = dict_con()
    for key in dict.fromkeys(k for k in keys if k):
        # +source_id / ORDER BY rowid: look up by term (the source index scanned all of Jitendex), same row order
        rows = con.execute("SELECT reading, gloss FROM term WHERE term=? AND +source_id="
                           "(SELECT id FROM source WHERE title LIKE 'Jitendex%' LIMIT 1) ORDER BY rowid", (key,)).fetchall()
        if not rows and not has_kanji(key):
            # ほとんど is filed under 殆ど: look it up by reading, kana-usual entries first
            kata = "".join(chr(ord(c) + 0x60) if "ぁ" <= c <= "ゖ" else c for c in key)
            rows = con.execute("SELECT reading, gloss, term FROM term WHERE reading IN (?,?) AND +source_id="
                               "(SELECT id FROM source WHERE title LIKE 'Jitendex%' LIMIT 1) ORDER BY rowid", (hira(key), kata)).fetchall()
            rows = sorted(rows, key=lambda x: "usually written using kana" not in (x[1] or "") and 'data-sc-code="uk"' not in (x[1] or "")
                          and "kana" not in (x[1] or "").split("@@tags")[-1][:200])
            rows = [(rd, g) for rd, g, _t in rows]
        if not rows:
            continue
        entries = {}
        for rd, g in rows:
            tags, senses, ex, prio = parse_gloss(g)
            e = entries.setdefault(hira(rd or ""), {"term": key, "reading": hira(rd or ""), "tags": [], "senses": [],
                                                     "ex": None, "prio": False})
            e["tags"] += [t for t in tags if t not in e["tags"]]
            e["senses"] += [x for x in senses if x not in e["senses"]]     # the index can hold the same entry twice
            e["ex"] = e["ex"] or ex
            e["prio"] = e["prio"] or prio
        r = hira(reading or "")

        def fit(e):
            common = 0
            for a, b in zip(e["reading"], r):
                if a != b:
                    break
                common += 1
            return (e["reading"] == r, common, e["prio"], len(e["senses"]) > 0)
        out = sorted((e for e in entries.values() if e["senses"]), key=fit, reverse=True)
        for e in out:
            e["senses"] = e["senses"][:5]
        return {"term": key, "entries": out[:3]}
    return {"term": keys[0] if keys else "", "entries": []}


# ---------------------------------------------------------------- 📖 Dictionary page (#dict): look up anything, act on it
_JA_CH = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff々]")


def _jitendex_id():
    r = dict_con().execute("SELECT id FROM source WHERE title LIKE 'Jitendex%' LIMIT 1").fetchone()
    return r[0] if r else -1


def _kanji_row(k):
    st = IX.kanji.get(k) or ("studied" if k in marked_known_kanji() else "missing")
    d = dict_kanji(k)
    return {"k": k, "status": st, "meaning": ", ".join(dict.fromkeys(m.strip().lower() for x in (d.get("meanings") or []) for m in str(x).split(",") if m.strip()))[:70], "lv": jlpt_of(k) or ""}


def dict_lookup(q):
    """Everything the Dictionary page shows for one query (Japanese word or phrase, or English)."""
    q = re.sub(r"\s+", " ", (q or "").strip())[:60]
    if not q:
        return {"q": q}
    con, sid = dict_con(), _jitendex_id()
    if not _JA_CH.search(q):                          # English → Japanese: senses that contain the word
        like = f"%{q}%"
        pat, hits = re.compile(rf"(?<![a-z]){re.escape(q.lower())}(?![a-z])"), {}
        rows, parsed = con.execute("SELECT term, reading, gloss FROM term WHERE source_id=? AND gloss LIKE ?", (sid, like)), 0
        for term, rd, g in rows:
            if not pat.search(g.lower()):             # "eat" inside great / seat: skip before parsing
                continue
            parsed += 1
            if parsed > 4000:
                break
            tags, senses, _e, prio = parse_gloss(g)
            for n, sense in enumerate(senses[:4]):
                parts = [x.strip().lower() for x in re.split(r"[;,]", sense)]
                if pat.search(sense.lower()):
                    pos = parts.index(q.lower()) if q.lower() in parts else 9
                    lvw = jlpt_of(term); score = (0 if pos < 9 else 1, 0 if prio else 1, 5 - int(lvw[1]) if lvw else 5, n, pos, len(term))
                    if term not in hits or score < hits[term][0]:
                        hits[term] = (score, {"term": term, "reading": hira(rd or ""), "m": "; ".join(senses[:2])[:140], "common": prio,
                                              "senses": senses[:5], "tags": tags[:4], "hit": n})
                    break
        res = [h[1] for h in sorted(hits.values(), key=lambda x: x[0])[:40]]
        # Jisho-style: each result with its level and whether you know it; the kanji of the top results on the side
        manual, confirms = manual_words(), confirms_map()
        for r in res:
            r["lv"] = jlpt_of(r["term"]) or ""
            st = word_state(r["term"], r["term"], manual, confirms)
            r["known"], r["manual"] = bool(st.get("known")), manual.get(r["term"])
        ks = list(dict.fromkeys(ch for r in res[:12] for ch in r["term"] if "\u4e00" <= ch <= "\u9fff"))[:16]
        return {"q": q, "english": True, "results": res, "kanji": [_kanji_row(k) for k in ks]}
    with TOK_LOCK:
        ms = [(m.surface(), m.normalized_form(), m.dictionary_form(), m.reading_form(), m.part_of_speech()) for m in TOK.tokenize(q, SplitMode.C)]
    content = [m for m in ms if m[4][0] in CONTENT_POS]
    d = define([q], "")
    if re.fullmatch(r"[\u3040-\u309fー]+", q):     # typed in kana: the usual kanji word with that reading first (いま → 今)
        best = None
        for t_, g_ in con.execute("SELECT term, gloss FROM term WHERE source_id=? AND (reading=? OR norm_reading=?) LIMIT 80", (sid, q, q)):
            if not re.search(r"[\u4e00-\u9fff]", t_):
                continue
            prio = parse_gloss(g_)[3]; lvk = jlpt_of(t_)
            score = (0 if prio else 1, 5 - int(lvk[1]) if lvk else 5, len(t_))
            if best is None or score < best[0]:
                best = (score, t_)
        if best and (best[0][0] == 0 or best[0][1] < 5):
            alt = define([best[1]], q)
            if alt["entries"]:
                d = alt
    tok = ms[0] if len(ms) == 1 else None
    if not d["entries"] and content:                  # 食べた → 食べる; a phrase → its first word (the others are chips)
        tok = content[0]
        d = define([tok[2], tok[1], tok[0]], hira(tok[3]))
    term = d["term"] or q
    norm = tok[1] if tok else term
    manual, confirms = manual_words(), confirms_map()
    st = word_state(norm, term, manual, confirms)
    rd = (d["entries"][0]["reading"] if d["entries"] else "") or (hira(tok[3]) if tok else "")
    # words containing it: common ones first, then shorter
    contains = []
    if len(q) <= 6:
        seen = set()
        rows = con.execute("SELECT term, reading, gloss FROM term WHERE source_id=? AND term LIKE ? AND term<>? LIMIT 600",
                           (sid, f"%{term}%", term)).fetchall()
        for t, r_, g in rows:
            if t in seen:
                continue
            seen.add(t)
            _tg, senses, _e, prio = parse_gloss(g)
            if senses:
                contains.append({"term": t, "reading": hira(r_ or ""), "m": "; ".join(senses[:2])[:120], "common": prio,
                                 "lv": jlpt_of(t) or ""})
        contains.sort(key=lambda x: (not x["common"], not x["lv"], len(x["term"])))
        contains = contains[:40]
    words = [{"s": m[0], "d": m[2]} for m in content] if len(content) > 1 else []
    return {"q": q, "term": term, "norm": norm, "reading": rd, "entries": d["entries"], "lv": jlpt_of(term, norm) or "",
            "state": st.get("st"), "known": bool(st.get("known")), "why": st.get("why", ""), "manual": manual.get(norm),
            "kanji": [_kanji_row(k) for k in dict.fromkeys(ch for ch in term if "\u4e00" <= ch <= "\u9fff")],
            "contains": contains, "words": words}


KVG_DIR = DATA / "kanjivg"       # KanjiVG stroke order (CC BY-SA 3.0, Ulrich Apel, kanjivg.tagaini.net), one SVG per kanji


def kanji_strokes(k):
    """Stroke paths of one character, in writing order, plus where KanjiVG puts each stroke number."""
    k = (k or "")[:1]
    f = KVG_DIR / f"{ord(k):05x}.svg" if k else None
    if not f or not f.exists():
        return {"k": k, "strokes": []}
    svg = f.read_text(encoding="utf-8")
    paths = re.findall(r'<path[^>]*id="kvg:[0-9a-f]+-s(\d+)"[^>]*\sd="([^"]+)"', svg)
    nums = re.findall(r'<text transform="matrix\(1 0 0 1 ([\d.]+) ([\d.]+)\)">(\d+)</text>', svg)
    paths.sort(key=lambda x: int(x[0]))
    return {"k": k, "strokes": [d for _, d in paths], "nums": [[float(x), float(y), int(n)] for x, y, n in nums]}


def dict_random():
    """A word you're expected to know by now (JLPT N5–N3, mostly N3) that yomu doesn't count as known yet."""
    import random as _r
    manual, confirms = manual_words(), confirms_map()
    pools = {lv: [w for w, l in JLPT_WORDS.items() if l == lv and re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", w)] for lv in ("N3", "N4", "N5")}
    for _ in range(80):
        lv = _r.choices(["N3", "N4", "N5"], weights=[6, 2.5, 1.5])[0]
        if not pools[lv]:
            continue
        w = _r.choice(pools[lv])
        with TOK_LOCK:
            ms = list(TOK.tokenize(w, SplitMode.C))
        norm = ms[0].normalized_form() if len(ms) == 1 else w
        if manual.get(norm) == "known" or manual.get(w) == "known":
            continue
        if word_state(norm, w, manual, confirms).get("known"):
            continue
        return {"word": w, "lv": lv}
    return {"word": ""}


def dict_ja(word, reading=""):
    """Plain-Japanese explanation of a word (written once by the AI, then kept): for the 日本語 toggle."""
    key = hashlib.sha1(f"{word}|{reading}".encode()).hexdigest()[:16]
    d = CACHE / "dict_ja"; d.mkdir(parents=True, exist_ok=True)
    f = d / f"{key}.json"
    if f.exists():
        return json.loads(f.read_text(encoding="utf-8"))
    e = define([word], reading)
    en = "; ".join(" / ".join(x["senses"][:4]) for x in e["entries"][:2])[:600]
    out = claude_json(f"""You write entries for a Japanese learner's monolingual dictionary (level: JLPT N3 going to N2).
Word: {word}（{reading or "?"}）. English senses for reference: {en}
Explain each main meaning in short, simple Japanese (国語辞典 style but easy; words an N3 learner knows; no English, no romaji).
Give one natural example sentence per meaning. Return JSON only:
{{"senses": [{{"def": "…", "ex": "…"}}], "note": "a usage note in simple Japanese, or empty"}}""", timeout=90)
    out = {"word": word, "reading": reading, "senses": out.get("senses", [])[:5], "note": out.get("note", "")}
    f.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return out


def practice_explain(x, choice):
    """🤖 A short explanation for one quiz question: why the answer fits, why the picked option doesn't, 2 examples."""
    key = hashlib.sha1(f"{x['id']}|{choice}".encode()).hexdigest()[:16]
    d = CACHE / "practice_explain"; d.mkdir(parents=True, exist_ok=True)
    f = d / f"{key}.json"
    if f.exists():
        return json.loads(f.read_text(encoding="utf-8"))
    opts = "\n".join(f"{i + 1}. {o}" for i, o in enumerate(x["opts"]))
    picked = f"The learner picked {choice} ({x['opts'][choice - 1]})." if 0 < choice <= len(x["opts"]) and choice != x["ans"] else ""
    out = claude_json(f"""A JLPT {x.get('lv') or 'N2'} quiz question ({x.get('sec')}). Learner: N3 going to N2, native Spanish and English.
Question: {x['q']}
Options:
{opts}
Correct: {x['ans']}. Book note: {x.get('why', '')}
{picked}
Explain in English, briefly (≤ 110 words): what the tested point means and how it's formed, why the answer fits here,
and {"why the picked option doesn't" if picked else "how it differs from the closest wrong option"}. If Spanish has a close equivalent, mention it.
Then give 2 short natural example sentences using the point. Return JSON only:
{{"explain": "…", "examples": [{{"ja": "…", "en": "…"}}]}}""", timeout=90)
    out = {"explain": out.get("explain", ""), "examples": out.get("examples", [])[:3]}
    f.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return out


def practice_more(fam):
    """＋ 5 new questions on one family (a grammar point or word you keep missing), written by the AI in the book's style.
    Saved to practice/ai_more.json with src "🤖 yomu" — the ⚑ button drops any that are wrong."""
    qs = practice.bank(DATA)
    ids = practice._BANK["fam"].get(fam, [])
    if not ids:
        return {"error": "unknown point"}
    sample = [qs[k] for k in ids[:3]]
    sec = sample[0].get("sec")
    if sec not in ("文法形式", "文章の文法", "並べ替え", "文脈規定", "言い換え類義", "語形成", "用法", "漢字読み", "表記"):
        sec = "文法形式"
    shown = "\n".join(json.dumps({k: s_[k] for k in ("sec", "q", "opts", "ans")}, ensure_ascii=False) for s_ in sample)
    label = practice.fam_label(fam)
    out = claude_json(f"""Write 5 NEW JLPT N2-style multiple-choice questions that test 「{label}」, for a learner who keeps missing it.
Use the same format as these examples from a workbook (copy the style, not the sentences):
{shown}
Rules: natural, correct Japanese; exactly one correct option; the wrong options must be plausible (other grammar points or
words a learner confuses with it); vary the situations; for 表記/漢字読み/言い換え put the tested part in ［ ］; for 並べ替え use
＿＿ ＿＿ ★ ＿＿ and ans = the piece in the ★ slot. Each item gets a short English "why" starting with the point, like the examples.
Return JSON only: {{"questions": [{{"sec": "{sec}", "q": "…", "opts": ["…","…","…","…"], "ans": 1, "why": "…"}}]}}""", timeout=150)
    f = DATA / "practice" / "ai_more.json"
    cur = json.loads(f.read_text(encoding="utf-8")) if f.exists() else []
    base = max([x.get("n", 0) for x in cur] + [0])
    added = 0
    for i, x in enumerate(out.get("questions", [])[:5]):
        o = x.get("opts") or []
        if len(o) < 2 or not isinstance(x.get("ans"), int) or not 1 <= x["ans"] <= len(o) or len(set(o)) != len(o):
            continue
        cur.append({"sec": x.get("sec") or sec, "round": 0, "n": base + i + 1, "q": x["q"], "opts": o, "ans": x["ans"],
                    "why": x.get("why", ""), "lv": "N2", "src": "🤖 yomu", "fam": fam})
        added += 1
    f.write_text(json.dumps(cur, ensure_ascii=False, indent=0), encoding="utf-8")
    return {"added": added, "label": label}


def dict_sentences(q, norm="", limit=40):
    """Sentences in your Japanese books / manga / articles that use the word (any conjugation: checked by the tokenizer)."""
    q = (q or "").strip()
    if not q:
        return {"sentences": []}
    norm = norm or q
    key = q
    if has_kanji(q):                                  # 食べる → look for 食べ…; 大丈夫 stays whole
        m = re.match(r"^(.*[\u4e00-\u9fff々])", q)
        key = m.group(1) if m else q
    elif len(q) > 2 and q[-1] in "うくぐすつぬぶむるい":
        key = q[:-1]
    out, per, t0 = [], Counter(), time.time()
    with db() as c:
        texts = c.execute("""SELECT id, title, kind FROM texts WHERE removed IS NULL AND COALESCE(lang,'ja')='ja'
                             ORDER BY (status='in_progress') DESC, updated DESC""").fetchall()
        for t in texts:
            if len(out) >= limit or time.time() - t0 > 6:
                break
            chs = c.execute("SELECT idx, body FROM chapters WHERE text_id=? AND instr(body, ?) ORDER BY idx", (t["id"], key)).fetchall()
            if not chs:
                chs = [(0, r[0]) for r in c.execute("SELECT body FROM texts WHERE id=? AND instr(body, ?)", (t["id"], key))]
            for ch, body in chs:
                if per[t["id"]] >= 4 or len(out) >= limit:
                    break
                for i, (_p, x) in enumerate(split_sentences(body or "")):
                    if key not in x:
                        continue
                    with TOK_LOCK:
                        hit = next((m.surface() for m in TOK.tokenize(x, SplitMode.C)
                                    if m.surface() == q or m.dictionary_form() == q or m.normalized_form() == norm), None)
                    if not hit:
                        continue
                    out.append({"tid": t["id"], "title": t["title"], "kind": t["kind"], "ch": ch, "i": i, "text": x[:220], "hit": hit})
                    per[t["id"]] += 1
                    if per[t["id"]] >= 4 or len(out) >= limit:
                        break
    return {"sentences": out, "searched": len(texts), "partial": time.time() - t0 > 6}


def text_payload(tid, ch=None):
    with db() as c:
        t = c.execute("SELECT * FROM texts WHERE id=?", (tid,)).fetchone()
        if not t or t["removed"]:
            return None
        book = t["kind"] in MULTI
        extra = {}
        if book:
            chs = c.execute("SELECT idx, title, n_sent, chars FROM chapters WHERE text_id=? ORDER BY idx", (tid,)).fetchall()
            ch = t["chapter"] if ch is None else max(0, min(int(ch), len(chs) - 1))
            body = c.execute("SELECT body FROM chapters WHERE text_id=? AND idx=?", (tid, ch)).fetchone()["body"]
            done = {r[0]: r[1] for r in c.execute(
                "SELECT chapter, COUNT(DISTINCT idx) FROM reads WHERE text_id=? GROUP BY chapter", (tid,))}
            lv = {r[0]: r[1] for r in c.execute("SELECT idx, level FROM chapters WHERE text_id=?", (tid,))}
            extra = {"chapter": ch, "chapters": [{"i": r["idx"], "title": r["title"], "n": r["n_sent"], "level": lv.get(r["idx"]),
                                                  "read": done.get(r["idx"], 0), "chars": r["chars"]} for r in chs],
                     "book_stats": text_stats(c, tid, book_sentences(c, tid)), "author": t["author"]}
        else:
            ch, body = 0, t["body"]
        if t["kind"] == "manga":
            extra["pages"] = manga_pages(c, tid, ch)
        sents = split_sentences(body)
        read = {r[0]: r[1] for r in c.execute(
            "SELECT idx, COUNT(*) FROM reads WHERE text_id=? AND chapter=? GROUP BY idx", (tid, ch))}
        stats = text_stats(c, tid, len(sents), ch if book else None)
        same_ch = (not book) or ch == t["chapter"]
        pin = c.execute("SELECT idx, hi FROM pins WHERE text_id=? AND chapter=?", (tid, ch)).fetchone()
        fin = c.execute("SELECT COUNT(*), MAX(ts) FROM finished WHERE text_id=? AND chapter=?", (tid, ch)).fetchone()
        saved = c.execute("SELECT idx, off FROM positions WHERE text_id=? AND chapter=?", (tid, ch)).fetchone()
        extra["last_pin"] = last_pin(c, tid)
        extra["last_read"] = last_read(c, tid)        # for 📜 "previously on…" after a break
        if book and t["kind"] == "book":
            sp = sync_payload(c, tid, ch)
            if sp:
                extra["sync"] = sp
    lang = (t["lang"] if "lang" in t.keys() else None) or "ja"
    if lang == "pt":
        with db() as c:
            known = lang_pt.known_words(c)
        toks = lang_pt.render_sentences([s for _, s in sents], known)
        rendered = [{"i": i, "p": p, "text": s, "reads": read.get(i, 0), "toks": toks[i]} for i, (p, s) in enumerate(sents)]
    else:
        manual, conf = manual_words(), confirms_map()
        mread = {**book_readings(tid), **manual_readings()}
        nm = names_for(tid)
        rendered = [{"i": i, "p": p, "text": s, "reads": read.get(i, 0),
                     "toks": render_sentence(s, manual, mread, conf, nm)} for i, (p, s) in enumerate(sents)]
    return {"id": tid, "lang": lang, "keep_days": CFG["link_keep_days"], "kind": t["kind"], "title": t["title"], "source": t["source"], "status": t["status"], "level": t["level"],
            "position": saved[0] if saved else (t["position"] if same_ch else 0), "offset": saved[1] if saved else 0, "pin": pin[0] if pin else None, "pin_hi": pin[1] if pin else None,
            "rereading": bool(t["reread_from"] and fin[0] and (fin[1] or 0) < t["reread_from"]), "dropped": t["status"] == "dropped",
            "finished_n": fin[0], "finished_at": fin[1], "kept": bool(t["kept"]), "is_link": is_link(t["source"]), "stats": stats, **extra,
            "sentences": rendered}


def last_pin(c, tid):
    """The 📍 placed most recently in this text, in any chapter / volume."""
    r = c.execute("SELECT chapter, idx FROM pins WHERE text_id=? ORDER BY ts DESC LIMIT 1", (tid,)).fetchone()
    return {"chapter": r[0], "idx": r[1]} if r else None





# ---------------------------------------------------------------- 🎧 audiobook read-along (sync) + 🖼 covers
COVERS = DATA / "covers"
AUDIO_EXT = {".mp3", ".m4a", ".m4b", ".aac", ".ogg", ".opus", ".flac", ".wav"}


def sync_db_init():
    with db() as c:
        # the book's audiobook files, in order (part 0, 1, …)
        c.execute("CREATE TABLE IF NOT EXISTS book_audio(text_id INTEGER, part INTEGER, path TEXT, dur REAL, PRIMARY KEY(text_id, part))")
        # when each sentence is spoken: part, start, end, and its words [[b, e, t0, t1], …] (b/e = character offsets)
        c.execute("CREATE TABLE IF NOT EXISTS book_sync(text_id INTEGER, chapter INTEGER, idx INTEGER, part INTEGER, t0 REAL, t1 REAL, "
                  "marks TEXT, PRIMARY KEY(text_id, chapter, idx))")
        # where an imported book file came from (for its cover)
        c.execute("CREATE TABLE IF NOT EXISTS book_files(text_id INTEGER PRIMARY KEY, path TEXT)")
        # the publisher's blurb from the EPUB (shown on the book's card in the Library)
        c.execute("CREATE TABLE IF NOT EXISTS book_meta(text_id INTEGER PRIMARY KEY, description TEXT)")
        # 😊 favourites in the Library: "t:<text id>", "s:<series>" (a stack of volumes), "a:<show>" (anime)
        c.execute("CREATE TABLE IF NOT EXISTS favorites(key TEXT PRIMARY KEY, ts REAL)")
        # "you know X% of its kanji words", per book (sig = the state of what you know when it was worked out)
        c.execute("CREATE TABLE IF NOT EXISTS known_pct(text_id INTEGER PRIMARY KEY, pct INTEGER, n INTEGER, ts REAL, sig TEXT)")


def epub_cover(data):
    """-> (bytes, ext) of an EPUB's cover image, or None."""
    import io, posixpath, zipfile
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        cont = z.read("META-INF/container.xml").decode("utf-8", "replace")
        opf = re.search(r'full-path="([^"]+)"', cont).group(1)
        o = z.read(opf).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return None
    base = posixpath.dirname(opf)
    items = []
    for tag in re.findall(r"<(?:\w+:)?item\b[^>]*>", o):
        a = dict(re.findall(r'([\w:-]+)="([^"]*)"', tag))
        if a.get("media-type", "").startswith("image/") and a.get("href"):
            items.append(a)
    if not items:
        return None
    meta = re.search(r'<meta[^>]+name="cover"[^>]+content="([^"]+)"', o) or re.search(r'<meta[^>]+content="([^"]+)"[^>]+name="cover"', o)
    pick = next((a for a in items if "cover-image" in a.get("properties", "")), None) \
        or (next((a for a in items if meta and a.get("id") == meta.group(1)), None)) \
        or next((a for a in items if "cover" in (a.get("id", "") + a.get("href", "")).lower()), None) or items[0]
    path = posixpath.normpath(posixpath.join(base, urllib.parse.unquote(pick["href"])))
    try:
        img = z.read(path)
    except KeyError:
        return None
    return img, (posixpath.splitext(path)[1].lower() or ".jpg")


def epub_description(data):
    import io, zipfile
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        opf = re.search(r'full-path="([^"]+)"', z.read("META-INF/container.xml").decode("utf-8", "replace")).group(1)
        o = z.read(opf).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return ""
    m = re.search(r"<dc:description[^>]*>(.*?)</dc:description>", o, re.S)
    if not m:
        return ""
    t = html.unescape(re.sub(r"<[^>]+>", "\n", html.unescape(m.group(1))))
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", t)).strip()[:2000]


def book_epub(c, tid):
    """The EPUB file a book came from, if it can still be found."""
    t = c.execute("SELECT source FROM texts WHERE id=?", (tid,)).fetchone()
    cands = []
    bf = c.execute("SELECT path FROM book_files WHERE text_id=?", (tid,)).fetchone()
    if bf:
        cands.append(Path(bf["path"]))
    src = (t["source"] if t else "") or ""
    if src.startswith("file:"):
        cands.append(Path(src[5:]))
    m = re.match(r"(?:file|upload)\|(.+)\|\d+$", src)
    if m:
        cands += [BOOKS_DIR / m.group(1), DATA / "inbox" / m.group(1), Path.home() / "Downloads" / m.group(1)]
    return next((f for f in cands if f.suffix.lower() == ".epub" and f.is_file()), None)


def book_info(tid):
    """For the Library's book card: blurb, author, size, audio."""
    with db() as c:
        t = c.execute("SELECT id, title, author, kind, level, status FROM texts WHERE id=?", (tid,)).fetchone()
        if not t:
            return None
        r = c.execute("SELECT description FROM book_meta WHERE text_id=?", (tid,)).fetchone()
        desc = r["description"] if r else None
        if desc is None and t["kind"] == "book":
            f = book_epub(c, tid)
            desc = epub_description(f.read_bytes()) if f else ""
            c.execute("INSERT OR REPLACE INTO book_meta(text_id, description) VALUES(?,?)", (tid, desc))
        n_ch, chars = c.execute("SELECT COUNT(*), COALESCE(SUM(chars),0) FROM chapters WHERE text_id=?", (tid,)).fetchone()
        synced = bool(c.execute("SELECT 1 FROM book_audio WHERE text_id=? LIMIT 1", (tid,)).fetchone())
        vols = []
        if t["kind"] == "manga":       # a manga's chapters are its volumes: list them with how far you got in each
            for r in c.execute("SELECT idx, title, body, n_sent FROM chapters WHERE text_id=? ORDER BY idx", (tid,)).fetchall():
                n = r["n_sent"] or len(split_sentences(r["body"] or ""))
                done = c.execute("SELECT COUNT(DISTINCT idx) FROM reads WHERE text_id=? AND chapter=?", (tid, r["idx"])).fetchone()[0]
                vols.append({"i": r["idx"], "title": r["title"] or f"Vol. {r['idx'] + 1}", "pct": round(min(done, n) * 100 / n) if n else 0})
    found = [] if synced or t["kind"] != "book" else audio_for(t["title"])
    return {"id": tid, "title": t["title"], "author": t["author"], "kind": t["kind"], "level": t["level"], "status": t["status"],
            "description": desc or "", "chapters": n_ch, "chars": chars, "sync": synced, "audio_files": [Path(p).name for p in found],
            "ai": ai_desc_get(f"t{tid}"), "volumes": vols}


AI_DESC_FILE = DATA / "book_ai.json"     # ✨ learner-focused descriptions, keyed "t<id>" or "f<file name>"
_AI_DESC_LOCK = threading.Lock()
DESC_PROMPT = """You help a Japanese learner (around JLPT N2, studies N1 grammar, likes anime and light novels) choose books.
Book title: {title}
Author: {author}
Publisher's blurb: {blurb}
Opening of the book (sample):
{sample}

Reply with ONLY a JSON object, no other text:
{{"genre": "2-4 plain English genre words, e.g. 'Josei romance', 'Historical drama', 'Slice of life · school', 'Isekai fantasy', 'Mystery', 'Military fantasy', 'Non-fiction · culture'",
 "about": "1-2 sentences: what the book is about, no spoilers",
 "known_for": "1 sentence: why it's known (anime/drama/film adaptation, award, classic, bestseller) or '' if not notable",
 "learner": "1-2 sentences for an N2 learner: how hard it is and why (dialogue vs narration, sentence length, old-fashioned or technical vocabulary, furigana), and who'd enjoy it",
 "level": "one of N3, N3-N2, N2, N2-N1, N1"}}"""


def _ai_desc_all():
    try:
        return json.loads(AI_DESC_FILE.read_text())
    except Exception:  # noqa: BLE001
        return {}


def ai_desc_get(key):
    return _ai_desc_all().get(key)


def describe_book(tid=None, pick=None, force=False):
    """✨ Ask Claude for a short, learner-focused description (genre, what it's about, why it's known, how hard)."""
    if tid is not None:
        key = f"t{tid}"
        info = book_info(tid) or {}
        title, author, blurb = info.get("title", ""), info.get("author") or "", info.get("description", "")
        with db() as c:
            body = c.execute("SELECT body FROM chapters WHERE text_id=? ORDER BY idx LIMIT 3", (tid,)).fetchall()
        sample = "\n".join(r["body"] for r in body)
    else:
        p = json.loads(PICKS_FILE.read_text())[pick]
        f = Path(p["file"]); key = "f" + f.name
        title, author, blurb, chs = p["title"], "", "", []
        try:
            t2, author, chs, _ = parse_epub(f.read_bytes())
            blurb = epub_description(f.read_bytes())
        except Exception:  # noqa: BLE001
            pass
        sample = "\n".join("\n".join(ps) if isinstance(ps, list) else str(ps) for _t, ps in (chs or [])[:3])
    if not force and ai_desc_get(key):
        return ai_desc_get(key)
    st = ai_status()
    if not st["ok"]:
        return {"error": st["why"]}
    sample = re.sub(r"\s+", " ", sample)[:2500]
    prompt = DESC_PROMPT.format(title=title, author=author or "?", blurb=blurb[:800] or "(none)", sample=sample or "(none)")
    cmd = [claude_cli(), "-p", "--model", CFG.get("ai_model", "sonnet"), "--output-format", "json", "--tools", "",
           "--setting-sources", "", "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"]
    env = {**os.environ, "PATH": os.environ.get("PATH", "") + ":/opt/homebrew/bin:/usr/local/bin"}
    wd = DATA / "ai_tmp"; wd.mkdir(exist_ok=True)
    try:
        r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=150, cwd=wd, env=env)
        res = json.loads(r.stdout).get("result", "")
        d = json.loads(re.search(r"\{.*\}", res, re.S).group(0))
    except Exception as ex:  # noqa: BLE001
        return {"error": f"couldn't get a description: {ex}"}
    d = {k: str(d.get(k, "")).strip() for k in ("genre", "about", "known_for", "learner", "level")}
    with _AI_DESC_LOCK:
        allv = _ai_desc_all(); allv[key] = d
        AI_DESC_FILE.write_text(json.dumps(allv, ensure_ascii=False, indent=1))
    return d


def claude_json(prompt, timeout=150):
    """Ask Claude (the local claude command, no tools) and return the JSON object/list in its answer."""
    st = ai_status()
    if not st["ok"]:
        raise RuntimeError(st["why"])
    cmd = [claude_cli(), "-p", "--model", CFG.get("ai_model", "sonnet"), "--output-format", "json", "--tools", "",
           "--setting-sources", "", "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"]
    env = {**os.environ, "PATH": os.environ.get("PATH", "") + ":/opt/homebrew/bin:/usr/local/bin"}
    wd = DATA / "ai_tmp"; wd.mkdir(exist_ok=True)
    r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout, cwd=wd, env=env)
    res = json.loads(r.stdout).get("result", "")
    return json.loads(re.search(r"[\[{].*[\]}]", res, re.S).group(0))


def text_so_far(c, tid, ch, idx, budget=14000, tail=5000):
    """What you've read of a book up to (chapter, sentence): the last `tail` characters in full, plus evenly
    spaced bits of everything before, so the AI only ever sees what you've already read (no spoilers)."""
    chs = [r[0] for r in c.execute("SELECT idx FROM chapters WHERE text_id=? AND idx<=? ORDER BY idx", (tid, ch))]
    sents = []
    for k in chs:
        ss = chapter_sentences(c, tid, k)
        sents += ss[:idx + 1] if k == ch else ss
    recent, n = [], 0
    while sents and n < tail:
        x = sents.pop(); recent.insert(0, x); n += len(x)
    earlier, total = "", sum(len(x) for x in sents)
    if sents:
        step = max(1, total // max(1, budget - tail) )
        acc = 0
        for x in sents:
            acc += len(x)
            if acc >= step:
                earlier += x; acc = 0
    return earlier[-(budget - tail):], "".join(recent)


AI_EXTRA_FILE = DATA / "ai_extra.json"      # recaps and character lists, cached
_AI_EXTRA_LOCK = threading.Lock()


def _ai_extra(key, make):
    with _AI_EXTRA_LOCK:
        allv = json.loads(AI_EXTRA_FILE.read_text()) if AI_EXTRA_FILE.exists() else {}
    if key in allv:
        return allv[key]
    d = make()
    with _AI_EXTRA_LOCK:
        allv = json.loads(AI_EXTRA_FILE.read_text()) if AI_EXTRA_FILE.exists() else {}
        allv[key] = d; AI_EXTRA_FILE.write_text(json.dumps(allv, ensure_ascii=False, indent=1))
    return d



# ---------------------------------------------------------------- word patterns, kanji history, 日本語で説明
# Sources: Wiktionary (CC BY-SA, fetched once per page and cached), Jitendex, your Anki vocabulary, and the
# Japanese–Japanese dictionary built by import_ja_dict.py (Japanese Wiktionary via kaikki.org).
JA_DICT = DATA / "dict_ja.db"
WIKT_CACHE = CACHE / "wikt"


def wikt_raw(title, site="en"):
    """Raw wikitext of a Wiktionary page ('' if missing); cached on disk so it works offline afterwards."""
    WIKT_CACHE.mkdir(parents=True, exist_ok=True)
    f = WIKT_CACHE / f"{site}_{hashlib.sha1(title.encode()).hexdigest()[:16]}.txt"
    if f.exists():
        return f.read_text(encoding="utf-8")
    import urllib.request, urllib.parse, urllib.error
    url = f"https://{site}.wiktionary.org/w/index.php?title={urllib.parse.quote(title)}&action=raw"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "yomu-reader/1.0 (personal Japanese reading app)"})
        txt = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as ex:
        txt = "" if ex.code == 404 else None
    except Exception:      # noqa: BLE001  offline: try again next time
        txt = None
    if txt is None:
        raise RuntimeError("Wiktionary isn't reachable right now")
    f.write_text(txt, encoding="utf-8")
    return txt


def wikt_section(txt, lang, sub=None, limit=3500):
    m = re.search(rf"^=={re.escape(lang)}==\s*$(.*?)(?=^==[^=]|\Z)", txt, re.S | re.M)
    if not m:
        return ""
    body = m.group(1)
    if sub:
        parts = re.findall(rf"^===+\s*{sub}[^=]*===+\s*$(.*?)(?=^===|\Z)", body, re.S | re.M)
        body = "\n".join(parts)
    return body.strip()[:limit]


def jitendex_common(pattern, limit=6, exclude=()):
    """Common (★) Jitendex words matching a LIKE pattern, shortest first."""
    try:
        rows = dict_con().execute("SELECT DISTINCT term, reading FROM term WHERE source_id=1 AND term LIKE ? AND length(term) BETWEEN 2 AND 4 "
                                  "AND gloss LIKE '%@@entrymeta%★%' ORDER BY length(term) LIMIT 60", (pattern,)).fetchall()
    except sqlite3.Error:
        return []
    return [(t, hira(r or "")) for t, r in rows if t not in exclude][:limit]


def known_vocab():
    out = set(manual_words_known())
    out |= {w for w in IX.vocab if IX.vocab_known(w)}
    return out


def ja_define(word, reading=""):
    """日本語の辞書: Japanese Wiktionary entries; follows 「〜の漢字表記」 pointers once."""
    if not JA_DICT.exists():
        return {"entries": [], "missing": True}
    con = sqlite3.connect(f"file:{JA_DICT}?mode=ro", uri=True)
    out = []
    try:
        for w in [word]:
            rows = con.execute("SELECT term, reading, pos, glosses, examples FROM term WHERE term=? LIMIT 8", (w,)).fetchall()
            for t, r, pos, g, ex in rows:
                gl = json.loads(g)
                m = re.match(r"^(.+?)の(漢字表記|別表記|異表記|旧字体|略|古い表記)。?$", gl[0]) if len(gl) == 1 else None
                if m and m.group(1) != word:
                    for t2, r2, pos2, g2, ex2 in con.execute("SELECT term, reading, pos, glosses, examples FROM term WHERE term=? LIMIT 4", (m.group(1),)):
                        out.append({"term": word, "reading": r2 or m.group(1), "pos": pos2, "glosses": json.loads(g2)[:5], "examples": json.loads(ex2)[:1]})
                    continue
                out.append({"term": t, "reading": r, "pos": pos, "glosses": gl[:5], "examples": json.loads(ex)[:1]})
    finally:
        con.close()
    return {"entries": out[:4], "source": "Japanese Wiktionary (CC BY-SA)", "url": f"https://ja.wiktionary.org/wiki/{word}"}


LANG_NOTE = {"en": "Write the explanations in clear, simple English.",
             "ja": "説明はすべて、やさしい日本語（N3レベル、短い文）で書いてください。英語は使わないでください。"}


def word_patterns(word, reading="", lang="en"):
    lang = "ja" if lang == "ja" else "en"
    def make():
        known = known_vocab()
        ks = [c for c in word if is_kanji(c)]
        cands = []
        for i, c in enumerate(ks[:4]):
            pos = "end" if word.endswith(c) and len(word) > 1 else "start" if word.startswith(c) and len(word) > 1 else "any"
            pat = {"end": f"%{c}", "start": f"{c}%", "any": f"%{c}%"}[pos]
            fam = sorted(w for w in known if c in w and w != word and len(w) <= 4
                         and (pos == "any" or (w.endswith(c) if pos == "end" else w.startswith(c))))[:6]
            new = [t for t, _r in jitendex_common(pat, 8, exclude=set(fam) | {word}) if t not in known][:5]
            cands.append(f"{c} ({pos}): familiar (the learner knows these): {', '.join(fam) or 'none'}; new: {', '.join(new) or 'none'}")
        try:
            ety = wikt_section(wikt_raw(word), "Japanese", "Etymology", 1500)
        except RuntimeError:
            ety = ""
        try:
            d = define([word], reading)
            gloss = "; ".join(str(x) for x in (d.get("entries") or [{}])[0].get("senses", [])[:3])
        except Exception:      # noqa: BLE001
            gloss = ""
        prompt = f"""A Japanese learner (around N3, working towards N2/N1) looked up the word 「{word}」{f'（{reading}）' if reading else ''}. Dictionary meaning: {gloss or 'unknown'}.

Explain how the word is built, for the reader's "Word patterns & origins" box. {LANG_NOTE[lang]}

Candidate related words per kanji (pick from these; prefer one FAMILIAR word and one NEW word that share the same building block, so the pattern clicks):
{chr(10).join(cands) or 'none'}

Wiktionary etymology text for the word (the ONLY source you may use for the origin; may be empty):
<<<{ety or ''}>>>

Return ONLY JSON:
{{"parts":[{{"part":"…","reading":"…","meaning":"…","role":"stem|prefix|suffix|kanji"}}],
 "pattern":"1-3 short sentences: what each part contributes, especially a productive prefix/suffix (like ～化 = to make/become …)",
 "examples":[{{"word":"…","reading":"…","meaning":"…","familiar":true}},{{"word":"…","reading":"…","meaning":"…","familiar":false}}],
 "origin":"one or two sentences on where the word comes from, ONLY if the Wiktionary text supports it, else null",
 "origin_uncertain":false}}
Use 1-2 examples. Readings in hiragana. Keep it short."""
        r = claude_json(prompt, timeout=120)
        r["origin_url"] = f"https://en.wiktionary.org/wiki/{word}#Japanese" if ety and r.get("origin") else None
        return r
    return _ai_extra(f"wpat:{lang}:{word}:{reading}", make)


def kanji_history(k, lang="en"):
    lang = "ja" if lang == "ja" else "en"
    def make():
        raw = wikt_raw(k)
        ja = wikt_section(raw, "Japanese", None, 4000)
        kyu = re.search(r"\|kyu=([^|}\s]+)", ja) or re.search(r"\{\{ja-kanji forms\|[^|}]+\|([^|}]+)", ja)
        old = kyu.group(1) if kyu and kyu.group(1) != k else ""
        src = {"k": k, "japanese": ja, "glyph": wikt_section(raw, "Chinese", "Glyph origin", 2000) or wikt_section(raw, "Translingual", "Glyph origin", 2000)}
        if old:
            raw2 = wikt_raw(old)
            src["old_glyph"] = wikt_section(raw2, "Chinese", "Glyph origin", 2500) or wikt_section(raw2, "Translingual", "Glyph origin", 2500)
        known = known_vocab()
        comp = [t for t, _r in jitendex_common(f"%{k}%", 12)]
        comp = sorted(comp, key=lambda w: (w not in known, len(w)))[:6]
        prompt = f"""Explain the history of the kanji 「{k}」 for a Japanese learner. {LANG_NOTE[lang]}
Use ONLY the Wiktionary wikitext below for historical claims (older forms, how the character was formed, sound/meaning components).
If something isn't in the text, leave it out; if the text marks it as uncertain or debated, say so in "uncertain".

Japanese section of 「{k}」:
<<<{src['japanese']}>>>
Glyph origin of 「{k}」:
<<<{src['glyph']}>>>
{f'Glyph origin of its older form 「{old}」:{chr(10)}<<<{src.get("old_glyph", "")}>>>' if old else ''}

Modern compounds to show (pick 2-3, readings in hiragana): {', '.join(comp) or 'none'}

Return ONLY JSON:
{{"old_forms":[{{"form":"…","note":"e.g. kyūjitai, the form used before 1946"}}],
 "formation":"pictogram | ideogram | compound ideogram | phono-semantic compound | simplified form | unknown",
 "components":[{{"part":"…","role":"meaning|sound|shape","note":"…"}}],
 "story":"2-3 short sentences tying it together",
 "uncertain":"what is debated or unclear, or null",
 "compounds":[{{"word":"…","reading":"…","meaning":"…"}}]}}"""
        r = claude_json(prompt, timeout=120)
        r["sources"] = [f"https://en.wiktionary.org/wiki/{k}"] + ([f"https://en.wiktionary.org/wiki/{old}"] if old else [])
        return r
    return _ai_extra(f"khist:{lang}:{k}", make)

def book_recap(tid, ch, idx):
    """📜 "Previously on…": a short, spoiler-free reminder of where you are, from what you've read only."""
    def make():
        with db() as c:
            t = c.execute("SELECT title FROM texts WHERE id=?", (tid,)).fetchone()
            earlier, recent = text_so_far(c, tid, ch, idx)
        prompt = f"""A Japanese learner (around JLPT N2) is coming back to the novel 「{t['title']}」 after a break.
Below is ONLY what they have already read: some earlier bits, then the most recent pages up to where they stopped.
Write a spoiler-free "previously on" in simple English, using ONLY this text (never anything that happens later,
even if you know the book). Reply with JSON only:
{{"recap": ["3 to 5 short bullet sentences: the situation so far, ending with exactly where they stopped"],
  "who": [{{"name": "name as written in the text", "reading": "its reading in kana", "note": "who they are, a few words"}}]}}
"who": the 3-6 people who matter right now.

EARLIER BITS:
{earlier}

MOST RECENT PAGES (they stopped at the end of this):
{recent}"""
        return claude_json(prompt)
    return _ai_extra(f"recap:{tid}:{ch}:{idx // 40}", make)


def book_characters(tid, ch, idx):
    """👥 The characters so far, with readings and a line each (only from what you've read)."""
    def make():
        with db() as c:
            t = c.execute("SELECT title FROM texts WHERE id=?", (tid,)).fetchone()
            earlier, recent = text_so_far(c, tid, ch, idx, budget=20000, tail=6000)
        prompt = f"""From the Japanese text below (the part of 「{t['title']}」 a learner has read so far), list the characters
that appear. Use ONLY this text, never anything later in the story. Reply with JSON only, most important first, at most 25:
[{{"name": "as written", "reading": "kana reading", "note": "one short line in simple English: who they are / relation"}}]

TEXT:
{earlier}
{recent}"""
        return claude_json(prompt)
    return _ai_extra(f"chars:{tid}:{ch}", make)


def book_key_words(tid, ch=0, limit=30):
    """🔑 The words you don't know yet that come up most in the rest of this book (learn these few first)."""
    manual, confirms = manual_words(), confirms_map()
    cnt, form = Counter(), {}
    with db() as c:
        bodies = [r[0] for r in c.execute("SELECT body FROM chapters WHERE text_id=? AND idx>=? ORDER BY idx", (tid, ch))]
        names = {r[0] for r in c.execute("SELECT surface FROM names WHERE is_name=1 AND text_id IN (0, ?)", (tid,))}
    text = "".join(bodies)
    step = max(1, len(text) // 120000)
    for k, (_p, x) in enumerate(s for b in bodies for s in split_sentences(b or "")):
        if step > 1 and k % step:
            continue
        with TOK_LOCK:
            ms = [(m.surface(), m.normalized_form(), m.dictionary_form(), m.reading_form(), m.part_of_speech()) for m in TOK.tokenize(x, SplitMode.B)]
        for surf, norm, dform, rd, pos in ms:
            if pos[0] not in CONTENT_POS or pos[1] == "固有名詞" or not (has_kanji(surf) or kana_word(surf, pos[0])) or surf in names \
                    or all(ch_ in NUMERALS for ch_ in surf) or is_counter(surf):
                continue
            if word_state(norm, surf, manual, confirms).get("known"):
                continue
            cnt[norm] += 1; form.setdefault(norm, (dform, rd))
    out = []
    for w, n in cnt.most_common(limit * 2):
        if n < 3:
            break
        try:
            d = define([w, form[w][0]], hira(form[w][1]))
        except Exception:  # noqa: BLE001
            d = None
        e = ((d or {}).get("entries") or [None])[0]
        sense = "; ".join(str(x) for x in (e or {}).get("senses", [])[:2])[:90] if isinstance(e, dict) else ""
        if not sense:
            continue                  # not in the dictionary: almost always a name
        out.append({"word": w, "reading": hira(e.get("reading") if isinstance(e, dict) and e.get("reading") else form[w][1]),
                    "times": n * step, "meaning": sense, "lv": jlpt_of(w, form[w][0]), "shown": form[w][0]})
        if len(out) >= limit:
            break
    return out


def media_clip(src, t0, t1, image=False):
    """(mp3 bytes, jpg bytes | None) cut from an audio/video file."""
    t0, t1 = max(0.0, float(t0) - 0.15), float(t1) + 0.25
    a = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{t0:.2f}", "-to", f"{t1:.2f}", "-i", str(src),
                        "-vn", "-ac", "1", "-b:a", "96k", "-f", "mp3", "-"], capture_output=True, timeout=60).stdout
    jpg = None
    if image:
        jpg = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{(t0 + t1) / 2:.2f}", "-i", str(src), "-frames:v", "1",
                              "-vf", "scale=640:-2", "-f", "image2", "-c:v", "mjpeg", "-"], capture_output=True, timeout=60).stdout or None
    return a, jpg


PICKS_FILE = DATA / "picks.json"
_PICK_DESC = {}


def picks():
    """⭐ Claude's picks (DATA/picks.json): each with whether it's already in your library."""
    try:
        items = json.loads(PICKS_FILE.read_text())
    except Exception:  # noqa: BLE001
        return []
    with db() as c:
        rows = c.execute("SELECT t.id, t.title, t.source, t.status, b.path FROM texts t LEFT JOIN book_files b ON b.text_id=t.id "
                         "WHERE t.removed IS NULL").fetchall()
        synced = {r[0] for r in c.execute("SELECT DISTINCT text_id FROM book_audio")}
    out = []
    for n, p in enumerate(items):
        f = Path(p["file"]) if p.get("file") else None
        hit = None
        for r in rows:
            if (f and ((r["path"] and Path(r["path"]).name == f.name) or f.name in (r["source"] or ""))) or \
                    (p.get("in_library_title") and p["in_library_title"] in r["title"]):
                hit = r; break
        if f and f.is_file() and f not in _PICK_DESC:
            _PICK_DESC[f] = epub_description(f.read_bytes())
        out.append({"n": n, "group": p.get("group", ""), "title": p["title"], "level": p.get("level"), "why": p.get("why", ""),
                    "tid": hit["id"] if hit else None, "status": hit["status"] if hit else None,
                    "available": bool(hit) or bool(f and f.is_file()), "sync": bool(hit and hit["id"] in synced),
                    "audio_found": bool(audio_for(p["title"])) and not (hit and hit["id"] in synced),
                    "description": _PICK_DESC.get(f, "") if f else "",
                    "ai": ai_desc_get(f"t{hit['id']}") if hit else (ai_desc_get("f" + f.name) if f else None)})
    return out


def pick_cover(n):
    try:
        p = json.loads(PICKS_FILE.read_text())[n]
    except Exception:  # noqa: BLE001
        return None
    f = Path(p.get("file") or "")
    if not f.is_file():
        return None
    COVERS.mkdir(parents=True, exist_ok=True)
    key = "pick_" + hashlib.md5(str(f).encode()).hexdigest()[:12]
    for g in COVERS.glob(key + ".*"):
        return g
    got = epub_cover(f.read_bytes())
    return _save_cover(key, *got) if got else None


def add_pick(n):
    p = json.loads(PICKS_FILE.read_text())[n]
    f = Path(p["file"])
    r = _import_book_file(f)
    with db() as c:
        c.execute("INSERT OR REPLACE INTO book_files(text_id, path) VALUES(?,?)", (r["id"], str(f)))
    return r


def _save_cover(tid, img, ext):
    COVERS.mkdir(parents=True, exist_ok=True)
    f = COVERS / f"{tid}{ext}"
    f.write_bytes(img)
    try:    # keep them small: 480 px tall is plenty for the library
        subprocess.run(["sips", "-Z", "560", str(f)], capture_output=True, timeout=20)
    except Exception:  # noqa: BLE001
        pass
    return f


def cover_file(tid):
    """The cover image for a book/manga (found once, then cached in DATA/covers)."""
    COVERS.mkdir(parents=True, exist_ok=True)
    for f in COVERS.glob(f"{tid}.*"):
        return None if f.suffix == ".none" else f
    with db() as c:
        t = c.execute("SELECT kind, source FROM texts WHERE id=?", (tid,)).fetchone()
        if not t:
            return None
        if t["kind"] == "manga":
            r = c.execute("SELECT img FROM manga_pages WHERE text_id=? ORDER BY vol, page LIMIT 1", (tid,)).fetchone()
            if r and Path(r["img"]).is_file():
                return _save_cover(tid, Path(r["img"]).read_bytes(), Path(r["img"]).suffix.lower())
        if t["kind"] == "book":
            f = book_epub(c, tid)
            got = epub_cover(f.read_bytes()) if f else None
            if got:
                return _save_cover(tid, *got)
    (COVERS / f"{tid}.none").touch()
    return None


_AUDIO_IX = {"t": 0, "ix": {}}
# parts of ONE audiobook (前編 / 後編, CD 2…) are dropped; 上 / 中 / 下 are separate books and become 1 / 2 / 3
_PART_RE = re.compile(r"[（(【\[]?(前編|後編|part\s*\d+|disc\s*\d+|cd\s*\d+)[）)】\]]?$", re.I)
_UMD_RE = re.compile(r"[\s　]*[（(【\[‐\-]?([上中下])巻?[）)】\]‐\-]?$")


def _akey(name, novol=False):
    """A title reduced for matching a book with its audiobook: 幼女戦記 2 Plus Ultra （前編）.mp3 -> 幼女戦記2plusultra.
    novol: leave out the [N巻] number of a file whose title has none (青春ブタ野郎は…の夢を見ない = vol 3 of a series
    whose books carry no number). audio_index files a book under both keys."""
    import unicodedata
    n = unicodedata.normalize("NFKC", Path(name).stem if Path(name).suffix.lower() in AUDIO_EXT | {".epub", ".azw3", ".mobi", ".txt"} else name)
    vol = re.match(r"^\[(\d*)[^\]]*巻[^\]]*\]\s*", n)      # [3巻] / [1巻・前編] / [上巻]
    n = n[vol.end():] if vol else n
    n = re.sub(r"\s*\[?B0[0-9A-Z]{8}\]?", "", n)              # Audible ASIN: [B01N76H9W0]
    n = re.sub(r"^第\d+弾\s*|^新装版\s*|[<＜][^>＞]*[>＞]|『[^』]*』シリーズ", "", n).strip()
    n = re.sub(r"[（(]([上中下])[）)]\s*$", r" \1", n)               # 海辺のカフカ（上） -> 海辺のカフカ 上 (-> 1)
    n = re.sub(r"[\s~〜～\-]*(完全版)?\s*(オーディオブック|audio\s*book)\s*$", "", n, flags=re.I)   # 「…１～完全版オーディオブック」 folder
    n = re.sub(r"\s*[\(（][^)）]*(文庫|コミックス|ノベルス|BOX|Kindle|版)[^)）]*[\)）]", "", n)
    n = re.split(r"\s+-\s+", n)[0] if " - " in n and not re.search(r"\d", n.split(" - ")[0][-3:]) else n
    n = _PART_RE.sub("", n.strip())
    n = _UMD_RE.sub(lambda m: " " + str("上中下".index(m.group(1)) + 1), n.strip())
    kan = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
    m = re.search(r"[\s　]([一二三四五六七八九十])$", n)
    if m:
        n = n[:m.start()] + str(kan[m.group(1)])
    rom = re.search(r"(?<=[^\x00-\x7f])(XII|XI|X|IX|VIII|VII|VI|V|IV|III|II)$", n)   # バッテリーVI (角川文庫) = volume 6
    if rom:
        n = n[:rom.start()] + str(["II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII"].index(rom.group(1)) + 2)
    if vol and vol.group(1) and not novol and not re.search(r"\d", n):     # only when the title has no number of its own
        n += str(int(vol.group(1)))                      # [01巻] -> 1, like the book's title
    return re.sub(r"[\s　・:：!！?？『』「」()（）\[\]【】〜~,，、。.\-‐‑–—―─]+", "", n).lower()


def _mtime(p):
    try:
        return p.stat().st_mtime
    except OSError:
        return time.time()


def _on_disk(p):
    """False for a file that's only partly there: a torrent that skipped it (or is still on it) leaves it sparse, under
    its real name, with holes where the missing pieces go. Whisper on that would make a broken read-along."""
    try:
        st = os.stat(p)
    except OSError:
        return False
    return st.st_size < 1_000_000 or st.st_blocks * 512 >= st.st_size * 0.98


def audio_index():
    """{title key: [audio files…]} for the audiobook folders (rescanned every 10 minutes)."""
    if time.time() - _AUDIO_IX["t"] < 600:
        return _AUDIO_IX["ix"]
    ix, folders = {}, {}
    nat = lambda p: [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", unicodedata.normalize("NFKC", Path(p).name))]
    for d in CFG.get("audio_dirs") or []:
        root = Path(os.path.expanduser(d))
        if not root.is_dir():
            continue
        for dp, _dn, fn in os.walk(root):
            _dn[:] = [x for x in _dn if not x.startswith((".", "$"))]          # $RECYCLE.BIN, .Trash…
            # a file written in the last 15 min is probably still downloading: wait for the next scan
            auds = [f for f in fn if Path(f).suffix.lower() in AUDIO_EXT and not f.startswith(".")
                    and time.time() - _mtime(Path(dp) / f) > 900 and _on_disk(Path(dp) / f)]
            for f in auds:
                for k in {_akey(f), _akey(f, novol=True)}:
                    ix.setdefault(k, []).append(str(Path(dp) / f))
            if len(auds) >= 3:
                # one audiobook split into chapter files (第1章….m4a, あとがき.m4a): the FOLDER name is the title; the
                # order comes from its .m3u/.m3u8 playlist when there is one, else natural sort with あとがき last
                order = []
                for pl in sorted(f for f in fn if f.lower().endswith((".m3u", ".m3u8"))):
                    try:
                        lines = Path(dp, pl).read_text(encoding="utf-8-sig", errors="replace").splitlines()
                    except OSError:
                        continue
                    order = [ln.strip() for ln in lines if ln.strip() and not ln.startswith("#") and ln.strip() in auds]
                    if order:
                        break
                rest = sorted((f for f in auds if f not in order), key=lambda f: (1 if "あとがき" in f else 0, nat(f)))
                folders[_akey(Path(dp).name)] = [str(Path(dp) / f) for f in order + rest]
    for v in ix.values():
        v.sort(key=lambda p: (0 if "前編" in p else 2 if "後編" in p else 1, p))
    for k, v in folders.items():
        ix.setdefault(k, v)
    _AUDIO_IX.update(t=time.time(), ix=ix)
    return ix


_COMING = {"mt": None, "tids": {}}


def audio_coming():
    """<data>/audio_coming.json {"tids": {text id: where from}}: books whose audiobook is downloading (🎧 soon)."""
    f = DATA / "audio_coming.json"
    try:
        mt = f.stat().st_mtime
    except OSError:
        return {}
    if _COMING["mt"] != mt:
        try:
            _COMING["tids"] = json.loads(f.read_text(encoding="utf-8")).get("tids", {})
        except (OSError, ValueError):
            return _COMING["tids"]
        _COMING["mt"] = mt
    return _COMING["tids"]


def audio_for(title):
    """Audiobook files that look like this book (same title, same volume number)."""
    k = _akey(title)
    if len(k) < 2:
        return []
    ix = audio_index()
    if k in ix:
        return ix[k]
    nums = re.findall(r"\d+", k)
    for ak, files in ix.items():
        an = re.findall(r"\d+", ak)
        if len(ak) >= 3 and (ak.startswith(k) or k.startswith(ak)) and (an == nums or (not nums and an == ["1"])):   # volume 1 often has no number
            return files
    return []


# ---------------------------------------------------------------- "you know X%": kanji words you can read, per book
def known_sig():
    """Changes whenever what counts as known changes (kanji studied, words marked, weekly checks)."""
    with db() as c:
        marked = c.execute("SELECT COUNT(*), COALESCE(MAX(ts),0) FROM words WHERE word NOT LIKE 'pt:%'").fetchone()
        conf = c.execute("SELECT COUNT(*) FROM confirms").fetchone()[0]
    return f"{sum(v == 'studied' for v in IX.kanji.values())}-{marked[0]}-{int(marked[1])}-{conf}"


def book_known_pct(c, tid, manual, confirms, budget=40000):
    """Share of the kanji words in a book that you know, by the reader's own rules (studied kanji, words you
    marked, weekly checks). Kana-only words aren't counted either way. Sampled evenly across the book."""
    sents = [x for (b,) in c.execute("SELECT body FROM chapters WHERE text_id=? ORDER BY idx", (tid,))
             for _p, x in split_sentences(b or "")]
    if not sents:
        return None, 0
    total = sum(len(x) for x in sents)
    step = max(1, round(total / budget))
    known = n = 0
    for x in sents[::step]:
        with TOK_LOCK:
            ms = [(m.surface(), m.normalized_form(), m.part_of_speech()) for m in TOK.tokenize(x, SplitMode.B)]
        for surf, norm, pos in ms:
            if pos[0] not in CONTENT_POS or pos[1] == "固有名詞" or not (has_kanji(surf) or kana_word(surf, pos[0])) \
                    or all(ch in NUMERALS for ch in surf) or is_counter(surf):
                continue
            n += 1
            known += bool(word_state(norm, surf, manual, confirms).get("known"))
    return (round(known * 100 / n) if n >= 50 else None), n


_BATT = {"t": 0, "on": False}


def on_battery():
    """True while a Mac runs on battery (checked at most once a minute); False elsewhere or when unknown."""
    if time.time() - _BATT["t"] > 60:
        _BATT["t"] = time.time()
        try:
            out = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True, timeout=5).stdout
            _BATT["on"] = "Battery Power" in out
        except Exception:      # noqa: BLE001
            _BATT["on"] = False
    return _BATT["on"]


def wait_for_power():
    """The library-wide scans hold off while on battery (they can take an hour of CPU) and carry on when plugged in."""
    while on_battery():
        time.sleep(60)


def known_pct_loop():
    """Works the score out for every book and manga in the background; again when what you know changes."""
    time.sleep(30)
    while True:
        try:
            sig = known_sig()
            with db() as c:
                todo = [r[0] for r in c.execute(
                    "SELECT t.id FROM texts t LEFT JOIN known_pct k ON k.text_id=t.id WHERE t.removed IS NULL "
                    "AND t.kind IN ('book','manga') AND COALESCE(t.lang,'ja')='ja' AND (k.sig IS NULL OR k.sig != ?) ORDER BY t.updated DESC", (sig,))]
            if todo:
                manual, confirms = manual_words(), confirms_map()
                for tid in todo:
                    wait_for_power()
                    with db() as c:
                        pct, n = book_known_pct(c, tid, manual, confirms)
                        c.execute("INSERT OR REPLACE INTO known_pct(text_id, pct, n, ts, sig) VALUES(?,?,?,?,?)",
                                  (tid, pct, n, time.time(), sig))
                    time.sleep(0.02)
        except Exception as ex:      # noqa: BLE001
            print("known % loop:", ex)
        time.sleep(300)


# ---------------------------------------------------------------- 📈 grammar you actually meet
# Extra points (not in your deck) come from Hanabira's free JLPT lists (CC BY 4.0, hanabira.org): only the N1/N2
# points your deck doesn't have. They're shown in the reader marked "not in deck" and never written to Anki.
EXTRA_DIR = Path(os.path.expanduser(_user_cfg.get("grammar_extra_dir") or str(DATA.parent / "jlpt_sources" / "hanabira_json")))
EXTRA = {}          # point -> {formation, explain, examples, src}


def _gcore(s):
    s = unicodedata.normalize("NFKC", s)
    return re.sub(r"\(.*?\)|（.*?）|[A-Za-z~〜～・、。/\s\-…+]", "", s)


def merge_extra_grammar(points):
    if not EXTRA_DIR.is_dir():
        return
    try:
        deck = {_gcore(k.split(" · ")[0]) for k in points if not points[k].get("extra")}
        deck = {d for d in deck if len(d) >= 2}
        added = {}
        for lv in ("N1", "N2"):
            f = EXTRA_DIR / f"grammar_{lv}.json"
            if not f.exists():
                continue
            for it in json.loads(f.read_text(encoding="utf-8")):
                title = it.get("title") or ""
                core = _gcore(title)
                if not core or any(core in d or d in core for d in deck):
                    continue                                   # your deck already has it
                t = re.sub(r"[\(（][^)）]*[)）]", " ", title)
                t = re.sub(r"[A-Za-z]+|[+。、！？!?]", " ", t)
                parts = [x for x in re.split(r"[\s〜～~・…]+", t) if re.search(r"[ぁ-んァ-ヶ一-龯]", x)]
                sig = [[grammar_key(tok) for tok in tokenize(x, SplitMode.A) if tok[4] != "補助記号"] for x in parts]
                sig = [x for x in sig if x]
                if not sig or core in ("それが",):          # それが "however" can't be told from それが "that one"
                    continue
                flat = [k for x in sig for k in x if k not in ("た/助動詞", "だ/助動詞")]
                if len(flat) == 1 and flat[0].split("/")[1] in ("動詞", "名詞", "形容詞"):
                    continue                                   # 抜く alone is just the verb
                exs = [e for e in it.get("examples", []) if e.get("jp")]
                hits = sum(bool(find_parts([grammar_key(tk) for tk in tokenize(e["jp"], SplitMode.A)], sig)) for e in exs)
                if not exs or hits * 2 < len(exs):
                    continue                                   # the pattern doesn't find its own examples: skip it
                name = "〜".join(parts)
                if name in points and not points[name].get("extra"):
                    continue
                added[name] = {"level": lv, "meaning": (it.get("short_explanation") or "").strip(), "notes": [], "reviewed": 0,
                               "sigs": [sig], "shared": [], "extra": "hanabira"}
                EXTRA[name] = {"formation": it.get("formation") or "", "explain": it.get("long_explanation") or "",
                               "examples": [{"jp": e["jp"], "en": e.get("en", "")} for e in exs[:3]], "title": title}
        points.update(added)
        print(f"extra grammar: {len(added)} points not in your deck (Hanabira N1/N2)")
    except Exception as ex:      # noqa: BLE001
        print("extra grammar:", ex)


# ---------------------------------------------------------------- 📌 patterns (not in your deck, not JLPT-listed)
# Chains like 〜てはいるが that books use all the time but no grammar list names. Mined from your library (Claude picks
# the real ones and writes the card) or saved from Ask AI. Shown with a muted "pattern" tag; never sent to Anki, never
# counted in the N1/N2 stats or the library scan. Each one matches by the exact tokens it has in real sentences.
PATTERNS = {}       # point -> {meaning, formation, explain, contrast, examples, source}


def _sig_from_marks(sent, marks):
    """Token keys of each marked piece of a real sentence: 呼んではいるが + ではいるが -> [[て/助詞, は/助詞, 居る/動詞, が/助詞]]."""
    toks = [t for t in tokenize(sent, SplitMode.A) if t[4] != "補助記号"]
    sig, pos = [], 0
    for mk in marks:
        i = sent.find(mk, pos)
        if i < 0 or not mk:
            return None
        j = i + len(mk)
        part = [grammar_key(t) for t in toks if t[5] >= i and t[6] <= j]
        if not part:
            return None
        sig.append(part); pos = j
    return sig


def _pattern_ok(sig, examples):
    """How many example sentences the token pattern finds."""
    return sum(bool(find_parts([grammar_key(t) for t in tokenize(x["jp"], SplitMode.A) if t[4] != "補助記号"], sig)) for x in examples)


def merge_patterns(points):
    try:
        with db() as c:
            rows = c.execute("SELECT point, meaning, formation, explain, contrast, examples, sig, source FROM grammar_patterns").fetchall()
    except Exception as ex:      # noqa: BLE001
        print("patterns:", ex); return
    PATTERNS.clear()
    for r in rows:
        if r["point"] in points and points[r["point"]].get("extra") != "pattern":
            continue                         # your deck has a point with that name now: the deck wins
        sigs = json.loads(r["sig"] or "[]")
        if not sigs:
            continue
        points[r["point"]] = {"level": "", "meaning": r["meaning"] or "", "notes": [], "reviewed": 0, "sigs": sigs, "shared": [], "extra": "pattern"}
        PATTERNS[r["point"]] = {"meaning": r["meaning"], "formation": r["formation"], "explain": r["explain"], "contrast": r["contrast"],
                                "examples": json.loads(r["examples"] or "[]"), "source": r["source"]}


def pattern_store(it, source):
    """it: {point, meaning, formation, explain, contrast, examples:[{jp, en, marks:[…]}]} -> saved point name, or raises."""
    exs = [x for x in it.get("examples") or [] if x.get("jp")]
    sigs = []
    for x in exs:
        marks = x.get("marks") or ([x["mark"]] if x.get("mark") else [])
        sg = _sig_from_marks(x["jp"], marks) if marks else None
        if sg and sg not in sigs:
            sigs.append(sg)
    # every variant comes from a real sentence (呼んでは and 知っては tokenize differently): keep each one that finds its example
    sigs = [sg for sg in sigs if _pattern_ok(sg, exs) >= 1]
    if not sigs:
        raise ValueError("couldn't find the pattern's words in its example sentences")
    flat = [k for sg in sigs[0] for k in sg]
    if len(flat) < 2:
        raise ValueError("too short to be a pattern (one word only)")
    name = (it.get("point") or "").strip()
    if not name:
        raise ValueError("no name")
    for x in exs:
        x.pop("mark", None)
    with db() as c:
        c.execute("INSERT OR REPLACE INTO grammar_patterns(point, meaning, formation, explain, contrast, examples, sig, source, created) "
                  "VALUES(?,?,?,?,?,?,?,?,?)", (name, it.get("meaning", ""), it.get("formation", ""), it.get("explain", ""),
                                                it.get("contrast", ""), json.dumps(exs, ensure_ascii=False), json.dumps(sigs, ensure_ascii=False),
                                                source, time.time()))
    merge_patterns(IX.points)
    _GSEARCH["key"] = None
    return name


def pattern_list():
    with db() as c:
        rows = c.execute("SELECT point, meaning, source, created FROM grammar_patterns ORDER BY created DESC").fetchall()
    return [dict(r) for r in rows]


def pattern_delete(point):
    with db() as c:
        c.execute("DELETE FROM grammar_patterns WHERE point=?", (point,))
    if (IX.points.get(point) or {}).get("extra") == "pattern":
        IX.points.pop(point, None)
    PATTERNS.pop(point, None)
    _GSEARCH["key"] = None


_PAT_PROMPT = """You write short grammar study cards for an N3 Japanese learner (native Spanish, fluent English) who reads light novels.
{task}
Each card is JSON: {{"point": the pattern with 〜 where words go (e.g. "〜てはいるが"), "meaning": a few English words,
"formation": e.g. "V-te + は + いる + が", "explain": 2-4 plain English sentences on what it adds and the nuance,
"contrast": one line comparing it with the closest pattern a learner already knows, "examples": [{{"jp": sentence, "en": translation,
"marks": [the exact substring(s) of jp that are the pattern itself, without the verb/noun it attaches to, e.g. "ではいるが"]}}]}}
Rules: "marks" must be copied character for character from "jp"; two pieces only for split patterns (〜ば〜ほど).
Only patterns worth knowing for reading (N4-N1 feel), not plain particles, not set words, not patterns already in the learner's list."""


def pattern_save_from_ai(b):
    """📌 Save as pattern (Ask AI): Claude names the pattern being discussed in this sentence and writes its card."""
    with db() as c:
        ss = chapter_sentences(c, int(b["text_id"]), int(b.get("chapter") or 0))
    sent = b.get("text") or (ss[int(b["idx"])] if 0 <= int(b.get("idx", -1)) < len(ss) else "")
    if not sent:
        raise ValueError("no sentence")
    convo = "\n".join(f"{m.get('role')}: {m.get('text', '')[:1500]}" for m in (b.get("history") or [])[-6:])
    have = [m["point"] for m in match_grammar(sent, include_low=True)]
    task = (f"Sentence: {sent}\nThe learner's conversation about it:\n{convo or '(none)'}\n"
            f"Points from their deck already found in it: {', '.join(have) or 'none'}\n"
            "Write ONE card for the grammar pattern the conversation is about (or the most useful one in the sentence that their deck "
            "doesn't cover). The first example must be the sentence above, exactly; add two more natural examples. "
            'Answer with only the JSON object. If there is no such pattern, answer {"none": "why"}.')
    it = claude_json(_PAT_PROMPT.format(task=task), timeout=180)
    if it.get("none"):
        raise ValueError(it["none"])
    name = pattern_store(it, "saved")
    m = [x for x in match_grammar(sent) if x["point"] == name]
    return {"point": name, "meaning": it.get("meaning", ""), "found_here": bool(m)}


# function words a pattern is made of (beyond particles and auxiliaries)
_PAT_FUNC = set("居る 有る 仕舞う 置く 来る 行く 見る 為る 成る 事 物 訳 所 筈 為 様 儘 積もり 方 気 上 中 際 限り 以上 癖 許り 程 所為 お陰 内 振り "
                "上げる 呉れる 貰う 遣る 過ぎる 出す 始める 続ける 得る 兼ねる 言う 思う 見える みたい らしい そう 筈 ばかり くらい だけ".split())
MINE = {"state": "idle"}


def _func_tok(t):
    return t[4] in ("助詞", "助動詞", "接尾辞") or t[2] in _PAT_FUNC or t[3] in _PAT_FUNC


def pattern_mine(max_sent=24000, top=160):
    """Scan the library for frequent chains of function words that no grammar point covers, then let Claude pick the real
    patterns and write their cards. Runs in the background; MINE says how far it got."""
    MINE.update(state="sampling", t0=time.time(), added=[], errors=[])
    with db() as c:
        books = [r[0] for r in c.execute(
            "SELECT t.id FROM texts t WHERE t.removed IS NULL AND COALESCE(t.lang,'ja')='ja' AND t.kind='book' "
            "ORDER BY COALESCE((SELECT MAX(ts) FROM positions p WHERE p.text_id=t.id), 0) DESC, t.updated DESC")]
    per = max(40, max_sent // max(1, len(books)))
    cnt, docs, surf, exs = Counter(), defaultdict(set), defaultdict(Counter), defaultdict(list)
    n = 0
    for tid in books:
        if n >= max_sent:
            break
        with db() as c:
            sents = [x for _ch, b in c.execute("SELECT idx, body FROM chapters WHERE text_id=? ORDER BY idx", (tid,))
                     for _p, x in split_sentences(b or "") if 8 <= len(x) <= 80]
        step = max(1, len(sents) // per)
        for x in sents[::step][:per]:
            n += 1
            toks = [t for t in tokenize(x, SplitMode.A) if t[4] != "補助記号"]
            covered = [tuple(sp) for m in match_grammar(x, include_low=True) for sp in m["spans"]]
            seen_here = set()
            for i in range(len(toks)):
                for L in range(2, 6):
                    w = toks[i:i + L]
                    if len(w) < L or not all(_func_tok(t) for t in w):
                        break
                    if not any(t[4] in ("助詞", "助動詞") for t in w) or sum(len(t[0]) for t in w) < 3:
                        continue
                    b0, e0 = w[0][5], w[-1][6]
                    if any(a <= b0 and e0 <= b for a, b in covered):
                        continue
                    k = tuple(grammar_key(t) for t in w)
                    if k in seen_here:
                        continue
                    seen_here.add(k)
                    cnt[k] += 1; docs[k].add(tid); surf[k]["".join(t[0] for t in w)] += 1
                    if len(exs[k]) < 3 and (not exs[k] or exs[k][-1][0] != tid):
                        exs[k].append((tid, x))
            if n % 500 == 0:
                MINE.update(state=f"sampling {n} sentences")
        time.sleep(0.01)
    # rank: in many books, then often; drop chains contained in a better-ranked one with about the same count
    cands = sorted((k for k in cnt if len(docs[k]) >= 4), key=lambda k: (-len(docs[k]), -cnt[k]))
    pick = []
    for k in cands:
        if any(len(k) < len(q) and cnt[q] >= cnt[k] * 0.8 and any(q[i:i + len(k)] == k for i in range(len(q) - len(k) + 1)) for q in pick):
            continue
        pick.append(k)
        if len(pick) >= top:
            break
    MINE.update(state=f"asking Claude about {len(pick)} candidates", sampled=n, candidates=len(pick))
    deck = sorted({p.split(" · ")[0] for p, e in IX.points.items() if not e.get("extra")} | set(PATTERNS))
    for bi in range(0, len(pick), 40):
        batch = pick[bi:bi + 40]
        lines = []
        for j, k in enumerate(batch):
            lines.append(f"{j + 1}. 「{surf[k].most_common(1)[0][0]}」 in {len(docs[k])} books, {cnt[k]}× · e.g. " +
                         " / ".join(x for _t, x in exs[k][:3]))
        task = ("Below are word chains that are frequent in the learner's books but not covered by their grammar list. Most are just "
                "particles next to each other; pick only the ones that are a real, useful pattern (at most 10), and write a card for each. "
                "Use the given example sentences (copied exactly) as the examples; give all of them, with marks.\n"
                "Learner's list (do not repeat these): " + "、".join(deck) + "\n\nCandidates:\n" + "\n".join(lines) +
                "\nAnswer with only a JSON list of cards (empty list if none).")
        try:
            cards = claude_json(_PAT_PROMPT.format(task=task), timeout=420)
        except Exception as ex:      # noqa: BLE001
            MINE["errors"].append(str(ex)); continue
        for it in cards if isinstance(cards, list) else []:
            try:
                MINE["added"].append(pattern_store(it, "mined"))
            except Exception as ex:      # noqa: BLE001
                MINE["errors"].append(f"{it.get('point')}: {ex}")
        MINE.update(state=f"asked Claude {min(bi + 40, len(pick))}/{len(pick)}")
    MINE.update(state="done", secs=round(time.time() - MINE["t0"]))
    return MINE


_GSIG = {}


def grammar_lib_sig():
    try:
        ov = hashlib.sha1(OVERRIDES_FILE.read_bytes()).hexdigest()[:8]
    except OSError:
        ov = "-"
    # what the matcher actually uses (each point's patterns + level), not when the Anki index was rebuilt: a rebuild
    # with nothing changed used to re-scan the whole library (an hour+ of CPU, several times a day)
    if _GSIG.get("built") != (IX.built, id(IX.points)):
        _GSIG["built"] = (IX.built, id(IX.points))
        # 📌 patterns are left out: saving one mustn't re-scan the whole library (they aren't counted there anyway)
        real = [(p, e["sigs"], e["level"]) for p, e in IX.points.items() if e.get("extra") != "pattern"]
        _GSIG["n"] = len(real)
        _GSIG["pts"] = hashlib.sha1(json.dumps(sorted(real), ensure_ascii=False, default=str).encode()).hexdigest()[:10]
    pts = _GSIG["pts"]
    return f"{_GSIG['n']}:{pts}:{GRAMMAR_MATCHER}:{ov}"


def _grammar_sig_migrate():
    """One-time: rows scanned under the old time-based signature for this same index keep counting."""
    try:
        ov = hashlib.sha1(OVERRIDES_FILE.read_bytes()).hexdigest()[:8]
    except OSError:
        ov = "-"
    old, new = f"{len(IX.points)}:{IX.built}:{GRAMMAR_MATCHER}:{ov}", grammar_lib_sig()
    with db() as c:
        c.execute("UPDATE grammar_lib_done SET sig=? WHERE sig=?", (new, old))
        c.execute("UPDATE settings SET value=? WHERE key='grammar_lib_ex_sig' AND value=?", (new, old))


def grammar_lib_loop():
    """Counts every grammar point across the library (up to 240 sentences per book, spread evenly), in the background."""
    time.sleep(90)
    try:
        _grammar_sig_migrate()
    except Exception as ex:      # noqa: BLE001
        print("grammar sig migrate:", ex)
    while True:
        try:
            sig = grammar_lib_sig()
            with db() as c:
                old = c.execute("SELECT value FROM settings WHERE key='grammar_lib_ex_sig'").fetchone()
                if not old or old[0] != sig:       # the example sentences came from another matcher: find them again
                    c.execute("DELETE FROM grammar_lib_ex")
                    c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('grammar_lib_ex_sig', ?)", (sig,))
                todo = [r[0] for r in c.execute(
                    "SELECT t.id FROM texts t LEFT JOIN grammar_lib_done d ON d.text_id=t.id WHERE t.removed IS NULL AND COALESCE(t.lang,'ja')='ja' "
                    "AND t.kind IN ('book','manga') AND (d.sig IS NULL OR d.sig != ?) ORDER BY t.updated DESC", (sig,))]
                ex_n = Counter(r[0] for r in c.execute("SELECT point FROM grammar_lib_ex"))
            for tid in todo:
                if not IX.points:
                    break
                wait_for_power()
                with db() as c:
                    sents = [(ch, i, x) for ch, b in c.execute("SELECT idx, body FROM chapters WHERE text_id=? ORDER BY idx", (tid,))
                             for i, (_p, x) in enumerate(split_sentences(b or ""))]
                sents = [s for s in sents if len(s[2]) >= 6]
                step = max(1, len(sents) // 240)
                cnt, ex = Counter(), []
                for ch, i, x in sents[::step]:
                    for m in {mm["point"] for mm in match_grammar(x, include_low=True, patterns=False)}:
                        cnt[m] += 1
                        if ex_n[m] < 12 and len(x) <= 90:
                            ex_n[m] += 1; ex.append((m, tid, ch, i, x))
                    time.sleep(0.001)
                with db() as c:
                    c.execute("DELETE FROM grammar_lib WHERE text_id=?", (tid,))
                    c.executemany("INSERT INTO grammar_lib(text_id, point, n) VALUES(?,?,?)", [(tid, p, n) for p, n in cnt.items()])
                    c.executemany("INSERT OR IGNORE INTO grammar_lib_ex(point, text_id, chapter, idx, sent) VALUES(?,?,?,?,?)", ex)
                    c.execute("INSERT OR REPLACE INTO grammar_lib_done(text_id, sig, sampled, ts) VALUES(?,?,?,?)",
                              (tid, sig, len(sents[::step]), time.time()))
        except Exception as ex:      # noqa: BLE001
            print("grammar library loop:", ex)
        time.sleep(600)


def grammar_library(levels):
    hidden, weak = hidden_grammar(), weak_state()["points"]
    seen = seen_counts()
    with db() as c:
        lib = {r[0]: (r[1], r[2]) for r in c.execute(
            "SELECT g.point, SUM(g.n), COUNT(*) FROM grammar_lib g JOIN texts t ON t.id=g.text_id WHERE t.removed IS NULL GROUP BY g.point")}
        done = c.execute("SELECT COUNT(*) FROM grammar_lib_done d JOIN texts t ON t.id=d.text_id WHERE t.removed IS NULL AND d.sig=?",
                         (grammar_lib_sig(),)).fetchone()[0]
        total = c.execute("SELECT COUNT(*) FROM texts WHERE removed IS NULL AND kind IN ('book','manga')").fetchone()[0]
    # 📚 compendium order: your deck's order (first note id = when the deck added it), then the extras in list order
    order = sorted(range(len(IX.points)), key=lambda i, ks=list(IX.points.values()): (0, min(ks[i]["notes"]), i) if ks[i].get("notes") else (1, 0, i))
    ordof = {k: n for n, k in zip(range(len(order)), (list(IX.points)[i] for i in order))}
    out = []
    for p, e in IX.points.items():
        pat = e.get("extra") == "pattern"          # 📌 always listed (they have no level), under their own filter
        if levels and e["level"] not in levels and not pat:
            continue
        n, books = lib.get(p, (0, 0))
        out.append({"point": p, "level": e["level"], "meaning": e["meaning"], "extra": bool(e.get("extra")), "pattern": pat,
                    "lib": n, "books": books, "seen": seen.get(p, 0), "hidden": p in hidden, "weak": weak.get(p), "low": grammar_low(p),
                    "notes": len(e["notes"]), "reviewed": e["reviewed"], "ord": ordof[p]})
    out.sort(key=lambda x: (-x["books"], -x["lib"], x["point"]))
    return {"points": out, "scanned": done, "total": total}


_GMARKS = {}


def grammar_known():
    with db() as c:
        return {r[0] for r in c.execute("SELECT point FROM grammar_known")}


def chapter_grammar_marks(tid, ch):
    """文 every N1–N4 point in a chapter with where it sits in each sentence, for highlighting in the text. Matching a
    chapter takes ~1 s, so results are kept (memory + disk) until the chapter text or the grammar deck changes."""
    with db() as c:
        sents = chapter_sentences(c, tid, ch)
    return grammar_marks_for(tid, ch, sents)


def grammar_marks_for(tid, ch, sents):
    """The marks for any list of sentences (a chapter, or an episode's subtitle lines: tid "m<id>")."""
    key = "n1-4b:" + grammar_lib_sig() + ":" + hashlib.sha1("\n".join(sents).encode()).hexdigest()[:12]
    hit = _GMARKS.get((tid, ch))
    if not hit or hit[0] != key:
        f = DATA / "cache" / "gmarks" / f"{tid}_{ch}.json"
        marks = None
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            if d.get("key") == key:
                marks = d["marks"]
        except (OSError, ValueError):
            pass
        if marks is None:
            marks = {}
            for i, x in enumerate(sents):
                ms = [{"p": m["point"], "lv": m["level"], "sp": m["spans"], "m": m["meaning"]}
                      for m in match_grammar(x) if m["level"] in ("N1", "N2", "N3", "N4")]
                if ms:
                    marks[str(i)] = ms
            try:
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(json.dumps({"key": key, "marks": marks}, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
        if len(_GMARKS) > 40:
            _GMARKS.clear()
        _GMARKS[(tid, ch)] = hit = (key, marks)
    hidden = hidden_grammar()
    with db() as c:
        wrong = {(r[0], r[1]) for r in c.execute("SELECT point, sent FROM grammar_wrong")}
    out = {}
    for i, ms in hit[1].items():
        x = sents[int(i)].strip() if int(i) < len(sents) else ""
        keep = [m for m in ms if m["p"] not in hidden and (m["p"], x) not in wrong]
        if keep:
            out[i] = keep
    return {"marks": out, "known": sorted(grammar_known()), "paused": sorted(anki_paused())}


def anki_paused():
    """Points you paused as known in Anki (grammar-pause add-on, exported every 30 s): not highlighted in the text."""
    try:
        d = json.loads((EXCHANGE / "weak_points.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    ps = set(d.get("paused") or [])
    return ps | {p.split(" · ")[0] for p in ps}       # the add-on stores split points as 'で · With, By'


def gmarks_todo():
    """Books whose 文 N2/N1 marks are worked out ahead (for now): the first book of each favourite series, and each
    favourite book that isn't part of a series. Returns [(text_id, chapters)]."""
    with db() as c:
        favs = [r[0] for r in c.execute("SELECT key FROM favorites")]
        rows = c.execute("SELECT t.id, t.title, (SELECT COUNT(*) FROM chapters ch WHERE ch.text_id=t.id) n FROM texts t "
                         "WHERE t.removed IS NULL AND t.kind='book' AND COALESCE(t.lang,'ja')='ja'").fetchall()
    title = {r[0]: r[1] or "" for r in rows}
    series = lambda t: (m.group(1).strip() if (m := re.match(r"(.+?)[\s\u3000]*[0-9０-９]", t)) and len(m.group(1).strip()) >= 2 else None)
    vol = lambda t: int(unicodedata.normalize("NFKC", m.group(1))) if (m := re.search(r"([0-9０-９]+)", t)) else 0
    names, singles = set(), set()
    for k in favs:
        if k.startswith("s:"):
            names.add(k[2:])
        elif k.startswith("t:") and k[2:].isdigit() and int(k[2:]) in title:
            sname = series(title[int(k[2:])])
            names.add(sname) if sname else singles.add(int(k[2:]))
    out = [(r[0], r[2]) for r in rows if r[0] in singles and r[2]]
    for sname in names:
        vols = sorted((r for r in rows if r[1].startswith(sname) and r[2]), key=lambda r: vol(r[1][len(sname):]))
        if vols:
            out.append((vols[0][0], vols[0][2]))
    return out


def gmarks_warm_loop():
    time.sleep(120)
    while True:
        try:
            for tid, n in gmarks_todo():
                for ch in range(n):
                    try:
                        chapter_grammar_marks(tid, ch)     # cached on disk: done chapters return at once
                    except Exception as ex:                # noqa: BLE001
                        print("grammar marks", tid, ch, ex)
                    time.sleep(0.05)
        except Exception as ex:      # noqa: BLE001
            print("grammar marks loop:", ex)
        time.sleep(1800)


_CH_GRAMMAR = {}

def chapter_grammar(tid, ch):
    """文 the N1/N2 grammar in one chapter (each point counted once per sentence), plus extras; cached."""
    key = (tid, ch, grammar_lib_sig())
    if key not in _CH_GRAMMAR:
        with db() as c:
            sents = chapter_sentences(c, tid, ch)
        cnt = Counter()
        for x in sents:
            for m in {mm["point"] for mm in match_grammar(x)}:
                cnt[m] += 1
        if len(_CH_GRAMMAR) > 60:
            _CH_GRAMMAR.clear()
        _CH_GRAMMAR[key] = cnt
    cnt = _CH_GRAMMAR[key]
    hidden, weak = hidden_grammar(), weak_state()["points"]
    seen = seen_counts()
    with db() as c:
        lib = {r[0]: r[1] for r in c.execute("SELECT point, COUNT(*) FROM grammar_lib GROUP BY point")}
    out = []
    for p, n in cnt.items():
        e = IX.points.get(p)
        if not e or e["level"] not in ("N1", "N2") or p in hidden:
            continue
        out.append({"point": p, "level": e["level"], "meaning": e["meaning"], "extra": bool(e.get("extra")), "here": n,
                    "books": lib.get(p, 0), "seen": seen.get(p, 0), "weak": weak.get(p)})
    out.sort(key=lambda x: (not x["weak"], -x["here"], -x["books"]))
    return out


def grammar_lib_examples(point, limit=4):
    with db() as c:
        rows = c.execute("""SELECT x.text_id, x.chapter, x.idx, x.sent, t.title FROM grammar_lib_ex x JOIN texts t ON t.id=x.text_id
                            WHERE x.point=? AND t.removed IS NULL LIMIT ?""", (point, limit)).fetchall()
    out = []
    for r in rows:
        m = next((mm for mm in match_grammar(r["sent"]) if mm["point"] == point), None)
        out.append({"jp": r["sent"], "spans": m["spans"] if m else [], "title": r["title"], "tid": r["text_id"],
                    "ch": r["chapter"], "idx": r["idx"]})
    return out


def sync_parts(c, tid):
    return [{"part": r["part"], "dur": r["dur"]} for r in c.execute(
        "SELECT part, dur FROM book_audio WHERE text_id=? ORDER BY part", (tid,))]


def sync_payload(c, tid, ch):
    """For the reader: the audiobook parts and when each sentence of this chapter is spoken."""
    parts = sync_parts(c, tid)
    if not parts:
        return None
    times = {r["idx"]: [r["part"], r["t0"], r["t1"], json.loads(r["marks"] or "[]")] for r in c.execute(
        "SELECT idx, part, t0, t1, marks FROM book_sync WHERE text_id=? AND chapter=?", (tid, ch))}
    return {"parts": parts, "times": times}

# ---------------------------------------------------------------- 🎬 media: anime, dramas, movies — played where they are
VIDEO_EXT = {".mkv", ".mp4", ".m4v", ".webm", ".mov", ".avi", ".ts"}
ARCH_EXT = {".zip", ".rar", ".7z"}
SUB_EXT = {".srt", ".ass", ".ssa", ".vtt"}
MEDIA_CACHE = DATA / "media_cache"
MEDIA_THUMBS = DATA / "media_thumbs"
MEDIA_SUBS = DATA / "media_subs"
MEDIA_JOBS = {}            # media id -> "extracting" | "ready" | "error: …"
MEDIA_LAST = {"ts": 0.0}   # last time something was watched (for the idle clean-up)
MEDIA_LOCK = threading.Lock()


def media_db_init():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS media(id INTEGER PRIMARY KEY, path TEXT, member TEXT DEFAULT '', series TEXT, season INTEGER,
            episode REAL, title TEXT, size INTEGER, dur REAL, added REAL, missing INTEGER DEFAULT 0, UNIQUE(path, member));
        CREATE TABLE IF NOT EXISTS media_pos(id INTEGER PRIMARY KEY, pos REAL, dur REAL, ts REAL);
        CREATE TABLE IF NOT EXISTS watch(media_id INTEGER, day TEXT, seconds REAL, PRIMARY KEY(media_id, day));
        CREATE TABLE IF NOT EXISTS media_sub(id INTEGER PRIMARY KEY, src TEXT, offset REAL DEFAULT 0);
        """)
        if "deleted" not in {r[1] for r in c.execute("PRAGMA table_info(media)")}:
            c.execute("ALTER TABLE media ADD COLUMN deleted REAL")   # file deleted; the row stays as watch history
        if "remove_on" not in {r[1] for r in c.execute("PRAGMA table_info(media)")}:
            c.execute("ALTER TABLE media ADD COLUMN remove_on REAL")  # ✓ finished series: files deleted on this date (NULL = keep)


def media_dirs():
    out = []
    for d in CFG.get("media_dirs") or []:
        pth = Path(os.path.expanduser(str(d).strip()))
        if str(d).strip() and pth.is_dir():
            out.append(pth)
    return out


def media_remotes():
    out = []
    for d in CFG.get("media_remote") or []:
        m = re.fullmatch(r"([\w.-]+):(/.+?)/?", str(d).strip())
        if m:
            out.append((m.group(1), m.group(2)))
    return out


def _rem(path):
    """'mypi:/srv/anime/x.mkv' -> ('mypi', '/srv/anime/x.mkv'); a local path -> None."""
    m = re.match(r"^([\w.-]+):(/.*)$", str(path))
    return (m.group(1), m.group(2)) if m else None


def ssh_run(host, cmd, timeout=60, **kw):
    return subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host, cmd], timeout=timeout, **kw)


def _remote_find(host, root, exts, extra=""):
    """(size, path) of the files under root with these extensions."""
    names = " -o ".join(f"-iname '*{e}'" for e in sorted(exts))
    r = ssh_run(host, f"find {shlex.quote(root)} {extra} -type f \\( {names} \\) -printf '%s\\t%p\\n'", capture_output=True, text=True)
    if r.returncode not in (0, 1):
        raise OSError(r.stderr.strip() or "ssh failed")
    return [(int(a), b) for a, b in (ln.split("\t", 1) for ln in r.stdout.splitlines() if "\t" in ln)]


_SUBIX = {"t": 0, "ix": set()}


def media_sub_index():
    """{(host or '', folder, file name)} of every subtitle file next to the videos. Never waits: the listing (an ssh `find`
    on the Pi can take 10 s) is refreshed in the background every 5 minutes and the last one is returned right away."""
    if time.time() - _SUBIX["t"] >= 300 and not _SUBIX.get("busy"):
        _SUBIX["busy"] = True
        def run():
            try:
                _media_sub_scan()
            finally:
                _SUBIX["busy"] = False
        threading.Thread(target=run, daemon=True, name="subix").start()
    return _SUBIX["ix"]


def _media_sub_scan():
    ix = set()
    with db() as c:
        paths = [r[0] for r in c.execute("SELECT DISTINCT path FROM media WHERE missing=0 AND deleted IS NULL")]
    for d in {str(Path(p).parent) for p in paths if not _rem(p)}:
        try:
            ix.update(("", d, f.name) for f in Path(d).iterdir() if f.suffix.lower() in SUB_EXT)
        except OSError:
            pass
    for host, root in media_remotes():          # already (host, folder) pairs
        try:
            ix.update((host, str(Path(fp).parent), Path(fp).name) for _sz, fp in _remote_find(host, root, SUB_EXT))
        except (OSError, subprocess.SubprocessError):   # a Pi that's off / unreachable: just no badges from it
            pass
    _SUBIX.update(t=time.time(), ix=ix)
    return ix


def media_has_subs(path, ix):
    rm = _rem(path)
    host, fp = (rm[0], rm[1]) if rm else ("", path)
    stem, folder = Path(fp).stem, str(Path(fp).parent)
    # "Show 1.ja.srt" / "Show 1.srt" belong to "Show 1.mkv", but "Show 10.srt" doesn't
    return any(h == host and d == folder and n.startswith(stem + ".") for h, d, n in ix)


_TAGS = re.compile(r"\[[^\]]*\]|\([^)]*(?:1080|720|2160|480|x26[45]|HEVC|AAC|FLAC|BD|WEB)[^)]*\)|【[^】]*】", re.I)


def _clean_series(t):
    t = _TAGS.sub(" ", t)
    t = re.sub(r"[._]+", " ", t)
    t = re.sub(r"\b(1080p|720p|2160p|480p|x26[45]|HEVC|AVC|AAC|FLAC|BluRay|BDRip|WEB-?DL|WEBRip|10bit|8bit|Dual Audio)\b.*$", "", t, flags=re.I)
    return re.sub(r"\s+", " ", t).strip(" -–_~")


def parse_episode(name, parents):
    """'[Grp] Show - 03 [1080p].mkv', 'Show S02E05', 'ドラマ 第3話' -> (series, season, episode or None, title)."""
    stem = Path(name).stem
    raw = _TAGS.sub(" ", stem)
    season = ep = None
    series = ""
    m = re.search(r"[Ss](\d{1,2})[ ._-]?[Ee](\d{1,3}(?:\.5)?)", raw)
    mb = re.search(r"\[(\d{1,3}(?:\.5)?)(?:v\d)?\]", stem)          # [VCB-Studio] Show [06][1080p]
    if not m and mb:
        ep = float(mb.group(1)); series = stem[:mb.start()]
    elif m:
        season, ep = int(m.group(1)), float(m.group(2)); series = raw[:m.start()]
    else:
        for pat in (r"第\s*(\d{1,3})\s*[話回]", r"(?:^|[\s._-])(?:EP?|Episode)[\s._]?(\d{1,3}(?:\.5)?)(?!\d)",
                    r"\s[-–]\s(\d{1,3}(?:\.5)?)(?:v\d)?(?=\s|$)", r"(?:^|\s)(\d{2,3})(?:v\d)?(?=\s*$)"):
            m = re.search(pat, raw, re.I)
            if m:
                ep = float(m.group(1)); series = raw[:m.start()]
                break
    folder = next((x for x in reversed(parents) if not re.fullmatch(r"(?i)(season|s)\s*\d+|第\s*\d+\s*期|specials?|extras?", x.strip())), "")
    for x in [stem] + list(reversed(parents)):
        sm = re.search(r"(?i)(?:season\s*|(?<![a-z])s)(\d{1,2})(?![\de])|第\s*(\d{1,2})\s*期|(\d)(?:nd|rd|th)\s*season", x)
        if season is None and sm and not re.search(r"[Ss]\d{1,2}[Ee]\d", x):
            season = int(next(g for g in sm.groups() if g))
            break
    if ep is None:                     # a movie or a one-off: its own title
        t = _clean_series(stem) or stem
        return t, None, None, t
    series = _clean_series(series) or _clean_series(folder) or _clean_series(stem)
    series = re.sub(r"(?i)[\s:-]*(?:\d+(?:st|nd|rd|th)\s*season|season\s*\d+|第\s*\d+\s*期)\s*$", "", series) or series
    return series, season or 1, ep, f"{'S%d ' % season if season and season > 1 else ''}E{ep:g}"


def _archive_videos(arch):
    try:
        r = subprocess.run(["7zz", "l", "-slt", "-ba", str(arch)], capture_output=True, text=True, timeout=60)
    except Exception:
        return []
    out, cur_p, cur_s = [], None, 0
    for line in r.stdout.splitlines() + [""]:
        if line.startswith("Path = "):
            cur_p = line[7:]
        elif line.startswith("Size = "):
            cur_s = int(line[7:] or 0)
        elif not line.strip() and cur_p:
            if Path(cur_p).suffix.lower() in VIDEO_EXT:
                out.append((cur_p, cur_s))
            cur_p, cur_s = None, 0
    return out


MEDIA_SKIP_DIRS = {"cds", "cd", "scans", "sps", "sp", "menu", "menus", "music", "ost", "soundtrack", "artbook", "bonus", "extras", "featurettes"}


def scan_media():
    seen, added = set(), 0
    with db() as c:
        known = {(r[0], r[1]): r[2] for r in c.execute("SELECT path, member, id FROM media")}
        for root in media_dirs():
            for dp, dns, fns in os.walk(root):
                dns[:] = [d for d in dns if not d.startswith(".") and d.lower() not in MEDIA_SKIP_DIRS]
                rel = Path(dp).relative_to(root).parts
                for fn in fns:
                    if fn.startswith("."):
                        continue
                    f = Path(dp) / fn; ext = f.suffix.lower()
                    items = []
                    if ext in VIDEO_EXT:
                        st = f.stat()
                        if st.st_blocks * 512 < st.st_size * 0.98:   # still downloading (sparse file)
                            continue
                        items = [("", st.st_size, fn, list(rel))]
                    elif ext in ARCH_EXT:
                        vids = _archive_videos(f)
                        items = [(m, sz, Path(m).name, list(rel) + [f.stem] + list(Path(m).parts[:-1])) for m, sz in vids]
                    for member, size, name, parents in items:
                        key = (str(f), member); seen.add(key)
                        if key in known:
                            c.execute("UPDATE media SET missing=0, deleted=NULL WHERE id=?", (known[key],)); continue
                        series, season, ep, title = parse_episode(name, parents)
                        c.execute("INSERT INTO media(path, member, series, season, episode, title, size, added) VALUES(?,?,?,?,?,?,?,?)",
                                  (str(f), member, series, season, ep, title, size, time.time()))
                        added += 1
        offline = []
        for host, root in media_remotes():
            try:
                found = _remote_find(host, root, VIDEO_EXT)
            except Exception:
                offline.append(host)
                seen |= {k for k in known if k[0].startswith(f"{host}:{root}/")}   # unreachable: keep them as they are
                continue
            for size, rp in found:
                rel = Path(rp).relative_to(root).parts[:-1]
                if any(x.startswith(".") or x.lower() in MEDIA_SKIP_DIRS for x in rel) or Path(rp).name.startswith("."):
                    continue
                key = (f"{host}:{rp}", ""); seen.add(key)
                if key in known:
                    c.execute("UPDATE media SET missing=0, deleted=NULL WHERE id=?", (known[key],)); continue
                series, season, ep, title = parse_episode(Path(rp).name, list(rel))
                c.execute("INSERT INTO media(path, member, series, season, episode, title, size, added) VALUES(?,?,?,?,?,?,?,?)",
                          (key[0], "", series, season, ep, title, size, time.time()))
                added += 1
        for key, mid in known.items():
            if key not in seen:
                c.execute("UPDATE media SET missing=1 WHERE id=?", (mid,))
    return {"added": added, "total": len(seen), "offline": offline}


def media_row(c, mid):
    return c.execute("SELECT * FROM media WHERE id=?", (mid,)).fetchone()


def media_file(r):
    """The file to play: the video itself, or its unpacked copy (None while it isn't ready)."""
    if not r["member"] and not _rem(r["path"]):
        return Path(r["path"])
    f = MEDIA_CACHE / f"{r['id']}{Path(r['member'] or r['path']).suffix.lower()}"
    return f if f.exists() else None


def _trim_cache(keep):
    """Keep the cache small while watching: only the episodes in `keep` and running jobs stay."""
    if not MEDIA_CACHE.exists():
        return
    busy = {k for k, v in MEDIA_JOBS.items() if v in ("extracting", "copying")}
    for f in MEDIA_CACHE.iterdir():
        try:
            fid = int(f.name.split(".", 1)[0])
        except ValueError:
            continue
        if fid not in keep and fid not in busy:
            f.unlink(missing_ok=True); MEDIA_JOBS.pop(fid, None)


def media_prepare(mid):
    """Unpack an episode that sits inside an archive, or copy one from another computer (in the background)."""
    with db() as c:
        r = media_row(c, mid)
    rem = _rem(r["path"]) if r else None
    if not r or not (r["member"] or rem) or media_file(r) or MEDIA_JOBS.get(mid) in ("extracting", "copying"):
        return
    _trim_cache({mid, MEDIA_LAST.get("id")})
    MEDIA_JOBS[mid] = "copying" if rem else "extracting"

    def run():
        MEDIA_CACHE.mkdir(parents=True, exist_ok=True)
        out = MEDIA_CACHE / f"{mid}{Path(r['member'] or r['path']).suffix.lower()}"
        part = out.with_name(out.name + ".part")
        try:
            with open(part, "wb") as fh:
                if rem:
                    ssh_run(rem[0], f"cat -- {shlex.quote(rem[1])}", timeout=7200, stdout=fh, stderr=subprocess.DEVNULL, check=True)
                else:
                    subprocess.run(["7zz", "e", "-so", r["path"], r["member"]], stdout=fh, stderr=subprocess.DEVNULL, check=True, timeout=3600)
            if rem and r["size"] and part.stat().st_size != r["size"]:
                raise OSError("the copy is incomplete")
            part.rename(out); MEDIA_JOBS[mid] = "ready"
        except Exception as ex:  # noqa: BLE001
            part.unlink(missing_ok=True); MEDIA_JOBS[mid] = f"error: {ex}"
    threading.Thread(target=run, daemon=True).start()


def media_neighbors(c, r):
    eps = c.execute("SELECT id, season, episode FROM media WHERE series=? AND episode IS NOT NULL AND missing=0 AND deleted IS NULL ORDER BY season, episode, id",
                    (r["series"],)).fetchall()
    ids = [e["id"] for e in eps]
    if r["id"] not in ids:
        return None, None
    k = ids.index(r["id"])
    return (ids[k - 1] if k > 0 else None), (ids[k + 1] if k + 1 < len(ids) else None)


def media_probe(f):
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=index,codec_type,codec_name:stream_tags=language,title",
                            "-of", "json", str(f)], capture_output=True, text=True, timeout=30)
        return json.loads(r.stdout or "{}")
    except Exception:
        return {}


def _is_ja(text):
    kana = len(re.findall(r"[぀-ヿ]", text))
    return kana >= 20 and kana / max(1, len(re.sub(r"\s", "", text))) > 0.15


def parse_subs(raw, kind):
    """SRT / ASS / VTT -> [{t0, t1, text}] (sorted; ASS drawing and override tags removed)."""
    cues = []
    ts = lambda h, m, s_, f: int(h) * 3600 + int(m) * 60 + int(s_) + float("0." + f)
    if kind in ("ass", "ssa"):
        fmt = None
        for line in raw.splitlines():
            if line.startswith("Format:") and fmt is None and "Text" in line and "Start" in line:
                fmt = [x.strip() for x in line[7:].split(",")]
            elif line.startswith("Dialogue:") and fmt:
                parts = line[9:].split(",", len(fmt) - 1)
                d = dict(zip(fmt, [x.strip() for x in parts]))
                txt = d.get("Text", "")
                if re.search(r"\\p[1-9]", txt):
                    continue                       # vector drawing, not words
                txt = re.sub(r"\{[^}]*\}", "", txt).replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ").strip()
                m0 = re.match(r"(\d+):(\d+):(\d+)\.(\d+)", d.get("Start", "")); m1 = re.match(r"(\d+):(\d+):(\d+)\.(\d+)", d.get("End", ""))
                if txt and m0 and m1:
                    cues.append({"t0": ts(*m0.groups()), "t1": ts(*m1.groups()), "text": txt})
    else:
        for blk in re.split(r"\n\s*\n", raw.replace("\r", "")):
            m = re.search(r"(?:(\d+):)?(\d+):(\d+)[,.](\d+)\s*-->\s*(?:(\d+):)?(\d+):(\d+)[,.](\d+)", blk)
            if not m:
                continue
            g = m.groups()
            t0 = ts(g[0] or 0, g[1], g[2], g[3]); t1 = ts(g[4] or 0, g[5], g[6], g[7])
            txt = re.sub(r"<[^>]+>", "", blk[m.end():]).strip()
            if txt:
                cues.append({"t0": t0, "t1": t1, "text": txt})
    cues.sort(key=lambda x: (x["t0"], x["t1"]))
    out = []
    for q in cues:                                    # same line repeated (karaoke / signs): keep one
        if out and q["text"] == out[-1]["text"] and q["t0"] <= out[-1]["t1"] + 0.05:
            out[-1]["t1"] = max(out[-1]["t1"], q["t1"]); continue
        out.append(q)
    return out


def media_sub_sources(r, f, probe):
    """Japanese subtitle candidates: tracks inside the file, files next to it, ones you attached."""
    out = []
    for st in (probe or {}).get("streams", []):
        if st.get("codec_type") != "subtitle" or st.get("codec_name") in ("hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle"):
            continue
        tags = st.get("tags") or {}
        lang = (tags.get("language") or "").lower()
        out.append({"key": f"emb:{st['index']}", "label": f"In the file: {tags.get('title') or lang or 'track ' + str(st['index'])}",
                    "lang": lang, "ja": lang in ("jpn", "ja", "jp") or bool(re.search(r"日本|japanese|jpn", tags.get("title") or "", re.I))})
    rem = _rem(r["path"])
    base = Path(r["member"] or (rem[1] if rem else r["path"]))
    vdir = Path(rem[1] if rem else r["path"]).parent
    stem = base.stem
    _s, _se, ep, _t = parse_episode(base.name, [])
    subdirs = ("Subs", "subs", "Subtitles", "subtitles", "Japanese", "ja", "jpn")
    if rem:
        try:
            cands = [Path(pth) for _sz, pth in _remote_find(rem[0], str(vdir), SUB_EXT, "-maxdepth 2")]
        except Exception:
            cands = []
        cands = sorted(x for x in cands if x.parent == vdir or (x.parent.parent == vdir and x.parent.name in subdirs))
    else:
        cands = [sf for d in [vdir] + [vdir / x for x in subdirs if (vdir / x).is_dir()] for sf in (sorted(d.iterdir()) if d.is_dir() else [])]
    for sf in cands:
            if sf.suffix.lower() not in SUB_EXT or sf.name.startswith("."):
                continue
            same = sf.name.startswith(stem)
            if not same and ep is not None:
                _a, _b, sep, _c = parse_episode(sf.name, [])
                same = sep == ep
            if same:
                ja = bool(re.search(r"(?i)[._\-\s\[(](ja|jp|jpn|japanese)[._\-\s\])]|日本語", sf.name))
                out.append({"key": f"file:{rem[0] + ':' if rem else ''}{sf}", "label": f"File: {sf.name}", "ja": ja})
    up = MEDIA_SUBS / f"{r['id']}.upload"
    for x in sorted(MEDIA_SUBS.glob(f"{r['id']}.upload.*")) if MEDIA_SUBS.exists() else []:
        out.append({"key": f"up:{x.name}", "label": f"Attached: {x.name.split('.upload.', 1)[1]}", "ja": True})
    return out


def media_load_sub(r, f, key):
    if key.startswith("emb:"):
        if not f:
            return None, "the episode is still being unpacked"
        idx = key[4:]
        res = subprocess.run(["ffmpeg", "-v", "error", "-i", str(f), "-map", f"0:{idx}", "-f", "ass", "-"], capture_output=True, timeout=120)
        return parse_subs(res.stdout.decode("utf-8", "ignore"), "ass"), None
    if key.startswith("file:"):
        pth = Path(key[5:])
    elif key.startswith("up:"):
        pth = MEDIA_SUBS / key[3:]
    else:
        return None, "unknown source"
    rem = _rem(key[5:]) if key.startswith("file:") else None
    if rem:
        res = ssh_run(rem[0], f"cat -- {shlex.quote(rem[1])}", capture_output=True)
        if res.returncode:
            return None, "couldn't read the subtitles from " + rem[0]
        data, pth = res.stdout, Path(rem[1])
    else:
        data = pth.read_bytes()
    for enc in ("utf-8-sig", "utf-16", "cp932", "utf-8"):
        try:
            raw = data.decode(enc); break
        except UnicodeDecodeError:
            continue
    ext = pth.suffix.lower().lstrip(".")
    if pth.name.count(".upload.") and ext not in ("srt", "ass", "ssa", "vtt"):
        ext = "srt"
    return parse_subs(raw, "ass" if ext in ("ass", "ssa") else "srt"), None


def media_info(mid):
    with db() as c:
        r = media_row(c, mid)
        if not r:
            return None
        prev_id, next_id = media_neighbors(c, r)
        pos = c.execute("SELECT pos FROM media_pos WHERE id=?", (mid,)).fetchone()
        sub = c.execute("SELECT src, offset FROM media_sub WHERE id=?", (mid,)).fetchone()
        watched = c.execute("SELECT COALESCE(SUM(seconds),0) FROM watch WHERE media_id=?", (mid,)).fetchone()[0]
    rem = _rem(r["path"])
    MEDIA_LAST["id"] = mid
    if r["member"] or rem:
        media_prepare(mid)
    f = media_file(r)
    probe = media_probe(f) if f else {}
    dur = float((probe.get("format") or {}).get("duration") or r["dur"] or 0)
    if dur and not r["dur"]:
        with db() as c:
            c.execute("UPDATE media SET dur=? WHERE id=?", (dur, mid))
    srcs = media_sub_sources(r, f, probe)
    auds = [st for st in probe.get("streams", []) if st.get("codec_type") == "audio"]
    MEDIA_LAST["ts"] = time.time()
    return {"id": mid, "series": r["series"], "season": r["season"], "episode": r["episode"], "title": r["title"],
            "remove_on": r["remove_on"] if "remove_on" in r.keys() else None,
            "name": Path(r["member"] or r["path"]).name, "archive": Path(r["path"]).name if r["member"] else None,
            "ready": bool(f), "state": MEDIA_JOBS.get(mid, "ready" if f else "waiting"), "dur": dur, "remote": rem[0] if rem else None,
            "progress": _progress(r),
            "pos": pos[0] if pos else 0, "prev": prev_id, "next": next_id, "watched": watched,
            "audio": [{"lang": (a.get("tags") or {}).get("language"), "codec": a.get("codec_name")} for a in auds],
            "subs": srcs, "sub": sub[0] if sub else None, "offset": sub[1] if sub else 0}


def _progress(r):
    part = MEDIA_CACHE / f"{r['id']}{Path(r['member'] or r['path']).suffix.lower()}.part"
    try:
        return round(part.stat().st_size / r["size"], 3) if r["size"] and part.exists() else None
    except OSError:
        return None


def media_finished_cleanup():
    """Series marked ✓ Finished (not 📌 kept): their files go once remove_on has passed. Watch history stays."""
    with db() as c:
        ids = [r[0] for r in c.execute("SELECT id FROM media WHERE remove_on IS NOT NULL AND remove_on < ? AND deleted IS NULL", (time.time(),))]
    if ids and not _media_recently_played():
        media_delete(ids)


def _media_recently_played():
    return time.time() - MEDIA_LAST["ts"] < 600          # never delete while something was just being watched


def media_cleanup_loop():
    n = 0
    while True:
        time.sleep(60)
        n += 1
        if n % 60 == 1:
            try:
                media_finished_cleanup()
            except Exception:
                pass
        try:
            idle = float(CFG.get("media_idle_minutes", 30)) * 60
            if MEDIA_CACHE.exists() and time.time() - MEDIA_LAST["ts"] > idle and not {"extracting", "copying"} & set(MEDIA_JOBS.values()):
                for f in MEDIA_CACHE.iterdir():
                    if not f.name.endswith(".part"):
                        f.unlink(missing_ok=True)
                MEDIA_JOBS.clear()
        except Exception:
            pass


def media_thumb(mid):
    MEDIA_THUMBS.mkdir(parents=True, exist_ok=True)
    out = MEDIA_THUMBS / f"{mid}.jpg"
    if out.exists():
        return out
    with db() as c:
        r = media_row(c, mid)
    f = media_file(r) if r else None
    if not f:
        return None
    try:
        d = float(media_probe(f).get("format", {}).get("duration") or 0)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", str(max(5, d * 0.12)), "-i", str(f), "-frames:v", "1",
                        "-vf", "scale=360:-2", "-q:v", "5", str(out)], timeout=60, capture_output=True)
    except Exception:
        return None
    return out if out.exists() else None


def media_delete_plan(ids):
    """Exactly what Delete removes: the video files (or whole archives) and subtitle files next to them."""
    with db() as c:
        rows = [media_row(c, int(i)) for i in ids]
        rows = [r for r in rows if r]
        files, episodes, extra = {}, [], []
        for r in rows:
            episodes.append(f"{r['series']} {r['title']}")
            rem = _rem(r["path"])
            if rem:
                rp = Path(rem[1])
                try:
                    for sz, x in _remote_find(rem[0], str(rp.parent), SUB_EXT | {rp.suffix.lower()}, "-maxdepth 1"):
                        if x == rem[1] or (Path(x).name.startswith(rp.stem) and Path(x).suffix.lower() in SUB_EXT):
                            files[f"{rem[0]}:{x}"] = sz
                except Exception:
                    files[r["path"]] = r["size"] or 0
                continue
            p = Path(r["path"])
            if p.exists():
                files[str(p)] = p.stat().st_size
            if r["member"]:
                for o in c.execute("SELECT id, series, title FROM media WHERE path=? AND member!='' AND deleted IS NULL AND id NOT IN (%s)" % ",".join("?" * len(rows)),
                                   (r["path"], *[x["id"] for x in rows])):
                    t = f"{o['series']} {o['title']} (same archive)"
                    if t not in extra:
                        extra.append(t)
            else:
                for sf in p.parent.glob(glob_escape(p.stem) + "*"):
                    if sf.suffix.lower() in SUB_EXT:
                        files[str(sf)] = sf.stat().st_size
    return {"files": [{"path": k.replace(str(Path.home()), "~").replace(":/srv/", ": /srv/"), "size": v} for k, v in files.items()],
            "episodes": episodes, "also_removed": extra, "total": sum(files.values()), "_paths": list(files)}


def glob_escape(t):
    return re.sub(r"([\[\]*?])", r"[\1]", t)


def media_delete(ids):
    plan = media_delete_plan(ids)
    trash = Path.home() / ".Trash"
    home_dev = Path.home().stat().st_dev
    for pth in plan["_paths"]:
        rem = _rem(pth)
        if rem:
            ssh_run(rem[0], f"rm -f -- {shlex.quote(rem[1])}", timeout=60)
            continue
        p = Path(pth)
        if not p.exists():
            continue
        if p.stat().st_dev == home_dev and trash.is_dir():
            dest = trash / p.name
            if dest.exists():
                dest = trash / f"{p.stem} {time.strftime('%H%M%S')}{p.suffix}"
            shutil.move(str(p), str(dest))
        else:
            p.unlink()
    with db() as c:
        gone = set()
        for i in ids:
            r = media_row(c, int(i))
            if r:
                gone.add(r["id"])
                if r["member"]:
                    gone |= {x[0] for x in c.execute("SELECT id FROM media WHERE path=?", (r["path"],))}
        now = time.time()
        for g in gone:                       # the file goes; what you watched stays (history, stats)
            c.execute("UPDATE media SET deleted=?, missing=1 WHERE id=?", (now, g))
            c.execute("DELETE FROM media_sub WHERE id=?", (g,))
            for f in list(MEDIA_CACHE.glob(f"{g}.*")) if MEDIA_CACHE.exists() else []:
                f.unlink(missing_ok=True)
    plan.pop("_paths", None)
    return {"deleted": len(gone), **plan}


def watch_history():
    """Everything ever watched, per series, including deleted files."""
    with db() as c:
        rows = c.execute("""SELECT m.id, m.series, m.season, m.episode, m.title, m.dur, m.added, m.deleted, m.missing,
                            p.pos, (SELECT COALESCE(SUM(seconds),0) FROM watch w WHERE w.media_id=m.id) AS watched,
                            (SELECT MIN(day) FROM watch w WHERE w.media_id=m.id) AS first, (SELECT MAX(day) FROM watch w WHERE w.media_id=m.id) AS last
                            FROM media m LEFT JOIN media_pos p ON p.id=m.id ORDER BY m.series, m.season, m.episode""").fetchall()
    series = {}
    for r in rows:
        dur = r["dur"] or 0
        fin = bool(dur and ((r["pos"] or 0) >= dur * 0.9 or r["watched"] >= dur * 0.8))
        s = series.setdefault(r["series"], {"series": r["series"], "episodes": 0, "started": 0, "finished": 0, "seconds": 0.0,
                                            "first": None, "last": None, "deleted": 0, "deleted_at": None, "eps": []})
        s["episodes"] += 1; s["seconds"] += r["watched"]
        s["started"] += r["watched"] > 30 or (r["pos"] or 0) > 30; s["finished"] += fin
        if r["first"]: s["first"] = min(filter(None, [s["first"], r["first"]]))
        if r["last"]: s["last"] = max(filter(None, [s["last"], r["last"]]))
        if r["deleted"]:
            s["deleted"] += 1; s["deleted_at"] = max(s["deleted_at"] or 0, r["deleted"])
        if r["watched"] > 30 or (r["pos"] or 0) > 30 or r["deleted"]:
            s["eps"].append({"title": r["title"], "season": r["season"], "episode": r["episode"], "dur": dur, "pos": r["pos"] or 0,
                             "watched": r["watched"], "finished": fin, "last": r["last"], "deleted": r["deleted"]})
    out = [s for s in series.values() if s["seconds"] > 30 or s["started"] or s["deleted"]]
    out.sort(key=lambda s: (s["last"] or "", s["deleted_at"] or 0), reverse=True)
    return {"series": out, "total": sum(s["seconds"] for s in out)}


def watch_stats():
    with db() as c:
        rows = c.execute("SELECT day, SUM(seconds) FROM watch GROUP BY day ORDER BY day").fetchall()
        by_series = c.execute("SELECT m.series, SUM(w.seconds) s FROM watch w JOIN media m ON m.id=w.media_id GROUP BY m.series ORDER BY s DESC LIMIT 12").fetchall()
        recent = c.execute("SELECT m.id, m.series, m.title, SUM(w.seconds) s, MAX(w.day) d FROM watch w JOIN media m ON m.id=w.media_id "
                           "GROUP BY m.id ORDER BY d DESC, s DESC LIMIT 20").fetchall()
    today = time.strftime("%Y-%m-%d")
    week = [time.strftime("%Y-%m-%d", time.localtime(time.time() - k * 86400)) for k in range(7)]
    days = {d: s for d, s in rows}
    return {"today": days.get(today, 0), "week": sum(days.get(d, 0) for d in week), "total": sum(days.values()),
            "days": [{"d": d, "s": s} for d, s in rows], "by_series": [{"series": a, "s": b} for a, b in by_series],
            "recent": [dict(x) for x in recent]}


# ---------------------------------------------------------------- AI tutor (Ask AI on a sentence)
AI_SYSTEM = """You are a warm, patient Japanese tutor inside a reading app. The learner speaks English, reads at about
JLPT N3 and is studying N2/N1 grammar; their spoken Japanese is still weak. Explain in clear, simple English.
Quote Japanese in Japanese script; after kanji words above N3 level add the reading in parentheses once, e.g. 承諾(しょうだく).
Be concrete about THIS sentence in THIS context: who does what, what is implied or left unsaid, tone and nuance.
Keep answers short and scannable: a few short paragraphs or bullets, **bold** for key parts, no headings above ###,
no tables. Never mention being an AI model, tools or files. If the learner writes in Japanese, answer in English but
show natural Japanese where useful."""

AI_TASKS = {
    "understand": "Help me UNDERSTAND what this sentence is really saying here, not a word-for-word translation. "
                  "Say in plain English what is going on and why it is said this way (implied subject, feeling, nuance), "
                  "then walk through it in 2-4 meaningful chunks: each chunk in Japanese and what it contributes. "
                  "End with one line: 'In short: …'.",
    "grammar": "Explain the grammar in this sentence in context: for each important pattern, what it means here and why "
               "the writer chose it. Focus on N3-N1 patterns; skip the trivial ones. Reader's grammar matcher found: {points}.",
    "translate": "Give a natural English translation first (how a translator would write it in a novel). Then a closer, "
                 "more literal version, and 1-3 short notes where the two differ.",
    "example": "Give ONE new example sentence that uses the same key grammar/expression as this sentence, at about N2 level, "
               "different from any example already given in this conversation. Format: the Japanese sentence on its own line, "
               "then the reading of harder words, then the English, then one line on what the pattern does in it.",
    "own": "The learner tried to make their own sentence, inspired by this one. It may come from speech recognition, so "
           "expect mis-heard words, missing particles or very broken Japanese: first work out what they most likely MEANT "
           "and say it back in English. Then give: **Natural version:** (correct, natural Japanese), a more casual or more "
           "polite alternative if useful, and 1-3 kind, specific corrections (what was wrong and why). Encourage briefly. "
           "Their attempt: 「{attempt}」",
    "chat": "{question}",
}


def claude_cli():
    import shutil
    for c in (shutil.which("claude"), "/opt/homebrew/bin/claude", str(Path.home() / ".local/bin/claude"),
              str(Path.home() / ".claude/local/claude"), "/usr/local/bin/claude"):
        if c and Path(c).exists():
            return c
    return None


def ai_status():
    if CFG.get("ai_backend", "claude-cli") == "off":
        return {"ok": False, "why": "Ask AI is turned off in ⚙ Settings"}
    if not claude_cli():
        return {"ok": False, "why": "The Claude Code command (claude) isn't installed on this Mac"}
    return {"ok": True, "model": CFG.get("ai_model", "sonnet")}


def ai_context(tid, ch, idx):
    with db() as c:
        t = c.execute("SELECT title, kind FROM texts WHERE id=?", (tid,)).fetchone()
        sents = chapter_sentences(c, tid, ch)
    if not t or not (0 <= idx < len(sents)):
        return None
    return {"title": t["title"], "before": sents[max(0, idx - 3):idx], "sentence": sents[idx], "after": sents[idx + 1:idx + 3]}


def ai_ask(b):
    st = ai_status()
    if not st["ok"]:
        return {"error": st["why"]}
    if isinstance(b.get("ctx"), dict):        # 🎬 a subtitle line: the page sends the line and the lines around it
        x = b["ctx"]
        ctx = {"title": str(x.get("title") or "")[:200], "sentence": str(x.get("sentence") or "")[:500],
               "before": [str(t)[:300] for t in (x.get("before") or [])[-4:]], "after": [str(t)[:300] for t in (x.get("after") or [])[:4]]}
    else:
        ctx = ai_context(int(b["text_id"]), int(b.get("chapter") or 0), int(b["idx"]))
    if not ctx or not ctx["sentence"]:
        return {"error": "sentence not found"}
    mode = b.get("mode") if b.get("mode") in AI_TASKS else "chat"
    try:
        points = ", ".join(m["point"] for m in match_grammar(ctx["sentence"])[:8]) or "nothing"
    except Exception:
        points = "nothing"
    task = AI_TASKS[mode].format(points=points, attempt=(b.get("attempt") or "").strip()[:400],
                                 question=(b.get("question") or "").strip()[:2000])
    hist = b.get("history") or []
    convo = "\n\n".join(f"{'Learner' if h.get('role') == 'user' else 'Tutor'}: {str(h.get('text', ''))[:3000]}" for h in hist[-12:])
    prompt = (f"Book/article: {ctx['title']}\n"
              f"Text before: {' '.join(ctx['before']) or '(start)'}\n"
              f"THE SENTENCE: 「{ctx['sentence']}」\n"
              f"Text after: {' '.join(ctx['after']) or '(end)'}\n\n"
              + (f"Conversation so far:\n{convo}\n\n" if convo else "")
              + f"Learner's request now: {task}")
    import subprocess
    wd = DATA / "ai_tmp"; wd.mkdir(exist_ok=True)
    cmd = [claude_cli(), "-p", "--model", CFG.get("ai_model", "sonnet"), "--output-format", "json",
           "--system-prompt", AI_SYSTEM, "--tools", "", "--setting-sources", "", "--strict-mcp-config",
           "--disable-slash-commands", "--no-session-persistence"]
    env = {**os.environ, "PATH": os.environ.get("PATH", "") + ":/opt/homebrew/bin:/usr/local/bin"}
    try:
        r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=150, cwd=wd, env=env)
    except subprocess.TimeoutExpired:
        return {"error": "The tutor took too long. Try again."}
    try:
        out = json.loads(r.stdout)
    except Exception:
        return {"error": (r.stderr or r.stdout or "no answer").strip()[:300]}
    if out.get("is_error"):
        return {"error": str(out.get("result") or "error")[:300]}
    return {"answer": out.get("result", "").strip(), "mode": mode}


# ---------------------------------------------------------------- books (EPUB / TXT)

BOOK_DIRS = [Path.home() / "Downloads", DATA / "inbox"]
BOOK_EXT = (".epub", ".txt")
CHAPTER_MAX = 9000      # characters; longer chapters are split into parts at paragraph breaks
_HEAD = re.compile(r"^(第[0-9０-９一二三四五六七八九十百千]+[章話部回幕]|プロローグ|エピローグ|序章|終章|あとがき|まえがき)")


def _ruby_runs(html_text, found):
    """Replace <ruby> with its base text; remember base->reading for words (adjacent rubies joined)."""
    def one(m):
        base = re.sub(r"<rt[^>]*>.*?</rt>|<rp[^>]*>.*?</rp>|<[^>]+>", "", m, flags=re.S)
        rt = "".join(re.findall(r"<rt[^>]*>(.*?)</rt>", m, flags=re.S))
        return html.unescape(base), html.unescape(re.sub(r"<[^>]+>", "", rt))

    def run(m):
        parts = [one(x) for x in re.findall(r"<ruby\b.*?</ruby>", m.group(0), flags=re.S)]
        base, rd = "".join(b for b, _ in parts), "".join(r for _, r in parts)
        if len(base) >= 2 and has_kanji(base) and rd and re.fullmatch(r"[ぁ-ゖァ-ヺー]+", rd):
            found[base] = hira(rd)
        return base
    return re.sub(r"(?:<ruby\b.*?</ruby>)+", run, html_text, flags=re.S)


BREAK = ("brk", "")   # page break marker (［＃改ページ］ in Aozora-style text)


def _para_lines(x, found):
    out = []
    for line in x.split("\n"):
        head = line.startswith("\x01")
        raw = line.replace("\x01", "")
        if re.search(r"［＃改(ページ|丁|頁)］", raw):
            out.append(BREAK)
            continue
        head = head or bool(re.search(r"［＃[^］]*見出し］", raw))
        t = re.sub(r"［＃[^］]*］", "", raw)
        t = re.sub(r"[ \t\r　]+", " ", t).strip()
        if t:
            out.append((head, t))
    return out


def html_paragraphs(x, found):
    """-> list of (is_heading, text) or BREAK."""
    x = re.sub(r"<(script|style|head)\b[^>]*>.*?</\1>", "", x, flags=re.S | re.I)
    x = _ruby_runs(x, found)
    x = re.sub(r"<h[1-6]\b[^>]*>", "\n\x01", x, flags=re.I)
    x = re.sub(r"</(p|div|h[1-6]|li|blockquote|tr)>|<br\s*/?>", "\n", x, flags=re.I)
    return _para_lines(html.unescape(re.sub(r"<[^>]+>", "", x)), found)


def aozora_paragraphs(text, found):
    text = re.sub(r"-{20,}\n.*?記号について.*?-{20,}\n", "", text, flags=re.S)
    text = re.split(r"\n底本[：:]", text)[0]

    def rb(m):
        base, rd = m.group(1), m.group(2)
        if len(base) >= 2 and has_kanji(base):
            found[base] = hira(rd)
        return base
    text = re.sub(r"[｜|]?([一-鿿々〆ヶ]+|[^｜|《》\s]+?)《([^》]+)》", rb, text.replace("\r", ""))
    return _para_lines(text, found)


def _looks_like_title(t):
    return len(t) <= 30 and not re.match(r"^[「『（(―─…]", t) and not re.search(r"[。、」]$", t)


def sections_from_paras(paras, fallback):
    """No usable table of contents: a heading, a 第N章 line or a page break starts a chapter."""
    secs, cur, pending_break = [], None, False
    for item in paras:
        if item == BREAK:
            pending_break = True
            continue
        head, t = item
        if head or (len(t) <= 40 and _HEAD.match(t)):
            cur = {"title": t, "paras": []}; secs.append(cur); pending_break = False
            continue
        if pending_break or cur is None:
            title = t if (pending_break and _looks_like_title(t)) else None
            cur = {"title": title, "paras": []}; secs.append(cur)
            pending_break = False
            if title:
                continue
        cur["paras"].append(t)
    if len(secs) == 1 and not secs[0]["title"]:
        secs[0]["title"] = fallback
    return [(sec["title"], sec["paras"]) for sec in secs]   # None titles are numbered after merging


def finish_chapters(secs):
    """Merge tiny sections (contents, dedications) into the next one; split long ones into parts."""
    merged, carry = [], []
    for i, (title, ps) in enumerate(secs):
        if sum(len(t) for t in ps) < 300 and i < len(secs) - 1:
            carry += ps
            continue
        merged.append((title, carry + ps)); carry = []
    if carry:
        merged.append((secs[-1][0], carry))
    n = 0
    for i, (title, ps) in enumerate(merged):
        if not title:
            n += 1
            merged[i] = (f"第{n}章", ps)
    out = []
    for title, ps in merged:
        total = sum(len(t) for t in ps)
        k = max(1, -(-total // CHAPTER_MAX))          # number of parts, then equal-sized parts
        target = total / k
        parts, buf, size = [], [], 0
        for t in ps:
            if size >= target and buf and len(parts) < k - 1:
                parts.append(buf); buf, size = [], 0
            buf.append(t); size += len(t)
        if buf:
            parts.append(buf)
        for k, chunk in enumerate(parts):
            out.append((title + (f"（{k + 1}/{len(parts)}）" if len(parts) > 1 else ""), "\n".join(chunk)))
    return out


def clean_title(t):
    t = re.sub(r"^\s*(\([^)]*\)|（[^）]*）)\s*", "", t or "")
    t = re.sub(r"^\s*\[[^\]]*\]\s*", "", t)
    t = re.sub(r"\s*[\(（][^)）]*(txt|ルビ|ﾙﾋﾞ|挿絵|表紙)[^)）]*[\)）]\s*", "", t)
    return t.strip()


def _toc(z, opf, base):
    """{file: title} from toc.ncx or nav.xhtml, in reading order."""
    toc = {}
    names = z.namelist()
    ncx = [n for n in names if n.lower().endswith(".ncx")]
    nav = re.search(r'<item\b[^>]*properties="[^"]*nav[^"]*"[^>]*href="([^"]+)"', opf) or \
        re.search(r'<item\b[^>]*href="([^"]+)"[^>]*properties="[^"]*nav', opf)
    pairs = []
    if ncx:
        t = z.read(ncx[0]).decode("utf-8", "replace")
        for m in re.finditer(r"<navPoint\b.*?<text>(.*?)</text>.*?<content\b[^>]*src=\"([^\"]+)\"", t, re.S):
            pairs.append((m.group(1), m.group(2)))
    if not pairs and nav:
        t = z.read(base + urllib.parse.unquote(nav.group(1))).decode("utf-8", "replace")
        for m in re.finditer(r'<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>', t, re.S):
            pairs.append((m.group(2), m.group(1)))
    for label, src in pairs:
        f = urllib.parse.unquote(src.split("#")[0]).rsplit("/", 1)[-1]
        label = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", label))).strip()
        if f and label and f not in toc:
            toc[f] = label
    return toc


def parse_epub(data):
    import io
    import zipfile
    z = zipfile.ZipFile(io.BytesIO(data))
    opf_path = re.search(r'full-path="([^"]+)"', z.read("META-INF/container.xml").decode("utf-8", "replace")).group(1)
    opf = z.read(opf_path).decode("utf-8", "replace")
    base = opf_path.rsplit("/", 1)[0] + "/" if "/" in opf_path else ""
    title = clean_title(html.unescape((re.findall(r"<dc:title[^>]*>(.*?)</dc:title>", opf, re.S) or [""])[0]))
    author = html.unescape((re.findall(r"<dc:creator[^>]*>(.*?)</dc:creator>", opf, re.S) or [""])[0]).strip()
    items = {}
    for m in re.finditer(r"<item\b[^>]*>", opf):
        tag = m.group(0)
        iid, href = re.search(r'id="([^"]+)"', tag), re.search(r'href="([^"]+)"', tag)
        if iid and href:
            items[iid.group(1)] = urllib.parse.unquote(href.group(1))
    docs = []
    found = {}
    for idref in re.findall(r'<itemref\b[^>]*idref="([^"]+)"', opf):
        href = items.get(idref)
        if not href or not href.lower().endswith((".xhtml", ".html", ".htm")):
            continue
        try:
            doc = z.read(base + href).decode("utf-8", "replace")
        except KeyError:
            continue
        docs.append((href.rsplit("/", 1)[-1], html_paragraphs(doc, found)))
    toc = _toc(z, opf, base)
    toc_hits = [f for f, _ in docs if f in toc]
    if len(set(toc_hits)) >= 2:
        secs = []
        for f, ps in docs:
            text = [t for x in ps if x != BREAK for h, t in [x] if not h]
            if f in toc or not secs:
                secs.append([toc.get(f, title), []])
            secs[-1][1] += text
        secs = [(t, ps) for t, ps in secs if ps]
    else:
        secs = sections_from_paras([x for _, ps in docs for x in ps], title)
    return title, author, secs, found


def import_book(name, data, source):
    found = {}
    stem = re.sub(r"\.(epub|txt)$", "", name, flags=re.I)
    if name.lower().endswith(".epub"):
        title, author, secs, found = parse_epub(data)
    else:
        for enc in ("utf-8-sig", "cp932", "euc_jp"):
            try:
                text = data.decode(enc); break
            except UnicodeDecodeError:
                continue
        else:
            raise ValueError("can't read this text file's encoding")
        title, author = "", ""
        secs = None
    title = title or clean_title(stem.split(" - ")[0]) or stem
    if secs is None:
        secs = sections_from_paras(aozora_paragraphs(text, found), title)
    chapters = finish_chapters(secs)
    if not chapters:
        raise ValueError("no Japanese text found")
    sample = "\n".join(b for _, b in chapters[:3])[:20000]
    lang = "pt" if lang_pt.looks_pt(sample) else "ja"
    if lang == "pt":
        found = {}
        chapters = [(re.sub(r"^第(\d+)章", r"Capítulo \1", t), b) for t, b in chapters]
    now = time.time()
    with db() as c:
        old = c.execute("SELECT id FROM texts WHERE source=? AND removed IS NULL", (source,)).fetchone()
        if old:
            return {"id": old["id"], "existing": True, "title": title}
        cur = c.execute("INSERT INTO texts(title, body, source, created, updated, kind, author, lang, level) VALUES(?,?,?,?,?,?,?,?,?)",
                        (title, "", source, now, now, "book", author, lang, "-" if lang != "ja" else None))
        tid = cur.lastrowid
        c.executemany("INSERT INTO chapters(text_id, idx, title, body, n_sent, chars, level) VALUES(?,?,?,?,?,?,?)",
                      [(tid, i, t, b, len(split_sentences(b)), len(re.sub(r"\s", "", b)), "-" if lang != "ja" else None)
                       for i, (t, b) in enumerate(chapters)])
        c.executemany("INSERT OR REPLACE INTO book_readings(text_id, surface, reading) VALUES(?,?,?)",
                      [(tid, k, v) for k, v in found.items()])
    threading.Thread(target=ensure_levels, daemon=True).start()
    if name.lower().endswith(".epub"):
        try:
            got = epub_cover(data)
            if got:
                _save_cover(tid, *got)
            with db() as c:
                c.execute("INSERT OR REPLACE INTO book_meta(text_id, description) VALUES(?,?)", (tid, epub_description(data)))
        except Exception:  # noqa: BLE001
            pass
    return {"id": tid, "title": title, "chapters": len(chapters), "readings": len(found), "lang": lang}


WEB_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"


def _web_novel(url, t, found):
    """📖 Web-novel chapters (小説家になろう / カクヨム): the chapter's own lines, which are short (dialogue), so the
    generic "paragraphs with 15+ kana" rule would throw them away. Returns (title, lines) or None for other pages."""
    if re.match(r"^https?://ncode\.syosetu\.com/n\w+/\d+", url):
        lines = re.findall(r'<p id="L\d+"[^>]*>(.*?)</p>', t, re.S)
        tt = re.search(r"<title>(.*?)</title>", t, re.S)           # 「作品名 - 話のタイトル」
        parts = html.unescape(tt.group(1)).split(" - ", 1) if tt else []
        novel = re.match(r"(.*)", parts[0]) if parts else None
        sub = re.match(r"(.*)", parts[1]) if len(parts) > 1 else None
    elif re.match(r"^https?://kakuyomu\.jp/works/\d+/episodes/\d+", url):
        m = re.search(r'class="widget-episodeBody[^"]*"[^>]*>(.*?)</div>', t, re.S)
        lines = re.findall(r"<p[^>]*>(.*?)</p>", m.group(1), re.S) if m else []
        novel = re.search(r'id="contentMain-header-workTitle"[^>]*>(.*?)</', t, re.S) or re.search(r'class="[^"]*workTitle[^"]*"[^>]*>(.*?)</', t, re.S)
        sub = re.search(r'class="widget-episodeTitle[^"]*"[^>]*>(.*?)</', t, re.S)
    else:
        return None
    clean = lambda x: re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", _ruby_runs(x, found)))).strip()
    out = [c for c in (clean(x) for x in lines) if c]
    name = " · ".join(clean(x.group(1)) for x in (novel, sub) if x and clean(x.group(1)))
    return name, out


def fetch_url(url):
    """Simple pages only: fetch, keep <p> text with Japanese in it. Pages built by JavaScript
    (NHK) come back nearly empty -> the page tells you to use the bookmarklet instead."""
    if not re.match(r"^https?://", url or ""):
        return 400, {"error": "Paste a full link starting with https://"}
    if re.match(r"^https?://([\w-]+\.)*(nhk\.or\.jp|web\.nhk)(/|$)", url):
        return 422, {"error": "NHK loads its articles with JavaScript, so a link only gives part of the text. "
                              "Open the article in your browser and click the 📥 読む bookmark instead.", "use_bookmarklet": True}
    try:
        req = urllib.request.Request(url, headers={"User-Agent": WEB_UA, "Accept-Language": "ja", "Accept": "text/html"})
        raw = urllib.request.urlopen(req, timeout=20).read(5_000_000)
    except Exception as ex:  # noqa: BLE001
        return 502, {"error": f"Couldn't open the page: {ex}", "use_bookmarklet": True}
    enc = re.search(rb'charset=["\']?([\w-]+)', raw[:3000])
    t = raw.decode((enc.group(1).decode() if enc else "utf-8"), "replace")
    title = re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)"', t) or re.search(r"<title>(.*?)</title>", t, re.S)
    title = html.unescape(title.group(1)).strip() if title else ""
    found = {}
    wn = _web_novel(url, t, found)
    if wn is not None:
        title, paras = wn[0] or title, wn[1]
        if sum(len(x) for x in paras) < 200:
            return 422, {"error": "Couldn't find the chapter text on that page. Use a chapter link (…/n1234ab/1/ or …/episodes/…)."}
        return _save_link(url, title, paras, found)
    t = re.sub(r"<(script|style|nav|header|footer|aside)\b.*?</\1>", "", t, flags=re.S | re.I)
    t = _ruby_runs(t, found)
    paras = []
    for m in re.finditer(r"<p\b[^>]*>(.*?)</p>", t, re.S | re.I):
        x = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", m.group(1)))).strip()
        if len(re.findall(r"[\u3040-\u30ff\u4e00-\u9fff]", x)) >= 15:
            paras.append(x)
    body = "\n".join(paras)
    if len(body) < 500 or sum(len(x) < 40 for x in paras) > len(paras) / 2:
        return 422, {"error": "This page builds its article with JavaScript, so it can't be read from the link. "
                              "Open it in your browser and click the 📥 読む bookmark instead.", "use_bookmarklet": True}
    return _save_link(url, title, paras, found)


def _save_link(url, title, paras, found):
    body = "\n".join(paras)
    now = time.time()
    with db() as c:
        old = c.execute("SELECT id FROM texts WHERE source=? AND removed IS NULL", (url,)).fetchone()
        if old:
            return 200, {"id": old["id"], "existing": True, "title": title}
        cur = c.execute("INSERT INTO texts(title, body, source, created, updated) VALUES(?,?,?,?,?)",
                        (title or paras[0][:30], body, url, now, now))
        c.executemany("INSERT OR REPLACE INTO book_readings(text_id, surface, reading) VALUES(?,?,?)",
                      [(cur.lastrowid, k, v) for k, v in found.items()])
    threading.Thread(target=ensure_levels, daemon=True).start()
    return 200, {"id": cur.lastrowid, "title": title}


NHK_CATS = [(0, "主要"), (1, "社会"), (2, "暮らし"), (3, "科学・文化"), (4, "政治"), (5, "経済"), (6, "国際"), (7, "スポーツ")]
_nhk_cache = {}


def nhk_id(url):
    m = re.search(r"/(n[a-z]-\d+[a-z]*\d*)", url or "")
    return m.group(1) if m else (url or "")


def nhk_list(cat):
    """NHK's official RSS feed for one category: title, link, time, short summary. Cached 10 minutes."""
    cat = int(cat) if str(cat).isdigit() and int(cat) in dict(NHK_CATS) else 0
    hit = _nhk_cache.get(cat)
    if not hit or time.time() - hit[0] > 600:
        req = urllib.request.Request(f"https://www.nhk.or.jp/rss/news/cat{cat}.xml", headers={"User-Agent": "Mozilla/5.0"})
        t = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", "replace")
        items = []
        for it in re.findall(r"<item>(.*?)</item>", t, re.S):
            g = lambda tag: html.unescape(re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", (re.findall(f"<{tag}>(.*?)</{tag}>", it, re.S) or [""])[0], flags=re.S)).strip()
            ts = None
            try:
                from email.utils import parsedate_to_datetime
                ts = parsedate_to_datetime(g("pubDate")).timestamp()
            except (TypeError, ValueError):
                pass
            items.append({"title": g("title"), "link": g("link"), "summary": re.sub(r"<[^>]+>", "", g("description")), "ts": ts})
        hit = _nhk_cache[cat] = (time.time(), items)
    with db() as c:
        have, was_read = {}, set()
        for r in c.execute("SELECT id, source, removed FROM texts WHERE source LIKE 'http%'"):
            (was_read.add(nhk_id(r["source"])) if r["removed"] else have.__setitem__(nhk_id(r["source"]), r["id"]))
    if "lv" not in (hit[1][0] if hit[1] else {"lv": 1}):
        for x in hit[1]:
            x["lv"] = estimate_level([x["title"], x["summary"]], min_words=8)
    items = [dict(x, text_id=have.get(nhk_id(x["link"])), was_read=nhk_id(x["link"]) in was_read) for x in hit[1]]
    items.sort(key=lambda x: x["ts"] or 0, reverse=True)
    return {"cat": cat, "cats": [{"id": i, "name": n} for i, n in NHK_CATS], "items": items, "fetched": hit[0]}


def inbox_list():
    with db() as c:
        have = {r[0] for r in c.execute("SELECT source FROM texts WHERE removed IS NULL")}
    out = []
    for d in BOOK_DIRS:
        if not d.is_dir():
            continue
        for f in sorted(d.rglob("*")):
            if f.suffix.lower() not in BOOK_EXT or len(f.relative_to(d).parts) > 3 or not f.is_file():
                continue
            if f.suffix.lower() == ".txt" and f.stat().st_size < 2000:
                continue
            if f.suffix.lower() == ".txt":
                head = f.read_bytes()[:4000]
                if not re.search("[\u3040-\u30ff]", head.decode("utf-8", "ignore") + head.decode("cp932", "ignore")):
                    continue  # not Japanese
            size = f.stat().st_size
            out.append({"path": str(f), "name": f.name, "title": clean_title(f.stem.split(" - ")[0]) or f.stem,
                        "folder": d.name, "size": size, "imported": f"file|{f.name}|{size}" in have})
    return out


# ---------------------------------------------------------------- grammar

def hidden_grammar():
    """Grammar points the owner hid from the sentence grammar view (too easy / known well)."""
    with db() as c:
        return {r[0] for r in c.execute("SELECT point FROM hidden_grammar")}


def _pos_detail(text):
    """Second part-of-speech level per token (格助詞 / 接続助詞 …), same split as tokenize(mode A)."""
    with TOK_LOCK:
        return [m.part_of_speech()[1] for m in TOK.tokenize(text, SplitMode.A)]


def _wrong_match(point, toks, pos2, spans):
    """Look-alikes the token pattern alone can't tell apart."""
    name = point.split(" · ")[0]
    a, b = spans[0][0], spans[-1][1]
    o = grammar_overrides().get(point)
    if o:
        nxt = toks[b][0] if b < len(toks) else ""
        prv = toks[a - 1][0] if a > 0 else ""
        if nxt in o.get("not_after", ()) or prv in o.get("not_before", ()):
            return True
        if o.get("after") and nxt not in o["after"]:
            return True
        if o.get("before") and prv not in o["before"]:
            return True
        if o.get("before_pos") and (a == 0 or toks[a - 1][4] not in o["before_pos"]):
            return True
        if o.get("max_gap") is not None and len(spans) > 1 and any(
                spans[k + 1][0] - spans[k][1] > o["max_gap"] for k in range(len(spans) - 1)):
            return True
        if o.get("sentence_start") and any(toks[i][4] != "補助記号" for i in range(0, a)):
            return True
        if o.get("after_pos") and (b >= len(toks) or toks[b][4] not in o["after_pos"]):
            return True
        if any(k in o for k in ("before_re", "not_before_re", "after_re", "not_after_re", "count")):
            text = "".join(t[0] for t in toks)
            pre, post = text[:toks[a][5]], text[toks[b - 1][6]:]
            if o.get("before_re") and not re.search(o["before_re"] + "$", pre):
                return True
            if o.get("not_before_re") and re.search(o["not_before_re"] + "$", pre):
                return True
            if o.get("after_re") and not re.match(o["after_re"], post):
                return True
            if o.get("not_after_re") and re.match(o["not_after_re"], post):
                return True
            if any(text.count(k) < n for k, n in (o.get("count") or {}).items()):
                return True
        if o.get("repeat"):      # あることはあるが / 便利であることは便利だ: the same word on both sides
            e1 = spans[0][1]
            if a == 0 or e1 >= len(toks) or toks[e1][3] not in {t[3] for t in toks[max(0, a - 3):a]}:
                return True
        if o.get("not_in_span") and any(toks[i][0] in o["not_in_span"] for i in range(a, b)):
            return True
    # ては (te-form + は) vs. で (particle / copula) + は:  態度ではない, 店内では
    if "ては" in name and not name.startswith("では"):
        if any(toks[i][0] == "で" and pos2[i] == "格助詞" for i in range(a, b)):
            return True
    # では・それでは "well then" only opens a sentence
    if name.startswith("では・それでは"):
        if any(toks[i][4] != "補助記号" for i in range(0, a)) and not (a == 1 and toks[0][2] == "其れ"):
            return True
    # まで(も) "even": not まで "until" in までの / までに / まで続く
    if name.startswith("まで(も)") and b < len(toks) and toks[b][0] in ("の", "に"):
        return True
    return False


_ANCHORS = {}
_CONJ = ("動詞", "形容詞", "助動詞")


OVERRIDES_FILE = HERE / "grammar_overrides.json"
_OVR = {"mtime": None, "points": {}}


def grammar_overrides():
    """Per-point fixes from grammar_overrides.json (see its "_doc"), reloaded when the file changes."""
    try:
        mt = OVERRIDES_FILE.stat().st_mtime
    except OSError:
        return {}
    if _OVR["mtime"] != mt:
        try:
            _OVR["points"] = json.loads(OVERRIDES_FILE.read_text(encoding="utf-8")).get("points", {})
            _OVR["mtime"] = mt
            _ANCHORS.clear(); _NPP.clear()
        except (OSError, json.JSONDecodeError) as ex:      # half-written: keep the last good copy, try again next time
            print("grammar_overrides.json:", ex)
    return _OVR["points"]


def grammar_low(point):
    """Low confidence: the matcher can't find this point reliably, so it isn't highlighted or counted as seen."""
    o = grammar_overrides().get(point) or {}
    return bool(o.get("low") or o.get("off"))


def grammar_anchors(point):
    """The literal kana a match must show next to it, from the point's written forms:
    にせよ・にしろ -> [にせよ, にしろ]; てしまう -> [てしま] (a dictionary-form ending may inflect).
    None = don't check: a form with kanji (尤も is often written もっとも), a one-kana form (ぬ, げ),
    or a placeholder-only form."""
    if point in _ANCHORS:
        return _ANCHORS[point]
    req = (grammar_overrides().get(point) or {}).get("require")
    if req is not None:
        _ANCHORS[point] = [_kana(x) for x in req] or None
        return _ANCHORS[point]
    name = re.sub(r"[（(].*?[)）]|\[.*?\]|[①-⑳]", "", point.split(" · ")[0])
    out = []
    for form in re.split(r"[・／/、,]", name):
        parts = [re.sub(r"[A-Za-zＡ-Ｚａ-ｚ0-9０-９\-]", "", x) for x in re.split(r"[〜～~…+＋\s]+|・・・+", form)]
        parts = [x for x in parts if x]
        if not parts:
            continue
        if any(has_kanji(x) for x in parts) or not re.fullmatch(r"[ぁ-ゖァ-ヺー]+", "".join(parts)):
            out = None
            break
        stems = [_talk(_anchor_stem(_kana(x))) for x in parts]       # ただ〜のみ: either part will do
        stems = [x for x in stems if len(x) >= 2]
        if not stems:
            out = None
            break
        out += [x[:3] for x in stems]       # the first three kana: 〜ようではないか -> ようで (ようではありませんか too)
    _ANCHORS[point] = out or None
    return _ANCHORS[point]


def _anchor_stem(a):
    """Drop an ending that inflects in real text: ふりをする -> ふりを (して), てもかまわない -> てもかま (いません),
    てしまう -> てしま (った), ではなくて -> ではなく. Forms like にせよ / にしろ / ものの stay whole."""
    if len(a) < 3:
        return "" if a[-1:] in "うくすつぬむるぐぶて" else a     # だす / がる / びる are verbs: no literal check
    if a.endswith("です"):
        a = a[:-2]
    elif a.endswith("だ"):
        a = a[:-1]
    if len(a) < 3:
        return a
    if a[-1] in "にの" and a[-2:] not in ("ずに", "ぬに"):
        return a[:-1]        # たびに / ぶりに / なりに: の度に, ぶりの, なりの
    if a.endswith(("する", "くる")):
        return a[:-2]
    if a.endswith("ない") and len(a) >= 4:
        return a[:-3] if a[-3] in "わかさたなまらがばあ" else a[:-2]
    if a.endswith("って") and len(a) >= 4:
        return a[:-2]
    if a[-1] in "うくすつぬむるぐぶいて":
        return a[:-1]
    return a


def _talk(h):
    return h.replace("もん", "もの").replace("って", "と").replace("じゃ", "では")


_UNVOICE = str.maketrans("がぎぐげござじずぜぞだぢづでどばびぶべぼぱぴぷぺぽ", "かきくけこさしすせそたちつてとはひふへほはひふへほ")


def _anchored(point, toks, spans):
    """True when one of the point's anchors is written at the match (as written or as read: 訳 = わけ)."""
    anchors = grammar_anchors(point)
    if not anchors:
        return True
    a, b = max(0, spans[0][0] - 3), min(len(toks), spans[-1][1] + 3)
    # compared without dakuten (読んで/て, くらい/ぐらい), as read (訳 = わけ, 良い事 = いいこと, 何 = なに) and with
    # spoken forms written out (もんか = ものか, っていうと = というと, じゃない = ではない)
    surf = _kana("".join(t[0] for t in toks[a:b]))
    read = _kana("".join(t[1] for t in toks[a:b]))
    hay = [surf, read, read.replace("よい", "いい").replace("なん", "なに"), _talk(surf), _talk(read)]
    if (grammar_overrides().get(point) or {}).get("voiced"):       # たって ≠ だって
        return any(x in h for x in anchors for h in hay)
    hay = [h.translate(_UNVOICE) for h in hay]
    return any(x.translate(_UNVOICE) in h for x in anchors for h in hay)


def match_grammar(text, include_low=False, patterns=True):
    """Grammar points in a sentence. Low-confidence points (grammar_overrides.json) only with include_low=True.
    patterns=False leaves out the 📌 patterns (library counts and N1/N2 stats never include them)."""
    toks = tokenize(text, SplitMode.A)
    ovr = grammar_overrides()
    pos2 = _pos_detail(text)
    keys = [grammar_key(t) for t in toks]
    levels = set(CFG["grammar_levels"])
    found, rejected = [], []
    for p, e in IX.points.items():
        o = ovr.get(p)
        if o and (o.get("off") or (o.get("low") and not include_low)):
            continue
        pat = e.get("extra") == "pattern"
        if pat and not patterns:
            continue
        if not pat and not name_parts_present(p, text, toks):
            continue
        hit = None
        for sig in ((o or {}).get("sigs_add") or []) + ([] if (o or {}).get("sigs_only") else e["sigs"]):   # hand-written first
            at = 0
            while hit is None:       # each place it fits, in order: the first may be a look-alike (ようだが … ように)
                spans = find_parts(keys, sig, max(12, (o or {}).get("max_gap") or 12), at)   # a long たとえ … ても clause
                if not spans:
                    break
                at = spans[0][0] + 1
                if e.get("auto") and (_one_word(sig) or "/名詞").split("/")[1] != "名詞" and (spans[0][0] == 0 or toks[spans[0][0] - 1][4] not in _ATTACH):
                    continue         # a one-word pattern made from the name (出す): only after a verb (飛び|出す ok, 水を出す no)
                if not pat and not _anchored(p, toks, spans):    # a pattern's tokens come from real sentences
                    continue         # the tokens fit but the point's own words aren't there (にしよう ≠ にしろ)
                if _wrong_match(p, toks, pos2, spans):
                    if not e["level"] or e["level"] in levels:
                        rejected.append((toks[spans[0][0]][5], toks[spans[-1][1] - 1][6]))
                    continue
                hit = spans
            if hit:
                spans = hit
                found.append({"point": p, "level": e["level"], "meaning": e["meaning"],
                              "spans": [[toks[a][5], toks[b - 1][6]] for a, b in spans],
                              "b": toks[spans[0][0]][5], "e": toks[spans[-1][1] - 1][6],
                              "notes": len(e["notes"]), "reviewed": e["reviewed"], "shared": e.get("shared", []),
                              "extra": bool(e.get("extra")), "pattern": pat})
                break
    # drop a match fully inside a longer match (に inside にもかかわらず)
    found.sort(key=lambda m: (m["b"], -(m["e"] - m["b"])))
    inlv = lambda m: not m["level"] or m["level"] in levels
    keep = []
    for m in found:
        # inside one of its parts, not just inside the gap of a pattern in pieces (か … か)
        outer = next((k for k in keep if (k["e"] - k["b"]) > (m["e"] - m["b"])
                      and any(sb <= m["b"] and m["e"] <= se for sb, se in k["spans"])), None)
        if outer:
            if inlv(m):
                outer["wins"] = True     # swallowed a point you'd have seen
            continue
        keep.append(m)
    # levels you don't match (N5) still win against look-alikes on the same words, and are
    # then shown so you see what it really is: ではない (N5) instead of では "well then"
    same = lambda m: any(k is not m and inlv(k) and k["b"] == m["b"] and k["e"] == m["e"] for k in keep)
    beat = lambda m: any(m["b"] <= b and e <= m["e"] for b, e in rejected)   # stood in for a wrong look-alike
    out = [m for m in keep if inlv(m) or m.pop("wins", False) or same(m) or beat(m)]
    for m in out:
        m.pop("wins", None)
    return out


_NPP = {}


def _npp_forms(point):
    """For name_parts_present: each written form of a multi-part name as [[kana spellings of part 1], …]; None = no check
    (a one-part form, or hand-written patterns decide). 決して～ない -> [[[けっして, 決して], [ない, ませ, ず, ぬ]]]."""
    if point in _NPP:
        return _NPP[point]
    o = grammar_overrides().get(point) or {}
    forms = None if o.get("require") is not None or o.get("sigs_add") else grammar_name_forms(point)
    out = None
    if forms and all(len(f) >= 2 for f in forms):
        out = []
        for parts in forms:
            row = []
            for x in parts:
                read = _kana("".join(t[1] for t in tokenize(x, SplitMode.A)))
                alts = {_kana(x), read}
                for a in list(alts):
                    if a.endswith("ない"):          # the ending inflects: 決して行きません / 行かず / 行かぬ / 行かなかった
                        alts |= {a[:-2] + "な", a[:-2] + "ませ", a[:-2] + "ず", a[:-2] + "ぬ"}
                    st = _anchor_stem(a)
                    if len(st) >= 2:
                        alts.add(st)
                row.append({a.translate(_UNVOICE) for a in alts if a})
            out.append(row)
    _NPP[point] = out
    return out


def name_parts_present(point, text, toks=None):
    """別に〜ない / も～ば～も / のはXの方だ: every part of one of the point's written forms is in the sentence, as written
    or as read (べつに = 別に, たとえ = 仮令), ignoring dakuten (ても / でも) and letting ない inflect (ません, ず)."""
    forms = _npp_forms(point)
    if not forms:
        return True
    hay = {_kana(text).translate(_UNVOICE)}
    if toks is not None:
        hay.add(_kana("".join(t[1] for t in toks)).translate(_UNVOICE))
    return any(all(any(a in h for a in alts for h in hay) for alts in row) for row in forms)


def find_parts(keys, sig, max_gap=12, start=0):
    """Match each part in order; parts after the first may start up to max_gap tokens later. start: where the first
    part may begin (match_grammar tries the next place when the first one is a look-alike)."""
    out = []
    for n, part in enumerate(sig):
        part = [_same_key(k) for k in part]          # signatures cached before 事/こと were made the same
        L = len(part)
        hi = len(keys) - L + 1 if n == 0 else min(len(keys) - L + 1, start + max_gap + 1)
        for i in range(start, hi):
            if keys[i:i + L] == part:
                out.append((i, i + L))
                start = i + L
                break
        else:
            return None
    return out



# ---------------------------------------------------------------- patterns for points whose notes mark no span

def grammar_name_forms(point):
    """Written forms of a point, each as a list of parts: たとえ〜ても -> [[たとえ, ても]]; ほか(に)は -> ほかは, ほかには."""
    name = re.sub(r"\[.*?\]|[①-⑳]", "", point.split(" · ")[0])
    name = re.sub(r"・・+|･･+|…+", "〜", name)      # まるで・・・ようだ: a gap, not three alternatives
    out = []
    for alt in re.split(r"[・／/、,]", name):
        opt = re.findall(r"[（(](.*?)[)）]", alt)
        variants = {re.sub(r"[（(].*?[)）]", "", alt)}
        if opt and len(opt) <= 2:
            for keep in itertools.product([0, 1], repeat=len(opt)):
                it = iter(keep)
                variants.add(re.sub(r"[（(](.*?)[)）]", lambda m: m.group(1) if next(it) else "", alt))
        for v in variants:
            if re.fullmatch(r"[ぁ-ゖー「」]+", v):
                v = v.replace("ー", "〜")      # よりーのほうが: ー stands for the gap in kana-only names
            parts = [re.sub(r"[^ぁ-ゖァ-ヺー一-龯々]", "", x) for x in re.split(r"[〜～~…+＋\s]+|・・・+", v)]
            parts = [x for x in parts if x]
            if parts:
                out.append(parts)
                j = [x.replace("では", "じゃ") for x in parts]
                if j != parts:
                    out.append(j)
    return out


_SIG_CTX = ("", "食べ", "猫", "食べれ", "猫の")
_CONTENT = ("動詞", "名詞", "形容詞")
_ATTACH = ("動詞", "形容詞", "助動詞", "接尾辞")


def _sig_part(x, ctx):
    """One part as token keys. ctx puts a word in front so a part that leans on one tokenizes as in real text:
    食べ + てから (not て = つう), 猫 + がする (not 賀する), 猫の + せいで. Only the part's own tokens are kept."""
    if ctx == "食べ" and x[0] not in "てでたちじな":
        return None
    if ctx == "食べれ" and x[0] != "ば":
        return None
    if ctx == "猫" and x[0] not in "がにをはでとのもへやよかけ":
        return None
    out = []
    for t in tokenize(ctx + x, SplitMode.A):
        if t[5] >= len(ctx):
            out.append(grammar_key(t))
        elif t[6] > len(ctx):
            return None       # the word in front swallowed part of it
    return [_same_key(k) for k in out] or None


def _one_word(sig):
    """The content word of a one-word pattern (すぎる, 出す), else None."""
    flat = [k for part in sig for k in part]
    return flat[0] if len(flat) == 1 and flat[0].split("/")[1] in _CONTENT else None


def _attached(keys_toks, sig):
    """In how many examples a one-word pattern follows a verb / adjective (食べ|すぎる), i.e. is used as grammar."""
    n = 0
    for ks, ts in keys_toks:
        sp = find_parts(ks, sig)
        if sp and sp[0][0] > 0 and ts[sp[0][0] - 1][4] in _ATTACH:
            n += 1
    return n


def derive_sigs(point, examples):
    """Signatures for a point whose notes mark no span: its written forms as tokens, kept when they show up in the
    point's own example sentences. Each part gets its own context word (とても + 食べ|ない); a form whose ending
    inflects is shortened a token at a time (ではない -> では); a trailing ない also tries ず (ません, ずに).
    A one-word pattern (すぎる) is kept only when the examples use it after a verb or adjective."""
    toks_ex = [tokenize(x, SplitMode.A) for x in examples]
    exk = [([grammar_key(t) for t in ts], ts) for ts in toks_ex]
    found = []
    for parts in grammar_name_forms(point):
        opts = []
        for x in parts:
            o = []
            for ctx in _SIG_CTX:
                t = _sig_part(x, ctx)
                if t and t not in o:
                    o.append(t)
            opts.append(o)
        if not all(opts):
            continue
        for toks in itertools.islice(itertools.product(*opts), 24):
            toks = list(toks)
            variants = [toks]
            if toks[-1][-1] == "ない/助動詞":
                variants.append(toks[:-1] + [toks[-1][:-1] + ["ず/助動詞"]])
            for tk in variants:
                for trim in range(0, 3):
                    last = tk[-1][:len(tk[-1]) - trim] if trim else tk[-1]
                    cut = tk[-1][-trim:] if trim else []
                    if not last or (trim and (len(last) < 2 or tk[-1][-trim].split("/")[1] not in ("動詞", "形容詞", "助動詞")
                                              or any(k in ("ない/助動詞", "ず/助動詞") for k in cut))):
                        break     # only an inflecting ending is dropped, never a particle (というと ≠ という) or the
                                  # negation itself (てくれない ≠ てくれる, ことはない ≠ ことは)
                    sig = tk[:-1] + [last]
                    flat = [k for part in sig for k in part]
                    if len(flat) == 1 and len(flat[0].split("/")[0]) < 2:
                        break
                    hits = sum(1 for k, _ in exk if find_parts(k, sig))
                    w = _one_word(sig)
                    if w and w.split("/")[1] != "名詞" and _attached(exk, sig) < max(2, len(exk) / 2):
                        break     # a plain verb (見える) isn't grammar; すぎる / 出す after a verb is
                    if w and w.split("/")[1] == "名詞" and hits < max(2, len(exk) / 2):
                        break     # a noun-like word (一応, 必要) only when it's in most of the examples
                    if hits:
                        found.append((trim, -hits, sig))
                        break
    found.sort(key=lambda t: (t[0], t[1]))
    seen, out = set(), []
    for trim, h, sig in found:
        key = str(sig)
        if key not in seen:
            seen.add(key)
            out.append(sig)
    return out[:6]

_PARTS_CACHE = {}


def _parts(p):
    """Cached: related_points() compares one point with every other one (the grammar pack does that for all of them)."""
    r = _PARTS_CACHE.get(p)
    if r is None:
        if len(_PARTS_CACHE) > 20000:
            _PARTS_CACHE.clear()
        r = _PARTS_CACHE[p] = frozenset(_parts_raw(p))
    return r


def _parts_raw(p):
    p = re.sub(r"[（(].*?[)）]", "", p.split(" · ")[0])
    p = p.replace("〜", "").replace("～", "").replace("~", "").replace(" ", "")
    return {re.sub(r"[①-⑳\d]+$", "", x.strip()) for x in re.split(r"[・／/、,]", p) if x.strip()}


def related_points(point, limit=8):
    mine = _parts(point)
    out = []
    for q, e in IX.points.items():
        if q == point or q.replace("～", "〜").replace("~", "〜") == point.replace("～", "〜").replace("~", "〜"):
            continue      # the same point spelled with a different tilde
        qp = _parts(q)
        if mine & qp or any(len(a) >= 2 and (a in b or b in a) for a in mine for b in qp if len(b) >= 2):
            out.append((-len(e["notes"]), q))
    out.sort()
    return [{"point": q, "level": IX.points[q]["level"], "meaning": IX.points[q]["meaning"]} for _, q in out[:limit]]


# ---------------------------------------------------------------- 🔎 grammar dictionary (search like Bunpro's library)
_GSEARCH = {"key": None, "items": []}
REF = {}            # Hanabira points that aren't in your deck (reference only): name -> {level, meaning, explain, formation, examples, title}


def _kana(s):
    """Katakana → hiragana, NFKC, lowercase: so ものの / モノノ / ﾓﾉﾉ all match."""
    s = unicodedata.normalize("NFKC", s or "").lower()
    return "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in s)


def grammar_search_index():
    key = (len(IX.points), IX.built)
    if _GSEARCH["key"] == key:
        return _GSEARCH["items"]
    items, seen_core = [], {}
    for name, e in IX.points.items():
        base = name.split(" · ")[0]
        it = {"point": name, "level": e.get("level") or "", "meaning": e.get("meaning") or "", "extra": bool(e.get("extra")),
              "pattern": e.get("extra") == "pattern", "ref": False, "notes": len(e.get("notes") or []), "romaji": "", "alias": ""}
        items.append(it)
        seen_core.setdefault(_gcore(base), it)
    REF.clear()
    for lv in ("N5", "N4", "N3", "N2", "N1"):
        f = EXTRA_DIR / f"grammar_{lv}.json"
        if not f.exists():
            continue
        for x in json.loads(f.read_text(encoding="utf-8")):
            title = x.get("title") or ""
            romaji = " ".join(re.findall(r"[\(（]([^)）]*)[)）]", title))
            jp = re.sub(r"[\(（][^)）]*[)）]", "", title).strip()
            core = _gcore(title)
            hit = seen_core.get(core) or next((v for k, v in seen_core.items() if len(k) >= 2 and len(core) >= 2 and (k == core)), None)
            if hit:                       # the same point is in your deck: add Hanabira's romaji/English as search words
                hit["romaji"] = (hit["romaji"] + " " + romaji).strip()
                hit["alias"] = (hit["alias"] + " " + (x.get("short_explanation") or "") + " " + jp).strip()
                continue
            name = jp or title
            if name in IX.points or name in REF:
                continue
            REF[name] = {"level": lv, "meaning": (x.get("short_explanation") or "").strip(), "explain": x.get("long_explanation") or "",
                         "formation": x.get("formation") or "", "examples": [{"jp": e.get("jp", ""), "en": e.get("en", "")} for e in (x.get("examples") or [])[:4]],
                         "title": title}
            items.append({"point": name, "level": lv, "meaning": REF[name]["meaning"], "extra": False, "ref": True, "notes": 0,
                          "romaji": romaji, "alias": ""})
    for it in items:
        it["_jp"] = _kana(it["point"] + " " + it["alias"])
        it["_en"] = (it["meaning"] + " " + it["alias"]).lower()
        it["_ro"] = it["romaji"].lower().replace("~", " ").replace("～", " ")
    _GSEARCH.update(key=key, items=items)
    return items


def grammar_search(q, limit=40):
    q0 = (q or "").strip()
    if not q0:
        return []
    qk = _kana(q0).replace("〜", "").replace("～", "").replace("~", "").strip()
    is_jp = bool(re.search(r"[぀-ヿ一-鿿]", qk))
    words = [w for w in re.split(r"\s+", qk) if w]
    out = []
    for it in grammar_search_index():
        name = _kana(it["point"]).replace("〜", "").replace("～", "")
        sc = 0
        if is_jp:
            if name == qk: sc = 100
            elif name.startswith(qk): sc = 80
            elif qk in name: sc = 60
            elif qk in it["_jp"]: sc = 40
        else:
            en, ro, mn = it["_en"], it["_ro"], it["meaning"].lower()
            if all(re.search(r"\b" + re.escape(w), mn) for w in words): sc = (78 if mn.startswith(qk) else 70) if re.search(r"\b" + re.escape(qk), mn) else 55
            elif all(re.search(r"\b" + re.escape(w), en) for w in words): sc = 42
            elif ro and all(w in ro for w in words): sc = 65 if ro.replace(" ", "").startswith(qk.replace(" ", "")) else 45
        if sc:
            lvl = {"N5": 5, "N4": 4, "N3": 3, "N2": 2, "N1": 1}.get(it["level"], 0)
            out.append((-(sc + (3 if not it["ref"] else 0)), -lvl, len(it["point"]), it))
    out.sort(key=lambda x: x[:3])
    return [{k: v for k, v in x[3].items() if not k.startswith("_")} for x in out[:limit]]


def grammar_detail(point, info=None, ctx=None):
    """The grammar card. info: {noteId: notesInfo row} fetched in bulk beforehand (grammar pack build) instead of one
    AnkiConnect call per point; ctx: {"seen", "weak", "hidden"} computed once for many points."""
    ctx = ctx or {}
    seen_c = ctx["seen"] if "seen" in ctx else None
    hidden_s = ctx["hidden"] if "hidden" in ctx else None
    e = IX.points.get(point)
    if not e and point in REF:
        x = REF[point]
        expl = (f"<p>{html.escape(x['explain'])}</p>" if x["explain"] else "") + (f"<p><b>Formation:</b> {html.escape(x['formation'])}</p>" if x["formation"] else "")
        with db() as c:
            lib = c.execute("SELECT COALESCE(SUM(n),0), COUNT(*) FROM grammar_lib WHERE point=?", (point,)).fetchone()
        return {"point": point, "level": x["level"], "meaning": x["meaning"], "seen": 0, "weak": None, "hidden": False, "extra": True,
                "ref": True, "source": "Hanabira (hanabira.org, CC BY 4.0) — not in your deck and not highlighted in the reader",
                "explain": expl, "examples": [{"jp": ex["jp"], "spans": [], "en": ex["en"], "nid": None} for ex in x["examples"]],
                "notes": 0, "reviewed": 0, "related": [], "lib": lib[0], "books": lib[1], "lib_examples": []}
    if not e:
        return None
    with db() as c:
        lib = c.execute("SELECT COALESCE(SUM(n),0), COUNT(*) FROM grammar_lib WHERE point=?", (point,)).fetchone()
    libinfo = {"lib": lib[0], "books": lib[1], "lib_examples": grammar_lib_examples(point)}
    if e.get("extra") == "pattern":
        x = PATTERNS.get(point, {})
        expl = "".join(f"<p>{html.escape(t)}</p>" for t in (x.get("explain") or "").split("\n") if t.strip())
        if x.get("formation"):
            expl += f"<p><b>Formation:</b> {html.escape(x['formation'])}</p>"
        if x.get("contrast"):
            expl += f"<p><b>Compare:</b> {html.escape(x['contrast'])}</p>"
        return {"point": point, "level": "", "meaning": e["meaning"], "seen": (seen_c if seen_c is not None else seen_counts()).get(point, 0),
                "weak": None, "hidden": point in (hidden_s if hidden_s is not None else hidden_grammar()), "extra": True, "pattern": True,
                "source": "📌 Pattern " + ("you saved from Ask AI" if x.get("source") == "saved" else "found in your books") + " · written by Claude · not in Anki",
                "explain": expl, "examples": [{"jp": ex["jp"], "spans": [], "en": ex.get("en", ""), "nid": None} for ex in x.get("examples", [])],
                "notes": 0, "reviewed": 0, "related": related_points(point), **libinfo}
    if e.get("extra"):
        x = EXTRA.get(point, {})
        expl = "".join(f"<p>{html.escape(t)}</p>" for t in [x.get("explain", "")] if t)
        if x.get("formation"):
            expl += f"<p><b>Formation:</b> {html.escape(x['formation'])}</p>"
        return {"point": point, "level": e["level"], "meaning": e["meaning"], "seen": (seen_c if seen_c is not None else seen_counts()).get(point, 0),
                "weak": None, "hidden": point in (hidden_s if hidden_s is not None else hidden_grammar()), "extra": True, "source": "Hanabira (hanabira.org, CC BY 4.0)",
                "explain": expl, "examples": [{"jp": ex["jp"], "spans": [], "en": ex["en"], "nid": None} for ex in x.get("examples", [])],
                "notes": 0, "reviewed": 0, "related": related_points(point), **libinfo}
    if info is None:
        info = notes_info(e["notes"][:40])
    else:
        info = [info[i] for i in e["notes"][:40] if i in info]
    best, examples = None, []
    for n in info:
        v = note_view({k: x["value"] for k, x in n["fields"].items()})
        if v["explain"] and (best is None or len(v["explain"]) > len(best["explain"])):
            best = v
        if len(examples) < 3:
            jp, spans = highlighted(v["jp_html"])
            examples.append({"jp": jp, "spans": spans, "en": plain(v["en"]), "nid": n["noteId"]})
    best = best or (note_view({k: x["value"] for k, x in info[0]["fields"].items()}) if info else {})
    seen = (seen_c if seen_c is not None else seen_counts()).get(point, 0)
    return {"point": point, "level": e["level"], "meaning": e["meaning"] or best.get("meaning", ""), "seen": seen,
            "weak": (ctx["weak"] if "weak" in ctx else weak_state()["points"]).get(point),
            "hidden": point in (hidden_s if hidden_s is not None else hidden_grammar()),
            "explain": best.get("explain", ""), "examples": examples, "notes": len(e["notes"]),
            "reviewed": e["reviewed"], "related": related_points(point), **libinfo}


# ---------------------------------------------------------------- kanji mnemonic

_KDET = {}            # kanji → (time, card details): Anki can take up to a minute to answer when macOS has it napping
_KDET_TTL = 30 * 60


def kanji_detail(k, fresh=False):
    """The kanji pop-up. Asks Anki for the card (4 s at most); remembers it for 30 min. If Anki doesn't answer in
    time, the last copy (however old) or the dictionary's own info, so the pop-up never hangs."""
    hit = _KDET.get(k)
    if hit and not fresh and time.time() - hit[0] < _KDET_TTL:
        return {**hit[1], "status": IX.kanji.get(k, hit[1].get("status", "missing"))}
    try:
        d = _kanji_card(k)
    except (OSError, TimeoutError) as ex:           # Anki asleep / busy / closed
        print("kanji pop-up: Anki didn't answer:", ex)
        if hit:
            return {**hit[1], "status": IX.kanji.get(k, hit[1].get("status", "missing")), "stale": True}
        try:
            dk = dict_kanji(k)
        except Exception:  # noqa: BLE001
            dk = {}
        return {"k": k, "status": IX.kanji.get(k, "missing"), **dk, "anki_slow": True}
    _KDET[k] = (time.time(), d)
    return d


def _kanji_card(k):
    ids = anki("findNotes", _timeout=4, query=f'"note:{CFG["kanji_note_type"]}" "{CFG["kanji_field"]}:{k}"')
    if not ids:
        return {"k": k, "status": "missing", **dict_kanji(k)}
    f = {a: b["value"] for a, b in anki("notesInfo", _timeout=4, notes=ids[:1])[0]["fields"].items()}
    mn, readings, parts = [], {}, []
    try:
        st = json.loads(f.get("Structured") or "{}")
        readings = st.get("readings", {})
        parts = [{"c": p.get("c"), "gloss": p.get("gloss")} for p in st.get("parts", [])]
        for m in st.get("mnemonics", []):
            if m.get("src") != "mine" and m.get("lang", "en") != "en":
                continue
            mn.append({"mine": m.get("src") == "mine", "text": m.get("text", ""), "author": m.get("author", "")})
    except json.JSONDecodeError:
        pass
    if not mn:
        mn = [{"mine": False, "text": plain(f.get(x, "")), "author": ""} for x in ("Koohii Story 1", "Koohii Story 2")
              if plain(f.get(x, ""))]
    mn.sort(key=lambda m: not m["mine"])
    try:
        strokes = [x for x in json.loads(f.get("Stroke Data") or "[]") if isinstance(x, str)]
    except json.JSONDecodeError:
        strokes = []
    words = []
    try:
        for row in json.loads(f.get(CFG.get("kanji_vocab_field", "Vocab")) or "[]")[:16]:
            if len(row) >= 3 and plain(row[0]):
                words.append({"w": plain(row[0]), "r": plain(row[1]), "m": plain(row[2])[:90],
                              "lv": JLPT_WORDS.get(plain(row[0]))})
    except (json.JSONDecodeError, TypeError):
        pass
    return {"k": k, "status": IX.kanji.get(k, "missing"), "keyword": plain(f.get("Keyword", "")), "words": words, "strokes": strokes,
            "jlpt": plain(f.get("JLPT Level", "")), "nstrokes": plain(f.get("Number of Strokes", "")),
            "on": plain(f.get("Onyomi", "")), "kun": plain(f.get("Kunyomi", "")), "readings": readings,
            "parts": parts, "mnemonics": mn[:4], "nid": ids[0]}


def kanji_reviews(nid):
    """Your Anki history for one kanji note (fresh, never cached): times reviewed, times forgotten, current interval.
    Suspended and not-yet-started cards (the writing card) are left out."""
    info = anki("cardsInfo", _timeout=4, cards=anki("findCards", _timeout=4, query=f"nid:{int(nid)}"))
    live = [c for c in info if c["queue"] != -1 and c["type"] != 0]
    last = 0
    if live:
        try:
            revs = anki("getReviewsOfCards", _timeout=4, cards=[str(c["cardId"]) for c in live])
            last = max((r["id"] for v in revs.values() for r in v), default=0)
        except (OSError, TimeoutError, RuntimeError):
            pass
    return {"cards": len(live), "reps": sum(c["reps"] for c in live), "lapses": sum(c["lapses"] for c in live),
            "interval": max((c["interval"] for c in live), default=0),
            "learning": any(c["type"] in (1, 3) for c in live),
            "last": time.strftime("%Y-%m-%d", time.localtime(last / 1000)) if last else None}


def kanji_reset(nid, k=""):
    """↺ Reset: this kanji's started cards become new again (Anki's Forget). With Anki's default "restore original
    position" it goes back to its place in the deck order, so it's one of the next new kanji you learn."""
    info = anki("cardsInfo", cards=anki("findCards", query=f"nid:{int(nid)}"))
    ids = [c["cardId"] for c in info if c["queue"] != -1 and c["type"] != 0]
    if ids:
        if os.environ.get("YOMU_ANKI_DRY_WRITES"):
            with open(DATA / "anki_dry_writes.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": time.time(), "action": "forgetCards", "params": {"cards": ids}}) + "\n")
        else:
            anki("forgetCards", cards=ids)
    _KDET.pop(k, None)
    return {"ok": True, "cards": len(ids)}


def dict_kanji(k):
    """Meaning and readings for a kanji that isn't in your deck (YomiLens' offline dictionary)."""
    try:
        r = dict_con().execute("SELECT onyomi, kunyomi, meanings FROM kanji WHERE character=? LIMIT 1", (k,)).fetchone()
    except sqlite3.Error:
        r = None
    if not r:
        return {"on": "", "kun": "", "keyword": "", "meanings": []}
    try:
        means = json.loads(r[2]) if (r[2] or "").startswith("[") else [x.strip() for x in (r[2] or "").split(",")]
    except json.JSONDecodeError:
        means = [r[2]]
    means = [re.sub(r"^🔑\s*", "", plain(str(m))) for m in means if m][:6]
    on = "、".join(x for x in (r[0] or "").split() if x)
    kun = "、".join(x for x in (r[1] or "").split() if x)
    return {"on": on, "kun": kun, "keyword": means[0] if means else "", "meanings": means}


# ---- ＋ Anki: a sentence you read becomes a card in your sentence deck (you confirm each one)
RED = '<span style="color: rgb(170, 0, 0);">{}</span>'


def anki_furigana(text, mreadings=None):
    """宿題を忘れた -> ' 宿題[しゅくだい]を 忘[わす]れた' (Anki's furigana format: a space before each reading run)."""
    out = []
    for t in apply_reading_fixes(tokenize(text), mreadings or {}):
        s, rd = t[0], t[1]
        if not has_kanji(s) or not rd or all(ch in NUMERALS for ch in s):
            out.append(s)
            continue
        for base, r in ruby_parts(s, rd):
            out.append(f" {base}[{r}]" if r and has_kanji(base) else base)
    return "".join(out).strip()


def _search_text(text):
    return re.sub(r'["\\*_:()]', " ", text).strip()


def anki_sentence_exists(text):
    deck = CFG.get("sentence_deck")
    if not deck:
        return []
    core = re.sub(r"[「」『』（）()\s。、！？!?…]", "", text)
    if len(core) < 4:
        return []
    return anki("findNotes", query=f'"deck:{deck}" "{_search_text(core[:40])}"')


def anki_sentence_add(b):
    deck, model = CFG.get("sentence_deck"), CFG.get("sentence_note_type")
    if not deck or not model:
        raise RuntimeError('set "Deck for new sentence cards" in ⚙ Settings → Anki')
    text = (b.get("text") or "").strip()
    if not text:
        raise RuntimeError("empty sentence")
    hl = (b.get("highlight") or "").strip()
    shown = html.escape(text)
    if hl and hl in text:
        shown = html.escape(text).replace(html.escape(hl), RED.format(html.escape(hl)), 1)
    fields = {CFG["sentence_field_text"]: shown}
    if CFG.get("sentence_field_reading"):
        rd = html.escape(anki_furigana(text, b.get("readings") or {}))
        if hl and hl in text:
            hr = html.escape(anki_furigana(hl, b.get("readings") or {}))
            rd = rd.replace(hr, RED.format(hr), 1) if hr in rd else rd
        fields[CFG["sentence_field_reading"]] = rd
    if CFG.get("sentence_field_meaning"):
        en = html.escape((b.get("english") or "").strip())
        fields[CFG["sentence_field_meaning"]] = en
    tags = list(CFG.get("sentence_tags") or [])
    point, lv = (b.get("point") or "").strip(), None
    if point:
        tags.append(re.sub(r"\s+", "_", point.split(" · ")[0]))
        lv = IX.points.get(point, {}).get("level")
        if lv:
            tags.append(lv)
    note = {"deckName": sentence_subdeck(deck, lv if point else None), "modelName": model, "tags": tags,
            "options": {"allowDuplicate": bool(b.get("force"))}, "fields": fields}
    audio = False
    clip = b.get("clip") or {}
    if CFG.get("sentence_audio_field") and clip:
        # the real voice: the audiobook narrator or the anime line (and a screenshot of the scene)
        import base64
        src = None
        with db() as c:
            if clip.get("book") is not None:
                r = c.execute("SELECT path FROM book_audio WHERE text_id=? AND part=?", (int(clip["book"]), int(clip.get("part", 0)))).fetchone()
                src = Path(r[0]) if r else None
            elif clip.get("media") is not None:
                r = media_row(c, int(clip["media"]))
                src = media_file(r) if r else None
        if src and src.exists():
            mp3, jpg = media_clip(src, clip["t0"], clip["t1"], image=clip.get("media") is not None)
            if mp3:
                tag = hashlib.sha1(f"{src}{clip['t0']}".encode()).hexdigest()[:16]
                note["audio"] = [{"data": base64.b64encode(mp3).decode(), "fields": [CFG["sentence_audio_field"]], "filename": f"yomu_{tag}.mp3"}]
                audio = "voice"
                if jpg:
                    try:
                        fields_ = anki("modelFieldNames", modelName=model)
                        imgf = CFG.get("sentence_field_image") or next((f for f in fields_ if re.search(r"image|picture|screenshot|画像", f, re.I)), None)
                    except Exception:  # noqa: BLE001
                        imgf = None
                    imgf = imgf or CFG.get("sentence_field_meaning")      # no picture field: it goes under the English
                    if imgf:
                        note["picture"] = [{"data": base64.b64encode(jpg).decode(), "fields": [imgf], "filename": f"yomu_{tag}.jpg"}]
                srcline = str(clip.get("source") or "").strip()[:200]
                mf = CFG.get("sentence_field_meaning")
                if srcline and mf:      # where the line came from: series · episode · time
                    fields[mf] = (fields.get(mf, "") + f'<div style="color:#888;font-size:.8em;margin-top:6px">🎬 {html.escape(srcline)}</div>')
    if CFG.get("sentence_audio_field") and b.get("audio", True) and not audio:
        try:
            import base64
            wav = synth(text)
            note["audio"] = [{"data": base64.b64encode(wav).decode(), "fields": [CFG["sentence_audio_field"]],
                              "filename": f"yomu_{hashlib.sha1(text.encode()).hexdigest()[:16]}.wav"}]
            audio = True
        except OSError:
            pass                 # VOICEVOX not running: the card is added without sound
    nid = anki("addNote", note=note)
    return {"id": nid, "deck": deck, "tags": tags, "audio": audio}


def kanji_add(k):
    """In the deck: make its cards due today (unsuspending them), like a "review now" button.
    Not in the deck: add a new kanji note (fields Keyword/English/Onyomi/Kunyomi if your note type has them) with the dictionary's meaning and readings, due today."""
    model, field = CFG["kanji_note_type"], CFG["kanji_field"]
    only = f' card:{CFG["kanji_card"]}' if CFG.get("kanji_card") else ""      # your study card only, never the flipped Recall card
    cards = anki("findCards", query=f'"note:{model}" "{field}:{k}"{only}')
    created = False
    if not cards:
        if not CFG.get("kanji_deck"):
            raise RuntimeError('set "kanji_deck" in config.json to add new kanji cards')
        d = dict_kanji(k)
        anki("addNote", note={"deckName": CFG["kanji_deck"], "modelName": model, "tags": ["reader-added"],
                              "options": {"allowDuplicate": False},
                              "fields": {field: k, "Keyword": d["keyword"], "English": ", ".join(d["meanings"]),
                                         "Onyomi": d["on"], "Kunyomi": d["kun"]}})
        cards = anki("findCards", query=f'"note:{model}" "{field}:{k}"{only}')
        created = True
        if only:      # a new note brings its Recall card too: suspended, like the rest of your deck
            other = anki("findCards", query=f'"note:{model}" "{field}:{k}" -card:{CFG["kanji_card"]}')
            if other:
                anki("suspend", cards=other)
    if not cards:
        raise RuntimeError("couldn't find the card after adding it")
    anki("unsuspend", cards=cards)
    anki("setDueDate", cards=cards, days="0")
    return {"k": k, "created": created, "cards": len(cards)}


def kanji_known(k):
    """✓ I know it: you know this kanji though your deck hasn't taught it yet. Marked known in the reader, and in Anki its
    NEW card(s) become review cards due in 25–40 days with a ~month interval (a check-in, not a lesson; Good then spaces it out) and get the tag reader-known.
    Cards you've already studied are left as they are."""
    with db() as c:
        c.execute("INSERT OR REPLACE INTO words(word, state, ts) VALUES(?,?,?)", (k, "known", time.time()))
    model, field = CFG["kanji_note_type"], CFG["kanji_field"]
    only = f' card:{CFG["kanji_card"]}' if CFG.get("kanji_card") else ""      # never wake the flipped Recall card
    new = anki("findCards", query=f'"note:{model}" "{field}:{k}" is:new{only}')
    if new:
        anki("unsuspend", cards=new)
        anki("setDueDate", cards=new, days="25-40!")
        notes = sorted({n for n in anki("cardsToNotes", cards=new)})
        if notes:
            anki("addTags", notes=notes, tags="reader-known")
        IX.kanji[k] = "studied"
    return {"k": k, "cards": len(new)}


# ---------------------------------------------------------------- audio

def speech_text(sentence):
    """What VOICEVOX should read: no brackets, dashes as a pause, ……  as a pause."""
    s = re.sub(r"[「」『』【】（）()]", "", sentence)
    s = re.sub(r"[―─—]{1,}", "、", s)
    s = re.sub(r"…+|‥+", "、", s)
    s = re.sub(r"、+", "、", s)
    # numbers written digit by digit in kanji: 一〇〇 / 二〇〇一年 / 一五枚 -> 100 / 2001年 / 15枚
    s = re.sub(r"[〇一二三四五六七八九]{2,}(?=[" + "".join(sorted(COUNTERS)) + r"㎞％%ヵカ ]|$)|[〇一二三四五六七八九]*〇[〇一二三四五六七八九]*",
               lambda m: m.group(0).translate(str.maketrans("〇一二三四五六七八九", "0123456789")) if len(m.group(0)) > 1 else m.group(0), s)
    # 宛 after a number or counter is ずつ (２回宛, 一人宛); VOICEVOX would say あて
    s = re.sub(r"([0-9０-９〇一二三四五六七八九十百千万" + "".join(sorted(COUNTERS)) + r"])宛", r"\1ずつ", s)
    return s.strip("、 ")


def _voice(sentence):
    is_dialogue = sentence.startswith(("「", "『"))
    spk = CFG["dialogue_speaker"] if is_dialogue else CFG["speaker"]
    text = speech_text(sentence)
    AUDIO_CACHE.mkdir(parents=True, exist_ok=True)
    return spk, text, AUDIO_CACHE / f"{hashlib.sha1(f'{spk}:{text}'.encode()).hexdigest()[:16]}"


def audio_query(spk, text, key):
    """VOICEVOX's plan for the sentence (sounds + their lengths), cached next to the wav."""
    f = key.with_suffix(".json")
    if f.exists():
        return f.read_bytes()
    q = urllib.request.urlopen(urllib.request.Request(
        f"{CFG['voicevox_url']}/audio_query?" + urllib.parse.urlencode({"text": text, "speaker": spk}), data=b"",
        method="POST"), timeout=60).read()
    f.write_bytes(q)
    return q


def synth(sentence):
    spk, text, key = _voice(sentence)
    path = key.with_suffix(".wav")
    if path.exists():
        try:
            os.utime(path)          # used now: the 2-day clean-up keeps it
        except OSError:
            pass
    else:
        base = CFG["voicevox_url"]
        q = audio_query(spk, text, key)
        wav = urllib.request.urlopen(urllib.request.Request(
            f"{base}/synthesis?speaker={spk}", data=q, method="POST",
            headers={"Content-Type": "application/json"}), timeout=120).read()
        path.write_bytes(wav)
    return path.read_bytes()


_SMALL = set("ゃゅょぁぃぅぇぉゎャュョァィゥェォヮ")


def _moras(kana):
    return sum(1 for ch in kana if ch not in _SMALL and ch not in "・ 　")


def audio_marks(sentence):
    """When each word is spoken: [{b, e, t0, t1}] with b/e = character offsets in the sentence and
    t0/t1 = seconds into the audio. Built from VOICEVOX's sound lengths, word by word."""
    spk, text, key = _voice(sentence)
    q = json.loads(audio_query(spk, text, key))
    speed = q.get("speedScale") or 1
    t, times, aps = q.get("prePhonemeLength", 0.1), [], []      # aps: (first mora, end mora, t0, t1) per accent phrase
    for ap in q["accent_phrases"]:
        m0, t0 = len(times), t
        for m in ap["moras"]:
            d = (m.get("consonant_length") or 0) + (m.get("vowel_length") or 0)
            times.append((t, t + d)); t += d
        aps.append((m0, len(times), t0, t))
        if ap.get("pause_mora"):
            t += ap["pause_mora"].get("vowel_length") or 0
    words = [(tk[5], tk[6], _moras(tk[1])) for tk in tokenize(sentence)
             if tk[4] not in ("補助記号", "空白") and re.search(r"[\u3040-\u30ff\u4e00-\u9fff0-9０-９a-zA-Z]", tk[0])]
    total, M = sum(w[2] for w in words), len(times)
    if not total or not M:
        return {"marks": [], "duration": t / speed}
    out, cum, wm = [], 0, []
    for b, e, n in words:
        i0, i1 = round(cum * M / total), round((cum + n) * M / total)
        cum += n
        wm.append((b, e, (i0 + i1) / 2))
        if i1 > i0:
            out.append({"b": b, "e": e, "t0": round(times[i0][0] / speed, 3), "t1": round(times[i1 - 1][1] / speed, 3)})
    # 🗣 chunks for shadowing: VOICEVOX's accent phrases (文節-like), with the words whose sounds fall inside each
    phrases = []
    for m0, m1, t0, t1 in aps:
        ws = [(b, e) for b, e, mid in wm if m0 <= mid < m1 or (m1 == M and mid >= m1)]
        ph = {"t0": round(t0 / speed, 3), "t1": round(t1 / speed, 3)}
        if ws:
            ph.update(b=min(w[0] for w in ws), e=max(w[1] for w in ws))
        phrases.append(ph)
    return {"marks": out, "phrases": phrases, "duration": round((t + q.get("postPhonemeLength", 0.1)) / speed, 3)}


AUDIO_PREP_DAYS = 2
_LISTENING = AUDIO_CACHE / ".listening"       # touched by every voice you ask for (read-aloud, shadowing, 🔊)


def voice_mark_listening():
    try:
        AUDIO_CACHE.mkdir(parents=True, exist_ok=True); _LISTENING.touch()
    except OSError:
        pass


def voice_wait_turn(max_s=180):
    """Background voice work (phone bundles, chapter preparation) waits while you're listening: VOICEVOX does one
    sentence at a time, so your sentence never queues behind 400 word recordings."""
    t0 = time.time()
    while time.time() - t0 < max_s:
        try:
            if time.time() - _LISTENING.stat().st_mtime > 10:
                return
        except OSError:
            return
        time.sleep(1)


def on_battery():
    try:
        return "Battery Power" in subprocess.run(["pmset", "-g", "ps"], capture_output=True, text=True, timeout=5).stdout
    except Exception:  # noqa: BLE001
        return False


def audio_prepare_once():
    """🔊 The voice is ready before you get there: for the books you're reading (Japanese), VOICEVOX audio for the rest of
    the current chapter and the next one, capped at about 2 days of your reading (7-day average). Audio of finished
    chapters, and anything not used for 2 days, is deleted (word clips and phone bundles are kept: they live elsewhere)."""
    with db() as c:
        daily = c.execute("SELECT COUNT(*) FROM reads WHERE ts > ?", (time.time() - 7 * 86400,)).fetchone()[0] / 7
        budget = int(max(300, daily * AUDIO_PREP_DAYS))
        books = c.execute("""SELECT id, kind, chapter, position FROM texts WHERE status='in_progress' AND kind IN ('book','text')
                             AND (removed IS NULL OR removed = 0) AND COALESCE(lang,'ja')='ja' ORDER BY updated DESC LIMIT 3""").fetchall()
        plan, keep = [], set()
        for n, b in enumerate(books):
            ch = b["chapter"] or 0
            p = c.execute("SELECT idx FROM positions WHERE text_id=? AND chapter=?", (b["id"], ch)).fetchone()
            cur_ch = chapter_sentences(c, b["id"], ch)
            nxt = chapter_sentences(c, b["id"], ch + 1) if b["kind"] in MULTI else []
            ahead = (cur_ch[(p["idx"] if p else (b["position"] or 0)):] + nxt)[:budget if n == 0 else budget // 4]
            plan += ahead
            keep |= {_voice(x)[2].name for x in cur_ch + ahead}        # the whole current chapter stays (re-reading)
    made = 0
    for sentence in plan:
        if _voice(sentence)[2].with_suffix(".wav").exists():
            continue
        if on_battery():
            break                                   # on battery: no voice work ahead; again when plugged in
        voice_wait_turn()
        try:
            synth(sentence); made += 1
        except OSError:
            break                                   # VOICEVOX not running: try again next round
        time.sleep(0.15)                            # leave room for what you're playing right now
    cutoff, removed = time.time() - AUDIO_PREP_DAYS * 86400, 0
    for f in AUDIO_CACHE.glob("*"):
        if f.is_file() and f.suffix in (".wav", ".json") and f.stem not in keep and f.stat().st_mtime < cutoff:
            try:
                f.unlink(); removed += 1
            except OSError:
                pass
    return {"planned": len(plan), "made": made, "removed": removed, "budget": budget}


def audio_prepare_loop():
    time.sleep(90)
    while True:
        try:
            r = audio_prepare_once()
            if r["made"] or r["removed"]:
                print(f"audio prepare: {r}", flush=True)
        except Exception as ex:   # noqa: BLE001
            print("audio prepare:", ex, flush=True)
        time.sleep(600)


# JapanesePod101 answers unknown words with this "audio not available" clip (same check Yomitan uses)
JPOD_MISSING = "ae6398b5a27bc8c0a771df6c907ade794be15518174773c58c7c7ddd17098906"


def word_reading(word):
    """Hiragana reading of a dictionary form (聞く -> きく)."""
    return hira("".join(t[1] for t in tokenize(word)))


_JPOD_LOCK = threading.Lock()
_JPOD_LAST = [0.0]
JPOD_GAP_S = 1.5          # at most one request to JapanesePod101 every 1.5 s (offline bundles fetch hundreds)


def _word_files(word, reading):
    d = AUDIO_CACHE / "words"
    d.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha1(f"{word}|{reading}".encode()).hexdigest()[:16]
    return d / f"{key}.mp3", d / f"{key}.none"


def _jpod_fetch(word, reading, mp3, none, throttle=False):
    """One recording from JapanesePod101, cached forever (.mp3, or .none = it has none). -> bytes or None."""
    q = {"kana": reading} if word == reading or not re.search(r"[\u4e00-\u9fff]", word) else {"kanji": word, "kana": reading}
    try:
        if throttle:
            with _JPOD_LOCK:
                wait = _JPOD_LAST[0] + JPOD_GAP_S - time.time()
                if wait > 0:
                    time.sleep(wait)
                _JPOD_LAST[0] = time.time()
        req = urllib.request.Request("https://assets.languagepod101.com/dictionary/japanese/audiomp3.php?" + urllib.parse.urlencode(q),
                                     headers={"User-Agent": "yomu-reader"})
        data = urllib.request.urlopen(req, timeout=8).read(2_000_000)
        if data[:3] == b"ID3" or data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
            if hashlib.sha256(data).hexdigest() != JPOD_MISSING:
                mp3.write_bytes(data)
                return data
            none.write_text("")      # no recording: don't ask again
    except OSError:
        pass                         # offline: use the local voice this time
    return None


def word_audio(word, reading=""):
    """-> (bytes, content type, source). Cached per word in cache/audio/words."""
    reading = hira(reading) if reading else word_reading(word)
    mp3, none = _word_files(word, reading)
    if mp3.exists():
        return mp3.read_bytes(), "audio/mpeg", "JapanesePod101"
    if CFG.get("word_audio", "online") == "online" and not none.exists():
        data = _jpod_fetch(word, reading, mp3, none)
        if data:
            return data, "audio/mpeg", "JapanesePod101"
    return synth(reading), "audio/wav", "VOICEVOX"


def word_audio_offline(word, reading=""):
    """For offline bundles: what 🔊 would play for this word, fetched once ever (JapanesePod101 throttled, cached), else
    the VOICEVOX voice (cached by synth). -> (bytes, content type) or None when neither is reachable."""
    reading = hira(reading) if reading else word_reading(word)
    mp3, none = _word_files(word, reading)
    if mp3.exists():
        return mp3.read_bytes(), "audio/mpeg"
    if CFG.get("word_audio", "online") == "online" and not none.exists():
        data = _jpod_fetch(word, reading, mp3, none, throttle=True)
        if data:
            return data, "audio/mpeg"
    try:
        voice_wait_turn()                 # you're listening: your sentences go first
        return synth(reading), "audio/wav"
    except Exception:  # noqa: BLE001  (VOICEVOX not running)
        return None


# ---------------------------------------------------------------- HTTP

class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json; charset=utf-8"):
        self._status = code
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file_range(self, f, ctype):
        """Video with seeking: answers Range requests (206) in 1 MB pieces."""
        size = f.stat().st_size
        rng = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
        start, end = 0, size - 1
        if rng:
            if rng.group(1):
                start = int(rng.group(1))
                if rng.group(2):
                    end = min(int(rng.group(2)), size - 1)
            elif rng.group(2):
                start = max(0, size - int(rng.group(2)))
        if start >= size:
            self.send_response(416); self.send_header("Content-Range", f"bytes */{size}"); self.end_headers(); return
        self.send_response(206 if rng else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if rng:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with open(f, "rb") as fh:
                fh.seek(start); left = end - start + 1
                while left > 0:
                    chunk = fh.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk); left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        try:
            self.route("GET")
        except Exception as ex:  # noqa: BLE001
            self.send(500, {"error": str(ex)})

    def do_POST(self):
        try:
            self.route("POST")
        except Exception as ex:  # noqa: BLE001
            self.send(500, {"error": str(ex)})

    def route(self, method):
        self._status = 200
        probe = sync.before(self, method)      # mobile: who moved the place / marked read (conflict detection)
        self._route(method)
        sync.after(self, probe)

    def _route(self, method):
        u = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        p = u.path
        # ---- mobile: device auth for every non-loopback request (static, audio, media too), then auth/jobs endpoints
        if not auth.check(self, p):
            return
        if auth.route(self, method, p, q) or jobs.route(self, method, p, q) or sync.route(self, method, p, q) \
                or audiobooks.route(self, method, p, q) or listening.route(self, method, p, q) \
                or voice.route(self, method, p, q) or librivox.route(self, method, p, q) or booksync.route(self, method, p, q):
            return
        if p.startswith(("/api/grammar/", "/api/anki_media/")) and (patterncorpus.route(self, method, p, q) or patternpractice.route(self, method, p, q) or grammarpage.route(self, method, p, q)):
            return
        # ---- end mobile
        if method == "GET" and p in ("/", "/index.html"):
            return self.send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        if p.startswith("/api/offline/"):
            return offline.handle(self, method, p, q)
        mm = re.fullmatch(r"/manga/(\d+)/(\d+)/(\d+)", p)
        if method == "GET" and mm:
            with db() as c:
                r = c.execute("SELECT img FROM manga_pages WHERE text_id=? AND vol=? AND page=?", tuple(map(int, mm.groups()))).fetchone()
            f = Path(r["img"]) if r else None
            if not f or not f.is_file() or f.suffix.lower() not in IMG_EXT:
                return self.send(404, {"error": "no such page"})
            ct = {".png": "image/png", ".webp": "image/webp"}.get(f.suffix.lower(), "image/jpeg")
            data = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ct); self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "max-age=86400"); self.end_headers()
            self.wfile.write(data)
            return
        mc = re.fullmatch(r"/api/cover/(\d+)", p)
        if method == "GET" and mc:
            f = cover_file(int(mc.group(1)))
            if not f:
                return self.send(404, {"error": "no cover"})
            data = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", {".png": "image/png", ".webp": "image/webp", ".gif": "image/gif"}.get(f.suffix, "image/jpeg"))
            self.send_header("Content-Length", str(len(data))); self.send_header("Cache-Control", "max-age=86400"); self.end_headers()
            self.wfile.write(data)
            return
        mi = re.fullmatch(r"/api/book_info/(\d+)", p)
        if method == "GET" and mi:
            d = book_info(int(mi.group(1)))
            return self.send(200 if d else 404, d or {"error": "not found"})
        if p == "/api/describe" and method == "POST":
            b = self.body()
            return self.send(200, describe_book(tid=b.get("tid"), pick=b.get("n"), force=bool(b.get("force"))))
        if p == "/api/picks" and method == "GET":
            return self.send(200, picks())
        if p in ("/api/recap", "/api/characters") and method == "POST":
            b = self.body()
            try:
                f = book_recap if p == "/api/recap" else book_characters
                return self.send(200, {"data": f(int(b["tid"]), int(b.get("ch") or 0), int(b.get("idx") or 0))})
            except Exception as ex:  # noqa: BLE001
                return self.send(200, {"error": str(ex)[:200]})
        if p == "/api/series_order" and method == "POST":
            b = self.body(); titles = [str(t) for t in (b.get("titles") or [])][:80]; series = str(b.get("series") or "")[:120]
            def make():
                got = claude_json(f"""These are the books of the Japanese series 「{series}」 in someone's library (some are other editions or side stories).
Put them in the order to READ them (publication order of the main series; side-story / short-story books where they belong).
Reply with JSON only: the same titles, exactly as given, as a list in reading order.

""" + "\n".join(titles))
                return [t for t in got if t in titles] + [t for t in titles if t not in got]
            try:
                return self.send(200, {"order": _ai_extra("order:" + series + ":" + hashlib.sha1("|".join(sorted(titles)).encode()).hexdigest()[:10], make)})
            except Exception as ex:  # noqa: BLE001
                return self.send(200, {"error": str(ex)[:200]})
        mk = re.fullmatch(r"/api/book_words/(\d+)", p)
        if mk and method == "GET":
            return self.send(200, book_key_words(int(mk.group(1)), int(q.get("ch") or 0)))
        if p == "/api/favorites" and method == "GET":
            with db() as c:
                return self.send(200, [r[0] for r in c.execute("SELECT key FROM favorites ORDER BY ts DESC")])
        if p == "/api/favorites" and method == "POST":
            b = self.body(); k = str(b.get("key") or "")[:300]
            if not re.fullmatch(r"[tsab]:.+", k):
                return self.send(400, {"error": "bad key"})
            with db() as c:
                if b.get("on"):
                    c.execute("INSERT OR REPLACE INTO favorites(key, ts) VALUES(?,?)", (k, time.time()))
                else:
                    c.execute("DELETE FROM favorites WHERE key=?", (k,))
            return self.send(200, {"ok": True})
        if p == "/api/picks/add" and method == "POST":
            return self.send(200, add_pick(int(self.body()["n"])))
        mp = re.fullmatch(r"/api/pick_cover/(\d+)", p)
        if method == "GET" and mp:
            f = pick_cover(int(mp.group(1)))
            if not f:
                return self.send(404, {"error": "no cover"})
            data = f.read_bytes()
            self.send_response(200); self.send_header("Content-Type", "image/png" if f.suffix == ".png" else "image/jpeg")
            self.send_header("Content-Length", str(len(data))); self.send_header("Cache-Control", "max-age=86400"); self.end_headers()
            self.wfile.write(data)
            return
        ma = re.fullmatch(r"/api/book_audio/(\d+)/(\d+)", p)
        if method == "GET" and ma:
            with db() as c:
                r = c.execute("SELECT path FROM book_audio WHERE text_id=? AND part=?", tuple(map(int, ma.groups()))).fetchone()
            f = Path(r["path"]) if r else None
            if not f or not f.is_file() or f.suffix.lower() not in AUDIO_EXT:
                return self.send(404, {"error": "no such audio"})
            return self.send_file_range(f, {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".m4b": "audio/mp4", ".ogg": "audio/ogg",
                                            ".opus": "audio/ogg", ".flac": "audio/flac", ".wav": "audio/wav"}.get(f.suffix.lower(), "audio/mpeg"))
        if method == "GET" and p == "/send.html":
            return self.send(200, (HERE / "send.html").read_bytes(), "text/html; charset=utf-8")
        if p == "/api/status":
            return self.send(200, {"anki": IX.summary(), "config": {k: CFG[k] for k in
                                   ("speaker", "dialogue_speaker", "grammar_levels")}})
        if p == "/api/refresh" and method == "POST":
            IX.error = None
            try:
                return self.send(200, IX.build())
            except Exception as ex:  # noqa: BLE001
                IX.error = str(ex)
                return self.send(502, {"error": f"Anki not reachable: {ex}"})
        if p == "/api/texts" and method == "GET":
            with db() as c:
                cleanup_links(c)
                rows = c.execute("SELECT * FROM texts WHERE removed IS NULL ORDER BY updated DESC").fetchall()
                with_audio = {r[0] for r in c.execute("SELECT DISTINCT text_id FROM book_audio")}
                kpct = {r[0]: r[1] for r in c.execute("SELECT text_id, pct FROM known_pct WHERE pct IS NOT NULL")}
                ai_all = _ai_desc_all()
                items = []
                for r in rows:
                    if r["kind"] in MULTI:
                        st = text_stats(c, r["id"], book_sentences(c, r["id"]))
                        n_ch, chars = c.execute("SELECT COUNT(*), COALESCE(SUM(chars),0) FROM chapters WHERE text_id=?",
                                                (r["id"],)).fetchone()
                        extra = {"chapters": n_ch, "chapter": r["chapter"], "author": r["author"]}
                        if r["kind"] == "manga":       # the page you're on in the current volume, and its length
                            pos = c.execute("SELECT idx FROM positions WHERE text_id=? AND chapter=?", (r["id"], r["chapter"] or 0)).fetchone()
                            extra["page"] = pos[0] if pos else 0
                            extra["pages"] = c.execute("SELECT COUNT(*) FROM manga_pages WHERE text_id=? AND vol=?",
                                                       (r["id"], r["chapter"] or 0)).fetchone()[0]
                    else:
                        st = text_stats(c, r["id"], len(split_sentences(r["body"])))
                        chars, extra = len(re.sub(r"\s", "", r["body"])), {}
                    extra["kept"] = bool(r["kept"])
                    if (r["lang"] or "ja") != "ja":
                        extra["lang"] = r["lang"]
                    g = ai_all.get(f"t{r['id']}")
                    if g and g.get("genre"):
                        extra["genre"] = g["genre"]
                    if r["id"] in kpct:
                        extra["known_pct"] = kpct[r["id"]]
                    if r["id"] in with_audio:
                        extra["audio"] = True
                    elif r["kind"] == "book" and audio_for(r["title"]):
                        extra["audio_found"] = len(audio_for(r["title"]))
                    elif str(r["id"]) in audio_coming():
                        extra["audio_coming"] = True     # 🎧 soon: its audiobook is downloading
                    if r["status"] == "dropped":
                        last = max(r["updated"] or 0, r["dropped"] or 0)
                        extra["dropped_at"] = r["dropped"]
                        extra["stale"] = time.time() - last > CFG.get("drop_stale_days", 365) * 86400
                    if is_link(r["source"]) and r["status"] == "read" and not r["kept"]:
                        extra["remove_on"] = (last_read(c, r["id"]) or time.time()) + CFG["link_keep_days"] * 86400
                    items.append({"id": r["id"], "kind": r["kind"], "title": r["title"], "status": r["status"], "level": r["level"],
                                  "updated": r["updated"], "chars": chars, **st, **extra})
            return self.send(200, items)
        if p == "/api/texts" and method == "POST":
            b = self.body()
            body = (b.get("body") or "").strip()
            if not body:
                return self.send(400, {"error": "empty text"})
            title = (b.get("title") or "").strip() or re.split(r"[。\n]", body)[0][:30]
            source = (b.get("source") or "paste").strip()
            now = time.time()
            with db() as c:
                if source.startswith("http"):
                    old = c.execute("SELECT id FROM texts WHERE source=? AND removed IS NULL", (source,)).fetchone()
                    if old:
                        return self.send(200, {"id": old["id"], "existing": True})
                cur = c.execute("INSERT INTO texts(title, body, source, created, updated) VALUES(?,?,?,?,?)",
                                (title, body, source, now, now))
                # furigana that came with the article (NHK) -> reading corrections for this text
                rd = {k: hira(v) for k, v in (b.get("readings") or {}).items()
                      if isinstance(k, str) and isinstance(v, str) and 2 <= len(k) <= 12 and has_kanji(k)
                      and re.fullmatch(r"[ぁ-ゖァ-ヺー]+", v)}
                c.executemany("INSERT OR REPLACE INTO book_readings(text_id, surface, reading) VALUES(?,?,?)",
                              [(cur.lastrowid, k, v) for k, v in rd.items()])
            threading.Thread(target=ensure_levels, daemon=True).start()
            return self.send(200, {"id": cur.lastrowid})
        # ---- 🎬 media
        mv = re.fullmatch(r"/media/v/(\d+)", p)
        if mv:
            with db() as c:
                r = media_row(c, int(mv.group(1)))
            f = media_file(r) if r else None
            if not f or not f.exists():
                return self.send(404, {"error": "not ready"})
            MEDIA_LAST["ts"] = time.time()
            ext = f.suffix.lower()
            ctype = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/mp4", ".webm": "video/webm"}.get(ext, "video/x-matroska" if ext == ".mkv" else "video/mp4")
            return self.send_file_range(f, ctype)
        mt = re.fullmatch(r"/media/thumb/(\d+)", p)
        if mt:
            f = media_thumb(int(mt.group(1)))
            return self.send(200, f.read_bytes(), "image/jpeg") if f else self.send(404, {"error": "no thumbnail"})
        if p == "/api/media/scan" and method == "POST":
            return self.send(200, scan_media())
        if p == "/api/media" and method == "GET":
            with db() as c:
                rows = c.execute("""SELECT m.id, m.series, m.season, m.episode, m.title, m.size, m.dur, m.member != '' AS archived,
                                    m.path, m.added, m.remove_on, p.pos, p.ts AS last, (SELECT COALESCE(SUM(seconds),0) FROM watch w WHERE w.media_id=m.id) AS watched
                                    FROM media m LEFT JOIN media_pos p ON p.id=m.id WHERE m.missing=0 AND m.deleted IS NULL
                                    ORDER BY m.series, m.season, m.episode, m.title""").fetchall()
            subix = media_sub_index()
            return self.send(200, {"dirs": [str(d).replace(str(Path.home()), "~") for d in media_dirs()],
                                   "items": [{**dict(r), "path": None, "file": Path(r["path"]).name, "remote": (_rem(r["path"]) or [None])[0],
                                              "subs": media_has_subs(r["path"], subix)} for r in rows]})
        if p == "/api/media/delete" and method == "POST":
            b = self.body()
            ids = [int(i) for i in b.get("ids") or []]
            if b.get("dry", True):
                plan = media_delete_plan(ids); plan.pop("_paths", None)
                return self.send(200, plan)
            return self.send(200, media_delete(ids))
        if p == "/api/media/finish" and method == "POST":    # ✓ finished a series: delete its files later, or 📌 keep them
            b = self.body()
            with db() as c:
                when = None if b.get("keep") else time.time() + float(CFG.get("media_finished_keep_days", 7)) * 86400
                n = c.execute("UPDATE media SET remove_on=? WHERE series=? AND deleted IS NULL", (when, b["series"])).rowcount
            return self.send(200, {"remove_on": when, "episodes": n})
        if p == "/api/watch_history":
            return self.send(200, watch_history())
        if p == "/api/watch_stats":
            return self.send(200, watch_stats())
        mi = re.fullmatch(r"/api/media/(\d+)(/[a-z_]+)?", p)
        if mi:
            mid, sub = int(mi.group(1)), mi.group(2) or ""
            if sub == "":
                d = media_info(mid)
                return self.send(200 if d else 404, d or {"error": "not found"})
            if sub == "/pos" and method == "POST":
                b = self.body(); MEDIA_LAST["ts"] = time.time()
                with db() as c:
                    c.execute("INSERT OR REPLACE INTO media_pos(id, pos, dur, ts) VALUES(?,?,?,?)", (mid, float(b.get("pos") or 0), float(b.get("dur") or 0), time.time()))
                return self.send(200, {"ok": True})
            if sub == "/watch" and method == "POST":
                secs = max(0.0, min(120.0, float(self.body().get("seconds") or 0)))
                day = time.strftime("%Y-%m-%d")
                with db() as c:
                    c.execute("INSERT INTO watch(media_id, day, seconds) VALUES(?,?,?) ON CONFLICT(media_id, day) DO UPDATE SET seconds=seconds+excluded.seconds",
                              (mid, day, secs))
                return self.send(200, {"ok": True})
            if sub == "/read" and method == "POST":
                # 📖 Japanese subtitle lines really seen while the video played count as sentences read, under the
                # video's own id (text_id = -media id). A line counts once per reading day (days start at 4:00).
                now = time.time()
                tid = -mid
                d0 = time.mktime(time.strptime(time.strftime("%Y-%m-%d", time.localtime(now - 4 * 3600)), "%Y-%m-%d")) + 4 * 3600
                got = {}
                for x in (self.body().get("cues") or [])[:500]:
                    try:
                        i, text = int(x["i"]), str(x.get("text") or "").replace("\n", " ").strip()
                    except (KeyError, TypeError, ValueError):
                        continue
                    if text and lang_pt._JA.search(text):
                        got[i] = text
                with db() as c:
                    seen = {r[0] for r in c.execute("SELECT idx FROM reads WHERE text_id=? AND ts>=?", (tid, d0))}
                    new = [(i, t) for i, t in sorted(got.items()) if i not in seen]
                    c.executemany("INSERT INTO reads(text_id, chapter, idx, ts, chars, words, level, lang) VALUES(?,?,?,?,?,?,NULL,NULL)",
                                  [(tid, 0, i, now) + sentence_size(t) for i, t in new])
                if new:
                    threading.Thread(target=record_grammar_seen, args=([(tid, 0, i, t, now) for i, t in new],), daemon=True).start()
                return self.send(200, {"ok": True, "counted": len(new)})
            if sub == "/prefetch" and method == "POST":
                with db() as c:
                    r = media_row(c, mid)
                    _pv, nx = media_neighbors(c, r) if r else (None, None)
                if nx:
                    media_prepare(nx)
                return self.send(200, {"next": nx, "state": MEDIA_JOBS.get(nx)})
            if sub == "/frame":        # 🎬 one still at t seconds (the Anki form's screenshot preview)
                with db() as c:
                    r = media_row(c, mid)
                f = media_file(r) if r else None
                if not f:
                    return self.send(404, {"error": "file not ready"})
                jpg = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{max(0.0, float(q.get('t') or 0)):.2f}", "-i", str(f),
                                      "-frames:v", "1", "-vf", "scale=640:-2", "-f", "image2", "-c:v", "mjpeg", "-"],
                                     capture_output=True, timeout=60).stdout
                return self.send(200, jpg, "image/jpeg") if jpg else self.send(404, {"error": "no frame"})
            if sub == "/sub":
                with db() as c:
                    r = media_row(c, mid)
                key = q.get("key") or ""
                cues, err = media_load_sub(r, media_file(r), key)
                if err:
                    return self.send(200, {"error": err})
                if q.get("marks"):         # 文 grammar marks for these lines (same as a book chapter's)
                    sents = [x["text"].replace("\n", " ") for x in cues or []]
                    return self.send(200, grammar_marks_for(f"m{mid}", hashlib.sha1(key.encode()).hexdigest()[:8], sents))
                with db() as c:
                    c.execute("INSERT INTO media_sub(id, src, offset) VALUES(?,?,0) ON CONFLICT(id) DO UPDATE SET src=excluded.src", (mid, key))
                manual, conf = manual_words(), confirms_map()
                mread = manual_readings()
                out = [{"i": k, "t0": x["t0"], "t1": x["t1"], "text": x["text"],
                        "toks": render_sentence(x["text"].replace("\n", " "), manual, mread, conf, {})} for k, x in enumerate(cues or [])]
                return self.send(200, {"cues": out, "ja": _is_ja(" ".join(x["text"] for x in (cues or [])[:200]))})
            if sub == "/offset" and method == "POST":
                off = float(self.body().get("offset") or 0)
                with db() as c:
                    c.execute("INSERT INTO media_sub(id, src, offset) VALUES(?,NULL,?) ON CONFLICT(id) DO UPDATE SET offset=excluded.offset", (mid, off))
                return self.send(200, {"offset": off})
            if sub == "/sub_upload" and method == "POST":
                name = re.sub(r"[/\\]", "_", urllib.parse.unquote(self.headers.get("X-Filename") or "subs.srt"))[-80:]
                n = int(self.headers.get("Content-Length") or 0)
                if n > 20_000_000:
                    return self.send(413, {"error": "too big for a subtitle file"})
                MEDIA_SUBS.mkdir(parents=True, exist_ok=True)
                (MEDIA_SUBS / f"{mid}.upload.{name}").write_bytes(self.rfile.read(n))
                return self.send(200, {"key": f"up:{mid}.upload.{name}"})
        if p == "/api/ai/status":
            return self.send(200, ai_status())
        if p == "/api/ai" and method == "POST":
            return self.send(200, ai_ask(self.body()))
        if p == "/api/backups":
            if method == "POST":
                return self.send(200, {"made": backup_now().name})
            fs = sorted(backup_dir().glob("reader-*.db"), key=lambda f: f.stat().st_mtime, reverse=True)
            return self.send(200, {"folder": str(backup_dir()).replace(str(Path.home()), "~"),
                                   "backups": [{"name": f.name, "size": f.stat().st_size} for f in fs]})
        if p == "/api/name" and method == "POST":
            b = self.body()
            tid = int(b.get("text_id") or 0) if b.get("scope") != "all" else 0
            with db() as c:
                if b.get("is_name") is None:
                    c.execute("DELETE FROM names WHERE surface=? AND text_id IN (0, ?)", (b["surface"], int(b.get("text_id") or 0)))
                else:
                    c.execute("INSERT OR REPLACE INTO names(surface, text_id, is_name, ts) VALUES(?,?,?,?)",
                              (b["surface"], tid, 1 if b["is_name"] else 0, time.time()))
            return self.send(200, {"ok": True})
        m_reset = re.fullmatch(r"/api/texts/(\d+)/reset", p)
        if m_reset and method == "POST":
            tid, forget = int(m_reset.group(1)), bool(self.body().get("forget"))
            with db() as c:
                n = c.execute("SELECT COUNT(*) FROM reads WHERE text_id=?", (tid,)).fetchone()[0]
                c.execute("UPDATE texts SET status='unread', position=0, chapter=0, updated=? WHERE id=?", (time.time(), tid))
                c.execute("DELETE FROM positions WHERE text_id=?", (tid,))
                c.execute("DELETE FROM pins WHERE text_id=?", (tid,))
                if forget:      # also take its sentences out of your stats
                    c.execute("DELETE FROM reads WHERE text_id=?", (tid,))
                    c.execute("DELETE FROM finished WHERE text_id=?", (tid,))
                    c.execute("DELETE FROM listens WHERE text_id=?", (tid,))
            return self.send(200, {"ok": True, "reads": n, "forgot": forget})
        m = re.fullmatch(r"/api/texts/(\d+)(/\w+)?", p)
        if m:
            tid, sub = int(m.group(1)), m.group(2)
            if not sub and method == "GET":
                d = text_payload(tid, q.get("ch"))
                return self.send(200 if d else 404, d or {"error": "not found"})
            b = self.body() if method == "POST" else {}
            now = getattr(self, "offline_now", None) or time.time()    # replayed offline events keep their own time
            with db() as c:
                t = c.execute("SELECT kind, body FROM texts WHERE id=?", (tid,)).fetchone()
                book = t["kind"] in MULTI
                ch = int(b.get("chapter") or 0) if book else 0
                if book:
                    n_ch = c.execute("SELECT n_sent FROM chapters WHERE text_id=? AND idx=?", (tid, ch)).fetchone()
                    n = n_ch[0] if n_ch else 0
                    n_all = book_sentences(c, tid)
                else:
                    n = n_all = len(split_sentences(t["body"]))
                if sub == "/position":
                    c.execute("INSERT OR REPLACE INTO positions(text_id, chapter, idx, off, ts) VALUES(?,?,?,?,?)",
                              (tid, ch, int(b["position"]), max(-3000.0, min(500.0, float(b.get("offset") or 0))), now))
                    # just looking doesn't start a text: it becomes "in progress" when you mark something read
                    c.execute("UPDATE texts SET position=?, chapter=?, updated=? WHERE id=?", (int(b["position"]), ch, now, tid))
                elif sub in ("/read", "/readto"):
                    just_finished = False
                    pr = c.execute("SELECT idx, hi, ts FROM pins WHERE text_id=? AND chapter=?", (tid, ch)).fetchone()
                    hi = pr["hi"] if pr else -1          # counted so far in this pass through the page
                    # an older change replayed from the phone (offline) never moves back or removes a NEWER pin
                    newer_pin = bool(pr and pr["ts"] and pr["ts"] > now)
                    if sub == "/readto":     # 📍 count what's new since the last pin, up to this sentence
                        upto = min(int(b["idx"]), n - 1)
                        idxs = list(range(hi + 1, upto + 1))          # empty when moving the pin back
                        if newer_pin and upto <= pr["idx"]:
                            pass                                       # keep the newer pin where it is
                        elif max(hi, upto) >= n - 1:
                            c.execute("DELETE FROM pins WHERE text_id=? AND chapter=?", (tid, ch))
                        else:
                            c.execute("INSERT OR REPLACE INTO pins(text_id, chapter, idx, hi, ts) VALUES(?,?,?,?,?)",
                                      (tid, ch, upto, max(hi, upto), now))
                    else:
                        idxs = b.get("idx")
                        # with a pin, "mark read" counts only what hasn't been counted yet
                        idxs = list(range(hi + 1, n)) if idxs is None else [int(i) for i in idxs]
                        if not newer_pin:
                            c.execute("DELETE FROM pins WHERE text_id=? AND chapter=?", (tid, ch))
                    sents = chapter_sentences(c, tid, ch)
                    rows = []
                    for i in idxs:
                        n_c, n_w = sentence_size(sents[i]) if 0 <= i < len(sents) else (0, 0)
                        rows.append((tid, ch, i, now, n_c, n_w))
                    lvl = (c.execute("SELECT level FROM chapters WHERE text_id=? AND idx=?", (tid, ch)).fetchone() if book
                           else c.execute("SELECT level FROM texts WHERE id=?", (tid,)).fetchone())
                    lvl = lvl[0] if lvl else None
                    tlang = (c.execute("SELECT lang FROM texts WHERE id=?", (tid,)).fetchone() or ["ja"])[0] or "ja"
                    c.executemany("INSERT INTO reads(text_id, chapter, idx, ts, chars, words, level, lang) VALUES(?,?,?,?,?,?,?,?)",
                                  [r + (lvl, None if tlang == "ja" else tlang) for r in rows])
                    items = [(tid, ch, i, sents[i], now) for i in idxs if 0 <= i < len(sents)]
                    if tlang == "ja":
                        threading.Thread(target=record_grammar_seen, args=(items,), daemon=True).start()
                    unique = text_stats(c, tid, n_all)["read_unique"]
                    c.execute("UPDATE texts SET status=CASE WHEN status='read' THEN 'read' ELSE ? END, dropped=NULL, updated=? WHERE id=?",
                              ("read" if unique >= n_all else "in_progress", now, tid))
                    # reached the end of the article / chapter -> one "finished" for the calendar (rereads count again)
                    if idxs and max(idxs) >= n - 1 and (not book or text_stats(c, tid, n, ch)["read_unique"] >= n) \
                            and (book or unique >= n_all):
                        c.execute("INSERT INTO finished(text_id, chapter, kind, ts) VALUES(?,?,?,?)", (tid, ch, t["kind"], now))
                        just_finished = True
                    counted = {"sentences": len(rows), "words": sum(r[5] for r in rows), "chars": sum(r[4] for r in rows)}
                elif sub == "/keep":     # keep a link: it won't leave the list after reading
                    c.execute("UPDATE texts SET kept=? WHERE id=?", (1 if b.get("keep") else 0, tid))
                    return self.send(200, {"kept": bool(b.get("keep"))})
                elif sub == "/status":
                    stv = b["status"]
                    if stv == "dropped":          # put aside: place and pins are kept
                        c.execute("UPDATE texts SET status='dropped', dropped=?, updated=? WHERE id=?", (now, now, tid))
                    elif stv == "resume":         # back from Dropped
                        c.execute("UPDATE texts SET status='in_progress', dropped=NULL, updated=? WHERE id=?", (now, tid))
                    elif stv == "reread":         # a finished book from the start again; stats stay, it counts again
                        c.execute("UPDATE texts SET status='in_progress', chapter=0, position=0, reread_from=?, updated=? WHERE id=?", (now, now, tid))
                        c.execute("DELETE FROM positions WHERE text_id=?", (tid,))
                        c.execute("DELETE FROM pins WHERE text_id=?", (tid,))
                    else:
                        c.execute("UPDATE texts SET status=?, updated=? WHERE id=?", (stv, now, tid))
                elif sub == "/delete":
                    remove_text(c, tid)
                    return self.send(200, {"ok": True})
                st = text_stats(c, tid, n, ch if book else None)
                status = c.execute("SELECT status FROM texts WHERE id=?", (tid,)).fetchone()["status"]
                extra = {"book_stats": text_stats(c, tid, n_all)} if book else {}
                if sub in ("/read", "/readto"):
                    pin = c.execute("SELECT idx, hi FROM pins WHERE text_id=? AND chapter=?", (tid, ch)).fetchone()
                    fin = c.execute("SELECT COUNT(*), MAX(ts) FROM finished WHERE text_id=? AND chapter=?", (tid, ch)).fetchone()
                    extra.update(counted=counted, pin=pin[0] if pin else None, pin_hi=pin[1] if pin else None,
                                 just_finished=just_finished, finished_n=fin[0], finished_at=fin[1], last_pin=last_pin(c, tid))
            return self.send(200, {"stats": st, "status": status, **extra})
        if p == "/api/summary":
            return self.send(200, summary())
        if p == "/api/manga/import" and method == "POST":
            b = self.body()
            folder = Path(os.path.expanduser((b.get("path") or "").strip())).resolve()
            if not folder.is_dir():
                return self.send(400, {"error": "folder not found"})
            if MOKURO_JOBS.get(str(folder), {}).get("state") == "running":
                return self.send(200, {**MOKURO_JOBS[str(folder)], "key": str(folder)})
            MOKURO_JOBS[str(folder)] = {"state": "running", "msg": "starting"}
            threading.Thread(target=run_mokuro, args=(folder, b.get("title")), daemon=True).start()
            return self.send(200, {"state": "running", "msg": "starting", "key": str(folder)})
        if p == "/api/names/nofuri":
            with db() as c:
                if method == "POST":
                    b = self.body(); surf = (b.get("surface") or "").strip()
                    if surf:
                        if b.get("hide"):
                            c.execute("INSERT OR REPLACE INTO name_nofuri VALUES (?, ?)", (surf, time.time()))
                        else:
                            c.execute("DELETE FROM name_nofuri WHERE surface=?", (surf,))
                return self.send(200, {"list": [r[0] for r in c.execute("SELECT surface FROM name_nofuri")]})
        if p == "/api/settings":
            if method == "POST":
                try:
                    return self.send(200, save_settings(self.body()))
                except (ValueError, TypeError) as e:
                    return self.send(400, {"error": str(e)})
            return self.send(200, settings_payload())
        if p == "/api/drop":
            return self.send(200, {"folder": str(DROP_DIR), "short": str(DROP_DIR).replace(str(Path.home()), "~"),
                                   "current": DROP["current"] and {**DROP["current"], "ocr": next((j["msg"] for j in MOKURO_JOBS.values()
                                                                   if j.get("state") == "running"), None)},
                                   "recent": DROP["recent"], "paused": str(CFG.get("scan_new_books", "on")).lower() in ("off", "no", "0", "false")})
        if p == "/api/manga/jobs":
            return self.send(200, {k: {x: y for x, y in v.items() if x != "result"} | {"id": (v.get("result") or {}).get("id")}
                                   for k, v in MOKURO_JOBS.items()})
        if p == "/api/kept":
            with db() as c:
                rows = c.execute("SELECT t.id, t.title, t.level, t.status, t.source, "
                                 "(SELECT MAX(ts) FROM finished f WHERE f.text_id=t.id) fin, "
                                 "(SELECT COUNT(*) FROM finished f WHERE f.text_id=t.id) n "
                                 "FROM texts t WHERE t.kept=1 AND t.removed IS NULL ORDER BY t.updated DESC").fetchall()
            return self.send(200, [dict(r) for r in rows])
        if p == "/api/calendar":
            return self.send(200, calendar_month(q.get("month")))
        if p == "/api/weak" and method == "GET":
            return self.send(200, weak_state())
        if p == "/api/weak" and method == "POST":
            b = self.body()
            if not b.get("point") or b.get("op") not in ("weak", "unweak"):
                return self.send(400, {"error": "point and op (weak|unweak) needed"})
            request_weak(b["point"], b["op"])
            return self.send(200, weak_state())
        if p == "/api/saved" and method == "GET":
            with db() as c:
                rows = c.execute("""SELECT s.*, t.title, t.kind, t.removed FROM saved s LEFT JOIN texts t ON t.id = s.text_id
                                    ORDER BY s.ts DESC""").fetchall()
            return self.send(200, [{**dict(r), "points": json.loads(r["points"] or "[]")} for r in rows])
        if p == "/api/saved" and method == "POST":
            b = self.body()
            pts = sorted({m["point"] for m in match_grammar(b["text"])})
            with db() as c:
                old = c.execute("SELECT id FROM saved WHERE text_id=? AND chapter=? AND idx=?",
                                (b.get("text_id"), b.get("chapter", 0), b.get("idx"))).fetchone()
                if old:
                    c.execute("UPDATE saved SET reason=?, ts=? WHERE id=?", (b.get("reason", "saved"), time.time(), old["id"]))
                    sid = old["id"]
                else:
                    sid = c.execute("INSERT INTO saved(text_id, chapter, idx, text, reason, note, points, ts) VALUES(?,?,?,?,?,?,?,?)",
                                    (b.get("text_id"), b.get("chapter", 0), b.get("idx"), b["text"], b.get("reason", "saved"),
                                     b.get("note", ""), json.dumps(pts, ensure_ascii=False), time.time())).lastrowid
            return self.send(200, {"id": sid, "points": pts})
        if p == "/api/saved/delete" and method == "POST":
            with db() as c:
                c.execute("DELETE FROM saved WHERE id=?", (int(self.body()["id"]),))
            return self.send(200, {"ok": True})
        if p == "/api/stats":
            return self.send(200, reading_stats())
        if p == "/api/goal" and method == "POST":
            b = self.body()
            g = {"unit": b.get("unit") if b.get("unit") in ("sentences", "words", "chars") else "sentences",
                 "target": max(1, int(b.get("target") or 100))}
            with db() as c:
                c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('goal', ?)", (json.dumps(g),))
            return self.send(200, reading_stats())
        if p == "/api/exam":
            if method == "POST":
                b, cur_ = self.body(), exam_plan()["plan"]
                try:
                    for k in ("date", "start"):
                        if b.get(k):
                            time.strptime(b[k], "%Y-%m-%d"); cur_[k] = b[k]
                    if b.get("level") in ("N5", "N4", "N3", "N2", "N1"):
                        cur_["level"] = b["level"]
                    for k, hi in (("sentences", 5000), ("listen_min", 600)):
                        if b.get(k) is not None:
                            cur_[k] = max(0, min(hi, int(b[k])))
                except (ValueError, TypeError):
                    return self.send(400, {"error": "dates as YYYY-MM-DD, numbers as whole numbers"})
                if cur_["date"] <= cur_["start"]:
                    return self.send(400, {"error": "the exam has to be after the start date"})
                with db() as c:
                    c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('exam', ?)", (json.dumps(cur_),))
            return self.send(200, exam_plan())
        if p == "/api/nhk":
            try:
                return self.send(200, nhk_list(q.get("cat", "0")))
            except OSError as ex:
                return self.send(502, {"error": f"Couldn't reach NHK: {ex}"})
        if p == "/api/inbox":
            if str(CFG.get("scan_new_books", "on")).lower() in ("off", "no", "0", "false"):
                return self.send(200, [])
            return self.send(200, inbox_list())
        if p == "/api/import" and method == "POST":
            name = urllib.parse.unquote(self.headers.get("X-Filename") or "upload.txt")
            n = int(self.headers.get("Content-Length") or 0)
            data = self.rfile.read(n)
            return self.send(200, import_book(name, data, f"upload|{name}|{len(data)}"))
        if p == "/api/import_path" and method == "POST":
            path = Path(self.body()["path"]).expanduser().resolve()
            if not any(str(path).startswith(str(d.resolve()) + "/") for d in BOOK_DIRS) or path.suffix.lower() not in BOOK_EXT:
                return self.send(403, {"error": "only .epub/.txt files in Downloads or the reader inbox"})
            data = path.read_bytes()
            return self.send(200, import_book(path.name, data, f"file|{path.name}|{len(data)}"))
        if p == "/api/fetch_url" and method == "POST":
            return self.send(*fetch_url(self.body().get("url", "")))
        if p == "/api/kanji/known" and method == "POST":
            kk = self.body().get("k", ""); _KDET.pop(kk, None)
            return self.send(200, kanji_known(kk))
        if p == "/api/practice/answer" and method == "POST":
            b = self.body()
            with db() as c:
                return self.send(200, practice.answer(c, DATA, b.get("id", ""), b.get("choice", 0), b.get("ms", 0), b.get("sure", 2)))
        if p == "/api/practice/more" and method == "POST":   # ＋ more questions on a point you keep missing
            try:
                return self.send(200, practice_more(self.body().get("f", "")))
            except Exception as ex:      # noqa: BLE001
                return self.send(503, {"error": f"couldn't make questions: {ex}"})
        if p == "/api/practice/flag" and method == "POST":
            b = self.body()
            with db() as c:
                return self.send(200, practice.flag(c, b.get("id", ""), None if b.get("undo") else b.get("note", "")))
        if p == "/api/word" and method == "POST":
            b = self.body()
            with db() as c:
                if b.get("state") in ("known", "unknown", "learning"):
                    c.execute("INSERT OR REPLACE INTO words(word, state, ts) VALUES(?,?,?)", (b["word"], b["state"], time.time()))
                else:
                    c.execute("DELETE FROM words WHERE word=?", (b["word"],))
            return self.send(200, {"ok": True})
        if p == "/api/confirm" and method == "POST":
            b = self.body()
            with db() as c:
                if b.get("forgot"):
                    c.execute("DELETE FROM confirms WHERE word=?", (b["word"],))
                else:
                    c.execute("INSERT INTO confirms(word, ts) VALUES(?,?)", (b["word"], time.time()))
            counted = counted_confirms(confirms_map().get(b["word"], []))
            return self.send(200, {"conf": len(counted), "need": CFG["confirm_needed"],
                                   "learned": len(counted) >= CFG["confirm_needed"]})
        if p == "/api/reading" and method == "POST":
            b = self.body()
            r = hira((b.get("reading") or "").strip())
            with db() as c:
                if b.get("text_id") and b.get("scope") == "book":     # a name in one book: 数 = かず
                    if r:
                        c.execute("INSERT OR REPLACE INTO book_readings(text_id, surface, reading) VALUES(?,?,?)", (int(b["text_id"]), b["surface"], r))
                    else:
                        c.execute("DELETE FROM book_readings WHERE text_id=? AND surface=?", (int(b["text_id"]), b["surface"]))
                    return self.send(200, {"ok": True, "scope": "book"})
                if r:
                    c.execute("INSERT OR REPLACE INTO readings(surface, reading, ts) VALUES(?,?,?)", (b["surface"], r, time.time()))
                else:
                    c.execute("DELETE FROM readings WHERE surface=?", (b["surface"],))
            return self.send(200, {"ok": True})
        if p == "/api/render" and method == "POST":
            return self.send(200, {"toks": render_sentence(self.body()["text"], manual_words(), manual_readings())})
        if p == "/api/grammar/wrong" and method == "POST":
            b = self.body()
            with db() as c:
                if b.get("undo"):
                    c.execute("DELETE FROM grammar_wrong WHERE point=? AND sent=?", (b["point"], b["text"].strip()))
                else:
                    c.execute("INSERT OR REPLACE INTO grammar_wrong(point, sent, ts) VALUES(?,?,?)", (b["point"], b["text"].strip(), time.time()))
                n = c.execute("SELECT COUNT(*) FROM grammar_wrong WHERE point=?", (b["point"],)).fetchone()[0]
            return self.send(200, {"ok": True, "times": n})
        if p == "/api/lookup" and method == "POST":
            b = self.body()
            with db() as c:
                # clicking the same word again within 10 minutes is the same lookup
                if not c.execute("SELECT 1 FROM lookups WHERE word=? AND ts>?", (b["word"], time.time() - 600)).fetchone():
                    c.execute("INSERT INTO lookups VALUES(?,?,?,?,?,?,?,?)", (b["word"], b.get("surface"), b.get("reading"), b.get("text_id"),
                              b.get("chapter") or 0, b.get("idx"), (b.get("sentence") or "")[:300], time.time()))
            return self.send(200, {"ok": True})
        if p == "/api/lookups":
            return self.send(200, lookups_summary(int(q.get("min", 2))))
        if p == "/api/kana_words" and method == "GET":
            return self.send(200, kana_word_list())
        if p == "/api/words/bulk" and method == "POST":
            b = self.body()
            st = b.get("state") if b.get("state") in ("known", "unknown") else None
            with db() as c:
                for w in b.get("words", [])[:2000]:
                    if st:
                        c.execute("INSERT OR REPLACE INTO words(word, state, ts) VALUES(?,?,?)", (w, st, time.time()))
                    else:
                        c.execute("DELETE FROM words WHERE word=?", (w,))
            return self.send(200, {"ok": True, "n": len(b.get("words", []))})
        if p == "/api/grammar":
            hidden = hidden_grammar()
            with db() as c:
                wrong = {r[0] for r in c.execute("SELECT point FROM grammar_wrong WHERE sent=?", (q["text"].strip(),))}
            ms = [m for m in match_grammar(q["text"]) if m["point"] not in wrong]
            return self.send(200, {"matches": [m for m in ms if m["point"] not in hidden],
                                   "hidden_here": sorted({m["point"] for m in ms if m["point"] in hidden}),
                                   "hidden_total": len(hidden)})
        if p == "/api/grammar/hide" and method == "POST":
            b = self.body()
            if not b.get("point") or b.get("op") not in ("hide", "show"):
                return self.send(400, {"error": "point and op (hide|show) needed"})
            with db() as c:
                if b["op"] == "hide":
                    c.execute("INSERT OR REPLACE INTO hidden_grammar(point, ts) VALUES(?, ?)", (b["point"], time.time()))
                else:
                    c.execute("DELETE FROM hidden_grammar WHERE point=?", (b["point"],))
            return self.send(200, {"hidden_total": len(hidden_grammar())})
        if p == "/api/grammar/hidden":
            with db() as c:
                rows = c.execute("SELECT point FROM hidden_grammar ORDER BY ts DESC").fetchall()
            return self.send(200, {"points": [{"point": r[0], "level": (IX.points.get(r[0]) or {}).get("level"), "meaning": (IX.points.get(r[0]) or {}).get("meaning", "")} for r in rows]})
        if p == "/api/define_ja":
            return self.send(200, ja_define(q.get("w") or "", q.get("r") or ""))
        if p in ("/api/word_patterns", "/api/kanji_history"):
            try:
                d = word_patterns(q.get("w") or "", q.get("r") or "", q.get("lang") or "en") if p == "/api/word_patterns" \
                    else kanji_history(q.get("k") or "", q.get("lang") or "en")
                return self.send(200, {"data": d})
            except Exception as ex:      # noqa: BLE001
                return self.send(200, {"error": str(ex)})
        if p == "/api/patterns" and method == "GET":
            return self.send(200, {"patterns": pattern_list(), "mine": {k: v for k, v in MINE.items() if k != "t0"}})
        if p == "/api/patterns/save" and method == "POST":
            try:
                return self.send(200, pattern_save_from_ai(self.body()))
            except Exception as ex:      # noqa: BLE001
                return self.send(200, {"error": str(ex)})
        if p == "/api/patterns/delete" and method == "POST":
            pattern_delete(self.body().get("point") or "")
            return self.send(200, {"ok": True})
        if p == "/api/patterns/mine" and method == "POST":
            if MINE.get("state", "idle") not in ("idle", "done"):
                return self.send(200, {"busy": MINE["state"]})
            threading.Thread(target=pattern_mine, daemon=True).start()
            return self.send(200, {"started": True})
        if p == "/api/grammar/library":
            lv = [x for x in (q.get("levels") or "N1,N2").split(",") if x]
            return self.send(200, grammar_library(set(lv)))
        mgm = re.fullmatch(r"/api/grammar_marks/(\d+)", p)
        if mgm:
            return self.send(200, chapter_grammar_marks(int(mgm.group(1)), int(q.get("ch") or 0)))
        if p == "/api/grammar/known" and method == "GET":
            return self.send(200, {"known": sorted(grammar_known()), "paused": sorted(anki_paused())})
        if p == "/api/grammar/known" and method == "POST":
            b = self.body()
            if not b.get("point"):
                return self.send(400, {"error": "point needed"})
            with db() as c:
                if b.get("known", True):
                    c.execute("INSERT OR REPLACE INTO grammar_known(point, ts) VALUES(?, ?)", (b["point"], time.time()))
                else:
                    c.execute("DELETE FROM grammar_known WHERE point=?", (b["point"],))
            return self.send(200, {"known": sorted(grammar_known()), "paused": sorted(anki_paused())})
        mcg = re.fullmatch(r"/api/chapter_grammar/(\d+)", p)
        if mcg:
            return self.send(200, chapter_grammar(int(mcg.group(1)), int(q.get("ch") or 0)))
        if p == "/api/grammar/search":
            return self.send(200, {"results": grammar_search(q.get("q") or "", int(q.get("limit") or 40))})
        if p == "/api/grammar/point":
            d = grammar_detail(q["point"])
            return self.send(200 if d else 404, d or {"error": "unknown point"})
        # ---- 🇧🇷 Portuguese texts
        if p == "/api/define_pt":
            return self.send(200, lang_pt.define(DATA / "dict_pt.db", q.get("l", ""), q.get("s", "")))
        if p == "/api/pt_audio":
            try:
                return self.send(200, lang_pt.tts(DATA / "cache" / "tts_pt", q.get("t", ""), q.get("rate")), "audio/mpeg")
            except RuntimeError as ex:
                return self.send(503, {"error": str(ex)})
        if p == "/api/grammar_pt":
            with db() as c:
                hidden = {r[0][3:] for r in c.execute("SELECT point FROM hidden_grammar WHERE point LIKE 'pt:%'")}
            pts = lang_pt.match_grammar(q.get("s", ""))
            return self.send(200, {"points": [x for x in pts if x["id"] not in hidden],
                                   "hidden_here": [x["id"] for x in pts if x["id"] in hidden]})
        if p == "/api/grammar_pt/point":
            x = next((x for x in lang_pt.grammar_points() if x["id"] == q.get("id")), None)
            return self.send(200 if x else 404, x or {"error": "unknown point"})
        if p == "/api/grammar_pt/points":
            return self.send(200, {"points": [{k: x.get(k) for k in ("id", "punto", "nivel", "significado", "explicacion", "contraste",
                                                                     "ejemplos", "relacionados")} for x in lang_pt.grammar_points()]})
        if p == "/api/dict":
            return self.send(200, dict_lookup(q.get("q", "")))
        if p == "/api/practice/next":
            with db() as c:
                return self.send(200, {"q": practice.next_q(c, DATA, set(filter(None, q.get("skip", "").split(","))), q.get("focus") or None)})
        if p == "/api/practice/explain":      # 🤖 why the right answer is right and yours isn't (kept once written)
            x = practice.bank(DATA).get(q.get("id", ""))
            if not x:
                return self.send(404, {"error": "unknown question"})
            try:
                return self.send(200, practice_explain(x, int(q.get("choice") or 0)))
            except Exception as ex:      # noqa: BLE001
                return self.send(503, {"error": f"explanation not available: {ex}"})
        if p == "/api/practice/audio":      # 🔊 read a question (and its options) or its answer aloud: for walking
            x = practice.bank(DATA).get(q.get("id", ""))
            if not x:
                return self.send(404, {"error": "unknown question"})
            txt = practice.speech(x, q.get("part", "q"))
            try:
                data = synth(txt)
            except Exception as ex:      # noqa: BLE001
                return self.send(503, {"error": f"voice not available: {ex}"})
            self.send_response(200); self.send_header("Content-Type", "audio/wav"); self.send_header("Content-Length", str(len(data)))
            self.end_headers(); self.wfile.write(data); return
        if p == "/api/practice/stats":
            with db() as c:
                return self.send(200, practice.stats(c, DATA))
        if p == "/api/dict/random":
            return self.send(200, dict_random())
        if p == "/api/dict/ja":
            try:
                return self.send(200, dict_ja(q.get("w", ""), q.get("r", "")))
            except Exception as ex:      # noqa: BLE001
                return self.send(503, {"error": f"Japanese explanation not available: {ex}"})
        if p == "/api/kanji/strokes":
            return self.send(200, {"kanji": [kanji_strokes(ch) for ch in q.get("k", "")[:6]]})
        if p == "/api/dict/sentences":
            return self.send(200, dict_sentences(q.get("q", ""), q.get("norm", "")))
        if p == "/api/define":
            try:
                return self.send(200, define([q.get("d"), q.get("s"), q.get("w")], q.get("r")))
            except sqlite3.Error as ex:
                return self.send(502, {"error": f"dictionary not readable: {ex}"})
        if p == "/api/anki/sentence" and method == "GET":
            try:
                return self.send(200, {"deck": CFG.get("sentence_deck"), "exists": len(anki_sentence_exists(q.get("text", ""))),
                                       "furigana": anki_furigana(q.get("text", ""))})
            except Exception as ex:  # noqa: BLE001
                return self.send(200, {"deck": CFG.get("sentence_deck"), "exists": 0, "error": f"Anki: {ex}"})
        if p == "/api/anki/sentence" and method == "POST":
            try:
                return self.send(200, anki_sentence_add(self.body()))
            except Exception as ex:  # noqa: BLE001
                return self.send(502, {"error": str(ex)})
        if p == "/api/kanji/add" and method == "POST":
            try:
                kk = self.body()["k"]; _KDET.pop(kk, None)
                return self.send(200, kanji_add(kk))
            except Exception as ex:  # noqa: BLE001
                return self.send(502, {"error": f"Anki: {ex}"})
        if p == "/api/kanji/reviews":
            return self.send(200, kanji_reviews(int(q["nid"])))
        if p == "/api/kanji/reset" and method == "POST":
            b = self.body()
            return self.send(200, kanji_reset(int(b["nid"]), str(b.get("k") or "")[:2]))
        if p == "/api/kanji":
            return self.send(200, kanji_detail(q["k"]))
        if p == "/api/open_note":
            anki("guiBrowse", query=f"nid:{int(q['nid'])}")
            return self.send(200, {"ok": True})
        if p == "/api/daily":
            return self.send(200, daily_series(min(730, int(q.get("days", 90)))))
        if p == "/api/vocab/books":
            return self.send(200, vocab_books())
        if p == "/api/vocab/deck":
            tids = [int(x) if x.isdigit() else x for x in (y.strip() for y in (q.get("tids") or "").split(","))
                    if x.isdigit() or re.fullmatch(r"m\d+", x)][:30]       # book ids, or m<id> for an anime episode
            return self.send(200, vocab_deck(tids, max(5, min(500, int(q.get("limit") or 50)))))
        if p == "/api/vocab/skip" and method == "POST":
            b = self.body()
            return self.send(200, vocab_skip(b.get("word") or "", bool(b.get("undo"))))
        mbk = re.fullmatch(r"/api/book_kanji/(\d+)", p)
        if mbk:
            return self.send(200, book_kanji(int(mbk.group(1)), int(q.get("limit", 20)), int(q.get("ch") or 0)))
        if p == "/api/kanji_meet":
            return self.send(200, kanji_meet(int(q.get("limit", 150))))
        if method == "GET" and p == "/api/version":     # the page reloads itself when this changes (phone app: new UI without a restart)
            return self.send(200, {"v": int(max((HERE / f).stat().st_mtime for f in ("index.html", "stats.html")))})
        if method == "GET" and p == "/stats":
            return self.send(200, (HERE / "stats.html").read_bytes(), "text/html; charset=utf-8")
        if p == "/api/known_history":
            return self.send(200, known_history(int(q.get("days", 365))))
        if p == "/api/audio_marks":
            try:
                return self.send(200, audio_marks(q["text"]))
            except OSError as ex:
                return self.send(502, {"error": f"VOICEVOX not reachable: {ex}"})
        if p == "/api/word_audio":
            try:
                data, ctype, src = word_audio(q.get("w", ""), q.get("r", ""))
            except OSError as ex:
                return self.send(502, {"error": f"no recording and VOICEVOX not reachable: {ex}"})
            self.send_response(200)
            self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Audio-Source", src); self.send_header("Cache-Control", "no-store")
            self.end_headers(); self.wfile.write(data)
            return
        if p == "/api/audio":
            if not lang_pt._JA.search(q.get("text", "")) and re.search(r"[A-Za-zÀ-ú]{2}", q.get("text", "")):
                try:              # 🇧🇷 a Portuguese sentence: the Brazilian voice
                    return self.send(200, lang_pt.tts(DATA / "cache" / "tts_pt", q["text"]), "audio/mpeg")
                except RuntimeError as ex:
                    return self.send(503, {"error": str(ex)})
            try:
                voice_mark_listening()
                return self.send(200, synth(q["text"]), "audio/wav")
            except OSError as ex:
                return self.send(502, {"error": f"VOICEVOX not reachable: {ex}"})
        return self.send(404, {"error": "not found"})


def backup_dir():
    return Path(os.path.expanduser(CFG.get("backup_dir") or str(DATA / "backups")))


def backup_now():
    """Copy reader.db (texts, progress, stats, known words) safely while it's in use; keep the last N days."""
    d = backup_dir(); d.mkdir(parents=True, exist_ok=True)
    target = d / f"reader-{time.strftime('%Y-%m-%d')}.db"
    src = sqlite3.connect(str(DB_PATH)); dst = sqlite3.connect(str(target))
    try:
        src.backup(dst)
    finally:
        dst.close(); src.close()
    daily = sorted(d.glob("reader-????-??-??.db"))
    for old in daily[:-max(1, int(CFG.get("backup_keep") or 30))]:
        old.unlink()
    return target


def backup_loop():
    """Once a day (checked every hour), and once at start if today's copy is missing."""
    while True:
        try:
            if not (backup_dir() / f"reader-{time.strftime('%Y-%m-%d')}.db").exists():
                backup_now()
        except Exception as ex:  # noqa: BLE001
            print("backup failed:", ex)
        time.sleep(3600)


def anki_autosync(every=1800):
    """Re-read Anki every 30 minutes (and once soon after start), so kanji you start studying count
    without pressing Refresh. Quietly skipped while Anki is closed."""
    time.sleep(60)
    while True:
        try:
            anki("version")
            IX.build(); IX.error = None
        except Exception:  # noqa: BLE001
            pass
        time.sleep(every)


def main():
    if "--bg-worker" in sys.argv:
        return bg_worker_main()
    init_db()
    start_bg_worker()
    if not IX.load():
        try:
            print("Building Anki index (first run)…", IX.build())
        except Exception as ex:  # noqa: BLE001
            IX.error = str(ex)
            print("Anki not reachable; furigana/grammar data empty until you press Refresh:", ex)
    offline.setup(sys.modules[__name__])
    grammarpack.setup(sys.modules[__name__])
    threading.Thread(target=anki_autosync, daemon=True).start()
    threading.Thread(target=backup_loop, daemon=True).start()
    threading.Thread(target=lambda: (time.sleep(20), kanji_meet()), daemon=True).start()     # warm the kanji counts (Stats page)
    port = int(os.environ.get("READER_PORT") or CFG["port"])
    # ---- mobile: devices + job queue; loopback always, plus Tailscale / home network when switched on
    auth.setup(DB_PATH, CFG, save_settings)
    jobs.setup(DB_PATH)
    jobs.start()
    sync.setup(sys.modules[__name__])
    autoset.setup(sys.modules[__name__])
    audiobooks.setup(sys.modules[__name__], scan=not os.environ.get("YOMU_NO_AUDIOBOOK_SCAN"))
    ankisync.setup(anki)
    grammarpage.setup(sys.modules[__name__])
    patterncorpus.setup(sys.modules[__name__])
    patternpractice.setup(sys.modules[__name__])
    voice.setup(sys.modules[__name__])
    librivox.setup(sys.modules[__name__])
    booksync.setup(sys.modules[__name__])
    print(f"Reader on http://127.0.0.1:{port}  (data: {DB_PATH})")
    extra = [a for a in (os.environ.get("READER_LISTEN") or "").split(",") if a.strip()]   # tests: extra addresses
    auth.Listeners(H, port, extra).serve()


if __name__ == "__main__":
    main()
