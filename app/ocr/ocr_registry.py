"""
ocr_registry.py -- remembers which files were already read by Gemini OCR.

Files are recognised by the SHA-256 of their CONTENT, so a renamed copy of
the same PDF or image is still recognised. Also stores the user's
"remember my choice" for what to do with duplicates.

Stored in ocr_registry.json next to app.py (written atomically).
"""

import os
import json
import time
import hashlib
import threading
from typing import Dict, Optional

from utils import paths
REGISTRY_FILE = paths.OCR_REGISTRY_FILE
_lock = threading.Lock()

VALID_CHOICES = ("ask", "skip", "redo")


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _load() -> Dict:
    try:
        with open(REGISTRY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            data.setdefault("files", {})
            data.setdefault("prefs", {})
            return data
    except Exception:
        pass
    return {"files": {}, "prefs": {}}


def _save(data: Dict) -> None:
    tmp = REGISTRY_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, REGISTRY_FILE)


def lookup(sha: str) -> Optional[Dict]:
    """The record for a file already read by GEMINI, else None. A file that was
    only ever read by the basic Tesseract fallback does not count."""
    with _lock:
        rec = _load()["files"].get(sha)
    if rec and rec.get("gemini"):
        return rec
    return None


def record(sha: str, **info) -> None:
    with _lock:
        data = _load()
        info["when"] = time.strftime("%Y-%m-%d %H:%M:%S")
        data["files"][sha] = info
        _save(data)


def forget(sha: str) -> None:
    with _lock:
        data = _load()
        data["files"].pop(sha, None)
        _save(data)


def get_choice() -> str:
    with _lock:
        c = _load()["prefs"].get("duplicate_choice", "ask")
    return c if c in VALID_CHOICES else "ask"


def set_choice(choice: str) -> str:
    if choice not in VALID_CHOICES:
        choice = "ask"
    with _lock:
        data = _load()
        data["prefs"]["duplicate_choice"] = choice
        _save(data)
    return choice


def count() -> int:
    with _lock:
        return len(_load()["files"])
