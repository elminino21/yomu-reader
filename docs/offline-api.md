# What the reader UI asks the server for (offline API reference)

This is the exact list of HTTP requests `index.html` makes while you read a **book** (kind `book`), so an app
shell (the Android WebView `shouldInterceptRequest`) can answer them from a prepared offline bundle and queue the
writes. Line numbers refer to `index.html` at the time of writing; search for the function names if they drift.

All JSON requests go through one helper:

```js
const api = async (path, body) => {
  const r = await fetch(path, body === undefined ? {} : {method: "POST",
      headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.error || r.statusText);
  return d;
};
```

So: no body → `GET`; a body → `POST` with a JSON body. Paths are **relative** (`/api/...`), so in the app they
arrive as `https://yomu.app/api/...`. A non-2xx answer becomes an exception whose message is `d.error`; most
callers catch it and show a toast or "Couldn't load", so an offline handler can answer
`503 {"error": "offline"}` for anything it doesn't have and the UI degrades gracefully.

## Query strings: how they are built

Every query value is built with `encodeURIComponent(...)` and concatenated by hand, in a fixed parameter order.
`encodeURIComponent` leaves `A-Z a-z 0-9 - _ . ! ~ * ' ( )` as is and percent-encodes everything else as UTF-8
(space → `%20`, never `+`). In Python the same string is `urllib.parse.quote(s, safe="-_.!~*'()")`.

The bundle's lookup tables are keyed by **the exact path + query the UI builds** (see `routes` / lookup files
below). Recommended matching in the interceptor: first try the raw `path?query` as received; if that misses,
parse the query (percent-decode each value), and rebuild the key with the canonical encoder above in the order
listed here. WebView normally passes the URL through unchanged, so the first try should hit.

Server side, `parse_qs` decodes the values; a missing parameter and an empty one are treated the same.

## 1. Opening a book / changing chapter

| When | Request | Notes |
|---|---|---|
| open from the Library, `#t<id>` in the address bar, start-up | `GET /api/texts/<tid>` | no `ch`: the server answers the book's *current* chapter (`texts.chapter`) |
| change chapter (chapter list, ◀ ▶, `goChapter`), read-along moving on (`bookNextChapter`), `openText(id,false,ch)` | `GET /api/texts/<tid>?ch=<n>` | `n` is a plain integer, 0-based |
| redraw after a word mark (`refreshText`) | `GET /api/texts/<tid>?ch=<cur.chapter>` | books always send `ch` here |
| right after every open, and after most writes | `GET /api/texts` (`loadLib`) | the Library list; sidebar only |
| start-up / after marking read | `GET /api/stats` (`loadStats`), `GET /api/status` (`loadStatus`) | sidebar only |
| book card in the Library | `GET /api/book_info/<tid>` | blurb, chapters, chars, `sync` (has audio) |
| covers | `GET /api/cover/<tid>` (image, `<img>` and Media Session artwork) | binary |

`GET /api/texts/<tid>[?ch=n]` → the whole chapter, ready to render:

```
{id, keep_days, kind:"book", title, source, status, level,
 position, offset,             // saved place in THIS chapter (sentence index, pixel offset)
 pin, pin_hi, rereading, dropped, finished_n, finished_at, kept, is_link,
 stats:{...}, chapter, chapters:[{i,title,n,level,read,chars}], book_stats:{...}, author,
 last_pin, last_read,
 sync: {parts:[{part,dur}], times:{"<idx>": [part, t0, t1, [[b,e,t0,t1], ...word marks]]}},   // only books with audio
 sentences:[{i, p, text, reads, toks:[token, ...]}]}
```

Tokens (`toks[]`): `{s, b, e}` always; clickable words also have `w` (normalised form), `d` (dictionary form),
`r` (hiragana reading), `pos`, `lv`, and either `kana:true` (kana-only content word), `name:true` (a person's
name) or kanji fields `ruby`, `k:{kanji: "studied"|"new"|"suspended"|"missing"}`, `known`, `st`, `why`, `conf`, `need`.

Offline: `position`/`offset` should be patched from the newest queued `position` event for that `(tid, ch)`
(the snapshot holds the place as it was when the bundle was built). For `GET /api/texts/<tid>` without `ch`,
answer the chapter of the newest queued position for that book (or the snapshot `api/texts_<tid>.json`).
Optionally bump `sentences[i].reads` for queued `read`/`readto` events so "✓ read" shows.

## 2. 🎧 Read-along (the `BK` object: `bookListen`, `bookPlay`, `bookTick`, `bookNextPart`)

There is **no separate sync request**: the timings come inside the chapter JSON as `cur.sync`
(`sync.times[idx] = [part, t0, t1, marks]`, seconds into audio part `part`; marks are `[charBegin, charEnd, t0, t1]`
per word). `bookTick` runs on `requestAnimationFrame` and makes no requests.

| When | Request |
|---|---|
| `bookAudio(part)` sets `BK.audio.src` | `GET /api/book_audio/<tid>/<part>` |

That is an `<audio>` element, so the WebView sends **`Range: bytes=N-`** requests and seeks constantly
(`bookSeek`). The offline handler **must** answer Range with `206 Partial Content`, `Content-Range`,
`Accept-Ranges: bytes` and the right `Content-Type` (`audio/mpeg` for .mp3, `audio/mp4` for .m4a/.m4b), or seeking
breaks. Parts are 0-based integers; a book can have several (前編/後編). Moving to the next chapter is a normal
`GET /api/texts/<tid>?ch=<n+1>` (with `BK.moving` set so playback continues), moving to the next volume opens
another book id (`bookNextVolume`) — only works offline if that volume is bundled too.

Not used by read-along but in the same player bar: `▶ Play` on a sentence without audiobook timings uses VOICEVOX:
`GET /api/audio?text=<enc(sentence)>` (WAV) and `GET /api/audio_marks?text=<enc(sentence)>` (JSON) — needs the
Mac; not bundled. Answer 503 offline (the UI toasts "VOICEVOX not reachable").

## 3. Word popup (tap a word: `wordPop` → `loadDefs`)

Clickable = token with `w`. Names (`name:true`) open `namePop`, which makes **no** dictionary request.

1. Always, fire-and-forget (errors ignored) — a **write**:
   `POST /api/lookup {word: t.w || t.s, surface: t.s, reading: t.r, text_id, chapter, idx, sentence}`
2. Definition — exactly one of:
   - English (default; `localStorage.explLang` is `"en"`):
     ```
     GET /api/define?d=${enc(t.d || "")}&s=${enc(t.s)}&w=${enc(t.w)}&r=${enc(t.r || "")}
     ```
     → `{term, entries:[{term, reading, tags:[], senses:[], ex:{ja,en}|null, prio}]}` (≤3 entries)
   - 日本語 (`explLang === "ja"`), `word = t.d || t.w || t.s`:
     ```
     GET /api/define_ja?w=${enc(word)}&r=${enc(t.r || "")}
     ```
     → `{entries:[{term, reading, pos, glosses:[], examples:[]}], source, url}` (or `{entries:[], missing:true}` when the
     Japanese dictionary isn't installed)
3. Only if the user opens "🧩 Word patterns & origins" (AI, needs the Mac + Claude; not bundled):
   `GET /api/word_patterns?w=..&r=..&lang=en|ja`, `GET /api/kanji_history?k=..&lang=..` → answer
   `200 {"error": "offline"}` (the UI shows the error text and lets you retry).
4. 🔊 button (`bindSay` → `sayWord`), uses `fetch` directly and reads the `X-Audio-Source` header:
   ```
   w = t.kana ? (t.d || t.s) : (t.d || t.w || t.s)
   GET /api/word_audio?w=${enc(w)}            (kanji words)
   GET /api/word_audio?w=${enc(w)}&r=${enc(w)} (kana words: reading = the word itself)
   ```
   → audio bytes (`audio/mpeg` from JapanesePod101 or `audio/wav` from VOICEVOX). The bundle only holds the
   recordings already cached on the Mac; otherwise answer 503 `{"error":"offline"}`.

Buttons in the popup (all **writes**, they change how the text renders; not queued in M1 — answer 503 offline so
the UI shows an error instead of pretending): `POST /api/confirm {word[, forgot:true]}`, `POST /api/word
{word, state:"known"|"unknown"|null}`, `POST /api/reading {...}`, `POST /api/name {...}`, `＋ Anki`
(`GET/POST /api/anki/sentence`), Google Translate (external URL, fails offline on its own).

## 4. Kanji popup (`kanjiPop`; Alt-click on a `.kj` span — every key of a token's `k` map)

```
GET /api/kanji?k=${enc(k)}
```
→ `{k, status, keyword, words:[{w,r,m,lv}], strokes:[svg path...], jlpt, nstrokes, on, kun, readings, parts,
mnemonics:[{mine,text,author}], nid}` (from the Anki kanji deck), or for a kanji not in the deck
`{k, status:"missing", on, kun, keyword, meanings:[]}`. In the popup: `▶` buttons → `GET /api/audio?text=…`
(VOICEVOX), "Open in Anki" → `GET /api/open_note?nid=` and `POST /api/kanji/add` (Mac only).

## 5. Sentence menu and grammar (文)

Tap the sentence control → `sentenceMenu` (no request). 文 Grammar → `openGrammar` → `fillGrammar`:

```
GET /api/grammar?text=${enc(sentence.text)}      → {matches:[{point, level, meaning, spans:[[b,e]], notes, ...}],
                                                    hidden_here:[point], hidden_total}
GET /api/weak                                    → {points:{point:"weak"|"adding"|"removing"}, anki_seen}
```
`sentence.text` is exactly `cur.sentences[i].text` from the chapter JSON. ⤢ Expand (`expandGrammar`) sends the
same `/api/grammar?text=` request. Opening a grammar point card:
`GET /api/grammar/point?point=${enc(point)}` (also for "related" points) → point detail incl. Anki examples.

Writes in the grammar panel (not queued in M1): `POST /api/weak {point, op}`, `POST /api/grammar/hide`,
`POST /api/grammar/wrong`. Other menu items: ▶ Play (VOICEVOX, see §2), ★ Save `POST /api/saved {...}`,
🤖 Ask AI `POST /api/ai` (Mac only; `GET /api/ai/status` at start-up), 📍 Read up to here (see §6).

Chapter tools (📈/🔑 panels, optional): `GET /api/chapter_grammar/<tid>?ch=<n>`, `GET /api/book_words/<tid>?ch=<n>`.

## 6. Writes that must be queued offline (position + reading progress)

These are the only writes the offline store queues; replay them with `POST /api/offline/sync` (§8). Each answer
shape matters because the UI reads fields from it.

| UI action | Request | Body | Offline answer the UI needs |
|---|---|---|---|
| scrolling stops 600 ms (`savePos`), chapter change, leaving the page (`pagehide` / `visibilitychange` use `navigator.sendBeacon`, same URL+body) | `POST /api/texts/<tid>/position` | `{position: <sentence idx>, offset: <px>, chapter: <n>}` | `200 {"stats":…, "status":…}` — the UI ignores the body (`.then(loadLib)`); `{}` is fine |
| 📍 Read up to here (`readUpTo`) | `POST /api/texts/<tid>/readto` | `{chapter, idx: <int>}` | uses `stats, status, pin, pin_hi, last_pin, finished_n, finished_at, just_finished, book_stats, counted:{sentences, words, chars}` |
| ✓ Mark read (`markRead`) | `POST /api/texts/<tid>/read` | `{chapter}` (no idx = everything after the pin) | same as readto |
| (manga only) page read | `POST /api/texts/<tid>/read` | `{chapter, idx: [ints]}` | same |
| word lookup log | `POST /api/lookup` | see §3 | `{"ok": true}` |
| 🎧 listening log (read-along / 🗣 shadow sentences heard; batched every ~20 s and on pause / close) | `POST /api/listen` | `{items: [{uid, kind: "readalong"\|"shadow", text_id, chapter, idx, seconds, ts, src}]}` | `{"ok": true}` — the page also keeps unsent items in its own localStorage outbox and resends them (items dedupe by `uid`), so a 503 loses nothing |
| 🗣 Try it: a sentence to check on a 🧩 pattern page | `POST /api/grammar/pattern/check` | `{uid, id, prompt, answer, spoken, ts}` | **don't queue it in the shell, answer 503**: the page keeps the attempt in its localStorage outbox (`ptQ`) until the Mac answers 200 (dedupe by `uid`), resends every 30 s / on `online`, then polls `GET /api/grammar/pattern/practice?id=` for the verdict. Pattern pages (`ppc:<id>`) and their prompts (`ppp:<id>`) are kept in localStorage for offline viewing |
| 🗣 Try it: ⏺ a recorded answer (MediaRecorder, ≤ 30 s) | `POST /api/grammar/pattern/check_audio?uid=&id=&prompt=&ts=` | raw audio body, `Content-Type: audio/webm` (or mp4/ogg) | **answer 503, don't queue**: the clip waits in IndexedDB (`yomu-practice` / `clips`, key = uid) with its `ptQ` entry, uploaded when the Mac answers (a resend of a known uid is ignored); the Mac keeps it in `<data>/practice_audio/<uid>.<ext>`, transcribes it with mlx-whisper (ja) and checks the transcript as a spoken answer. Played back from `GET /api/grammar/pattern/audio?uid=` (Range) |
| 文 sample sentences / prompts / furigana on a 🧩 pattern page | `GET /api/grammar/pattern/samples?id=` · `POST /api/grammar/pattern/samples/more {id}` · `POST /api/grammar/ruby {texts}` · `GET /api/audio?text=` (▶, VOICEVOX) · `GET /api/define` (word sheet) | — | **503 offline, don't queue**: the page keeps samples (`pps:<id>`) and prompts with their vocab chips (`ppp:<id>`) in localStorage, shows Japanese without furigana when `/api/grammar/ruby` fails, and ▶ falls back to the browser's `speechSynthesis` (ja-JP) |
| 🗣 results seen (pattern page, `#practice`) | `POST /api/grammar/pattern/seen` | `{uids: [...]}` | 503 is fine: they stay unseen and the corner notice comes back next time. `GET /api/grammar/pattern/unseen` → `{n, last}` drives the "N checked sentences are ready" notice; `GET /api/grammar/practice?show=all\|unseen\|bad` is the `#practice` list (both 503 offline; the page shows what's still in `ptQ`) |

Note `sendBeacon` sends `Content-Type: application/json` as a Blob POST; `shouldInterceptRequest` can't read POST
bodies on Android — the app needs the usual workaround (a JS shim that mirrors `fetch`/`sendBeacon` bodies to the
`YomuNative` bridge, or an injected fetch override) to capture them.

Offline answers for `readto`/`read`: the UI must not crash if fields are missing; a safe minimal reply is
`{"stats": <cur.stats>, "status": "in_progress", "pin": null, "pin_hi": null, "finished_n": 0, "finished_at": null,
"just_finished": false, "counted": {"sentences": 0, "words": 0, "chars": 0}}` — or better, take `stats` from the
cached chapter JSON. (`book_stats` absent → the UI keeps its old one.)

## 7. Requests that are not about the book (answer from a generic cache or a stub)

Fired on start-up / sidebar refresh regardless of view: `GET /api/texts`, `GET /api/stats`, `GET /api/status`,
`GET /api/ai/status`, `GET /api/picks`, `GET /api/favorites`, `GET /api/media`. Suggested offline behaviour: serve
the last successful online response (cache any 200 GET JSON) or these stubs:
`/api/texts` → `[]` plus the bundled books (each bundle carries `api/texts_list_item.json`, the book's own row of
`GET /api/texts`), `/api/stats` → last cached, `/api/status` → `{"anki":{}, "config":{}}`,
`/api/ai/status` → `{"ok": false, "why": "offline"}`, `/api/picks` → `[]`, `/api/favorites` → `[]`,
`/api/media` → `{"items": []}`.

## 8. Offline bundle endpoints (server, `offline.py`)

Like everything else, these need `Authorization: Bearer <device token>` when not called from the Mac itself.
A real build of a 39-chapter light novel with a 2-part audiobook takes about 5 minutes (mostly the AnkiConnect
kanji lookups) and is ~546 MB, 492 MB of it audio.


| Request | Answer |
|---|---|
| `GET /api/offline/estimate?tid=<id>&audio=1` | `{tid, bytes, parts:{text, dict, audio}, ready, built?}` (estimated until a bundle exists, then exact) |
| `POST /api/offline/prepare {tid, audio:true, rebuild?:false}` | enqueues job kind `offline_book` (jobs.py, one heavy job at a time) → `{job:{id, state, progress, eta_s, msg, ...}}`. Same book again → the same job (a `ready` one while its bundle exists); `rebuild:true` builds a fresh version. Follow it with `GET /api/jobs/<id>`; stop it with `POST /api/jobs/<id>/cancel` |
| `GET /api/offline/list` | `{bundles:[{tid, title, state: ready\|updating\|queued\|processing\|failed\|cancelled, bytes, files, built, expires, audio, index_version, job?:{id,state,progress,eta_s,msg,error}}]}` |
| `GET /api/offline/book_<tid>/manifest.json` | the manifest (below) |
| `GET /api/offline/book_<tid>/<path>` | one bundle file; honours `Range: bytes=a-b` (206) for resume |
| `POST /api/offline/remove {tid}` | deletes the bundle on the Mac |
| `POST /api/offline/sync {device_id, events:[...]}` | applies queued writes (below) |

### Bundle layout: `<DATA>/offline/book_<tid>/`

```
manifest.json
index.html                    the reader UI at build time (manifest.index_version = its sha256[:12])
api/texts_<tid>.json          GET /api/texts/<tid>           (current chapter at build time)
api/texts_<tid>_ch<n>.json    GET /api/texts/<tid>?ch=<n>    for EVERY chapter, byte-for-byte what the server sent
api/book_info_<tid>.json      GET /api/book_info/<tid>
api/texts_list_item.json      this book's row of GET /api/texts
api/weak.json                 GET /api/weak
cover.<ext>                   GET /api/cover/<tid>
dict.json                     {"<request key>": <JSON answer>} for every /api/define and /api/define_ja request
                              the UI can send for a token in the book
kanji.json                    {"/api/kanji?k=<enc(k)>": <answer>} for every kanji span in the book
grammar.json                  {"/api/grammar?text=<enc(sentence)>": <answer>} per sentence, plus
                              {"/api/grammar/point?point=<enc(p)>": <answer>} for every point matched
audio/<part>.<ext>            GET /api/book_audio/<tid>/<part>  (original files, no re-encode)
words/<key>.mp3               GET /api/word_audio?... (only recordings already cached on the Mac)
```

`manifest.json`:

```
{format: 1, tid, title, kind, built, anki_snapshot, index_version, audio: bool,
 files: [{path, bytes, sha256}], total_bytes,
 routes: {"<request key>": "<file path>" , ...},          // whole-file answers (texts, book_info, audio, cover, word audio)
 tables: ["dict.json", "kanji.json", "grammar.json"],      // key → JSON-answer maps
 content_types: {"<file path>": "audio/mpeg", ...}}        // for non-JSON files
```

Request keys are the path + query exactly as the UI builds them (§1–5), e.g. `/api/texts/50?ch=3`,
`/api/book_audio/50/1`, `/api/define?d=%E8%A8%80%E3%81%86&s=%E8%A8%80%E3%81%A3&w=%E8%A8%80%E3%81%86&r=%E3%81%84%E3%81%A3`.
Lookup order for an incoming GET: `routes[key]` → file (Range-capable for audio), else each table's `key`, else
the generic cache / stub (§7), else `503 {"error":"offline"}`.

The server marks a bundle ready only after re-hashing every file against the manifest. The app should verify
each downloaded file's sha256 too, and treat a changed manifest (`built` differs) as a new version.

### Sync

`POST /api/offline/sync`:

```
{device_id: "...", events: [
  {type: "position", tid, ch, idx, off?, ts},          // from POST /api/texts/<tid>/position {position→idx, offset→off, chapter→ch}
  {type: "read",     tid, ch, idx?: [ints], ts},       // from POST /api/texts/<tid>/read     {chapter, idx?}
  {type: "readto",   tid, ch, idx: <int>, ts},         // from POST /api/texts/<tid>/readto   {chapter, idx}
  {type: "lookup",   ts, body: {...}}                  // from POST /api/lookup (body as sent)
  {type: "listen",   ts, body: {items: [...]}}         // from POST /api/listen (body as sent; optional, see §6)
]}
```

`device_id` is taken from the device token when the request comes from a paired device (the body value is
only used for loopback callers). `ts` = Unix seconds (float) when it happened on the phone; it must be unique per event on that device (use ms
precision). The server applies each event through the reader's own `POST /api/texts/<tid>/<sub>` code path, with
the event's `ts` as the time (so reading stats land on the day you read). Idempotent: each
`(device_id, type, tid, ch, idx, ts)` is applied once; sending a batch again is a no-op. Positions: the newest
`ts` wins — an older offline position never overwrites a newer one made on the Mac.

Answer: `{applied, skipped, errors:[{i, error}], positions: {"<tid>": {ch, idx, ts}}}` — the server's place for
every book in the batch after applying; the app can drop the events it sent once it gets a 200.

## 9. 🎧 Audiobooks (audiobooks.py)

Not Japanese reading material: no tokens, no dictionary/grammar tables. Requests the UI makes:

| When | Request |
|---|---|
| Library | `GET /api/audiobooks` → `{items:[{id, title, series, vol, author, lang, course, parts, duration, listened, progress, position:{part,t,ts}, rate, kept, finished, status, transcript:{parts,of}, bundle}], scanning, langs}` |
| player page `#ab=<id>` | `GET /api/audiobooks/<id>` → the item plus `part_list:[{part, title, section, dur, start, chapters:[{t,title}], transcript, transcript_partial}]`, `marks`, `siblings`, `next`, `prev`, `cover`, `job` |
| audio | `GET /api/audiobooks/<id>/audio/<part>` (Range, `audio/mpeg` / `audio/mp4`) |
| cover | `GET /api/audiobooks/<id>/cover` (404 = none; the UI draws a gradient) |
| read-along | `GET /api/audiobooks/<id>/transcript/<part>` → `{part, lang, complete, segments:[{s, e, t}]}` |
| place | `POST /api/audiobooks/<id>/position {part, t[, rate]}` — newest wins (`ts` = now, or the offline event's) |
| settings | `POST /api/audiobooks/<id>/settings {lang?, rate?, kept?, finished?}` |
| bookmarks | `POST /api/audiobooks/<id>/marks {part, t, note}` / `{delete: <mark id>}` |
| 📝 | `POST /api/audiobooks/transcribe {id, parts?}` → `{job}` (kind `transcribe_audiobook`, heavy queue, 10-minute chunks, resumable) |
| 🗑 | `POST /api/audiobooks/delete {ids?|series?, dry:true}` → the plan; `dry:false` deletes |

Offline bundle: `tid = "ab<id>"` everywhere (`/api/offline/estimate?tid=ab12`, `POST /api/offline/prepare {tid:"ab12"}`,
`/api/offline/list`, `/api/offline/remove`, files under `/api/offline/book_ab12/…`). Layout:

```
manifest.json                kind "audiobook", tid "ab12", routes for everything below, tables []
api/audiobook_<id>.json      GET /api/audiobooks/<id>
api/ab_list_item.json        this audiobook's row of GET /api/audiobooks (offline Library)
api/transcript_<part>.json   GET /api/audiobooks/<id>/transcript/<part>
audio/<part>.<ext>           GET /api/audiobooks/<id>/audio/<part>   (original files, hard-linked)
cover.<ext>                  GET /api/audiobooks/<id>/cover
index.html
```

Offline place: `POST /api/audiobooks/<id>/position` is queued as `{type:"ab_position", tid:"ab12", part, t, ts}` and
replayed with `/api/offline/sync` (newest `ts` wins; the answer's `positions["ab12"] = {part, t, ts}`). In the app the
audio is played natively (`YomuNative.abPlay(json)`, `abCmd(cmd)`, `abState()`, state back through `window.abNative(state)`),
and the native player saves the place itself (online POST, else the queued event).

## 10. Always-on sync

See `docs/sync-api.md`: `GET /api/sync/state`, `POST /api/sync/ack`, the manifest's `version` / `sigs`, and the
`offline_refresh` job that keeps prepared bundles current automatically.

## 11. 文 The grammar pack (grammarpack.py)

One bundle for the whole grammar dictionary, so 🔎 grammar search, every grammar card and the 📈 Grammar page work
on the phone without the Mac. tid `"grammar"` everywhere: `GET /api/offline/estimate?tid=grammar`,
`POST /api/offline/prepare {tid:"grammar", rebuild?}` (job kind `grammar_pack`, heavy queue), `POST /api/offline/remove
{tid:"grammar"}`, a row in `/api/offline/list` (`kind:"grammar"`), files under `/api/offline/book_grammar/…`.

```
manifest.json   kind "grammar", version, sigs {points, hanabira, anki, format}, counts, routes {}, tables []
search.json     {format, points: [{point, level, meaning, extra, ref, notes, romaji, alias,      // = /api/grammar/search rows
                                   n, jp, en, ro, mn, lv}],                                     // precomputed normalised strings
                 library: {points, scanned, total}}                                             // = /api/grammar/library (all levels)
points.json     {"<point>": <GET /api/grammar/point?point=<point> answer>}                      // EVERY point: deck, extras, Hanabira reference
```

No timestamps inside the files, so an unchanged dictionary keeps its sha256 and the phone downloads nothing.
The app answers offline: `/api/grammar/search` with a port of `grammar_search()` (GrammarSearch.kt, tested against the
live server's answers), `/api/grammar/point` from points.json (else the books' grammar.json), `/api/grammar/library`
from the pack (else the last online copy, else `{points:[], offline:true, failed:true}`; the page shows a note).

Build: one bulk AnkiConnect `notesInfo` per 500 note ids (≈14k notes, ~1 minute for ~1400 points, ~5.4 MB). Anki closed →
the job ends as `{skipped}` and the previous pack stays. Rebuilt automatically (sync.py's 60 s loop, low priority) when the
deck's points (name, level, meaning, notes) or the Hanabira files change — after 2 min unchanged, at most every 10 min — and
when only the Anki index was re-read (`IX.built`) at most every 12 h. `/api/sync/state` carries `grammar: {version, built,
total_bytes, points, stale, reasons, job?}`; the phone downloads / updates it by itself (delta, atomic swap).
