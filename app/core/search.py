"""
search.py -- Full-text hybrid search across all collections.

Architecture:
    - In-memory inverted index (keyword search) built once, updated
      incrementally -- only new/changed files get re-read.
    - Semantic (vector) search runs alongside it for conceptual/
      paraphrased questions.
    - A robust longest-phrase match handles quote lookups even when
      wrapped in natural conversation ("find this poem: ... for me").
    - Mode-based filtering: when a real phrase match exists, ONLY other
      real phrase matches are allowed in (poetry/verse collections reuse
      the same vocabulary constantly, so keyword/semantic overlap alone
      is too noisy to distinguish "the same poem" from "a similar one").
    - Optional cross-encoder reranking (see reranker.py) for an extra
      precision pass on the final short-list, when available.
"""

import os
import re
import json
import hashlib
import threading
import time
import logging
from typing import List, Dict, Optional

from core import semantic_search

_recall_logger = logging.getLogger("recall")  # shares handlers configured in app.py -- same
                                                # process, same logger name, so warnings here
                                                # land in the same console+file log as everything else
try:
    from core import reranker
    HAS_RERANKER_MODULE = True
except ImportError:
    HAS_RERANKER_MODULE = False

from ocr import ocr_sidecar
from utils.util_names import ascii_filename, ascii_name

from utils import paths
BASE_DIR = paths.ROOT
COLLECTIONS_DIR = paths.COLLECTIONS_DIR
CACHE_DIR = paths.TEXT_CACHE_DIR
SUPPORTED = (".txt", ".md")
SNIPPET_CHARS = 400

try:
    import pdfplumber
    HAS_PDFPLUMBER = True
except ImportError:
    HAS_PDFPLUMBER = False

try:
    import fitz  # PyMuPDF
    HAS_PYMUPDF = True
except ImportError:
    HAS_PYMUPDF = False

HAS_PDF = HAS_PDFPLUMBER or HAS_PYMUPDF


# ── PDF text extraction (multi-strategy) ────────────────────────────

def _extract_with_pymupdf(path: str) -> str:
    if not HAS_PYMUPDF:
        return ""
    try:
        doc = fitz.open(path)
        parts = [page.get_text() for page in doc]
        doc.close()
        return "\n".join(parts)
    except Exception:
        return ""


def _extract_with_pdfplumber(path: str) -> str:
    if not HAS_PDFPLUMBER:
        return ""
    try:
        parts = []
        with pdfplumber.open(path) as pdf:
            for page in pdf.pages:
                t = page.extract_text()
                if t:
                    parts.append(t)
        return "\n".join(parts)
    except Exception:
        return ""


def _ocr_available() -> bool:
    try:
        import pytesseract, pdf2image  # noqa
        return True
    except ImportError:
        return False


def _extract_with_ocr(path: str) -> str:
    """
    Last-resort extraction for scanned PDFs (photographed/scanned pages
    with no real text layer at all -- common for older books). Uses
    Tesseract OCR, with Urdu+English language packs if installed.
    Slow, but this is only used when the normal extraction methods
    above yielded almost nothing.
    """
    if not _ocr_available():
        return ""
    try:
        import pytesseract
        from pdf2image import convert_from_path
        images = convert_from_path(path)
        parts = []
        for img in images:
            try:
                text = pytesseract.image_to_string(img, lang="urd+eng")
            except Exception:
                text = pytesseract.image_to_string(img)  # falls back to English if Urdu pack missing
            parts.append(text)
        return "\n".join(parts)
    except Exception:
        return ""


def _looks_low_quality(text: str) -> bool:
    """Near-empty or mostly-junk text signals a scanned PDF or a failed
    extraction -- worth trying OCR despite its cost."""
    stripped = text.strip()
    if len(stripped) < 50:
        return True
    alnum_count = sum(1 for c in stripped if c.isalnum())
    return (alnum_count / max(1, len(stripped))) < 0.3


def _extract_pdf_text(path: str, progress_cb=None) -> str:
    """
    Tries PyMuPDF and pdfplumber, keeps whichever extracted more text
    (a reasonable proxy for "worked better" on this particular PDF's
    layout/encoding/font quirks). If both still look like they failed
    (near-empty or mostly junk -- typical of a scanned PDF with no real
    text layer), falls back to OCR as a last resort.
    """
    def report(msg):
        if progress_cb:
            progress_cb(msg)

    text_fitz = _extract_with_pymupdf(path)
    text_plumber = _extract_with_pdfplumber(path)
    best = text_fitz if len(text_fitz) >= len(text_plumber) else text_plumber

    if _looks_low_quality(best) and _ocr_available():
        report("Normal extraction looked incomplete — trying OCR (slower, more thorough)...")
        ocr_text = _extract_with_ocr(path)
        if len(ocr_text.strip()) > len(best.strip()):
            best = ocr_text

    return best


# ── PDF text extraction cache ──────────────────────────────────────

def _cache_path_for(path: str) -> str:
    """Cache file of one PDF. The key is the collection + file name (not the drive path), so moving the
    Recall folder or tidying its layout never invalidates the cached text."""
    ap = os.path.abspath(path)
    try:
        rel = os.path.relpath(ap, COLLECTIONS_DIR).replace("\\", "/")
    except ValueError:
        rel = ap
    new = os.path.join(CACHE_DIR, hashlib.sha1(("rel:" + rel).encode("utf-8")).hexdigest() + ".json")
    if os.path.exists(new):
        return new
    # older cache files were keyed by the old absolute path -- still found (and used) if present
    for guess in (os.path.join(paths.ROOT, "collections", rel), ap):
        old = os.path.join(CACHE_DIR, hashlib.sha1(os.path.abspath(guess).encode("utf-8")).hexdigest() + ".json")
        if os.path.exists(old):
            return old
    return new


def _read_pdf_cached(path: str) -> str:
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return ""

    cache_file = _cache_path_for(path)
    if os.path.exists(cache_file):
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                cached = json.load(f)
            if cached.get("mtime") == mtime:
                return cached.get("text", "")
        except Exception:
            pass

    # Text that Gemini OCR already produced for this PDF beats any local extraction.
    text = ocr_sidecar.text(path) or _extract_pdf_text(path)

    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(cache_file, "w", encoding="utf-8") as f:
            json.dump({"mtime": mtime, "text": text, "source": path}, f)
    except Exception:
        pass

    return text


def _read_file(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext in (".txt", ".md"):
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                return f.read()
        except Exception:
            return ""
    if ext == ".pdf" and HAS_PDF:
        return _read_pdf_cached(path)
    return ""


# ── Metadata sidecar lookup ────────────────────────────────────────

def get_metadata(collection: str, filename: str) -> Optional[Dict]:
    base = os.path.splitext(filename)[0]
    meta_path = os.path.join(COLLECTIONS_DIR, collection, f"{base}.meta.json")
    if not os.path.exists(meta_path):
        return None
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


# ── Index = the Library Catalog (catalog.py) ───────────────────────
# The old in-memory word index (rebuilt on every start, re-read from disk) was replaced by a persistent
# SQLite catalog with full-text + fuzzy indexes. These few functions keep the old names working.
from core import catalog

_index_lock = threading.Lock()
_last_full_scan = 0.0


def _ensure_index_fresh() -> None:
    """Callers that set _last_full_scan = 0 just saved something: index it now (in the background)."""
    global _last_full_scan
    if _last_full_scan == 0.0:
        _last_full_scan = time.time()
        threading.Thread(target=catalog.sync, name="catalog-sync-now", daemon=True).start()
    else:
        catalog.ensure_fresh()


def force_reindex() -> None:
    global _last_full_scan
    _last_full_scan = time.time()
    threading.Thread(target=lambda: catalog.sync(force=True), name="catalog-resync", daemon=True).start()


def reprocess_all_pdfs() -> int:
    """Makes every PDF be extracted again with the current pipeline. The old extractions are MOVED to
    data\\versions\\_text_cache_<time> (never deleted), so old text can always be brought back."""
    count = 0
    if os.path.isdir(CACHE_DIR):
        dest = os.path.join(paths.VERSIONS_DIR, "_text_cache_" + time.strftime("%Y%m%d_%H%M%S"))
        os.makedirs(dest, exist_ok=True)
        for fname in os.listdir(CACHE_DIR):
            if fname.endswith(".json"):
                try:
                    os.replace(os.path.join(CACHE_DIR, fname), os.path.join(dest, fname))
                    count += 1
                except Exception:
                    pass
    force_reindex()
    return count


# ── Search ──────────────────────────────────────────────────────────

def _snippet(text: str, pos: int, end: int) -> str:
    half = SNIPPET_CHARS // 2
    start = max(0, pos - half)
    stop = min(len(text), end + half)
    s = text[start:stop].strip()
    if start > 0:
        s = "..." + s
    if stop < len(text):
        s = s + "..."
    return s


def _highlight(snippet: str, keywords: List[str]) -> str:
    for kw in keywords:
        if kw:
            pattern = re.compile(r"\b" + re.escape(kw) + r"\b", re.UNICODE)
            snippet = pattern.sub(lambda m: f"<mark>{m.group()}</mark>", snippet)
    return snippet


def _tokenize(query: str) -> List[str]:
    stops = {"a","an","the","is","in","on","of","and","or","to","i","me","my","what",
             "where","show","find","get","tell","please","about","from","for","with",
             "that","this","it","do","can","give","how","who"}
    words = re.findall(r"[\w\u0600-\u06FF\u0900-\u097F]+", query.lower())
    return [w for w in words if w not in stops and len(w) > 1]


def search(query: str, collection_filter: str = "all", rerank: bool = False) -> List[Dict]:
    """Library search (exact + full-text + extreme fuzzy + titles + meaning). One result per document,
    best passage first. `rerank` is accepted for old callers and ignored (the slow cross-encoder pass was
    removed: the catalog ranking is faster and, for Urdu/Arabic, more accurate)."""
    from core import library_chat
    hits, _info = library_chat.retrieve(query, collection_filter, allow_expand=False)
    keywords = _tokenize(query)
    results, seen = [], set()
    for h in hits:
        if h["doc_id"] in seen:
            continue
        seen.add(h["doc_id"])
        p = library_chat.passage(h, max_chars=1800, want_roman=False)
        text = p["text"]
        results.append({
            "title": h["title"], "collection": h["collection"], "filename": h["filename"],
            "snippet": _highlight(text[:SNIPPET_CHARS * 2], keywords), "full_text": text,
            "match_start": 0, "match_end": len(text), "score": h["score"],
            "matched_words": h.get("matched_words", 0), "source_url": h.get("source_url") or None,
            "match_type": h["kind"], "author": h.get("author", ""), "page": h.get("page"),
        })
    return results


# ── Document management ────────────────────────────────────────────

def add_document(collection: str, filename: str, content: str, source: str = "manual", author: str = "") -> bool:
    col_path = os.path.join(COLLECTIONS_DIR, collection)
    os.makedirs(col_path, exist_ok=True)
    safe = ascii_filename(filename, default_prefix="doc")   # English-only file names (no encoding crashes)
    if not safe.endswith(".txt"):
        safe += ".txt"
    target = os.path.join(col_path, safe)
    try:
        if os.path.exists(target):               # never lose older text: keep it before replacing
            with open(target, "r", encoding="utf-8", errors="ignore") as f:
                old = f.read()
            if old.strip() and old != content:
                from core import roman_store
                roman_store.keep_version(collection, safe, old, "replaced_by_save")
        if source != "ocr":                          # a permanent copy of every saved text (see ledger.py)
            try:
                from core import ledger
                ledger.record(collection, safe, content, author=author, source=source)
            except Exception as e:
                _recall_logger.error(f"LEDGER could not record '{safe}': {e}", exc_info=True)
        with open(target, "w", encoding="utf-8") as f:
            f.write(content)
        if author:
            try:
                catalog.set_author(collection, safe, author)
            except Exception:
                pass
        try:
            catalog.notify_changed(collection, safe)
        except Exception:
            pass
        return True
    except Exception as e:
        _recall_logger.error(f"add_document failed for '{safe}': {e}", exc_info=True)
        return False


def get_document(collection: str, filename: str) -> str:
    return _read_file(os.path.join(COLLECTIONS_DIR, collection, filename))


def delete_document(collection: str, filename: str) -> Dict:
    fpath = os.path.join(COLLECTIONS_DIR, collection, filename)
    if not os.path.exists(fpath):
        return {"success": False, "error": "File not found."}
    try:
        try:                                     # a deleted document is moved to the trash, never destroyed
            import shutil
            trash = os.path.join(paths.DATA, "trash", collection)
            os.makedirs(trash, exist_ok=True)
            shutil.copy2(fpath, os.path.join(trash, time.strftime("%Y%m%d_%H%M%S_") + filename))
        except Exception as e:
            _recall_logger.warning(f"could not copy '{filename}' to trash before deleting: {e}")
        os.remove(fpath)
        try:
            from core import ledger
            ledger.mark_deleted(collection, filename)
        except Exception:
            pass
        cache_file = _cache_path_for(fpath)
        if os.path.exists(cache_file):
            os.remove(cache_file)
        ocr_sidecar.remove(collection, filename)
        meta_path = os.path.join(COLLECTIONS_DIR, collection, os.path.splitext(filename)[0] + ".meta.json")
        if os.path.exists(meta_path):
            os.remove(meta_path)
        catalog.remove_doc(collection, filename)
        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}


def list_documents(collection: str) -> List[str]:
    col_path = os.path.join(COLLECTIONS_DIR, collection)
    if not os.path.isdir(col_path):
        return []
    return sorted([
        f for f in os.listdir(col_path)
        if os.path.splitext(f)[1].lower() in SUPPORTED
        or (os.path.splitext(f)[1].lower() == ".pdf" and HAS_PDF)
    ])


def list_collections() -> List[str]:
    if not os.path.isdir(COLLECTIONS_DIR):
        return []
    return [d for d in os.listdir(COLLECTIONS_DIR)
            if os.path.isdir(os.path.join(COLLECTIONS_DIR, d)) and d not in ("credentials", "images")]


def create_collection(name: str) -> Dict:
    safe = ascii_name(name, default_prefix="collection")
    if not safe:
        return {"success": False, "error": "Invalid name."}
    if safe.lower() in ("credentials", "images"):
        return {"success": False, "error": "That name is reserved."}
    col_path = os.path.join(COLLECTIONS_DIR, safe)
    if os.path.isdir(col_path):
        return {"success": False, "error": "A collection with that name already exists."}
    try:
        os.makedirs(col_path, exist_ok=True)
        return {"success": True, "name": safe}
    except Exception as e:
        return {"success": False, "error": str(e)}


def delete_collection(name: str) -> Dict:
    if name.lower() in ("credentials", "images"):
        return {"success": False, "error": "Cannot delete this reserved folder."}
    col_path = os.path.join(COLLECTIONS_DIR, name)
    if not os.path.isdir(col_path):
        return {"success": False, "error": "Collection not found."}
    try:
        import shutil as _shutil
        for fname in os.listdir(col_path):
            catalog.remove_doc(name, fname)
        try:
            from core import ledger
            ledger.collection_deleted(name)
        except Exception:
            pass
        trash = os.path.join(paths.DATA, "trash")          # moved, not destroyed
        os.makedirs(trash, exist_ok=True)
        _shutil.move(col_path, os.path.join(trash, time.strftime("%Y%m%d_%H%M%S_") + name))
        ocr_sidecar.remove_collection(name)
        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}


def rename_collection(old_name: str, new_name: str) -> Dict:
    safe_new = ascii_name(new_name, default_prefix="collection")
    if not safe_new:
        return {"success": False, "error": "Invalid new name."}
    old_path = os.path.join(COLLECTIONS_DIR, old_name)
    new_path = os.path.join(COLLECTIONS_DIR, safe_new)
    if not os.path.isdir(old_path):
        return {"success": False, "error": "Collection not found."}
    if os.path.isdir(new_path):
        return {"success": False, "error": "A collection with that name already exists."}
    try:
        authors = catalog._load_authors()
        for fname in os.listdir(old_path):
            catalog.remove_doc(old_name, fname)
            if f"{old_name}/{fname}" in authors:             # authors follow the renamed collection
                authors[f"{safe_new}/{fname}"] = authors.pop(f"{old_name}/{fname}")
        catalog._save_authors(authors)
        try:
            from core import ledger
            ledger.collection_renamed(old_name, safe_new)
        except Exception:
            pass
        os.rename(old_path, new_path)
        ocr_sidecar.rename_collection(old_name, safe_new)
        return {"success": True, "name": safe_new}
    except Exception as e:
        return {"success": False, "error": str(e)}


def collection_stats() -> Dict[str, int]:
    stats = {}
    for col in list_collections():
        stats[col] = len(list_documents(col))
    return stats


VIDEO_SOURCE_TYPES = {
    "youtube", "instagram", "tiktok", "facebook", "twitter",
    "vimeo", "local_video", "google_drive",
}


def storage_used_bytes() -> int:
    total = 0
    if not os.path.isdir(COLLECTIONS_DIR):
        return 0
    for root, _, files in os.walk(COLLECTIONS_DIR):
        for fname in files:
            try:
                total += os.path.getsize(os.path.join(root, fname))
            except OSError:
                pass
    return total


def count_videos_transcribed() -> int:
    count = 0
    for col in list_collections():
        for fname in list_documents(col):
            meta = get_metadata(col, fname)
            if meta and meta.get("source_type") in VIDEO_SOURCE_TYPES:
                count += 1
    return count
