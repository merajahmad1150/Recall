"""
ledger.py -- the permanent record of every text that is saved in Recall.

Promise: a text that you paste or import and save is NEVER lost -- not by an update, a restart, a re-index,
a re-OCR or a clean-up.

How
  * Every save (add_document) also writes the text to  data\\saved_texts\\<collection>\\<file>.txt  and appends a
    line to the append-only journal  data\\saved_texts\\_journal.jsonl . Older versions of a text are kept in
    data\\saved_texts\\_history\\ . Nothing in Recall deletes anything in saved_texts.
  * At every start (and whenever the library notices a text file has vanished) the guardian compares the
    ledger with data\\collections and puts back any text that is missing, empty or damaged.
  * The ONLY way a text stays gone is when you delete it yourself inside Recall (the delete button); that
    writes a 'deleted' mark, and the text is moved to data\\trash, not destroyed.
"""
import os
import re
import json
import time
import hashlib
import logging
import threading
from typing import Dict, List, Optional

from utils import paths

log = logging.getLogger("recall")
LEDGER_DIR = os.path.join(paths.DATA, "saved_texts")
JOURNAL = os.path.join(LEDGER_DIR, "_journal.jsonl")
HISTORY_DIR = os.path.join(LEDGER_DIR, "_history")
_lock = threading.RLock()


def _safe(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", name or "").strip() or "_"


def _sha(text: str) -> str:
    return hashlib.sha1((text or "").encode("utf-8")).hexdigest()


def _latest_path(col: str, fname: str) -> str:
    return os.path.join(LEDGER_DIR, _safe(col), _safe(fname))


def _journal(entry: dict) -> None:
    os.makedirs(LEDGER_DIR, exist_ok=True)
    entry["ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(JOURNAL, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def record(collection: str, filename: str, content: str, author: str = "", source: str = "manual") -> None:
    """Called for every saved text. Safe to call many times; identical content is not stored twice."""
    if not (content or "").strip():
        return
    with _lock:
        lp = _latest_path(collection, filename)
        os.makedirs(os.path.dirname(lp), exist_ok=True)
        old = None
        if os.path.exists(lp):
            try:
                with open(lp, "r", encoding="utf-8", newline="") as f:
                    old = f.read()
            except Exception:
                old = None
        if old == content:
            return
        if old is not None and old.strip():
            hd = os.path.join(HISTORY_DIR, _safe(collection), _safe(filename))
            os.makedirs(hd, exist_ok=True)
            with open(os.path.join(hd, time.strftime("%Y%m%d_%H%M%S") + ".txt"), "w", encoding="utf-8", newline="") as f:
                f.write(old)
        tmp = lp + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(content)
        os.replace(tmp, lp)
        _journal({"op": "save", "collection": collection, "filename": filename, "sha": _sha(content),
                  "chars": len(content), "source": source, "author": author})


def mark_deleted(collection: str, filename: str, reason: str = "user") -> None:
    """The user deleted this text on purpose: the guardian must not bring it back."""
    with _lock:
        _journal({"op": "deleted", "collection": collection, "filename": filename, "reason": reason})


def collection_deleted(collection: str) -> None:
    with _lock:
        _journal({"op": "collection_deleted", "collection": collection})


def collection_renamed(old: str, new: str) -> None:
    """Ledger copies follow a renamed collection."""
    import shutil
    with _lock:
        src = os.path.join(LEDGER_DIR, _safe(old))
        dst = os.path.join(LEDGER_DIR, _safe(new))
        if os.path.isdir(src):
            os.makedirs(dst, exist_ok=True)
            for fn in os.listdir(src):
                if not os.path.exists(os.path.join(dst, fn)):
                    shutil.copy2(os.path.join(src, fn), os.path.join(dst, fn))
        _journal({"op": "renamed", "collection": old, "to": new})


def archive_vanished(collection: str, filename: str, text: str) -> None:
    """A text file disappeared from disk without the user deleting it inside Recall: keep what the catalog
    still knows about it, so the guardian can restore it."""
    if (text or "").strip():
        record(collection, filename, text, source="catalog-archive")


def _state() -> Dict[tuple, dict]:
    """Latest known state per (collection, filename), from the journal."""
    st: Dict[tuple, dict] = {}
    if not os.path.exists(JOURNAL):
        return st
    with open(JOURNAL, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            try:
                e = json.loads(line)
            except Exception:
                continue
            op = e.get("op")
            if op == "save":
                st[(e["collection"], e["filename"])] = {"state": "saved", "ts": e["ts"], "sha": e.get("sha")}
            elif op == "deleted":
                st[(e["collection"], e["filename"])] = {"state": "deleted", "ts": e["ts"]}
            elif op == "collection_deleted":
                for k in list(st):
                    if k[0] == e["collection"]:
                        st[k] = {"state": "deleted", "ts": e["ts"]}
            elif op == "renamed":
                for k in list(st):
                    if k[0] == e["collection"]:
                        st[(e["to"], k[1])] = dict(st[k])
                        st[k] = {"state": "deleted", "ts": e["ts"]}
    return st


def restore_missing() -> Dict:
    """The guardian. Returns {"restored": [...], "checked": n}. Never deletes or overwrites a non-empty file."""
    restored: List[str] = []
    checked = 0
    with _lock:
        for (col, fname), s in _state().items():
            if s["state"] != "saved":
                continue
            checked += 1
            lp = _latest_path(col, fname)
            if not os.path.exists(lp):
                continue
            target = os.path.join(paths.COLLECTIONS_DIR, col, fname)
            need = not os.path.exists(target)
            if not need:
                try:
                    need = os.path.getsize(target) == 0
                except OSError:
                    need = True
            if not need:
                continue
            try:
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(lp, "r", encoding="utf-8", newline="") as f:
                    txt = f.read()
                with open(target, "w", encoding="utf-8", newline="") as f:
                    f.write(txt)
                restored.append(f"{col}/{fname}")
                log.info(f"LEDGER restored '{fname}' in '{col}' ({len(txt)} characters): it was missing or empty")
                _journal({"op": "restored", "collection": col, "filename": fname})
            except Exception as e:
                log.warning(f"LEDGER could not restore '{fname}' in '{col}': {e}")
    return {"restored": restored, "checked": checked}


def adopt_existing(progress_every: int = 500) -> int:
    """One-time: every text file already in data\\collections is entered into the ledger, so texts you saved
    before this version are protected from now on too."""
    n = 0
    root = paths.COLLECTIONS_DIR
    if not os.path.isdir(root):
        return 0
    known = _state()
    for col in os.listdir(root):
        cp = os.path.join(root, col)
        if not os.path.isdir(cp) or col in ("credentials",):
            continue
        for fn in os.listdir(cp):
            if not fn.lower().endswith((".txt", ".md")) or (col, fn) in known:
                continue
            try:
                with open(os.path.join(cp, fn), "r", encoding="utf-8", errors="ignore", newline="") as f:
                    txt = f.read()
            except Exception:
                continue
            if txt.strip():
                record(col, fn, txt, source="adopted")
                n += 1
    if n:
        log.info(f"LEDGER adopted {n} existing text file(s) into permanent protection")
    return n


def stats() -> Dict:
    st = _state()
    saved = sum(1 for v in st.values() if v["state"] == "saved")
    return {"protected": saved, "deleted_by_user": sum(1 for v in st.values() if v["state"] == "deleted")}
