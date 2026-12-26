# Always-on phone sync (sync.py)

The Mac is the main keeper: the phone app mirrors it ("laptop wins") and only asks when a book was read on
**both** devices since their last sync and the places differ. Device auth as everywhere else
(`Authorization: Bearer <device token>`; loopback is the Mac itself, device `"mac"`).

## Endpoints

| Request | Answer |
|---|---|
| `GET /api/sync/state?since=<cursor>&tids=1,2` | see below. `since` defaults to the cursor this device last acknowledged; `tids` adds books to the ones bundled on the Mac |
| `POST /api/sync/ack {cursor}` | remembers `cursor` as this device's last successful sync (`sync_devices`) → `{ok, cursor}`; a cursor in the future is refused (400) |

`GET /api/sync/state` →

```
{cursor, server_time, since, device,
 books: [{tid, title, kind, status, removed,
          position: {ch, idx, off, ts},           // the Mac's current place (texts.chapter + positions row)
          others_ts, others_since: bool,          // last reading activity by any OTHER device / the Mac; > since?
          mine_ts,                                // last reading activity by this device (online or replayed)
          pins: {"<ch>": {idx, hi}}, reads: {n, last},
          bundle: {version, built, audio, total_bytes, stale: bool, reasons: [content|state|anki|ui],
                   job?: {id, kind, state, progress, eta_s, msg}} | null}
         | {tid, missing: true}],
 known: {sig, words: [{word, state, ts}]},        // known_sig() and manual word marks changed after `since`
 anki: {snapshot, kanji_note_type, kanji_field},  // so the app can read the same deck from AnkiDroid
 grammar: {tid:"grammar", version, built, total_bytes, points, stale, reasons, job?} | null}   // 文 grammar pack, offline-api.md §11
```

`GET /api/sync/state?abs=ab12,ab13` also answers `audiobooks: [{tid:"ab12", id, title, kind:"audiobook",
position:{part, t, ts, device}, rate, finished, kept, remove_local, bundle}]` for every audiobook bundled on the Mac plus
the ones asked for (`{tid, missing:true, remove_local:true}` when it was deleted). The phone takes the Mac's place unless
it still has an unsent `ab_position` for that audiobook (then it pushes it; the newest wins on the Mac), refreshes its
copy when `bundle.version` differs, and drops its copy when `remove_local` is true (deleted, or finished and not
📌 kept for more than `audiobook_finished_keep_days`, default 2).

## Cursors and the conflict rule

* Cursor = server time of a state the phone fully applied (it acks it after the pull). Server-side only times
  are compared, so phone clock skew doesn't matter.
* **Reading activity** (`sync_activity`, one row per book × device): written around every
  `POST /api/texts/<tid>/position|read|readto` that succeeds — a position save that doesn't move the place
  (just opening the book) is not activity. Replayed offline events (`/api/offline/sync`) count as the phone's
  (`offline.call(..., device=)`), online reading through the app's proxy too (the token's device).
* `others_since` = some other device (normally the Mac, `"mac"`) read this book after `since`.
* The phone asks only when it **also** has unsent offline places for the book and they are more than 2
  sentences / a chapter away from the Mac's place. Otherwise: no unsent phone place → take the Mac's; only
  the phone read → push it (newest ts wins on the server, as before). Default answer: laptop.

## Stale bundles and automatic refresh

The manifest now records what a bundle was built from (`sigs`, computed before the build starts) and a
`version` (sha256 over every path + sha256, 16 hex):

| sig | changes when | |
|---|---|---|
| `content` | chapters (index, title, sentence count, size) or book audio | light refresh |
| `state` | read marks, pins, finished, status, word marks (`known_sig`), readings / names, grammar choices — *not* the reading position (the phone patches that itself) | light refresh |
| `ui` | `index.html` | light refresh |
| `anki` | the set of studied / suspended kanji, number of grammar points | full rebuild if the last full one is > 12 h old, else light |

A stale bundle is rebuilt by job kind `offline_refresh` (jobs.py "heavy": one heavy job at a time):

* only after the book has been left alone for 2 minutes (`QUIET_S`) and at most once per
  `offline_refresh_min` minutes per book (config, default 10);
* the background check (every 60 s) only enqueues when no other heavy job is queued or running (low
  priority); a phone asking via `/api/sync/state` enqueues regardless (it still waits its turn);
* light refresh = the normal build with `reuse`: chapters, book info, list row, weak points and the UI are
  produced fresh; dictionary / kanji / grammar answers are taken from the old bundle and only missing keys are
  asked for; files that are the very same file as before (hard-linked audio) keep their sha256 without
  re-hashing. Measured on a 4-chapter book: full build 156 s, light refresh 2.8 s.

The phone compares `bundle.version` with its own and downloads only files whose sha256 changed
(staging directory + atomic swap on the phone, so the book stays readable during the update).

## AnkiWeb (ankisync.py)

The Mac pushes its Anki collection to AnkiWeb with AnkiConnect `sync` every 15 minutes while Anki is open, and
45 s after any reader write to Anki (`addNote`, `setDueDate`, `unsuspend`). Skipped quietly when Anki is closed
or not logged in. `YOMU_NO_ANKI_SYNC=1` turns it off (tests). The phone reads AnkiDroid (synced with AnkiWeb)
while the Mac is out of reach.

## Testing

`tests/test_sync.py` runs against a test server on a database copy (instructions at the top of the file).

## 📲 Automatic phone library (autoset.py)

Whatever you read on the Mac is on the phone without asking. The Mac decides the set (the "auto set"), the phone obeys.

* **Active** = a saved place, read marks or reading activity (any device); audiobooks: a saved place.
* **Caps per kind**: the most recently active `phone_books` (5) books, `phone_manga` (5) manga, `phone_audiobooks` (3)
  audiobooks; older ones fall off. Dropped / finished (status `read`; an audiobook finished more than
  `audiobook_finished_keep_days` ago) / removed → off the phone, unless 📌 **Keep on phone** (`phone_keep`; audiobooks
  also their own 📌). Kept items stay beyond the caps; only removing them from the library takes them off.
* **Next volume**: past `phone_next_at` (80 %) of a volume in a series (books/manga by the Library's series rule +
  volume number, audiobooks by their `next`), the next volume joins with reason `next`, outside the caps until opened.
* **Travel mode** (`phone_travel`, switchable on the Mac and in the app): caps become `phone_travel_books` /
  `phone_travel_manga` (10 / 10), the next volume of everything in the set comes too, and all of it is prepared
  right away. Switched off: the caps come down by one per kind per day (oldest fall off first).
* Books come with their read-along audio; manga with the page images of the current volume and the next
  `phone_manga_vols - 1` (routes `/manga/<tid>/<vol>/<page>`); 🔊 recordings for up to `phone_word_audio` (400) unknown
  words per book, most frequent first, ≤ `phone_word_audio_mb` (20) MB, fetched once ever (JapanesePod101 at most one
  request per 1.5 s, cached; VOICEVOX when it has none).
* Bundles for the set are built as low-priority jobs (sync.py's loop: one at a time when the heavy queue is idle; a
  phone asking or travel mode: all queued at once, still one heavy job at a time).

`GET /api/sync/state?…&have=<every tid on the phone>` →
`auto: {on, caps, travel, travel_caps, travel_off_at, manga_vols, audio_mobile, storage_gb, next_at,
items: [{tid, kind, last, reason: recent|kept|next, audio, title, bundle: {version, total_bytes, …, job?} | null, job?}],
drop: [{tid, why: older|dropped|finished|removed}]}`.

The phone (SyncWorker + AutoSet.kt): downloads missing items (delta + staging as for any bundle; audio items wait for
Wi-Fi when `audio_mobile` is off), removes copies the set brought that left it, removes hand-picked copies only when
dropped / finished / removed. **Storage guard** (StorageGuard.kt): within `storage_gb` (default 15 GB, also settable on
the Offline screen) the grammar pack, hand-picked and kept items always count; the automatic ones fill up to 95 % in
priority order (kept → most recent → next volumes); what doesn't fit is removed (oldest automatic first, with a
notification) or not downloaded. The Offline screen and the reader's side panel show
"Last synced 5 min ago · 4 books · 3 manga · 1 audiobook · 6.2 GB of 15 GB" plus downloads and problems.

| Request | |
|---|---|
| `GET /api/sync/auto` | settings, the set (with Mac-side bundle sizes / jobs), kept tids, each phone's last report |
| `POST /api/sync/auto {phone_*}` | change settings (a phone may only change `phone_storage_gb` and `phone_travel`) |
| `POST /api/sync/keep {tid, keep}` | 📌 keep on phone ("12" book, "ab3" audiobook) |
| `POST /api/sync/report {bundles:[{tid,title,bytes,state,version,auto}], used_bytes, free_bytes, auto_on}` | the phone's holdings (Settings → Devices) |
