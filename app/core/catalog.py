"""
catalog.py -- the Library Catalog: one persistent, searchable record of EVERYTHING stored in Recall.

Why it exists
    Scanned books, OCR'd images, typed quotes, hadith, poetry, WhatsApp imports ... used to be re-read
    from many places on every question. Now every document is recorded ONCE in  data\\library.db :
        docs      one row per document (title, collection, author, script, pages, size ...)
        doc_text  the full ORIGINAL text, exactly as extracted
        units     the text cut into small passages (+ a cleaned form and a sound key for fuzzy search)
        heads     titles / headings / first lines of poems  (for "find the poem called ...")
        unit_fts  SQLite full-text index (instant keyword and phrase search, Urdu/Hindi/Arabic/Roman)
    It is a CACHE of the files: it can be deleted and rebuilt. The only user-made data that is not
    in a file (authors) is mirrored in data\\doc_authors.json, so a rebuild never loses it.

Search = exact phrase + full-text + EXTREME fuzzy sound-key search + titles + (optional) meaning.
"""
import os
import re
import json
import time
import sqlite3
import hashlib
import logging
import threading
from typing import Dict, List, Optional, Tuple

from utils import paths
from core import textnorm

log = logging.getLogger("recall")

try:
    from rapidfuzz import fuzz, process
    HAS_FUZZ = True
except Exception:                                    # pragma: no cover
    HAS_FUZZ = False

AUTHORS_FILE = os.path.join(paths.DATA, "doc_authors.json")
SUPPORTED = (".txt", ".md", ".pdf")
UNIT_TARGET = 380
UNIT_MIN = 160

_local = threading.local()
_write_lock = threading.RLock()
_mem_lock = threading.RLock()
_state = {"building": False, "progress": "", "docs_total": 0, "docs_done": 0, "last_sync": 0.0, "ready": False}

# in-memory fuzzy structures
_skel: List[str] = []
_skel_unit: List[int] = []
_head_skel: List[str] = []
_head_rows: List[tuple] = []

SCHEMA = """
CREATE TABLE IF NOT EXISTS docs(
  id INTEGER PRIMARY KEY, collection TEXT NOT NULL, filename TEXT NOT NULL, title TEXT, kind TEXT,
  author TEXT DEFAULT '', script TEXT, chars INTEGER DEFAULT 0, pages INTEGER DEFAULT 0,
  sig TEXT, indexed_at TEXT, roman_status TEXT DEFAULT 'none', source_url TEXT DEFAULT '', text_hash TEXT DEFAULT '',
  UNIQUE(collection, filename));
CREATE TABLE IF NOT EXISTS doc_text(doc_id INTEGER PRIMARY KEY, text TEXT);
CREATE TABLE IF NOT EXISTS units(
  id INTEGER PRIMARY KEY, doc_id INTEGER NOT NULL, ord INTEGER, l0 INTEGER, l1 INTEGER, page INTEGER,
  norm TEXT, skel TEXT, roman TEXT);
CREATE INDEX IF NOT EXISTS idx_units_doc ON units(doc_id, ord);
CREATE TABLE IF NOT EXISTS heads(
  id INTEGER PRIMARY KEY, doc_id INTEGER NOT NULL, line INTEGER, text TEXT, skel TEXT, kind TEXT);
CREATE INDEX IF NOT EXISTS idx_heads_doc ON heads(doc_id);
CREATE TABLE IF NOT EXISTS qcache(q TEXT PRIMARY KEY, val TEXT, ts REAL);
CREATE VIRTUAL TABLE IF NOT EXISTS unit_fts USING fts5(norm, roman, tokenize='unicode61 remove_diacritics 2');
"""


def conn() -> sqlite3.Connection:
    c = getattr(_local, "c", None)
    if c is None:
        os.makedirs(os.path.dirname(paths.CATALOG_DB), exist_ok=True)
        c = sqlite3.connect(paths.CATALOG_DB, timeout=60)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.executescript(SCHEMA)
        try:                                              # libraries created by v1.12 / v1.12.1 get the new column
            c.execute("ALTER TABLE docs ADD COLUMN text_hash TEXT DEFAULT ''")
            c.commit()
        except sqlite3.OperationalError:
            pass
        _local.c = c
    return c


# ── authors (survive a rebuild) ──────────────────────────────────────
def _load_authors() -> Dict[str, str]:
    try:
        with open(AUTHORS_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_authors(d: Dict[str, str]) -> None:
    tmp = AUTHORS_FILE + ".tmp"
    os.makedirs(os.path.dirname(AUTHORS_FILE), exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, AUTHORS_FILE)


def set_author(collection: str, filename: str, author: str) -> bool:
    author = (author or "").strip()[:120]
    with _write_lock:
        a = _load_authors()
        key = f"{collection}/{filename}"
        if author:
            a[key] = author
        else:
            a.pop(key, None)
        _save_authors(a)
        c = conn()
        c.execute("UPDATE docs SET author=? WHERE collection=? AND filename=?", (author, collection, filename))
        c.commit()
    log.info(f"LIBRARY author for '{filename}' ({collection}) set to '{author or '-'}'")
    return True


def get_author(collection: str, filename: str) -> str:
    return _load_authors().get(f"{collection}/{filename}", "")


# ── reading a document's text ────────────────────────────────────────
def _title_of(filename: str) -> str:
    return os.path.splitext(filename)[0].replace("_", " ").replace("-", " ").strip()


def _read_doc(path: str) -> Tuple[str, Optional[List[str]]]:
    """(text, pages) -- pages is the per-page list when Gemini OCR text exists for a PDF."""
    from core import search as S
    from ocr import ocr_sidecar
    ext = os.path.splitext(path)[1].lower()
    if ext == ".pdf":
        pages = ocr_sidecar.pages(path)
        if pages:
            return "\n\n".join(p.strip() for p in pages if (p or "").strip()), pages
        return S._read_pdf_cached(path), None
    return S._read_file(path), None


def _sig(path: str) -> str:
    from ocr import ocr_sidecar
    try:
        st = os.stat(path)
        s = f"{st.st_mtime:.0f}:{st.st_size}"
    except OSError:
        return ""
    sp = ocr_sidecar.sidecar_path(path) if path.lower().endswith(".pdf") else None
    if sp and os.path.exists(sp):
        try:
            s += f":{os.stat(sp).st_mtime:.0f}"
        except OSError:
            pass
    return s


# ── cutting text into units + finding headings ───────────────────────
def _make_units(lines: List[str]) -> List[Tuple[int, int]]:
    units, start, size = [], 0, 0
    n = len(lines)
    for i, ln in enumerate(lines):
        size += len(ln) + 1
        boundary = (not ln.strip()) and size >= UNIT_MIN
        if size >= UNIT_TARGET or boundary or i == n - 1:
            if any(x.strip() for x in lines[start:i + 1]):
                units.append((start, i))
            start, size = i + 1, 0
    return units


_END_PUNCT = re.compile(r"[.!?؟۔,;:،]$")


def _find_heads(lines: List[str]) -> List[Tuple[int, str, str]]:
    """Titles, markdown headings and the FIRST line of every verse block / paragraph."""
    heads = []
    n = len(lines)
    for i, raw in enumerate(lines):
        ln = raw.strip()
        if not ln or len(ln) > 140:
            continue
        prev_blank = i == 0 or not lines[i - 1].strip()
        if not prev_blank:
            continue
        nxt = lines[i + 1].strip() if i + 1 < n else ""
        words = len(ln.split())
        if re.match(r"^#{1,4}\s+", ln):
            heads.append((i, re.sub(r"^#{1,4}\s+", "", ln), "heading"))
        elif words <= 9 and not _END_PUNCT.search(ln) and (nxt or True):
            heads.append((i, ln, "title"))
        elif words >= 2:
            heads.append((i, ln[:110], "first_line"))
    return heads


def _index_doc(col: str, fname: str, path: str) -> Optional[int]:
    t0 = time.time()
    text, pages = _read_doc(path)
    text = text or ""
    script = textnorm.detect_script(text)
    lines = text.split("\n")
    units = _make_units(lines)
    heads = _find_heads(lines)
    # page number of each line (only when per-page OCR text is known)
    line_page = None
    if pages:
        line_page = []
        for pno, ptxt in enumerate(p for p in pages if (p or "").strip()):
            line_page.extend([pno + 1] * (len((ptxt.strip()).split("\n")) + 1))
    author = get_author(col, fname)
    kind = "pdf" if fname.lower().endswith(".pdf") else "text"
    roman_lines = None
    try:
        from core import roman_store
        roman_lines = roman_store.lines_for(col, fname)
    except Exception:
        roman_lines = None
    with _write_lock:
        c = conn()
        row = c.execute("SELECT id FROM docs WHERE collection=? AND filename=?", (col, fname)).fetchone()
        if row:
            doc_id = row["id"]
            _delete_children(doc_id)
        else:
            doc_id = c.execute("INSERT INTO docs(collection, filename) VALUES(?,?)", (col, fname)).lastrowid
        meta = {}
        try:
            from core import search as S
            meta = S.get_metadata(col, fname) or {}
        except Exception:
            pass
        src_url = meta.get("source_url", "") or ""
        if not src_url:                                   # pages / transcripts start with a "Source: <address>" line
            m = re.search(r"^Source:\s*(https?://\S+)", "\n".join(lines[:8]), re.M)
            src_url = m.group(1) if m else ""
        thash = hashlib.sha1(re.sub(r"\s+", "", textnorm.normalize(text)).encode("utf-8")).hexdigest() if text.strip() else ""
        c.execute("UPDATE docs SET title=?, kind=?, author=?, script=?, chars=?, pages=?, sig=?, indexed_at=?, "
                  "source_url=?, text_hash=? WHERE id=?",
                  (_title_of(fname), kind, author, script, len(text), len(pages or []) or 0, _sig(path),
                   time.strftime("%Y-%m-%d %H:%M:%S"), src_url, thash, doc_id))
        c.execute("INSERT OR REPLACE INTO doc_text(doc_id, text) VALUES(?,?)", (doc_id, text))
        for ordn, (l0, l1) in enumerate(units):
            chunk = "\n".join(lines[l0:l1 + 1])
            norm = textnorm.normalize(chunk)
            skel = textnorm.skeleton(chunk)
            if roman_lines is not None:
                rom = "\n".join(roman_lines[l0:l1 + 1]) if l1 < len(roman_lines) else textnorm.to_roman(chunk)
            else:
                rom = textnorm.to_roman(chunk) if script in ("urdu", "arabic", "hindi", "mixed") else ""
            page = line_page[l0] if line_page and l0 < len(line_page) else None
            uid = c.execute("INSERT INTO units(doc_id, ord, l0, l1, page, norm, skel, roman) VALUES(?,?,?,?,?,?,?,?)",
                            (doc_id, ordn, l0, l1, page, norm, skel, rom)).lastrowid
            c.execute("INSERT INTO unit_fts(rowid, norm, roman) VALUES(?,?,?)", (uid, norm, rom))
        try:
            from core import lexicon
            lexicon.ensure_table(c)
            lexicon.add_counts(c, lexicon.count_words(*[x for u in units for x in (textnorm.normalize("\n".join(lines[u[0]:u[1] + 1])),)]))
        except Exception as e:
            log.warning(f"LEXICON update failed for '{fname}': {e}")
        for (ln_no, htxt, hk) in heads:
            c.execute("INSERT INTO heads(doc_id, line, text, skel, kind) VALUES(?,?,?,?,?)",
                      (doc_id, ln_no, htxt, textnorm.skeleton(htxt), hk))
        c.execute("INSERT INTO heads(doc_id, line, text, skel, kind) VALUES(?,?,?,?,?)",
                  (doc_id, 0, _title_of(fname), textnorm.skeleton(_title_of(fname)), "doc"))
        c.commit()
    log.debug(f"LIBRARY indexed '{fname}' ({col}): {len(text)} chars, {len(units)} passages, "
              f"{len(heads)} headings, script={script} in {time.time() - t0:.1f}s")
    try:
        from core import semantic_search
        semantic_search.ensure_embedded(col, fname, text, os.path.getmtime(path))
    except Exception:
        pass
    try:
        from core import roman_store
        roman_store.ensure_backup(col, fname, text, script)
        roman_store.queue_if_needed(col, fname, script)
    except Exception as e:
        log.warning(f"LIBRARY could not back up / queue Roman copy of '{fname}': {e}")
    return doc_id


def _delete_children(doc_id: int) -> None:
    c = conn()
    ids = [r[0] for r in c.execute("SELECT id FROM units WHERE doc_id=?", (doc_id,))]
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        c.execute(f"DELETE FROM unit_fts WHERE rowid IN ({','.join('?' * len(part))})", part)
    c.execute("DELETE FROM units WHERE doc_id=?", (doc_id,))
    c.execute("DELETE FROM heads WHERE doc_id=?", (doc_id,))
    c.execute("DELETE FROM doc_text WHERE doc_id=?", (doc_id,))


def remove_doc(col: str, fname: str) -> None:
    with _write_lock:
        c = conn()
        row = c.execute("SELECT id FROM docs WHERE collection=? AND filename=?", (col, fname)).fetchone()
        if row:
            _delete_children(row["id"])
            c.execute("DELETE FROM docs WHERE id=?", (row["id"],))
            c.commit()
    _reload_memory()


# ── scanning the collections folder ──────────────────────────────────
def _scan_files() -> Dict[Tuple[str, str], str]:
    found = {}
    root = paths.COLLECTIONS_DIR
    if not os.path.isdir(root):
        return found
    for col in os.listdir(root):
        cp = os.path.join(root, col)
        if not os.path.isdir(cp) or col == "credentials":
            continue
        for fn in os.listdir(cp):
            if os.path.splitext(fn)[1].lower() in SUPPORTED:
                found[(col, fn)] = os.path.join(cp, fn)
    return found


def sync(force: bool = False, wait: bool = False) -> Dict:
    """Brings the catalog in line with the files. Only new / changed documents are read again.
    wait=True: if another sync is already running, wait for it to finish and then run once more."""
    if _state["building"]:
        if not wait:
            return {"skipped": True}
        while _state["building"]:
            time.sleep(1.0)
    _state.update(building=True, progress="scanning the library folders ...")
    t0 = time.time()
    done = changed = 0
    try:
        files = _scan_files()
        c = conn()
        known = {(r["collection"], r["filename"]): (r["id"], r["sig"]) for r in
                 c.execute("SELECT id, collection, filename, sig FROM docs")}
        todo = [(k, p) for k, p in files.items() if force or k not in known or known[k][1] != _sig(p)]
        gone = [k for k in known if k not in files]
        _state.update(docs_total=len(todo), docs_done=0)
        if todo:
            log.info(f"LIBRARY indexing {len(todo)} new/changed document(s) ({len(gone)} removed) ...")
        for (col, fn), p in sorted(todo):
            _state.update(progress=f"indexing {fn}", docs_done=done)
            try:
                from utils import busy
                busy.yield_to_chat(30.0)
                _index_doc(col, fn, p)
                changed += 1
            except Exception as e:
                log.warning(f"LIBRARY could not index '{fn}' in '{col}': {type(e).__name__}: {e}", exc_info=True)
            done += 1
            if done % 25 == 0:
                log.info(f"LIBRARY progress {done}/{len(todo)} document(s) ...")
        for (col, fn) in gone:
            try:                                  # a vanished text file is archived so it can be restored
                if fn.lower().endswith((".txt", ".md")):
                    from core import ledger
                    ledger.archive_vanished(col, fn, "\n".join(doc_lines(known[(col, fn)][0])))
            except Exception as e:
                log.warning(f"LEDGER could not archive vanished '{fn}': {e}")
            with _write_lock:
                _delete_children(known[(col, fn)][0])
                c.execute("DELETE FROM docs WHERE id=?", (known[(col, fn)][0],))
                c.commit()
        if todo or gone or not _state["ready"]:
            _reload_memory()
        _state["ready"] = True
        _state["last_sync"] = time.time()
        if todo:
            log.info(f"LIBRARY done: {changed} indexed, {len(gone)} removed in {time.time() - t0:.0f}s "
                     f"(total {len(files)} documents).")
    finally:
        _state.update(building=False, progress="", docs_done=done)
    return {"indexed": changed}


_SYNC_THROTTLE = 60.0


def ensure_fresh() -> None:
    """Cheap: starts a background sync at most once a minute. Never blocks a question."""
    if _state["building"] or time.time() - _state["last_sync"] < _SYNC_THROTTLE:
        return
    _state["last_sync"] = time.time()
    threading.Thread(target=sync, name="catalog-sync", daemon=True).start()


def notify_changed(col: str, fname: str) -> None:
    """Call right after a document was saved or OCR finished: it is searchable immediately."""
    path = os.path.join(paths.COLLECTIONS_DIR, col, fname)
    if os.path.exists(path):
        try:
            _index_doc(col, fname, path)
            _reload_memory()
        except Exception as e:
            log.warning(f"LIBRARY notify_changed failed for '{fname}': {e}")


def start_background() -> None:
    def _run():
        try:
            conn()
            _reload_memory()
            sync()
        except Exception as e:
            log.error(f"LIBRARY start-up sync failed: {e}", exc_info=True)
    threading.Thread(target=_run, name="catalog-start", daemon=True).start()


def is_indexing() -> bool:
    """True while the library is still being read in (answers may be incomplete)."""
    return bool(_state["building"] or not _state["ready"])


def status() -> Dict:
    try:
        c = conn()
        n = c.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
        u = c.execute("SELECT COUNT(*) FROM units").fetchone()[0]
    except Exception:
        n = u = 0
    return dict(_state, docs=n, units=u)


# ── in-memory fuzzy structures ───────────────────────────────────────
def _ensure_memory() -> None:
    """The fuzzy lists are loaded from the database the first time they are needed."""
    if not _skel and not _head_skel:
        try:
            if conn().execute("SELECT 1 FROM units LIMIT 1").fetchone():
                _reload_memory()
        except Exception as e:
            log.warning(f"LIBRARY could not load fuzzy index: {e}")


def _reload_memory() -> None:
    global _skel, _skel_unit, _head_skel, _head_rows
    c = conn()
    s, su = [], []
    for r in c.execute("SELECT id, skel FROM units"):
        s.append(r["skel"] or "")
        su.append(r["id"])
    hs, hr = [], []
    for r in c.execute("SELECT h.id, h.doc_id, h.line, h.text, h.skel, h.kind, d.collection, d.filename, d.title "
                       "FROM heads h JOIN docs d ON d.id = h.doc_id "
                       "WHERE h.kind != 'first_line' AND (h.kind = 'doc' OR d.chars >= 1500)"):
        hs.append(r["skel"] or "")
        hr.append((r["doc_id"], r["line"], r["text"], r["kind"], r["collection"], r["filename"], r["title"]))
    with _mem_lock:
        _skel, _skel_unit, _head_skel, _head_rows = s, su, hs, hr
    try:
        from core import lexicon
        lexicon.ensure_table(c)
        if not c.execute("SELECT 1 FROM vocab LIMIT 1").fetchone() and su:
            lexicon.rebuild_from_units(c)                 # first start after the upgrade: build the vocabulary once
        lexicon.load(c)
    except Exception as e:
        log.warning(f"LEXICON could not be loaded: {e}")


# ── search ───────────────────────────────────────────────────────────
STOP = {
    "a", "an", "the", "is", "in", "on", "of", "and", "or", "to", "i", "me", "my", "what", "where", "show",
    "find", "get", "tell", "please", "about", "from", "for", "with", "that", "this", "it", "do", "can", "give",
    "how", "who", "poem", "poetry", "poetries", "naat", "kalam", "qasida", "ghazal", "nazm", "sher", "shayari",
    "hadith", "hadees", "quote", "quotes", "verse", "ayat", "ayah", "line", "lines", "book", "named", "called",
    "name", "title", "titled", "full", "complete", "whole", "text", "original", "roman", "urdu", "english",
    "mujhe", "muje", "do", "dein", "dijiye", "dikhao", "dikha", "batao", "bata", "chahiye", "ka", "ki", "ke",
    "hai", "hain", "ye", "yeh", "wo", "woh", "se", "mein", "main", "par", "pe", "ko", "aur", "kya", "koi",
    "ek", "is", "us", "kon", "kaun", "kahan", "mil", "mile", "mila", "dhoond", "talash", "search", "please",
    "any", "all", "some", "write", "send", "want", "need", "like", "pls", "plz",
}


def query_words(q: str) -> List[str]:
    ws = textnorm.words_of(q)
    keep = [w for w in ws if w not in STOP and len(w) > 1]
    return keep or [w for w in ws if len(w) > 1]


def _fts_query(words: List[str], phrase: bool = False) -> str:
    toks = []
    for w in words:
        w = w.replace('"', "")
        if not w:
            continue
        toks.append(f'"{w}"*' if (len(w) >= 4 and not phrase) else f'"{w}"')
    if not toks:
        return ""
    return ('"' + " ".join(w.replace('"', "") for w in words) + '"') if phrase else " OR ".join(toks)


def _doc_info(c, doc_id: int, cache: Dict) -> Dict:
    if doc_id not in cache:
        r = c.execute("SELECT id, collection, filename, title, author, script, pages, source_url, roman_status, text_hash "
                      "FROM docs WHERE id=?", (doc_id,)).fetchone()
        cache[doc_id] = dict(r) if r else {}
    return cache[doc_id]


def _fuzzy_cut(n: int) -> int:
    return 92 if n <= 5 else 84 if n <= 8 else 76 if n <= 12 else 70


def search(query: str, collection: str = "all", limit: int = 20, extra_terms: Optional[List[str]] = None,
           semantic: Optional[List[Dict]] = None, extreme: bool = False) -> List[Dict]:
    """Returns passage hits, best first:
       {doc_id, collection, filename, title, author, unit_id, l0, l1, page, score, kind, matched_words}"""
    ensure_fresh()
    _ensure_memory()
    q = (query or "").strip()
    if not q:
        return []
    c = conn()
    words = query_words(q)
    if extra_terms:
        for t in extra_terms:
            words += [w for w in query_words(t) if w not in words]
    hits: Dict[int, Dict] = {}

    def add(uid: int, score: float, kind: str, matched: int = 0):
        h = hits.get(uid)
        if h is None:
            hits[uid] = {"unit_id": uid, "score": score, "kind": kind, "matched_words": matched, "kinds": {kind}}
        else:
            h["kinds"].add(kind)
            if score > h["score"]:
                h["score"], h["kind"] = score, kind
            h["matched_words"] = max(h["matched_words"], matched)
            h["score"] += 2.0                    # agreement between methods

    # Every spelling of every query word that exists in the library (Alam / Aalam / Alaam / Urdu spelling ...)
    import itertools
    from core import lexicon
    vmap = {w: lexicon.variants(w, extreme=extreme)[: (10 if extreme else 6)] for w in words}
    try:
        from core import learning
        for w in list(words):
            for alt in learning.aliases_for(w):
                for t in query_words(alt):
                    vmap.setdefault(t, lexicon.variants(t)[:4])
                    if t not in vmap[w]:
                        vmap[w].append(t)
    except Exception:
        pass

    # 1. exact phrase of the CONTENT words (2 or more), in any known spelling
    if len(words) >= 2:
        for span in range(min(len(words), 5), 1, -1):
            found = False
            for st in range(0, len(words) - span + 1):
                seq = words[st:st + span]
                combos = list(itertools.product(*[vmap[w][:3] for w in seq]))[:24]
                # NEAR(..., 3): the words may have up to 3 small words between them ("Alam-e-Ghaib", "Alam al Ghaib")
                pq = " OR ".join("NEAR(" + " ".join('"' + x.replace('"', "") + '"' for x in cb) + ", 3)" for cb in combos)
                try:
                    rows = c.execute("SELECT rowid FROM unit_fts WHERE unit_fts MATCH ? LIMIT 40", (pq,)).fetchall()
                except sqlite3.OperationalError:
                    rows = []
                for r in rows:
                    add(r[0], 100 + span * 12, "exact", span)
                    found = True
            if found:
                break

    # 2. full text over all spellings; every candidate is then judged by how many (rare-word weighted) query
    #    words it really contains, so a passage with "Ali" AND "Ahmad" beats one with only "Ali"
    toks = []
    for w in words:
        for i, v in enumerate(vmap[w]):
            v = v.replace('"', "")
            if v:
                toks.append(f'"{v}"*' if (i == 0 and len(v) >= 4) else f'"{v}"')
    fq = " OR ".join(dict.fromkeys(toks[:60]))
    if fq:
        try:
            rows = c.execute("SELECT rowid FROM unit_fts WHERE unit_fts MATCH ? ORDER BY bm25(unit_fts) LIMIT 220", (fq,)).fetchall()
        except sqlite3.OperationalError as e:
            log.debug(f"FTS query failed ({e}) for {fq!r}")
            rows = []
        ids = [r[0] for r in rows]
        texts = {}
        for i in range(0, len(ids), 200):
            part = ids[i:i + 200]
            for r in c.execute(f"SELECT id, norm, roman FROM units WHERE id IN ({','.join('?' * len(part))})", part):
                texts[r[0]] = lexicon.count_words(r[1], (r[2] or "").lower())
        wsum = sum(lexicon.weight(w) for w in words) or 1.0
        for rank, uid in enumerate(ids):
            toks_u = texts.get(uid, {})
            got = sum(lexicon.weight(w) for w in words if any(v in toks_u for v in vmap[w]))
            cov = got / wsum
            add(uid, 28.0 + 62.0 * cov + max(0.0, 6.0 - rank * 0.05), "keyword", int(round(cov * len(words))))

    # 3. EXTREME fuzzy: sound key of the query against sound key of every passage
    qs = textnorm.skeleton(" ".join(words) if words else q)
    qs_flat = qs.replace(" ", "")
    if HAS_FUZZ and len(qs_flat) >= 3 and _skel:
        with _mem_lock:
            skel, sunit = _skel, _skel_unit
        cut = _fuzzy_cut(len(qs_flat))
        L = len(qs_flat)
        # A few consonants can match by chance inside any long passage, so short queries are trusted less
        spec = 1.0 if L >= 10 else 0.85 if L >= 8 else 0.7 if L >= 6 else 0.5
        cand = process.extract(qs, skel, scorer=fuzz.partial_ratio, score_cutoff=cut, limit=150)
        qwords = qs.split()
        for (_txt, sc, idx) in cand:
            pw = _txt.split()
            ok = 0
            for w in qwords:
                need = 88 if len(w) <= 3 else 80
                # a word may also be a sound-prefix of the passage word ('sb' ~ 'sbr' = sabr / sabar)
                if any(fuzz.ratio(w, x) >= need or (len(w) >= 2 and x.startswith(w) and len(x) <= len(w) + 2)
                       for x in pw):
                    ok += 1
            cov = ok / max(1, len(qwords))
            if len(qwords) > 1 and cov < 0.5:
                continue
            if len(qwords) == 1 and cov < 1.0:
                continue
            fscore = (0.55 * sc + 45.0 * cov) * spec
            if fscore >= 50:
                add(sunit[idx], fscore * 0.92, "fuzzy", ok)

    # 4. titles / headings / first lines (a poem asked for by its name)
    title_hits = title_matches(q, limit=25, words=words)
    for th in title_hits:
        r = c.execute("SELECT id FROM units WHERE doc_id=? AND l0<=? AND l1>=? ORDER BY ord LIMIT 1",
                      (th["doc_id"], th["line"], th["line"])).fetchone()
        if r is None and th["kind"] == "doc":
            r = c.execute("SELECT id FROM units WHERE doc_id=? ORDER BY ord LIMIT 1", (th["doc_id"],)).fetchone()
        if r:
            # A title only counts strongly when the user clearly named it: a real book name, a markdown
            # heading, or a multi-word title matching almost exactly. Short single-word queries and the many
            # ordinary short lines that merely LOOK like titles must not outrank real text matches.
            boost = 0
            multi = len(words) >= 2
            if th["kind"] in ("doc", "heading") and th["score"] >= 85 and (multi or th["score"] >= 95):
                boost = 30
            elif th["kind"] == "title" and th["score"] >= 90 and multi:
                boost = 20
            elif th["kind"] in ("title", "heading") and th["score"] >= 80 and multi:
                boost = 6
            base = th["score"] if (multi or th["score"] >= 92) else th["score"] * 0.6
            add(r["id"], base + boost, "title", len(words))

    # 5. meaning (multilingual embeddings), supplied by the caller
    for sh in (semantic or []):
        r = c.execute("SELECT u.id FROM units u JOIN docs d ON d.id=u.doc_id WHERE d.collection=? AND d.filename=? "
                      "ORDER BY u.ord", (sh["collection"], sh["filename"])).fetchall()
        if not r:
            continue
        uid = r[0][0]
        chunk = (sh.get("chunk") or "")[:80]
        if chunk:
            try:
                row = c.execute("SELECT u.id FROM units u JOIN docs d ON d.id=u.doc_id JOIN doc_text t ON t.doc_id=d.id "
                                "WHERE d.collection=? AND d.filename=? AND instr(u.norm, ?)>0 LIMIT 1",
                                (sh["collection"], sh["filename"], textnorm.normalize(chunk))).fetchone()
                if row:
                    uid = row[0]
            except Exception:
                pass
        add(uid, 30 + 45 * float(sh.get("similarity", 0)), "meaning")

    if not hits:
        return []
    cache: Dict = {}
    out = []
    for uid, h in hits.items():
        u = c.execute("SELECT id, doc_id, l0, l1, page FROM units WHERE id=?", (uid,)).fetchone()
        if not u:
            continue
        d = _doc_info(c, u["doc_id"], cache)
        if not d or (collection != "all" and d["collection"] != collection):
            continue
        out.append({**h, "doc_id": u["doc_id"], "l0": u["l0"], "l1": u["l1"], "page": u["page"],
                    "collection": d["collection"], "filename": d["filename"], "title": d["title"],
                    "author": d["author"], "script": d["script"], "source_url": d["source_url"],
                    "kinds": sorted(h["kinds"])})
    out.sort(key=lambda r: r["score"], reverse=True)
    # at most 2 passages per document, so one big book cannot fill the whole answer
    per_doc: Dict[int, int] = {}
    final = []
    seen_same: Dict[tuple, int] = {}
    for r in out:
        if per_doc.get(r["doc_id"], 0) >= 2:
            continue
        # the same text stored twice (e.g. a PDF and its restored .txt) must not appear twice in the answer
        th = (cache.get(r["doc_id"]) or {}).get("text_hash") or ""
        if th:
            k = (th, r["l0"])
            if k in seen_same and seen_same[k] != r["doc_id"]:
                continue
            seen_same[k] = r["doc_id"]
        per_doc[r["doc_id"]] = per_doc.get(r["doc_id"], 0) + 1
        final.append(r)
        if len(final) >= limit:
            break
    return final


def title_matches(query: str, limit: int = 10, words: Optional[List[str]] = None, loose: bool = False) -> List[Dict]:
    """Closest titles / headings / first lines by sound. Used for 'find the poem called X' and for the
    'closest things I found' list when nothing matches exactly."""
    _ensure_memory()
    if not HAS_FUZZ or not _head_skel:
        return []
    words = words or query_words(query)
    qs = textnorm.skeleton(" ".join(words) if words else query)
    flat = qs.replace(" ", "")
    if len(flat) < 3:
        return []
    with _mem_lock:
        hs, hr = _head_skel, _head_rows
    # whole-title similarity (a title is short, so the whole string must resemble the query) ...
    res = list(process.extract(qs, hs, scorer=fuzz.ratio, score_cutoff=(60 if loose else 72) if len(flat) >= 6 else (74 if loose else 86),
                               limit=limit * 6))
    # ... and, for a longer query, the beginning of a poem / paragraph (its first line)
    if len(flat) >= 8:
        for (_t, sc, idx) in process.extract(qs, hs, scorer=fuzz.partial_ratio, score_cutoff=80 if loose else 90, limit=limit * 3):
            if hr[idx][3] == "first_line":
                res.append((_t, sc * 0.95, idx))
    out, seen = [], set()
    for (_t, sc, idx) in res:
        doc_id, line, text, kind, col, fn, dtitle = hr[idx]
        key = (doc_id, textnorm.normalize(text))
        if key in seen:
            continue
        seen.add(key)
        out.append({"doc_id": doc_id, "line": line, "text": text, "kind": kind, "collection": col,
                    "filename": fn, "doc_title": dtitle, "score": round(sc, 1)})
    out.sort(key=lambda r: r["score"], reverse=True)
    return out[:limit]


def closest_titles(query: str, limit: int = 8) -> List[Dict]:
    """List-style 'closest things' for a question that found no real match."""
    c = conn()
    cache: Dict = {}
    res = []
    seen = set()
    for t in title_matches(query, limit=limit * 3, loose=True):
        key = (t["doc_id"], textnorm.normalize(t["text"]))
        if key in seen:
            continue
        seen.add(key)
        d = _doc_info(c, t["doc_id"], cache)
        pg = None
        r = c.execute("SELECT page FROM units WHERE doc_id=? AND l0<=? AND l1>=? LIMIT 1",
                      (t["doc_id"], t["line"], t["line"])).fetchone()
        if r:
            pg = r["page"]
        res.append({"text": t["text"], "kind": t["kind"], "book": d.get("title", ""), "collection": d.get("collection", ""),
                    "author": d.get("author", ""), "page": pg, "score": t["score"]})
        if len(res) >= limit:
            break
    return res


# ── getting text back out ────────────────────────────────────────────
def doc_lines(doc_id: int) -> List[str]:
    r = conn().execute("SELECT text FROM doc_text WHERE doc_id=?", (doc_id,)).fetchone()
    return (r["text"] if r else "").split("\n")


def window(doc_id: int, l0: int, l1: int, max_chars: int = 2400, up: int = 10) -> Tuple[str, int, int]:
    """The passage plus its surroundings: extends to the blank-line boundaries of the poem / paragraph."""
    lines = doc_lines(doc_id)
    a, b = max(0, l0), min(len(lines) - 1, l1)
    steps = 0
    while a > 0 and lines[a - 1].strip() and steps < up:
        a -= 1
        steps += 1
    size = sum(len(x) + 1 for x in lines[a:b + 1])
    while b + 1 < len(lines) and size < max_chars:
        nxt = lines[b + 1]
        if not nxt.strip() and size >= UNIT_MIN * 2:
            break
        b += 1
        size += len(nxt) + 1
    return "\n".join(lines[a:b + 1]).strip(), a, b


def doc_record(collection: str, filename: str) -> Optional[Dict]:
    r = conn().execute("SELECT * FROM docs WHERE collection=? AND filename=?", (collection, filename)).fetchone()
    return dict(r) if r else None


def list_docs(collection: str = "") -> List[Dict]:
    c = conn()
    q = "SELECT id, collection, filename, title, author, script, chars, pages, roman_status, kind FROM docs"
    args: tuple = ()
    if collection:
        q += " WHERE collection=?"
        args = (collection,)
    q += " ORDER BY collection, title"
    return [dict(r) for r in c.execute(q, args)]


def set_roman_status(collection: str, filename: str, status: str) -> None:
    with _write_lock:
        c = conn()
        c.execute("UPDATE docs SET roman_status=? WHERE collection=? AND filename=?", (status, collection, filename))
        c.commit()


def refresh_roman(collection: str, filename: str) -> None:
    """After a Roman copy was made / improved: put it into the full-text index (the original is untouched)."""
    from core import roman_store
    rl = roman_store.lines_for(collection, filename)
    if rl is None:
        return
    with _write_lock:
        c = conn()
        d = c.execute("SELECT id FROM docs WHERE collection=? AND filename=?", (collection, filename)).fetchone()
        if not d:
            return
        for u in c.execute("SELECT id, l0, l1 FROM units WHERE doc_id=?", (d["id"],)).fetchall():
            rom = "\n".join(rl[u["l0"]:u["l1"] + 1])
            c.execute("UPDATE units SET roman=? WHERE id=?", (rom, u["id"]))
            c.execute("DELETE FROM unit_fts WHERE rowid=?", (u["id"],))
            nrm = c.execute("SELECT norm FROM units WHERE id=?", (u["id"],)).fetchone()["norm"]
            c.execute("INSERT INTO unit_fts(rowid, norm, roman) VALUES(?,?,?)", (u["id"], nrm, rom))
        c.commit()


def qcache_get(key: str, max_age: float = 30 * 86400):
    r = conn().execute("SELECT val, ts FROM qcache WHERE q=?", (key,)).fetchone()
    if r and time.time() - r["ts"] < max_age:
        try:
            return json.loads(r["val"])
        except Exception:
            return None
    return None


def qcache_set(key: str, val) -> None:
    with _write_lock:
        c = conn()
        c.execute("INSERT OR REPLACE INTO qcache(q, val, ts) VALUES(?,?,?)", (key, json.dumps(val, ensure_ascii=False), time.time()))
        c.commit()
