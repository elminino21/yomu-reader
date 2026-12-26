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
