"""progress.py -- lets a long answer tell the chat page what it is doing right now ("Reading part 3 of 9 ...")."""
import threading
import time
from typing import Dict

_local = threading.local()
_state: Dict[str, Dict] = {}


def bind(key: str) -> None:
    _local.key = key
    _state[key] = {"text": "", "ts": time.time()}


def say(text: str) -> None:
    k = getattr(_local, "key", None)
    if k:
        _state[k] = {"text": text, "ts": time.time()}


def get(key: str) -> str:
    return (_state.get(key) or {}).get("text", "")


def clear(key: str) -> None:
    _state.pop(key, None)
