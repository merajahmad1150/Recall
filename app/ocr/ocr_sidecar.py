"""
ocr_sidecar.py -- stores Gemini OCR text NEXT TO (not inside) a collection.

A scanned or handwritten PDF has no usable text of its own. After Gemini
reads it, the page-by-page result is saved in
    ocr_store/<collection>/<pdf file name>.json
and search.py / precise_extract.py prefer that text over their own weaker
extraction. The PDF itself is never modified.

Kept free of any other Recall import so search.py can use it without
creating an import loop.
"""

import os
import json
import time
import shutil
from typing import Dict, List, Optional

from utils import paths
COLLECTIONS_DIR = paths.COLLECTIONS_DIR
STORE_DIR = paths.OCR_STORE_DIR


def _rel_parts(pdf_path: str):
    """(collection, filename) if the file lives inside collections/, else None."""
    try:
        rel = os.path.relpath(os.path.abspath(pdf_path), COLLECTIONS_DIR)
    except ValueError:
        return None
    parts = rel.replace("\\", "/").split("/")
    if len(parts) != 2 or parts[0] in ("..", "."):
        return None
    return parts[0], parts[1]


def sidecar_path(pdf_path: str) -> Optional[str]:
    cp = _rel_parts(pdf_path)
    if not cp:
        return None
    return os.path.join(STORE_DIR, cp[0], cp[1] + ".json")


def load(pdf_path: str) -> Optional[Dict]:
    """Returns the stored record, or None when there is none (or it is stale)."""
    sp = sidecar_path(pdf_path)
    if not sp or not os.path.exists(sp):
        return None
    try:
        with open(sp, "r", encoding="utf-8") as f:
            rec = json.load(f)
        # If the PDF was replaced by a different file with the same name, the stored
        # text no longer belongs to it. Size is a cheap, reliable enough check.
        if rec.get("pdf_size") is not None and os.path.exists(pdf_path) \
                and rec["pdf_size"] != os.path.getsize(pdf_path):
            return None
        if not any((p or "").strip() for p in rec.get("pages", [])):
            return None
        return rec
    except Exception:
        return None


def pages(pdf_path: str) -> Optional[List[str]]:
    rec = load(pdf_path)
    return rec["pages"] if rec else None


def text(pdf_path: str) -> Optional[str]:
    p = pages(pdf_path)
    if not p:
        return None
    return "\n\n".join(x.strip() for x in p if (x or "").strip())


def save(pdf_path: str, page_texts: List[str], meta: Dict) -> str:
    """Atomic write (temp file + replace), keeps the previous version as .prev.json."""
    sp = sidecar_path(pdf_path)
    if not sp:
        raise ValueError("The PDF must be inside a collection to store OCR text for it.")
    os.makedirs(os.path.dirname(sp), exist_ok=True)
    if os.path.exists(sp):
        try:
            # A re-read that stops half-way must never destroy a fuller older text: when the new record has
            # less text than the old one, the old one is kept (timestamped) in data\\versions first.
            with open(sp, "r", encoding="utf-8") as f:
                old = json.load(f)
            old_n = sum(1 for p in old.get("pages", []) if (p or "").strip())
            new_n = sum(1 for p in page_texts if (p or "").strip())
            if old_n > new_n or (not old.get("partial") and meta.get("partial")):
                vd = os.path.join(paths.VERSIONS_DIR, os.path.basename(os.path.dirname(sp)), os.path.basename(sp)[:-5])
                os.makedirs(vd, exist_ok=True)
                shutil.copy2(sp, os.path.join(vd, time.strftime("%Y%m%d_%H%M%S") + "_before_reread.json"))
        except Exception:
            pass
        try:
            shutil.copy2(sp, sp[:-5] + ".prev.json")
        except Exception:
            pass
    rec = dict(meta)
    rec["pages"] = page_texts
    rec["pdf_size"] = os.path.getsize(pdf_path)
    rec["saved_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    tmp = sp + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rec, f, ensure_ascii=False)
    os.replace(tmp, sp)
    return sp


def remove(collection: str, filename: str) -> None:
    for suffix in (".json", ".prev.json"):
        p = os.path.join(STORE_DIR, collection, filename + suffix)
        if os.path.exists(p):
            try:                                   # moved to the trash, never destroyed
                td = os.path.join(paths.DATA, "trash", "ocr_store", collection)
                os.makedirs(td, exist_ok=True)
                shutil.move(p, os.path.join(td, time.strftime("%Y%m%d_%H%M%S_") + os.path.basename(p)))
            except Exception:
                pass


def remove_collection(collection: str) -> None:
    src = os.path.join(STORE_DIR, collection)
    if os.path.isdir(src):
        try:
            td = os.path.join(paths.DATA, "trash", "ocr_store")
            os.makedirs(td, exist_ok=True)
            shutil.move(src, os.path.join(td, time.strftime("%Y%m%d_%H%M%S_") + collection))
        except Exception:
            shutil.rmtree(src, ignore_errors=True)


def rename_collection(old: str, new: str) -> None:
    src = os.path.join(STORE_DIR, old)
    if os.path.isdir(src):
        try:
            os.rename(src, os.path.join(STORE_DIR, new))
        except Exception:
            pass
