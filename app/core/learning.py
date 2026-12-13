"""
learning.py -- Recall keeps learning from you. (It is switched on by default; switch it off on the Library page.)

What "learning" means here (honest version): Recall does not retrain a neural network. It remembers what worked
and what did not, and uses that the next time:

  * thumbs up / thumbs down on an answer          -> the documents used for that kind of question are pushed up or down
  * a self-correction in the chat ("no, I meant Aalam e Ghaib")  -> counted as a thumbs down for the previous answer,
                                                      and your new words are learned as another way to say the same thing
  * words you teach it (Library -> Learning)        -> "tafseer" also means "quran explanation", ...
  * questions it could not answer well ("gaps")     -> listed, so you can see what is missing from the library
  * optional reflection with Gemini on your corrections (small, budgeted): it suggests the missing keywords.

Everything is stored in data\\learning.db and used by the search (catalog / library_chat). Nothing is ever deleted
from your documents by learning.
"""
import os
import re
import json
import time
import sqlite3
import logging
import threading
from typing import Dict, List, Optional, Tuple

from utils import paths
from core import textnorm

log = logging.getLogger("recall")
DB = os.path.join(paths.DATA, "learning.db")
_lock = threading.RLock()
_local = threading.local()
_cache: Dict = {"alias": None, "pins": None, "ts": 0.0}

SCHEMA = """
CREATE TABLE IF NOT EXISTS feedback(id INTEGER PRIMARY KEY, ts TEXT, session_id TEXT, msg_id INTEGER, query TEXT,
  answer TEXT, rating INTEGER, comment TEXT, docs TEXT, auto INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS aliases(term TEXT, alias TEXT, weight REAL, source TEXT, ts TEXT, UNIQUE(term, alias));
CREATE TABLE IF NOT EXISTS pins(qkey TEXT, doc TEXT, delta REAL, ts TEXT, UNIQUE(qkey, doc));
CREATE TABLE IF NOT EXISTS gaps(id INTEGER PRIMARY KEY, ts TEXT, query TEXT, reason TEXT, count INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
"""


def _c() -> sqlite3.Connection:
    c = getattr(_local, "c", None)
    if c is None:
        os.makedirs(os.path.dirname(DB), exist_ok=True)
        c = sqlite3.connect(DB, timeout=30)
        c.row_factory = sqlite3.Row
        c.executescript(SCHEMA)
        _local.c = c
    return c


def enabled() -> bool:
    try:
        r = _c().execute("SELECT value FROM settings WHERE key='enabled'").fetchone()
        return (r["value"] != "0") if r else True
    except Exception:
        return True


def set_enabled(on: bool) -> None:
    with _lock:
        c = _c()
        c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('enabled', ?)", ("1" if on else "0",))
        c.commit()
    log.info(f"LEARNING switched {'ON' if on else 'OFF'}")


def qkey(query: str) -> str:
    """Questions that sound alike share a key: 'Aalam e Ghaib' and 'alam e gaib' are the same question."""
    from core import catalog
    words = catalog.query_words(query)
    return textnorm.skeleton(" ".join(words), keep_spaces=False)[:60] if words else ""


def _invalidate() -> None:
    _cache["alias"] = _cache["pins"] = None


# ── aliases ──────────────────────────────────────────────────────────
def add_alias(term: str, alias: str, source: str = "taught", weight: float = 1.0) -> bool:
    term, alias = textnorm.normalize(term).strip(), textnorm.normalize(alias).strip()
    if not term or not alias or term == alias or len(term) > 80 or len(alias) > 160:
        return False
    with _lock:
        c = _c()
        c.execute("INSERT INTO aliases(term, alias, weight, source, ts) VALUES(?,?,?,?,?) "
                  "ON CONFLICT(term, alias) DO UPDATE SET weight = MIN(5.0, weight + 0.5)",
                  (term, alias, weight, source, time.strftime("%Y-%m-%d %H:%M:%S")))
        c.commit()
    _invalidate()
    log.info(f"LEARNING alias learned ({source}): '{term}' -> '{alias}'")
    return True


def remove_alias(term: str, alias: str) -> None:
    with _lock:
        c = _c()
        c.execute("DELETE FROM aliases WHERE term=? AND alias=?", (term, alias))
        c.commit()
    _invalidate()


def _aliases() -> Dict[str, List[str]]:
    if _cache["alias"] is None:
        d: Dict[str, List[str]] = {}
        for r in _c().execute("SELECT term, alias FROM aliases WHERE weight >= 0.5 ORDER BY weight DESC"):
            d.setdefault(r["term"], []).append(r["alias"])
        _cache["alias"] = d
    return _cache["alias"]


def aliases_for(term: str) -> List[str]:
    if not enabled():
        return []
    return _aliases().get(textnorm.normalize(term).strip(), [])[:4]


# ── pins (which documents answered which kind of question) ───────────
def _pins() -> Dict[str, Dict[str, float]]:
    if _cache["pins"] is None:
        d: Dict[str, Dict[str, float]] = {}
        for r in _c().execute("SELECT qkey, doc, delta FROM pins"):
            d.setdefault(r["qkey"], {})[r["doc"]] = r["delta"]
        _cache["pins"] = d
    return _cache["pins"]


def adjust(query: str, hits: List[Dict]) -> List[Dict]:
    """Moves passages of documents that were liked for this kind of question up, disliked ones down."""
    if not enabled() or not hits:
        return hits
    k = qkey(query)
    if not k:
        return hits
    pins = _pins()
    best = pins.get(k)
    if best is None and len(k) >= 5:
        try:
            from rapidfuzz import fuzz, process
            m = process.extractOne(k, list(pins.keys()), scorer=fuzz.ratio, score_cutoff=88) if pins else None
            best = pins[m[0]] if m else None
        except Exception:
            best = None
    if not best:
        return hits
    for h in hits:
        d = best.get(f"{h['collection']}/{h['filename']}")
        if d:
            h["score"] += d
            h.setdefault("kinds", []).append("learned")
    hits.sort(key=lambda r: r["score"], reverse=True)
    return hits


# ── feedback ─────────────────────────────────────────────────────────
def record_feedback(session_id: str, msg_id: int, query: str, answer: str, rating: int, comment: str = "",
                    docs: Optional[List[List[str]]] = None, auto: bool = False) -> None:
    if not enabled():
        return
    docs = docs or []
    with _lock:
        c = _c()
        c.execute("INSERT INTO feedback(ts, session_id, msg_id, query, answer, rating, comment, docs, auto) VALUES(?,?,?,?,?,?,?,?,?)",
                  (time.strftime("%Y-%m-%d %H:%M:%S"), session_id, msg_id, query[:500], (answer or "")[:1500], rating,
                   comment[:600], json.dumps(docs), 1 if auto else 0))
        k = qkey(query)
        if k:
            step = 8.0 if rating > 0 else -10.0
            for d in docs[:8]:
                key = f"{d[0]}/{d[1]}"
                c.execute("INSERT INTO pins(qkey, doc, delta, ts) VALUES(?,?,?,?) ON CONFLICT(qkey, doc) DO UPDATE SET "
                          "delta = MAX(-60, MIN(40, delta + ?))", (k, key, step, time.strftime("%Y-%m-%d %H:%M:%S"), step))
        if rating < 0:
            c.execute("INSERT INTO gaps(ts, query, reason) VALUES(?,?,?)",
                      (time.strftime("%Y-%m-%d %H:%M:%S"), query[:300], "thumbs-down" + (f": {comment[:120]}" if comment else "")))
        c.commit()
    _invalidate()
    log.info(f"LEARNING feedback {'+' if rating > 0 else '-'} for {query[:60]!r} ({len(docs)} document(s))"
             f"{' [automatic: self-correction]' if auto else ''}")
    if rating < 0 and comment:
        learn_from_comment(query, comment)


def note_gap(query: str, reason: str) -> None:
    if not enabled() or not query.strip():
        return
    with _lock:
        c = _c()
        r = c.execute("SELECT id FROM gaps WHERE query=? AND reason=?", (query[:300], reason)).fetchone()
        if r:
            c.execute("UPDATE gaps SET count = count + 1, ts=? WHERE id=?", (time.strftime("%Y-%m-%d %H:%M:%S"), r["id"]))
        else:
            c.execute("INSERT INTO gaps(ts, query, reason) VALUES(?,?,?)", (time.strftime("%Y-%m-%d %H:%M:%S"), query[:300], reason))
        c.commit()


_CORRECTION = re.compile(r"^\s*(?:no\b|nope|not that|wrong|that'?s wrong|incorrect|i (?:meant|said|asked|want(?:ed)?|am looking for)|"
                         r"actually|nahi|nahin|galat|maine (?:kaha|pucha)|mera matlab)", re.I)
_MEANT = re.compile(r"(?:i meant|i mean|i said|i asked (?:for|about)|i want(?:ed)?|looking for|search for|mera matlab|matlab|means?)\s*[:\-]?\s*"
                    r"[\"“']?(?P<t>[^\"”'\n.?!]{3,90})", re.I)


def learn_from_comment(query: str, comment: str) -> None:
    m = _MEANT.search(comment or "")
    if m:
        new = m.group("t").strip()
        from core import catalog
        for w in catalog.query_words(query)[:3]:
            pass
        qn = " ".join(catalog.query_words(query))
        if qn and new and textnorm.normalize(new) != qn:
            add_alias(qn, new, source="your correction")


def on_user_message(session_id: str, history: List[Dict], message: str) -> Optional[str]:
    """Called before a question is answered. If it is a self-correction of the previous answer, that answer is
    counted as wrong and the new wording is learned. Returns the previous question if one was corrected."""
    if not enabled() or not _CORRECTION.match(message or ""):
        return None
    prev_q = prev_a = None
    for h in reversed(history):
        if h["role"] == "assistant" and prev_a is None:
            prev_a = h
        elif h["role"] == "user" and prev_a is not None:
            prev_q = h
            break
    if not prev_q:
        return None
    docs = [[d.get("collection", ""), d.get("filename", "")] for d in (prev_a.get("meta", {}).get("doc_sources") or [])
            if d.get("filename")] if prev_a else []
    record_feedback(session_id, 0, prev_q["content"], prev_a["content"] if prev_a else "", -1, comment=message,
                    docs=docs, auto=True)
    return prev_q["content"]


# ── reflection with Gemini (small, budgeted, only when you ask) ──────
_SYS = "You help a search engine over Urdu/Arabic/Hindi/English religious and spiritual texts. Output only valid JSON."
_PROMPT = ("A user asked the question below and was not satisfied with the answer; sometimes they explained what they "
           "wanted. Suggest up to 4 alternative search phrases / spellings (Roman Urdu, Urdu script, Arabic, English) "
           "that would find the right text.\nQUESTION: {q}\nUSER SAID: {c}\n"
           'Answer ONLY JSON: {{"aliases": ["...", "..."]}}')


def reflect(max_items: int = 8) -> Dict:
    """Asks Gemini (one small request per item) for better keywords for recent unsatisfied questions."""
    from ai import chat_engine
    from ai import gemini_pool
    done, used = 0, 0
    rows = _c().execute("SELECT id, query, comment FROM feedback WHERE rating < 0 AND comment != '' AND auto IN (0,1) "
                        "AND id NOT IN (SELECT CAST(value AS INTEGER) FROM settings WHERE key LIKE 'reflected_%') "
                        "ORDER BY id DESC LIMIT ?", (max_items,)).fetchall()
    for r in rows:
        try:
            used += 1
            raw = chat_engine.call_gemini_text_task(_PROMPT.format(q=r["query"][:300], c=r["comment"][:300]), _SYS,
                                                    raise_on_limit=True)
            raw = re.sub(r"^```\w*\n|\n```$", "", (raw or "").strip())
            data = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
            from core import catalog
            qn = " ".join(catalog.query_words(r["query"]))
            for a in data.get("aliases", [])[:4]:
                if add_alias(qn, a, source="reflection"):
                    done += 1
        except (gemini_pool.AllKeysLimited, gemini_pool.NoKeysConfigured, gemini_pool.GeminiOfflineError) as e:
            log.info(f"LEARNING reflection stopped: {e}")
            break
        except Exception as e:
            log.info(f"LEARNING reflection item skipped: {type(e).__name__}")
        with _lock:
            c = _c()
            c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)", (f"reflected_{r['id']}", str(r["id"])))
            c.commit()
    return {"requests": used, "aliases_learned": done}


def stats() -> Dict:
    c = _c()
    return {
        "enabled": enabled(),
        "thumbs_up": c.execute("SELECT COUNT(*) FROM feedback WHERE rating>0").fetchone()[0],
        "thumbs_down": c.execute("SELECT COUNT(*) FROM feedback WHERE rating<0").fetchone()[0],
        "self_corrections": c.execute("SELECT COUNT(*) FROM feedback WHERE auto=1").fetchone()[0],
        "aliases": [dict(r) for r in c.execute("SELECT term, alias, weight, source FROM aliases ORDER BY weight DESC, ts DESC LIMIT 100")],
        "gaps": [dict(r) for r in c.execute("SELECT query, reason, count, ts FROM gaps ORDER BY count DESC, ts DESC LIMIT 40")],
        "pins": c.execute("SELECT COUNT(*) FROM pins").fetchone()[0],
    }
