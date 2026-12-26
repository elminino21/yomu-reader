"""☁️ Keep AnkiWeb current from the Mac: AnkiConnect's `sync` action every SYNC_EVERY seconds while Anki is open,
and once shortly after the reader changes something in Anki (a card added, a due date moved, a kanji
unsuspended), so AnkiDroid on the phone sees the same study state even while the Mac sleeps.

Quietly does nothing while Anki is closed, not logged in to AnkiWeb, or busy. YOMU_NO_ANKI_SYNC=1 turns it off
(tests). server.py: setup(anki_fn) at start, changed() after every Anki write (done inside server.anki()).
"""
import os
import threading
import time

SYNC_EVERY = 15 * 60
DEBOUNCE_S = 45                  # a burst of writes (several cards added) → one sync
WRITES = {"addNote", "setDueDate", "unsuspend"}

_anki = None
_timer = None
_lock = threading.Lock()
_running = threading.Lock()
status = {"last_ok": None, "last_error": None, "last_try": None}


def enabled():
    return _anki is not None and os.environ.get("YOMU_NO_ANKI_SYNC") != "1"


def sync_now():
    """One AnkiWeb sync; True if it went through. Never raises."""
    if not enabled() or not _running.acquire(blocking=False):
        return False
    try:
        status["last_try"] = time.time()
        _anki("version")                  # Anki closed → ConnectionRefused, skipped quietly
        _anki("sync")
        status.update(last_ok=time.time(), last_error=None)
        return True
    except Exception as ex:  # noqa: BLE001
        status["last_error"] = str(ex)[:200]
        return False
    finally:
        _running.release()


def changed(action=None):
    """Called after an Anki write: sync once DEBOUNCE_S later (restarting the wait on every new write)."""
    global _timer
    if not enabled() or (action and action not in WRITES):
        return
    with _lock:
        if _timer:
            _timer.cancel()
        _timer = threading.Timer(DEBOUNCE_S, sync_now)
        _timer.daemon = True
        _timer.start()


def _loop():
    time.sleep(90)
    while True:
        sync_now()
        time.sleep(SYNC_EVERY)


def setup(anki_fn):
    global _anki
    _anki = anki_fn
    if enabled():
        threading.Thread(target=_loop, daemon=True, name="anki-sync").start()
