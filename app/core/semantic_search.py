"""
semantic_search.py -- search by MEANING across languages (English question -> Arabic / Urdu / Hindi text).

Uses the multilingual sentence model paraphrase-multilingual-MiniLM-L12-v2 (one vector space for
50+ languages, so "patience in hardship" can find a Quran verse written only in Arabic).

Fast version (v1.12): all vectors live in ONE in-memory numpy matrix; a question is one matrix product
(milliseconds, instead of looping over every vector in Python). Vectors are stored as .npy files next
to a small .json (chunks), converted once from the old JSON cache. New documents are embedded in a
background thread, so saving or searching is never blocked.
"""
import os
import re
import json
import time
import queue
import hashlib
import logging
import threading
from typing import Dict, List

import numpy as np

from utils import paths

log = logging.getLogger("recall")
BASE_DIR = paths.ROOT
EMBED_CACHE_DIR = paths.EMBED_LEGACY_DIR
EMBED_DIR = paths.EMBED_DIR
MODEL_NAME = "paraphrase-multilingual-MiniLM-L12-v2"
CHUNK_SIZE = 600
CHUNK_OVERLAP = 100
MIN_SIMILARITY_THRESHOLD = 0.35

_model = None
_availability_cache = None
_lock = threading.RLock()
_mat = None                    # (N, dim) float32, rows L2-normalised
_meta: List[tuple] = []        # per row: (collection, filename, chunk_index)
_chunks: Dict[tuple, List[str]] = {}
_version = 0
_loaded_version = -1
_q: "queue.Queue" = queue.Queue()
_worker = None


def is_available() -> bool:
    global _availability_cache
    if _availability_cache is not None:
        return _availability_cache
    try:
        import sentence_transformers  # noqa
        _availability_cache = True
    except Exception:
        _availability_cache = False
    return _availability_cache


_model_lock = threading.Lock()


def _get_model():
    """Loaded once. (Before, the warm-up and the first question loaded it TWICE at the same time.)"""
    global _model
    with _model_lock:
        if _model is None:
            os.environ.setdefault("HF_HOME", paths.MODELS_DIR)
            os.environ.setdefault("SENTENCE_TRANSFORMERS_HOME", paths.MODELS_DIR)
            from sentence_transformers import SentenceTransformer
            t0 = time.time()
            _model = SentenceTransformer(MODEL_NAME)
            log.info(f"SEMANTIC model loaded in {time.time() - t0:.1f}s")
        return _model


def _embed_texts(texts: List[str]) -> np.ndarray:
    v = _get_model().encode(texts, convert_to_numpy=True, show_progress_bar=False, batch_size=16)
    v = v.astype("float32")
    n = np.linalg.norm(v, axis=1, keepdims=True)
    n[n == 0] = 1
    return v / n


def _chunk_text(text: str) -> List[str]:
    text = (text or "").strip()
    if not text:
        return []
    out, i = [], 0
    while i < len(text):
        out.append(text[i:i + CHUNK_SIZE])
        if i + CHUNK_SIZE >= len(text):
            break
        i += CHUNK_SIZE - CHUNK_OVERLAP
    return out


def _key(collection: str, filename: str) -> str:
    return hashlib.sha1(f"{collection}/{filename}".encode("utf-8")).hexdigest()


def _paths(collection: str, filename: str):
    k = _key(collection, filename)
    return os.path.join(EMBED_DIR, k + ".npy"), os.path.join(EMBED_DIR, k + ".json")


def _bump():
    global _version
    _version += 1


def migrate_legacy() -> int:
    """Old JSON vectors -> numpy files. Runs once; the old files are kept (renamed folder stays)."""
    if not os.path.isdir(EMBED_CACHE_DIR):
        return 0
    os.makedirs(EMBED_DIR, exist_ok=True)
    n = 0
    for fn in os.listdir(EMBED_CACHE_DIR):
        if not fn.endswith(".json"):
            continue
        try:
            with open(os.path.join(EMBED_CACHE_DIR, fn), "r", encoding="utf-8") as f:
                d = json.load(f)
            col, name = d.get("collection", ""), d.get("filename", "")
            npy, js = _paths(col, name)
            if os.path.exists(npy) or not d.get("vectors"):
                continue
            v = np.asarray(d["vectors"], dtype="float32")
            nn = np.linalg.norm(v, axis=1, keepdims=True)
            nn[nn == 0] = 1
            np.save(npy, (v / nn).astype("float16"))
            with open(js, "w", encoding="utf-8") as f:
                json.dump({"collection": col, "filename": name, "mtime": d.get("mtime"), "chunks": d.get("chunks", [])}, f,
                          ensure_ascii=False)
            n += 1
        except Exception as e:
            log.warning(f"SEMANTIC could not convert {fn}: {e}")
    if n:
        log.info(f"SEMANTIC converted {n} old vector file(s) to the fast numpy format")
        _bump()
    return n


def _load_matrix() -> None:
    global _mat, _meta, _chunks, _loaded_version
    with _lock:
        if _loaded_version == _version and _mat is not None:
            return
        t0 = time.time()
        rows, meta, chunks = [], [], {}
        if os.path.isdir(EMBED_DIR):
            for fn in os.listdir(EMBED_DIR):
                if not fn.endswith(".json"):
                    continue
                try:
                    with open(os.path.join(EMBED_DIR, fn), "r", encoding="utf-8") as f:
                        d = json.load(f)
                    v = np.load(os.path.join(EMBED_DIR, fn[:-5] + ".npy")).astype("float32")
                    if len(v) != len(d["chunks"]):
                        continue
                    rows.append(v)
                    col, name = d["collection"], d["filename"]
                    chunks[(col, name)] = d["chunks"]
                    meta.extend((col, name, i) for i in range(len(v)))
                except Exception:
                    continue
        _mat = np.vstack(rows) if rows else np.zeros((0, 384), dtype="float32")
        _meta, _chunks, _loaded_version = meta, chunks, _version
        log.info(f"SEMANTIC {len(meta)} vectors from {len(chunks)} document(s) loaded in {time.time() - t0:.1f}s")


def ensure_embedded(collection: str, filename: str, full_text: str, mtime: float) -> None:
    """Queues the document for embedding in the background (never blocks the caller)."""
    if not is_available():
        return
    npy, js = _paths(collection, filename)
    if os.path.exists(npy) and os.path.exists(js):
        try:
            with open(js, "r", encoding="utf-8") as f:
                if json.load(f).get("mtime") == mtime:
                    return
        except Exception:
            pass
    _q.put((collection, filename, full_text, mtime))
    _start_worker()


def _start_worker():
    global _worker
    if _worker and _worker.is_alive():
        return

    def run():
        while True:
            try:
                col, name, text, mtime = _q.get(timeout=30)
            except queue.Empty:
                return
            try:
                from utils import busy
                busy.yield_to_chat()
                from core import textnorm
                chunks = _chunk_text(text)
                if not chunks:
                    continue
                v = _embed_texts([textnorm.normalize(c) for c in chunks])
                npy, js = _paths(col, name)
                os.makedirs(EMBED_DIR, exist_ok=True)
                np.save(npy, v.astype("float16"))
                with open(js, "w", encoding="utf-8") as f:
                    json.dump({"collection": col, "filename": name, "mtime": mtime, "chunks": chunks}, f, ensure_ascii=False)
                _bump()
                log.debug(f"SEMANTIC embedded '{name}' ({len(chunks)} chunks), {_q.qsize()} waiting")
            except Exception as e:
                log.warning(f"SEMANTIC embedding of '{name}' failed: {type(e).__name__}: {e}")

    _worker = threading.Thread(target=run, name="embed-worker", daemon=True)
    _worker.start()


def remove_embedding(collection: str, filename: str) -> None:
    for p in _paths(collection, filename):
        try:
            os.remove(p)
        except OSError:
            pass
    _bump()


def semantic_search(query: str, collection_filter: str = "all", top_k: int = 10) -> List[Dict]:
    if not is_available():
        return []
    if _model is None:
        # The model is still loading (10-170 s on this PC). A question must not wait for it: load it in the
        # background and answer now with the other search methods.
        threading.Thread(target=_get_model, name="semantic-load", daemon=True).start()
        log.info("SEMANTIC meaning search is still loading; this question uses the other search methods")
        return []
    try:
        if _loaded_version != _version or _mat is None:
            # never wait for the (slow) matrix load that start-up / another question is already doing
            if not _lock.acquire(blocking=False):
                log.info("SEMANTIC vectors are still loading; this question uses the other search methods")
                return []
            _lock.release()
            threading.Thread(target=_load_matrix, name="semantic-matrix", daemon=True).start()
            if _mat is None:
                return []
        if _mat is None or not len(_mat):
            return []
        from core import textnorm
        qv = _embed_texts([textnorm.normalize(query)])[0]
        sims = _mat @ qv
        order = np.argsort(-sims)[: top_k * 6]
        best: Dict[tuple, Dict] = {}
        for i in order:
            s = float(sims[i])
            if s < MIN_SIMILARITY_THRESHOLD:
                break
            col, name, ci = _meta[i]
            if collection_filter != "all" and col != collection_filter:
                continue
            if (col, name) not in best:
                best[(col, name)] = {"collection": col, "filename": name, "similarity": s,
                                     "chunk": _chunks.get((col, name), [""])[ci]}
        return sorted(best.values(), key=lambda r: r["similarity"], reverse=True)[:top_k]
    except Exception as e:
        log.warning(f"SEMANTIC search failed: {type(e).__name__}: {e}")
        return []


def warm() -> None:
    """Start-up helper: convert old vectors, load the matrix and the model so the first question is fast."""
    try:
        migrate_legacy()
        _load_matrix()
        if is_available():
            _get_model()
    except Exception as e:
        log.warning(f"SEMANTIC warm-up failed: {e}")
