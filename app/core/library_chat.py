"""
library_chat.py -- how a question is answered from the Library Catalog.

  1. understand the question  (wants the ORIGINAL text? Roman? a translation? poetry by name?)
  2. retrieve: exact phrase + full text + EXTREME fuzzy + titles + meaning; if the question is in
     English but the library is Urdu/Arabic/Hindi, the question is also expressed in those scripts
     (Gemini, cached) so the right passage is still found
  3. build the context for the AI -- titles, author, page; NEVER a file path
  4. or answer directly (no AI) when the user asks for the original text
  5. or, when nothing matches, list the closest titles / headings
"""
import re
import logging
from typing import Dict, List, Optional, Tuple

from core import catalog
from core import textnorm
from core import roman_store

log = logging.getLogger("recall")

# ── intent ───────────────────────────────────────────────────────────
_ORIGINAL = re.compile(
    r"\b(original|originally|asal|asli|aslii|mool|as\s+it\s+is|exact\s+text|urdu\s+(?:script|mein|me|main)|"
    r"in\s+urdu|in\s+arabic|in\s+hindi|in\s+its\s+language|haqiqi)\b|اصل|اردو\s*میں|عربی\s*میں", re.I)
_ROMAN = re.compile(r"\b(roman|romanized|romanised|transliterat\w*|in\s+english\s+letters|english\s+letters|latin)\b", re.I)
_TRANSLATE = re.compile(r"\b(translat\w*|tarjum\w*|tarjuma|meaning|matlab|mafhoom|english\s+mein|in\s+english|explain)\b", re.I)
_POETRY = re.compile(r"\b(poetry|poem|poems|naat|naat\s+sharif|kalam|qasida|qasidah|ghazal|nazm|sher|shayari|marsiya|manqabat|hamd|rubai|noha)\b", re.I)
_QUOTE_REF = re.compile(r"\b(quran|qur'?an|ayat|ayah|surah|sura|hadith|hadees|hadis|bukhari|muslim|tirmidhi|reference)\b", re.I)
_WEB_EXPLICIT = re.compile(
    r"\b(google|bing|duckduckgo|on\s+the\s+(?:web|internet)|online|internet|browse|look\s*up\s+online|"
    r"search\s+(?:the\s+)?(?:web|internet|online)|latest|news|today'?s?|weather|stock|price\s+of|"
    r"exchange\s+rate|live\s+score|score\s+of)\b", re.I)


def detect(message: str) -> Dict:
    m = message or ""
    return {
        "original": bool(_ORIGINAL.search(m)),
        "roman": bool(_ROMAN.search(m)),
        "translate": bool(_TRANSLATE.search(m)),
        "poetry": bool(_POETRY.search(m)),
        "quote_ref": bool(_QUOTE_REF.search(m)),
        "web": bool(_WEB_EXPLICIT.search(m)),
    }


def is_english_like(text: str) -> bool:
    """Latin letters and mostly ordinary English function words -> a likely English question."""
    if textnorm.detect_script(text) != "latin":
        return False
    ws = re.findall(r"[a-z']+", text.lower())
    eng = {"the", "of", "what", "is", "are", "about", "verse", "does", "say", "says", "tell", "which", "who",
           "how", "when", "why", "in", "on", "for", "with", "that", "this", "any", "have", "has", "there",
           "show", "give", "find", "quote", "hadith", "patience", "prayer", "charity", "mercy", "god", "allah"}
    return sum(1 for w in ws if w in eng) >= 2


# ── cross-language query expansion ───────────────────────────────────
_EXP_SYS = "You convert a search question into search keywords. Output ONLY valid JSON, no markdown."
_EXP_PROMPT = (
    "A user is searching a library of Urdu, Arabic, Hindi and English books (poetry, Quran references, "
    "Hadith, sufi writings). Their question:\n\"{q}\"\n\nReturn JSON exactly like:\n"
    '{{"arabic": ["up to 4 key words/phrases in Arabic script"], "urdu": ["up to 4 key words in Urdu script"], '
    '"roman": ["up to 6 key words in Roman Urdu / transliterated Arabic as people type them"], '
    '"english": ["up to 4 english key words or synonyms"]}}\n'
    "Use the core topic words only (e.g. patience -> sabr), never full sentences."
)


def expand_query(q: str) -> List[str]:
    """Extra search words in other scripts. Cached forever per question; [] if no Gemini key / limit."""
    key = "exp:" + textnorm.normalize(q)[:300]
    hit = catalog.qcache_get(key)
    if hit is not None:
        return hit
    try:
        from ai import chat_engine
        import json
        raw = chat_engine.call_gemini_text_task(_EXP_PROMPT.format(q=q.replace('"', "'")[:400]), _EXP_SYS,
                                                raise_on_limit=True)
        if not raw or raw.startswith("\u26a0"):
            return []
        raw = re.sub(r"^```\w*\n|\n```$", "", raw.strip())
        d = json.loads(raw)
        terms: List[str] = []
        for k in ("roman", "arabic", "urdu", "english"):
            for t in d.get(k, [])[:6]:
                if isinstance(t, str) and t.strip():
                    terms.append(t.strip())
        catalog.qcache_set(key, terms)
        log.info(f"LIBRARY cross-language expansion of {q[:50]!r}: {terms}")
        return terms
    except Exception as e:
        log.info(f"LIBRARY query expansion skipped ({type(e).__name__}: {e})")
        return []


# ── retrieval ────────────────────────────────────────────────────────
STRONG = 88.0
WEAK = 55.0


def retrieve(message: str, collection: str = "all", allow_expand: bool = True, extreme: bool = False,
             limit: int = 14) -> Tuple[List[Dict], Dict]:
    from core import semantic_search
    info = {"expanded": [], "stages": {}}
    import time
    t0 = time.time()
    sem = []
    try:
        sem = semantic_search.semantic_search(message, collection, top_k=10)
    except Exception as e:
        log.debug(f"semantic search skipped: {e}")
    info["stages"]["meaning_ms"] = int((time.time() - t0) * 1000)
    t1 = time.time()
    hits = catalog.search(message, collection, limit=limit, semantic=sem, extreme=extreme)
    try:
        from core import learning
        hits = learning.adjust(message, hits)             # liked / disliked documents for this kind of question
    except Exception:
        pass
    info["stages"]["catalog_ms"] = int((time.time() - t1) * 1000)
    top = hits[0]["score"] if hits else 0
    if allow_expand and top < STRONG and (is_english_like(message) or top < WEAK):
        t2 = time.time()
        terms = expand_query(message)
        info["stages"]["expand_ms"] = int((time.time() - t2) * 1000)
        if terms:
            info["expanded"] = terms
            hits2 = catalog.search(" ".join(terms), collection, limit=14, extra_terms=None)
            # keep the better score for each passage, then re-sort
            by = {h["unit_id"]: h for h in hits}
            for h in hits2:
                h["score"] *= 0.9
                if h["unit_id"] not in by or by[h["unit_id"]]["score"] < h["score"]:
                    by[h["unit_id"]] = h
            hits = sorted(by.values(), key=lambda r: r["score"], reverse=True)[:14]
    return hits, info


# ── formatting ───────────────────────────────────────────────────────
def _loc(h: Dict) -> str:
    s = f"'{h['title']}' ({h['collection']})"
    if h.get("author"):
        s += f" — author: {h['author']}"
    if h.get("page"):
        s += f" — page {h['page']}"
    return s


def passage(h: Dict, max_chars: int = 2400, want_roman: bool = True) -> Dict:
    text, a, b = catalog.window(h["doc_id"], h["l0"], h["l1"], max_chars=max_chars)
    roman = ""
    if want_roman and h.get("script") in ("urdu", "arabic", "hindi", "mixed"):
        rl = roman_store.lines_for(h["collection"], h["filename"])
        if rl and b < len(rl):
            roman = "\n".join(rl[a:b + 1]).strip()
    return {"text": text, "roman": roman, "l0": a, "l1": b}


def build_context(hits: List[Dict], per_doc_chars: int, total_chars: int, flags: Dict, max_passages: int = 6) -> Tuple[str, List[Dict]]:
    """The text given to the AI. Passages are numbered; book titles, collections, file names and pages are NOT
    included, so the answer cannot parrot them (they are shown only in the 'doc matches' list). An author is
    named only when you set one for the book (it is part of what you are quoting)."""
    blocks, sources, used = [], [], 0
    seen_docs = set()
    for n, h in enumerate(hits[:max_passages], 1):
        if used >= total_chars:
            break
        p = passage(h, max_chars=min(per_doc_chars, total_chars - used))
        head = f"Passage {n}" + (f" (written by {h['author']})" if h.get("author") else "") + ":"
        body = p["text"]
        if p["roman"]:
            body += "\n[Roman Urdu copy of the same lines]\n" + p["roman"]
        blocks.append(head + "\n" + body)
        used += len(body)
        if h["doc_id"] not in seen_docs:
            seen_docs.add(h["doc_id"])
            sources.append(_source(h))
    return "\n\n".join(blocks), sources


def _source(h: Dict) -> Dict:
    return {"title": h["title"], "collection": h["collection"], "filename": h["filename"],
            "author": h.get("author", ""), "page": h.get("page"), "url": h.get("source_url") or ""}


def scrub_sources(reply: str, sources: List[Dict]) -> str:
    """Titles, collection names and file names of the documents never appear inside the answer text."""
    if not reply or not sources:
        return reply
    names = set()
    for s in sources:
        for k in ("title", "collection", "filename"):
            v = (s.get(k) or "").strip()
            if len(v) >= 4:
                names.add(v)
                names.add(re.sub(r"\.(txt|pdf|jpg|jpeg|png|md)$", "", v, flags=re.I))
    out = reply
    for nm in sorted((n for n in names if len(n) >= 4), key=len, reverse=True):
        esc = re.escape(nm)
        # "(from 'Title')", "according to Title", "source: Title, page 4" ...
        out = re.sub(r"\s*[\(\[]\s*(?:from|in|source|taken from|according to|see)?:?\s*[\"“'*_]*" + esc + r"[\"”'*_]*[^)\]]{0,60}[\)\]]", "", out, flags=re.I)
        out = re.sub(r"(?:\b(?:from|in|according to|taken from|source:?|as (?:mentioned|stated|written) in)\s+)[\"“'*_]*" + esc + r"[\"”'*_]*(?:\s*\([^)]{0,60}\))?[,]?\s*", "", out, flags=re.I)
        out = re.sub(r"[\"“'*_]*" + esc + r"[\"”'*_]*", "", out, flags=re.I)
    out = re.sub(r"\b[\w\-. ]{3,80}\.(?:jpg|jpeg|png|webp|pdf|txt|docx)\b", "", out, flags=re.I)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\s+([,.;:!?])", r"\1", out)
    out = re.sub(r"\b(?:See|Refer to|Check|Read)\s+(?:for|in|at)\b[^.\n]*[.]?", "", out)      # "See  for more."
    out = re.sub(r"(^|[.!?]\s+|\n)([a-z])", lambda m: m.group(1) + m.group(2).upper(), out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


def direct_original_reply(hits: List[Dict]) -> Optional[Tuple[str, List[Dict]]]:
    """The ORIGINAL extracted text, character for character, straight from the backup folder."""
    if not hits:
        return None
    h = hits[0]
    p = passage(h, max_chars=3000, want_roman=False)
    text = p["text"]
    orig = roman_store.original_text(h["collection"], h["filename"])
    if orig is not None:
        ol = orig.split("\n")
        cl = catalog.doc_lines(h["doc_id"])
        if len(ol) == len(cl):
            text = "\n".join(ol[p["l0"]:p["l1"] + 1]).strip()
    reply = (f"**{h['author']}**\n\n" if h.get("author") else "") + text
    return reply, [_source(h)]


def closest_list_text(message: str, limit: int = 8) -> str:
    items = catalog.closest_titles(message, limit=limit)
    if not items:
        return ""
    lines = []
    for i, it in enumerate(items, 1):
        extra = it["book"] + (f" · {it['collection']}" if it["collection"] else "")
        if it.get("author"):
            extra += f" · {it['author']}"
        if it.get("page"):
            extra += f" · page {it['page']}"
        lines.append(f"{i}. **{it['text']}** — {extra}")
    return "\n".join(lines)


_PATH_RE = re.compile(r"(?:[A-Za-z]:[\\/](?:[^\\/\s\"'<>|:*?]+[\\/])*[^\\/\s\"'<>|:*?]*|\\\\[\w.$-]+\\[^\s\"'<>|]+|"
                      r"(?<![\w/])/(?:home|mnt|Users|var|tmp)/[^\s\"'<>]+)")


def scrub_paths(text: str) -> str:
    """Never show where a file sits on the computer."""
    if not text:
        return text
    return _PATH_RE.sub("[file]", text)
