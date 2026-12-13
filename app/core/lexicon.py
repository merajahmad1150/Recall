"""
lexicon.py -- every spelling of every word that exists in the library, grouped by SOUND.

Why: "Alam e Ghaib", "Aalam e Ghaib", "Alam-e-Gaib" and the Urdu spelling are one thing for a reader, but a plain
text search sees different words. The lexicon knows all spellings actually present in YOUR texts, so a question is
expanded to all of them -- both Roman and Urdu/Hindi/Arabic script, because words with the same sound share a key.

  variants("alam")  ->  ["alam", "aalam", "alaam", "عالم", ...]   (only spellings that exist in the library)

Learned spellings (taught by you, see learning.py) are added on top.
"""
import re
import math
import time
import logging
import threading
from collections import Counter
from typing import Dict, List, Tuple

from core import textnorm

log = logging.getLogger("recall")
try:
    from rapidfuzz import fuzz, process
    HAS_FUZZ = True
except Exception:                                   # pragma: no cover
    HAS_FUZZ = False

_lock = threading.RLock()
_by_skel: Dict[str, List[Tuple[str, int]]] = {}
_keys: List[str] = []
_freq: Dict[str, int] = {}
_loaded = False
_WORD = re.compile(r"[a-z\u0621-\u064A\u066E-\u06D3\u06FA-\u06FF\u0900-\u097F']{2,30}")


def ensure_table(c) -> None:
    c.execute("CREATE TABLE IF NOT EXISTS vocab(word TEXT PRIMARY KEY, skel TEXT, freq INTEGER)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_vocab_skel ON vocab(skel)")


def count_words(*texts: str) -> Counter:
    cnt: Counter = Counter()
    for t in texts:
        if t:
            cnt.update(_WORD.findall(t))
    return cnt


def add_counts(c, cnt: Counter) -> None:
    """Adds word counts to the table (called while a document is indexed)."""
    rows = []
    for w, n in cnt.items():
        sk = textnorm.skeleton(w, keep_spaces=False)
        if sk:
            rows.append((w, sk, n))
    c.executemany("INSERT INTO vocab(word, skel, freq) VALUES(?,?,?) "
                  "ON CONFLICT(word) DO UPDATE SET freq = freq + excluded.freq", rows)


def rebuild_from_units(c, progress=None) -> int:
    """One-time (or on demand): builds the vocabulary of an already indexed library."""
    t0 = time.time()
    ensure_table(c)
    c.execute("DELETE FROM vocab")
    total: Counter = Counter()
    n = 0
    for r in c.execute("SELECT norm, roman FROM units"):
        total.update(_WORD.findall(r[0] or ""))
        if r[1]:
            total.update(_WORD.findall((r[1] or "").lower()))
        n += 1
        if progress and n % 20000 == 0:
            progress(f"vocabulary: {n} passages read")
    rows = []
    for w, f in total.items():
        sk = textnorm.skeleton(w, keep_spaces=False)
        if sk:
            rows.append((w, sk, f))
    c.executemany("INSERT INTO vocab(word, skel, freq) VALUES(?,?,?)", rows)
    c.commit()
    log.info(f"LEXICON built: {len(rows)} distinct words from {n} passages in {time.time() - t0:.0f}s")
    return len(rows)


def load(c) -> None:
    global _by_skel, _keys, _freq, _loaded
    ensure_table(c)
    by: Dict[str, List[Tuple[str, int]]] = {}
    fr: Dict[str, int] = {}
    for r in c.execute("SELECT word, skel, freq FROM vocab"):
        by.setdefault(r[1], []).append((r[0], r[2]))
        fr[r[0]] = r[2]
    for k in by:
        by[k].sort(key=lambda x: -x[1])
    with _lock:
        _by_skel, _keys, _freq, _loaded = by, list(by.keys()), fr, True
    log.info(f"LEXICON loaded: {len(fr)} words in {len(by)} sound groups")


def is_loaded() -> bool:
    return _loaded


def freq(word: str) -> int:
    return _freq.get(word, 0)


def weight(word: str) -> float:
    """Rare words matter more than common ones when judging how well a passage fits a question."""
    f = _freq.get(word, 0)
    return 1.0 / (1.0 + math.log10(1 + f) / 2.0)


def _like(w: str, cand: str, extreme: bool) -> float:
    """How much `cand` looks like `w` when both are written in Roman letters (0-100)."""
    if not HAS_FUZZ:
        return 100.0
    cr = textnorm.to_roman(cand) if textnorm.needs_roman(cand) else cand
    return float(fuzz.ratio(w, cr.lower()))


def variants(word: str, extreme: bool = False, limit: int = 10) -> List[str]:
    """All spellings of `word` that exist in the library (same sound), most similar first."""
    w = textnorm.normalize(word).strip()
    if not w:
        return []
    sk = textnorm.skeleton(w, keep_spaces=False)
    if len(sk) < 2 or not _loaded:
        return [w]
    need = 44.0 if extreme else 56.0
    cands: List[str] = []
    with _lock:
        grp = _by_skel.get(sk, [])
        cands += [x for x, _f in grp[:limit * 6]]
        if extreme and HAS_FUZZ and len(sk) >= 4:
            for key, score, _i in process.extract(sk, _keys, scorer=fuzz.ratio, score_cutoff=86, limit=6):
                if key != sk:
                    cands += [x for x, _f in _by_skel[key][:4]]
    scored = []
    for x in dict.fromkeys(cands):
        if x == w or len(x) < 2:
            continue
        s = _like(w, x, extreme)
        if len(sk) == 2 and (abs(len(x) - len(w)) > 2 or s < 66):
            continue
        if s >= need:
            scored.append((s, _freq.get(x, 0), x))
    scored.sort(key=lambda t: (-t[0], -t[1]))
    return [w] + [x for _s, _f, x in scored[:limit + 4]]
