# yomu-reader 読む

A local Japanese reading app for learners. It runs on your own computer and opens in your browser,
so pop-up dictionaries like [Yomitan](https://github.com/yomidevs/yomitan) keep working on every word.
It knows which words you know, puts furigana only where you need it, finds grammar points
in each sentence, reads sentences aloud, and keeps track of everything you read.

![Reading view](docs/reader.png)

## What it does

**Reading**
- Paste any text, import EPUB, TXT, PDF and MOBI/AZW3 files, pick articles from the built-in NHK News list,
  or send any web article with the 📥 bookmarklet.
- Furigana only on words you don't know yet. Known words are drawn plainly, colored or underlined, your choice.
- Kanji you haven't studied get a soft tint. Unknown JLPT words up to the level you pick get a dotted underline.
- At the end of a chapter (or on any manga page), tick the words you already know in one go; 😕 I forgot this word brings furigana back.
- Words you click are remembered: 📊 Stats lists the ones you keep looking up, with ＋ Anki and ✓ Known.
- Click a word for its meaning, reading and JLPT level, and press 🔊 to hear it: a native recording from
  JapanesePod101 like Yomitan uses, or the offline VOICEVOX voice when there is none. Mark it known and its furigana goes away.
- People's names (二美子, ハリー) are found automatically or set with 👤 It's a name: no furigana, not counted as words.
- Words whose kanji you've all studied are highlighted; confirm you know one 3 times, a week apart, and it counts as learned.
- Manga: drop a ZIP/RAR/CBZ of pages and it is OCR'd with [mokuro](https://github.com/kha-white/mokuro),
  so every speech bubble can be looked up with Yomitan.
  Zoom into the page (pinch, ⌘/Ctrl-scroll, double-click), drag to move around, or press ↓ / “bubble ▶”
  to follow the page bubble by bubble in reading order.

**Understanding**
- ◦ menu on each sentence: play it aloud ([VOICEVOX](https://voicevox.hiroshiba.jp/), offline), show its grammar points, or translate it in a pop-up.
- Grammar points come from your own Anki sentence cards (for example Bunpro-style notes), with meaning and explanation.
  Points you already know can be hidden with 🙈; a wrong match can be removed from that sentence with ✗.
- Audio player: each word lights up as it is spoken. Go back, replay, pause, skip ahead, 🔁 repeat one sentence,
  go on by itself (off by default; ⚙ Settings), or slow it down (0.6×–1.3×). Click any word to hear just that word again, as it was said in the sentence.
- 🗣 Shadowing mode: plays each sentence, pauses for you to repeat, then goes on.

**Progress**
- Mark a passage, chapter or manga page read, or pin 📍 "read up to here". Nothing is ever counted twice.
- Your exact place is saved in every book and chapter.
- 📊 Stats dashboard in its own tab: tiles for today, words, kanji, level and grammar; click one for details.
  A month or year calendar map of your reading, sentences per day, the kanji you meet most but haven't studied
  (with how much of your reading you'd recognize after the next 50/100/250/500), a chart of how many words you know over time, JLPT words known and left per level,
  a calendar of the days you read, daily goal, sentences, words and characters read, JLPT word coverage, level of each text.
- Finished articles leave the list after 10 days (📌 Keep stops that); your stats stay even when texts or files are deleted.

**🎧 Audiobooks (any language)**
- Everything in your audiobook folder (`~/Documents/LanguageLibrary/audiobooks` by default; ⚙ Settings → Audiobooks) shows under
  🎧 Audiobooks in the Library: a series folder becomes one stacked card with its volumes in order (`1 - …`, `Level 1…5`),
  each volume's files in order (lessons U01…U30, a `Readings` sub-folder after the lessons, CD/Disc folders), M4B chapters too.
- These are just for listening: no word, kanji, grammar or reading stats.
- Player: chapters, ±15 / 30 s, speed 0.8–2× (remembered per book), sleep timer (minutes or end of chapter, fades out),
  bookmarks with a note, back 10 s after a long pause, lock-screen / headphone controls, on to the next part and volume.
  Your place is saved and synced with the phone app, which plays in the background with the screen off.
- 📝 Transcribe: local Whisper ([mlx-whisper](https://github.com/ml-explore/mlx-examples), Apple Silicon) writes down what is said,
  then you can read along with the line being spoken lit up; tap a line to go there. Install it once:
  `python3 -m venv tools/whisper-venv && tools/whisper-venv/bin/pip install mlx-whisper` (or set `whisper_python`).
- 🗑 Delete shows exactly what goes (the folder goes to the Trash; transcripts, cover, offline copy, place and bookmarks are removed).

**Safety**
- A copy of your reading data every day (the last 30 are kept); ⚙ Settings shows them and has Back up now.

**Files**
- A drop folder (`userdata/drop` by default, or any folder you choose in ⚙ Settings): put a PDF, EPUB, MOBI, TXT, ZIP or RAR in it and it is added on its own (books to the library, image files to 📚 Manga).

**Settings**
- ⚙ Settings page for how known words look, furigana, highlights, font, spacing, size and theme,
  plus Anki, audio and folder options.

![Settings](docs/settings.png)

## Everything is optional except Python

| Part | Needed for | Without it |
|---|---|---|
| Python 3.10+ | everything | — |
| [Anki](https://apps.ankiweb.net/) + [AnkiConnect](https://ankiweb.net/shared/info/2055492159) | known kanji, grammar points | nothing counts as known until you mark words yourself; no grammar view |
| [VOICEVOX engine](https://github.com/VOICEVOX/voicevox_engine) | audio | ▶ is silent |
| [mokuro](https://github.com/kha-white/mokuro) | manga OCR | manga import is off |
| 7-Zip (`7zz`) | RAR / 7z in the drop folder | ZIP still works |
| A Yomitan-style SQLite index with Jitendex | meanings in the word pop-up | Yomitan itself still works |
| [Claude Code](https://claude.com/claude-code) (`claude` command, signed in) | 🤖 Ask AI tutor on a sentence | Ask AI is greyed out; set `ai_backend` to `off` to hide it |
| ffmpeg / ffprobe | 🎧 Audiobooks (durations, chapters, covers, transcripts) | the audiobook library stays empty |
| [mlx-whisper](https://pypi.org/project/mlx-whisper/) (own venv) | 📝 audiobook transcripts | no read-along for audiobooks |
| Chrome (Web Speech API) | 🎤 speaking Japanese into Ask AI | type instead; Chrome sends the audio to Google to recognize it |

Anki is read-only, except for buttons you click yourself: “＋ Add to Anki” on a sentence (a card for your sentence deck,
with the grammar part in red, Anki furigana and the English; set the deck and fields in ⚙ Settings → Anki),
“＋ Add to kanji deck” and “＋ Add to today's kanji reviews”.

## Start

```sh
git clone https://github.com/elminino21/yomu-reader.git
cd yomu-reader
./run.sh
```

Then open <http://127.0.0.1:8790>. The first run creates `.venv` and installs the Python packages
(`SudachiPy` for splitting words; `pymupdf` and `mobi` for PDF and MOBI files).

Open ⚙ Settings to point it at your Anki note types and decks. Settings are stored in `config.json`
(see `config.example.json`). Your texts, progress and stats are in `userdata/` and never leave your computer.

## How "known" works

Nothing is assumed. A word counts as known only if:
- it is a single kanji you've studied in your Anki kanji deck (a card that isn't new or suspended), or
- you marked it known in the reader, or
- all its kanji are studied and you confirmed it enough times (⚙ Settings → Known words).

## Notes

- Translation uses Google Translate from your browser and needs the internet. Everything else works offline.
- Only import texts you have the right to read. Nothing is uploaded anywhere.
- The JLPT word lists in `data/jlpt_words` are from [open-anki-jlpt-decks](https://github.com/jamsinclair/open-anki-jlpt-decks) (MIT), based on Jonathan Waller's lists (CC BY).

## License

MIT. See [LICENSE](LICENSE).
