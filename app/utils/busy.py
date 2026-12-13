"""busy.py -- lets background work (indexing, embeddings, Roman copies) step aside while a question is
being answered. On a 2-core PC the background work used to make answers take 10-25 s longer."""
import time
import threading

_lock = threading.Lock()
_active = 0
_last_end = 0.0


def chat_started() -> None:
    global _active
    with _lock:
        _active += 1


def chat_finished() -> None:
    global _active, _last_end
    with _lock:
        _active = max(0, _active - 1)
        _last_end = time.time()


def chat_active() -> bool:
    return _active > 0 or (time.time() - _last_end) < 3.0


def yield_to_chat(max_wait: float = 120.0) -> None:
    """Background threads call this between small units of work."""
    t0 = time.time()
    while chat_active() and time.time() - t0 < max_wait:
        time.sleep(0.5)


def idle_for(seconds: float) -> bool:
    """True when no question has been asked for at least `seconds`."""
    return _active == 0 and (time.time() - _last_end) >= seconds
