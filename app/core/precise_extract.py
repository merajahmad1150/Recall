"""
precise_extract.py -- exhaustive, page-aware, high-accuracy quote/passage
pinpointing across EVERY document in EVERY collection.

Why this exists: search.py's normal search() is optimized for speed and
everyday questions -- it works off an in-memory keyword/semantic index,
caps how much of each document it looks at, and flattens PDFs into one
big string with no page numbers. That's the wrong tool when the ask is
"find this *exact* quote, tell me exactly which PDF and which page it's
on" -- which needs to read the FULL text of every candidate document,
keep page boundaries, and be tolerant of OCR noise/line-wrap without
being fooled by a merely similar passage.

This module trades speed for accuracy on purpose (per instructions:
accuracy first, slow is fine). Passes run cheapest-first, each only
running if the previous one found nothing:

  1. TITLE FUZZY -- fuzzy-matches the phrase against every document's
               TITLE/filename first. Cheap (titles are short), and a
               very natural fit for "find this qasida called X" --
               tolerant of heavy typos/phonetic Roman-Urdu spelling
               drift ("Sample Writerr sey dilllbaarri" -> "Sample Writer
               Se Dilbari Ki Hai") since it compares the whole short
               title as one unit rather than scanning body text.
  2. EXACT    -- whitespace-flexible, case-insensitive substring match
               against the real page text. Exact page number, exact
               quote, 100% confidence.
  3. FUZZY    -- word-level fuzzy match over the body text, for typos/
               OCR noise/odd line-wraps a plain substring match won't
               survive. Confidence is always shown to the user so an
               approximate hit is never presented as if it were certain.
  4. AI-ASSISTED -- last resort. Hands the AI model (whatever is
               configured in Settings -- Groq / Anthropic / Gemini)
               the strongest existing keyword/semantic candidates and
               asks it to point to the exact wording, strictly, with
               instructions to say "not found" rather than paraphrase
               a near-miss as a match.
"""

import os
import re
import json
from typing import List, Dict, Optional

from core import search as search_engine

try:
    from rapidfuzz import fuzz as _rf_fuzz
    HAS_RAPIDFUZZ = True
except ImportError:
    HAS_RAPIDFUZZ = False


def _levenshtein_ratio(a: str, b: str) -> float:
    """
    Pure-Python fallback (0-100 scale, same convention as rapidfuzz)
    for when rapidfuzz isn't installed -- so fuzzy matching still works
    at all rather than silently disabling itself. rapidfuzz is used
    instead whenever it's available (faster, and its WRatio/
    token_sort_ratio handle word-reordering better than this alone).
    """
    a, b = a.lower(), b.lower()
    if not a and not b:
        return 100.0
    if not a or not b:
        return 0.0
    len_b = len(b)
    prev = list(range(len_b + 1))
    for i, ca in enumerate(a, start=1):
        curr = [i] + [0] * len_b
        for j, cb in enumerate(b, start=1):
            cost = 0 if ca == cb else 1
            curr[j] = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
        prev = curr
    distance = prev[len_b]
    max_len = max(len(a), len_b)
    return (1 - distance / max_len) * 100 if max_len else 100.0


def _token_sort_ratio(a: str, b: str) -> float:
    """Word-order-independent fuzzy ratio: sorts each string's words
    alphabetically before comparing, so word reordering doesn't tank
    the score the way a raw character-by-character ratio would."""
    a_sorted = " ".join(sorted(re.findall(r"[a-z0-9']+", a.lower())))
    b_sorted = " ".join(sorted(re.findall(r"[a-z0-9']+", b.lower())))
    return _levenshtein_ratio(a_sorted, b_sorted)


def fuzzy_score(a: str, b: str) -> float:
    """Best-of-several-strategies fuzzy match score, 0-100. Takes the
    best of a plain ratio and a word-order-independent ratio -- for
    heavily misspelled/phonetic text (Roman Urdu especially), a
    straightforward ratio sometimes actually scores HIGHER than
    token-sorting, since alphabetically re-sorting differently-spelled
    versions of the same word can scramble an alignment that was
    already fine word-for-word. Prefers rapidfuzz (WRatio + token_sort)
    when available, otherwise uses the pure-Python fallbacks above."""
    if HAS_RAPIDFUZZ:
        return max(_rf_fuzz.WRatio(a, b), _rf_fuzz.token_sort_ratio(a, b), _rf_fuzz.ratio(a, b))
    return max(_levenshtein_ratio(a, b), _token_sort_ratio(a, b))


EXACT_CONTEXT_CHARS = 1500     # generous window around a confirmed hit -- accuracy over brevity
FUZZY_WINDOW_OVERLAP = 200
FUZZY_MIN_SCORE = 68           # lowered from 82 -- heavily misspelled Roman-Urdu queries
                                # ("Sample Writerr sey dilllbaarri kiii h") scored well below the
                                # old threshold despite clearly being the same phrase; confidence
                                # is always shown, so a looser floor here just means more (clearly
                                # labeled) candidates rather than false certainty.
TITLE_FUZZY_MIN_SCORE = 62     # titles are short, so even a fairly loose score is meaningful
MAX_DOCS_TO_SCAN = 500         # safety ceiling only, not a normal-use limit
AI_VERIFY_MAX_CANDIDATES = 5


# ── Helpers ──────────────────────────────────────────────────────────

def _normalize_for_fuzzy(text: str) -> str:
    t = text.lower()
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\s*\n\s*", " ", t)
    return t.strip()


def _build_flexible_pattern(phrase: str) -> Optional[re.Pattern]:
    """
    Exact-but-whitespace-tolerant matcher: the phrase's own words must
    appear in order, but any amount/kind of whitespace (including a
    PDF line-wrap in the middle of the quote) between them is allowed.
    """
    words = [w for w in phrase.split() if w]
    if not words:
        return None
    pattern = r"\s+".join(re.escape(w) for w in words)
    try:
        return re.compile(pattern, re.IGNORECASE | re.UNICODE)
    except re.error:
        return None


def _extract_query_phrase(query: str) -> str:
    """
    If the user wrapped the actual quote in quotation marks inside a
    conversational request ('find this for me: "..." -- which pdf?'),
    pull out just the quoted part. Otherwise, strip common command
    wrapper phrasing ("find out this qasida", "translate this poem",
    "which ghazal is") so the searchable phrase is just the actual
    title/opening line/content -- not the whole sentence, which would
    never literally appear in any document and would always "fail" to
    match even when the item genuinely exists in the library.
    """
    m = re.search(r'["\u201c\u2018]([^"\u201d\u2019]{4,})["\u201d\u2019]', query)
    if m:
        return m.group(1).strip()

    stripped = re.sub(
        r"^\s*(please\s+)?(find( out)?|search( for)?|locate|show me|give me|what is|"
        r"which|what does|translate|transliterate)\s+(this|that|the)?\s*"
        r"(qasida|ghazal|nazm|sher|kalaam|naat|hamd|manqabat|poem|poetry|quote|passage|verse)s?\s*"
        r"(of|called|titled|named|starting with|that (goes|starts)|is|goes)?\s*[:\-]?\s*",
        "", query, flags=re.IGNORECASE,
    )
    stripped = re.sub(r"\b(mean|means|meaning)\??\s*$", "", stripped, flags=re.IGNORECASE).strip()
    return stripped if len(stripped) >= 4 else query.strip()


def _grab_context(text: str, start: int, match_len: int, window_chars: int) -> str:
    half = window_chars // 2
    ctx_start = max(0, start - half)
    ctx_end = min(len(text), start + match_len + half)
    snippet = text[ctx_start:ctx_end].strip()
    prefix = "[...] " if ctx_start > 0 else ""
    suffix = " [...]" if ctx_end < len(text) else ""
    return prefix + snippet + suffix


def _page_texts_for_pdf(path: str, progress_cb=None) -> List[str]:
    """
    Per-page text for a PDF, trying the same multi-strategy extraction
    as search.py (PyMuPDF -> pdfplumber -> OCR fallback), but keeping
    pages SEPARATE. search.py's own cache flattens a whole document
    into one string, which throws away exactly the information needed
    to "pinpoint" a quote: its page number.
    """
    def report(msg):
        if progress_cb:
            progress_cb(msg)

    from ocr import ocr_sidecar
    stored = ocr_sidecar.pages(path)
    if stored:                      # Gemini OCR already read this PDF page by page
        return stored

    pages: List[str] = []
    try:
        import fitz
        doc = fitz.open(path)
        pages = [page.get_text() for page in doc]
        doc.close()
    except Exception:
        pages = []

    if not pages or all(not p.strip() for p in pages):
        try:
            import pdfplumber
            with pdfplumber.open(path) as pdf:
                pages = [(page.extract_text() or "") for page in pdf.pages]
        except Exception:
            pages = []

    total_len = sum(len(p) for p in pages)
    if (not pages or total_len < 50) and search_engine._ocr_available():
        report(f"{os.path.basename(path)} looks scanned/empty -- running OCR (slower, thorough)...")
        try:
            import pytesseract
            from pdf2image import convert_from_path
            images = convert_from_path(path)
            ocr_pages = []
            for img in images:
                try:
                    ocr_pages.append(pytesseract.image_to_string(img, lang="urd+eng"))
                except Exception:
                    ocr_pages.append(pytesseract.image_to_string(img))
            if ocr_pages:
                pages = ocr_pages
        except Exception:
            pass

    return pages


def _partial_score(needle: str, haystack_segment: str) -> float:
    """Best-substring-alignment score for the body sliding-window scan.
    Uses rapidfuzz's partial_ratio (true best-alignment search) when
    available; falls back to a plain ratio otherwise -- an
    approximation, since the segments passed in are already sized to
    roughly the phrase's own length, but this keeps fuzzy matching
    WORKING rather than silently disabled when rapidfuzz is missing."""
    if HAS_RAPIDFUZZ:
        return _rf_fuzz.partial_ratio(needle, haystack_segment)
    return _levenshtein_ratio(needle, haystack_segment)


def _iter_all_documents(collection_filter: str = "all"):
    """Yields (collection, filename, full_path) for every searchable doc."""
    cols_dir = search_engine.COLLECTIONS_DIR
    if not os.path.isdir(cols_dir):
        return
    collections = [collection_filter] if collection_filter != "all" else search_engine.list_collections()
    for col in collections:
        col_path = os.path.join(cols_dir, col)
        if not os.path.isdir(col_path):
            continue
        for fname in sorted(os.listdir(col_path)):
            ext = os.path.splitext(fname)[1].lower()
            if ext not in (".pdf", ".txt", ".md"):
                continue
            yield col, fname, os.path.join(col_path, fname)



def fuzzy_title_search(phrase: str, collection_filter: str = "all", max_results: int = 5) -> List[Dict]:
    """
    Fuzzy-matches `phrase` against every document's TITLE (filename,
    not body text) -- cheap since titles are short, and a very natural
    fit for "find this qasida called X" style requests. Tolerant of
    heavy phonetic/spelling drift in Roman Urdu ("Sample Writerr sey
    dilllbaarri kiii h" -> a file literally named "Sample Writer Se
    Dilbari Ki Hai.txt") in a way that scanning body text page-by-page
    isn't, since it compares the whole short title as one unit.
    """
    results = []
    for col, fname, fpath in _iter_all_documents(collection_filter):
        title = os.path.splitext(fname)[0].replace("_", " ").replace("-", " ")
        score = fuzzy_score(phrase, title)
        if score >= TITLE_FUZZY_MIN_SCORE:
            results.append({"collection": col, "filename": fname, "title": title,
                             "path": fpath, "confidence": round(float(score), 1)})
    results.sort(key=lambda r: r["confidence"], reverse=True)
    return results[:max_results]


# ── Main entry point ─────────────────────────────────────────────────

def find_quote(query: str, collection_filter: str = "all", progress_cb=None,
               use_ai_assist: bool = True, max_results: int = 5) -> List[Dict]:
    """
    Returns a list of dicts, each with: collection, filename, page
    (1-based int for PDFs, None for .txt/.md), method ("title" /
    "exact" / "fuzzy" / "ai"), confidence (0-100), and a verbatim
    context window around the hit. Empty list means genuinely not
    found anywhere -- this function never invents a match.
    """
    def report(msg):
        if progress_cb:
            progress_cb(msg)

    phrase = _extract_query_phrase(query)
    if len(phrase.strip()) < 4:
        return []

    # Title match first -- cheap, and often the strongest, most direct
    # signal for "find this qasida/poem called X" style requests. A
    # confident title match returns the document's own opening content
    # directly rather than requiring the phrase to also appear verbatim
    # in the body (which it may not, if the title itself was the only
    # thing garbled/misremembered).
    title_hits = fuzzy_title_search(phrase, collection_filter, max_results)
    strong_title_hits = [h for h in title_hits if h["confidence"] >= 78]
    if strong_title_hits:
        report(f"Strong title match: {strong_title_hits[0]['title']}")
        out = []
        for h in strong_title_hits:
            try:
                with open(h["path"], "r", encoding="utf-8", errors="ignore") as f:
                    text = f.read()
            except Exception:
                text = ""
            if not text and h["filename"].lower().endswith(".pdf"):
                pages = _page_texts_for_pdf(h["path"], progress_cb=report)
                text = "\n\n".join(pages)
            out.append({
                "collection": h["collection"], "filename": h["filename"], "page": None,
                "method": "title", "confidence": h["confidence"],
                "context": text[:EXACT_CONTEXT_CHARS] + (" [...]" if len(text) > EXACT_CONTEXT_CHARS else ""),
            })
        return out

    flexible_pattern = _build_flexible_pattern(phrase)
    norm_phrase = _normalize_for_fuzzy(phrase)

    exact_hits: List[Dict] = []
    fuzzy_hits: List[Dict] = []
    docs_scanned = 0

    for col, fname, fpath in _iter_all_documents(collection_filter):
        if docs_scanned >= MAX_DOCS_TO_SCAN:
            break
        docs_scanned += 1
        ext = os.path.splitext(fname)[1].lower()

        report(f"Reading {fname} ({col})...")

        if ext == ".pdf":
            pages = _page_texts_for_pdf(fpath, progress_cb=report)
        else:
            try:
                with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                    pages = [f.read()]
            except Exception:
                pages = []

        for page_num, page_text in enumerate(pages, start=1):
            if not page_text or not page_text.strip():
                continue

            if flexible_pattern:
                m = flexible_pattern.search(page_text)
                if m:
                    exact_hits.append({
                        "collection": col, "filename": fname,
                        "page": page_num if ext == ".pdf" else None,
                        "method": "exact", "confidence": 100,
                        "context": _grab_context(page_text, m.start(), m.end() - m.start(), EXACT_CONTEXT_CHARS),
                    })
                    continue  # exact match on this page -- no need to fuzzy-scan it too

            if len(fuzzy_hits) < max_results * 3:
                norm_page = _normalize_for_fuzzy(page_text)
                if not norm_page:
                    continue
                window = max(len(norm_phrase) * 2, 200)
                step = max(window - FUZZY_WINDOW_OVERLAP, 50)
                for start in range(0, max(1, len(norm_page) - 20), step):
                    segment = norm_page[start:start + window]
                    if not segment:
                        continue
                    score = _partial_score(norm_phrase, segment)
                    if score >= FUZZY_MIN_SCORE:
                        # Position is in NORMALIZED space; map back
                        # proportionally -- approximate, which is why
                        # this tier always reports its confidence
                        # rather than presenting itself as exact.
                        approx_orig = int(start * len(page_text) / max(1, len(norm_page)))
                        fuzzy_hits.append({
                            "collection": col, "filename": fname,
                            "page": page_num if ext == ".pdf" else None,
                            "method": "fuzzy", "confidence": round(float(score), 1),
                            "context": _grab_context(page_text, approx_orig, len(phrase), EXACT_CONTEXT_CHARS),
                        })

    if exact_hits:
        return exact_hits[:max_results]

    # A weaker title match (below the "strong" bar above) is still
    # worth surfacing here if body scanning found nothing at all.
    if not fuzzy_hits and title_hits:
        out = []
        for h in title_hits:
            try:
                with open(h["path"], "r", encoding="utf-8", errors="ignore") as f:
                    text = f.read()
            except Exception:
                text = ""
            out.append({
                "collection": h["collection"], "filename": h["filename"], "page": None,
                "method": "title", "confidence": h["confidence"],
                "context": text[:EXACT_CONTEXT_CHARS] + (" [...]" if len(text) > EXACT_CONTEXT_CHARS else ""),
            })
        return out

    if fuzzy_hits:
        fuzzy_hits.sort(key=lambda h: h["confidence"], reverse=True)
        # De-duplicate near-identical windows from the same file
        seen = set()
        deduped = []
        for h in fuzzy_hits:
            key = (h["collection"], h["filename"], h["page"])
            if key in seen:
                continue
            seen.add(key)
            deduped.append(h)
        return deduped[:max_results]

    if use_ai_assist:
        report("No exact/fuzzy match -- asking the configured AI model to verify the closest candidates...")
        ai_hits = _ai_assisted_find(query, phrase, collection_filter)
        if ai_hits:
            return ai_hits[:max_results]

    return []


def _ai_assisted_find(query: str, phrase: str, collection_filter: str) -> List[Dict]:
    """
    Last-resort pass: hands the AI model the strongest existing
    keyword/semantic candidates (search.py already ranked these) and
    asks it to strictly confirm the exact wording -- never a
    paraphrase -- rather than guessing. If the configured AI says a
    candidate doesn't genuinely contain the quote, that candidate is
    dropped, not returned anyway.
    """
    try:
        from ai import chat_engine
        from core import search as doc_search
    except Exception:
        return []

    cfg = chat_engine.get_ai_config()
    if not cfg.get("api_key"):
        return []

    try:
        candidates = doc_search.search(query, collection_filter, rerank=True)[:AI_VERIFY_MAX_CANDIDATES]
    except Exception:
        candidates = []
    if not candidates:
        return []

    results = []
    for c in candidates:
        full_text = c.get("full_text", "")
        excerpt = full_text[:6000]
        prompt = (
            "You are strictly verifying whether an EXACT quote appears in a document "
            "excerpt. Small OCR typos are acceptable; a paraphrase or a merely similar "
            "passage is NOT a match -- in that case say found: false.\n\n"
            f"Quote to find:\n{phrase}\n\n"
            f"Document excerpt:\n{excerpt}\n\n"
            "Reply with ONLY valid JSON and nothing else, in exactly this shape:\n"
            '{"found": true or false, "exact_text": "the verbatim matching passage '
            'copied exactly from the excerpt, or empty string if not found", '
            '"confidence": a number from 0 to 100}'
        )
        messages = [
            {"role": "system", "content": "You verify exact quotes inside documents. Reply with JSON only, no commentary."},
            {"role": "user", "content": prompt},
        ]
        try:
            reply = chat_engine.call_ai(messages)
            parsed = _parse_json_loose(reply)
        except Exception:
            parsed = None
        if parsed and parsed.get("found") and parsed.get("exact_text", "").strip():
            results.append({
                "collection": c["collection"], "filename": c["filename"],
                "page": None, "method": "ai",
                "confidence": parsed.get("confidence", 70),
                "context": parsed["exact_text"].strip(),
            })

    results.sort(key=lambda r: r["confidence"], reverse=True)
    return results


def _parse_json_loose(text: str) -> Optional[dict]:
    text = (text or "").strip()
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        return None
    try:
        return json.loads(m.group())
    except Exception:
        return None


def format_context_blocks(hits: List[Dict]) -> str:
    """Formats find_quote() results into a context block the AI (or a
    direct-mode reply) can present to the user, with clear provenance
    and, crucially, an honest confidence level for non-exact hits."""
    if not hits:
        return ""
    lines = ["[PRECISE QUOTE SEARCH -- exhaustive, page-by-page scan of every document]"]
    for h in hits:
        loc = f"{h['filename']} ({h['collection']})"
        if h.get("page"):
            loc += f", page {h['page']}"
        method_label = {"exact": "EXACT match", "fuzzy": f"approximate match, {h['confidence']}% similarity",
                         "title": f"title match, {h['confidence']}% similarity",
                         "ai": f"AI-verified match, {h['confidence']}% confidence"}.get(h["method"], h["method"])
        lines.append(f"• {loc} -- {method_label}:\n{h['context']}")
    return "\n\n".join(lines)


def is_available() -> bool:
    return True  # exact + full-scan always works; fuzzy/AI passes are bonus accuracy layers
