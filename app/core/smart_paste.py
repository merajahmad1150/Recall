"""
smart_paste.py -- paste one HUGE mixed text; Recall cuts it into its real pieces, labels each piece
(Quran reference, Hadith reference, poetry / kalaam / qasida / naat / ghazal / nazm by <author>, health tip,
dua, quote, article ...) and, after you have looked at the preview, saves every piece under the right
collection with its author.

The words are NEVER changed. Pieces are cut out of your text by line numbers (copied exactly, character for
character); the program only decides where one piece ends and what to call it. Marker lines such as
"Poetry by Ahmed Faraz:" become the label / author and are not part of the piece. verify() proves that
nothing was lost or altered.

Two engines work together:
  * rules   -- instant, offline: markers, references, keywords, verse shape, signatures
  * Gemini  -- optional: small batches of pieces are shown to the model, which only returns a label, an author
               and a title (copied from the text). It never rewrites anything.
"""
import re
import json
import time
import logging
import hashlib
from typing import Dict, List, Optional, Tuple

from utils import paths
from core import textnorm

log = logging.getLogger("recall")

CATEGORIES = ["Quran References", "Hadith References", "Poetry", "Kalaam", "Qasida", "Naat", "Ghazal", "Nazm",
              "Health Tips", "Dua", "Quotes", "Articles", "Other"]
POETRY_LIKE = {"Poetry", "Kalaam", "Qasida", "Naat", "Ghazal", "Nazm"}

# ── patterns ─────────────────────────────────────────────────────────
_SEP = re.compile(r"^\s*([-=_*~#•.]{3,}|\*\s*\*\s*\*+)\s*$")
_KW = {
    "Quran References": r"quran|qur'?an|ayat|ayah|aayat|surah|surat|sura|قرآن|قران|آیت|آیات|سورۃ|سورة|سورہ",
    "Hadith References": r"hadith|hadees|hadis|ahadith|احادیث|حدیث",
    "Poetry": r"poetry|poem|shayari|shairi|sher|ashaar|شاعری|شعر|اشعار",
    "Kalaam": r"kalaam|kalam|کلام",
    "Qasida": r"qasida|qaseeda|qasidah|قصیدہ|قصیدة",
    "Naat": r"naat|nat sharif|naat sharif|نعت",
    "Ghazal": r"ghazal|غزل",
    "Nazm": r"nazm|نظم",
    "Health Tips": r"health tips?|health|tip|tips|remedy|nuskha|nuskhay|صحت|نسخہ|نسخے|علاج",
    "Dua": r"dua|duaa|du'?a|دعا",
    "Quotes": r"quote|quotes|saying|aqwal|اقوال|قول",
    "Articles": r"article|essay|blog|مضمون",
}
_KWRE = {k: re.compile(r"^(?:%s)$" % v, re.I) for k, v in _KW.items()}
_ALLKW = "|".join(v for v in _KW.values())
# "Poetry by Ahmed Faraz:"  /  "Hadith:"  /  "[Kalam - X]"  /  "## Health Tips"
_MARKER = re.compile(r"^\s*[#*\[\(<\-–—•]*\s*(?P<kw>%s)\s*(?:(?:by|of|from|-|–|—|:|،)\s*(?P<val>[^\n]{0,60}?))?\s*[\]\)>*#:\-–—]*\s*$" % _ALLKW, re.I)
_AUTHOR_LINE = re.compile(r"^\s*(?:author|poet|shayar|shaayar|written by|by|writer|kalam|kalaam|شاعر|کلام|مصنف|از)\s*[:\-–—]\s*(?P<a>.{2,60})$", re.I)
_SIGN = re.compile(r"^\s*[\-–—~]{1,3}\s*(?P<a>[^\n\d]{2,40}?)\s*$|^\s*\((?P<b>[^\n\d()]{2,40})\)\s*$")

_QURAN_REF = re.compile(r"\b\d{1,3}\s*[:：]\s*\d{1,3}(?:\s*[-–]\s*\d{1,3})?\b")
_TASHKEEL = re.compile("[\u064B-\u0652\u0670]")
_ARABIC = re.compile("[\u0600-\u06FF]")
_QURAN_WORDS = re.compile(r"quran|qur'?an|ayat|ayah|surah|surat|sura\b|قرآن|آیت|آیات|سورۃ|سورة|سورہ|﴿|﴾|۞|بسم الله|بسم اللہ", re.I)
_HADITH_WORDS = re.compile(r"bukhari|muslim|tirmidhi|tirmizi|abu dawud|abu daud|nasai|nasa'?i|ibn majah|mishkat|riyad|sahih|sunan|musnad|"
                           r"hadith|hadees|hadis|narrated|reported by|prophet.{0,30}said|messenger of allah|rasool ?ullah|"
                           r"رواہ|حدیث|راوی|قال رسول|رسول اللہ|صحیح|بخاری|مسلم|ترمذی|ابو داود", re.I)
_HEALTH_WORDS = re.compile(r"\b(health|healthy|remedy|remedies|vitamin|diet|cure|treatment|symptom|symptoms|doctor|honey|"
                           r"benefit|benefits|blood pressure|diabetes|immunity|stomach|digest|headache|sleep|drink|water|exercise|"
                           r"nuskha|sehat|ilaaj|ilaj|fayda|fayde)\b|صحت|علاج|نسخہ|فائدہ|فوائد|بیماری|دوا", re.I)
_DUA_WORDS = re.compile(r"^\s*(?:allahumma|ya allah|rabbi|rabbana|اللهم|اللھم|ربنا|رب\b|یا اللہ|اے اللہ)|\bdua\b|دعا", re.I)
_SENT_END = re.compile(r"[.!?؟۔]\s*$")


def _clean_val(v: Optional[str]) -> str:
    v = (v or "").strip(" \t:-–—*#[]()<>،")
    return v if 1 < len(v) <= 60 else ""


def _kw_category(word: str) -> Optional[str]:
    for cat, rx in _KWRE.items():
        if rx.match(word.strip()):
            return cat
    return None


def estimate_requests(text: str, use_ai: bool = True) -> int:
    return max(1, len(text) // 5500 + 1) if use_ai else 0


# ── 1. cut the text into blocks (exact line ranges) ──────────────────
def _blocks(lines: List[str]) -> List[Dict]:
    """Blocks of consecutive non-blank lines. Marker / author / separator lines are recorded separately and are
    not part of any block's text. Every block keeps its exact line range."""
    out: List[Dict] = []
    cur: Optional[List[int]] = None
    ctx_cat: Optional[str] = None            # category set by the latest marker line
    ctx_author: str = ""
    labels: List[int] = []
    pending_break = False

    def flush():
        nonlocal cur, pending_break
        if cur:
            out.append({"start": cur[0], "end": cur[-1], "cat_hint": ctx_cat, "author_hint": ctx_author,
                        "break_before": pending_break})
            pending_break = False
        cur = None

    for i, ln in enumerate(lines):
        s = ln.strip()
        if not s:
            flush()
            continue
        if _SEP.match(s):
            flush()
            labels.append(i)
            pending_break = True
            continue
        m = _MARKER.match(s) if len(s) <= 70 and not _QURAN_REF.search(s) else None
        if m:
            cat = _kw_category(m.group("kw"))
            val = _clean_val(m.group("val"))
            if cat:
                flush()
                labels.append(i)
                ctx_cat = cat
                ctx_author = val if (val and cat in POETRY_LIKE) else ("" if cat not in POETRY_LIKE else ctx_author if not val else val)
                pending_break = True
                continue
        a = _AUTHOR_LINE.match(s)
        if a and len(s.split()) <= 8:
            flush()
            labels.append(i)
            ctx_author = _clean_val(a.group("a"))
            pending_break = True
            continue
        if cur is None:
            cur = [i]
        else:
            cur.append(i)
    flush()
    for b in out:
        b["lines"] = lines[b["start"]:b["end"] + 1]
    return out, labels


# ── 2. classify one block ────────────────────────────────────────────
def _shape(lines: List[str]) -> Tuple[float, float, int]:
    ne = [l.strip() for l in lines if l.strip()]
    if not ne:
        return 0, 0, 0
    lens = sorted(len(x) for x in ne)
    med = lens[len(lens) // 2]
    return sum(lens) / len(lens), med, len(ne)


def _is_verse(lines: List[str]) -> float:
    avg, med, n = _shape(lines)
    if n < 2 or med == 0:
        return 0.0
    ne = [l.strip() for l in lines if l.strip()]
    mx = max(len(x) for x in ne)
    if avg > 70 or mx > 110:
        return 0.0
    close = sum(1 for x in ne if 0.5 * med <= len(x) <= 1.6 * med) / n
    ended = sum(1 for x in ne if _SENT_END.search(x)) / n
    score = 0.55 * close + 0.25 * (1 - ended) + (0.2 if n >= 4 else 0.1)
    if re.search(r"ؔ\s*$|\s{3,}\S|\t", "\n".join(ne)):
        score += 0.15                                           # takhallus mark or hemistich gap
    return min(1.0, score)


def classify(lines: List[str], cat_hint: Optional[str] = None) -> Tuple[str, float, str]:
    text = "\n".join(lines)
    n_text = len(text)
    scores: Dict[str, float] = {}
    why = []
    arabic = len(_ARABIC.findall(text))
    tash = len(_TASHKEEL.findall(text))
    q = 0.0
    if _QURAN_WORDS.search(text):
        q += 0.45
    if _QURAN_REF.search(text):
        q += 0.25
    if arabic and tash / max(1, arabic) > 0.18:
        q += 0.5
    scores["Quran References"] = min(1.0, q)
    h = 0.0
    hw = len(_HADITH_WORDS.findall(text))
    if hw:
        h += min(0.8, 0.35 + 0.15 * hw)
    scores["Hadith References"] = min(1.0, h)
    hl = len(_HEALTH_WORDS.findall(text))
    scores["Health Tips"] = min(1.0, 0.25 * hl) if hl >= 2 else 0.0
    if _DUA_WORDS.search(text) and n_text < 600:
        scores["Dua"] = 0.6
    v = _is_verse(lines)
    scores["Poetry"] = v * 0.9 if v >= 0.55 else 0.0
    ne = [l for l in lines if l.strip()]
    if 1 <= len(ne) <= 3 and re.search(r"^\s*[\"“”'«»].+[\"“”'»«]|\n\s*[\-–—~]\s*\S", text):
        scores["Quotes"] = 0.65
    if n_text > 500 and v < 0.55:
        scores["Articles"] = 0.5
    # structure beats keywords only when nothing is cited
    best = max(scores.items(), key=lambda kv: kv[1])
    cat, conf = best
    if cat_hint and cat_hint != "Poetry" or (cat_hint and conf < 0.8):
        if cat_hint in POETRY_LIKE and scores.get("Poetry", 0) >= 0.4:
            return cat_hint, max(0.9, scores["Poetry"]), "marker line + verse shape"
        if cat_hint not in POETRY_LIKE:
            return cat_hint, 0.92, "marker line"
        if cat_hint in POETRY_LIKE:
            return cat_hint, 0.7, "marker line"
    if conf < 0.35:
        return "Other", 0.3, "no clear signal"
    if cat == "Poetry":
        head = "\n".join(lines[:3]).lower()
        for sub in ("Naat", "Qasida", "Ghazal", "Nazm", "Kalaam"):
            if re.search(_KW[sub], head, re.I):
                return sub, conf, "verse shape + keyword in the first lines"
    return cat, conf, "rules"


def _find_author(lines: List[str], hint: str) -> str:
    if hint:
        return hint
    ne = [l for l in lines if l.strip()]
    if len(ne) >= 3:
        m = _SIGN.match(ne[-1].strip())
        if m:
            return _clean_val(m.group("a") or m.group("b"))
    for l in ne[:2] + ne[-2:]:
        a = _AUTHOR_LINE.match(l.strip())
        if a:
            return _clean_val(a.group("a"))
    return ""


def _title_of(lines: List[str]) -> str:
    ne = [l.strip() for l in lines if l.strip()]
    if not ne:
        return ""
    first = ne[0]
    if len(ne) >= 3:
        rest = sorted(len(x) for x in ne[1:])
        med = rest[len(rest) // 2]
        if len(first) <= 50 and len(first) < 0.65 * med and not _SENT_END.search(first):
            return first
    words = first.split()
    return " ".join(words[:8]) + ("…" if len(words) > 8 else "")


def _starts_new_poem(lines: List[str]) -> bool:
    ne = [l.strip() for l in lines if l.strip()]
    if len(ne) < 3:
        return bool(ne) and bool(re.match(r"^\s*(?:\d+|[IVXivx]+)[\.\)\-]\s*\S*", ne[0]))
    rest = sorted(len(x) for x in ne[1:])
    med = rest[len(rest) // 2]
    return len(ne[0]) <= 50 and len(ne[0]) < 0.65 * med and not _SENT_END.search(ne[0]) \
        or bool(re.match(r"^\s*(?:\d+|[IVXivx]+)[\.\)\-]\s*\S*", ne[0]))


# ── 3. the whole analysis ────────────────────────────────────────────
def analyze(text: str, use_ai: bool = True, merge_stanzas: bool = True, progress_cb=None) -> Dict:
    def say(msg):
        log.info(f"SMARTPASTE {msg}")
        if progress_cb:
            progress_cb(msg)

    t0 = time.time()
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    blocks, label_lines = _blocks(lines)
    say(f"{len(lines)} lines, {len(blocks)} block(s) found by blank lines and markers")
    items: List[Dict] = []
    for b in blocks:
        cat, conf, why = classify(b["lines"], b["cat_hint"])
        auth = _find_author(b["lines"], b["author_hint"] if cat in POETRY_LIKE else "")
        items.append({"start": b["start"], "end": b["end"], "category": cat, "confidence": round(conf, 2),
                      "author": auth if cat in POETRY_LIKE or cat == "Quotes" else "", "why": why,
                      "break_before": b["break_before"], "cat_hint": b["cat_hint"], "author_hint": b["author_hint"]})
    # stanzas of one poem (separated by a blank line) are put back together
    if merge_stanzas:
        merged: List[Dict] = []
        for it in items:
            prev = merged[-1] if merged else None
            if (prev and it["category"] in POETRY_LIKE and prev["category"] in POETRY_LIKE
                    and not it["break_before"] and it["author"] == prev["author"]
                    and not _starts_new_poem(lines[it["start"]:it["end"] + 1])
                    and it["start"] - prev["end"] <= 2 and prev["cat_hint"] == it["cat_hint"]):
                prev["end"] = it["end"]
                prev["confidence"] = max(prev["confidence"], it["confidence"])
                continue
            merged.append(dict(it))
        if len(merged) != len(items):
            say(f"{len(items) - len(merged)} stanza block(s) joined to the poem they belong to")
        items = merged
    # Gemini: label only
    ai_used = 0
    if use_ai:
        ai_used = _ai_refine(lines, items, say)
    out = []
    for n, it in enumerate(items, 1):
        seg = lines[it["start"]:it["end"] + 1]
        body = "\n".join(seg).strip("\n")
        title = it.get("title") or _title_of(seg)
        out.append({"id": n, "category": it["category"], "author": it["author"], "title": title,
                    "text": body, "confidence": it["confidence"], "why": it["why"],
                    "start_line": it["start"] + 1, "end_line": it["end"] + 1})
    res = {"items": out, "label_lines": [lines[i] for i in label_lines], "ai_requests": ai_used,
           "seconds": round(time.time() - t0, 1)}
    res["verify"] = verify(text, res)
    counts: Dict[str, int] = {}
    for o in out:
        counts[o["category"]] = counts.get(o["category"], 0) + 1
    say(f"done in {res['seconds']}s: {len(out)} piece(s) {counts}; AI requests: {ai_used}; "
        f"no text lost: {res['verify']['ok']}")
    return res


# ── Gemini labelling (never rewrites) ────────────────────────────────
_SYS = "You label pieces of text. You never rewrite, translate or shorten anything. Output only valid JSON."
_PROMPT = (
    "Below are numbered pieces cut out of a big pasted text (Urdu, Arabic, Hindi, English or Roman Urdu mixed). "
    "For EACH piece decide:\n"
    "  category: exactly one of " + json.dumps(CATEGORIES) + "\n"
    "  author: the poet / speaker / narrator if the text itself names him (a signature, takhallus, 'by X', a "
    "heading) else empty string. Never guess.\n"
    "  title: a title that is copied EXACTLY from the piece's own words, or an empty string.\n"
    "Pieces that are verses with no named author keep an empty author. Hadith or Quran references are those "
    "citing a book / surah / verse number or narrator.\n"
    'Answer ONLY a JSON list like [{"id":1,"category":"Hadith References","author":"","title":""}, ...] with one '
    "entry per piece.\n\nPIECES:\n"
)


def _ai_refine(lines: List[str], items: List[Dict], say) -> int:
    try:
        from ai import chat_engine
        from ai import gemini_pool
    except Exception:
        return 0
    todo = [i for i, it in enumerate(items)
            if it["confidence"] < 0.8 or (it["category"] in POETRY_LIKE and not it["author"]) or it["category"] == "Other"]
    if not todo:
        say("rules were confident about every piece; Gemini not needed")
        return 0
    batches, cur, size = [], [], 0
    for i in todo:
        seg = "\n".join(lines[items[i]["start"]:items[i]["end"] + 1])
        snippet = seg[:500] + (" …" if len(seg) > 500 else "")
        cur.append((i, snippet))
        size += len(snippet) + 20
        if size >= 5500 or len(cur) >= 25:
            batches.append(cur)
            cur, size = [], 0
    if cur:
        batches.append(cur)
    used = 0
    for bi, batch in enumerate(batches, 1):
        body = "\n\n".join(f"[{n}]\n{s}" for n, (_i, s) in enumerate(batch, 1))
        try:
            say(f"asking Gemini to label {len(batch)} piece(s) (batch {bi}/{len(batches)})")
            used += 1
            raw = chat_engine.call_gemini_text_task(_PROMPT + body, _SYS, raise_on_limit=True)
            if not raw or raw.startswith("\u26a0"):
                say("Gemini gave no answer for this batch; the rule-based labels stay")
                continue
            raw = re.sub(r"^```\w*\n|\n```$", "", raw.strip())
            data = json.loads(raw[raw.index("["):raw.rindex("]") + 1])
        except (gemini_pool.AllKeysLimited, gemini_pool.NoKeysConfigured, gemini_pool.GeminiOfflineError) as e:
            say(f"Gemini not available ({e}); the rule-based labels stay")
            break
        except Exception as e:
            say(f"Gemini answer could not be read ({type(e).__name__}); the rule-based labels stay")
            continue
        for d in data:
            try:
                n = int(d["id"])
                i, snippet = batch[n - 1]
            except Exception:
                continue
            it = items[i]
            cat = d.get("category")
            if cat in CATEGORIES and (it["confidence"] < 0.8 or it["category"] == "Other"):
                it["category"], it["confidence"], it["why"] = cat, 0.85, "Gemini"
            auth = (d.get("author") or "").strip()
            if auth and not it["author"] and it["category"] in POETRY_LIKE | {"Quotes"} and auth in "\n".join(
                    lines[it["start"]:it["end"] + 1]) + (it.get("author_hint") or ""):
                it["author"] = auth[:60]                       # only an author the text itself names
            tit = (d.get("title") or "").strip()
            if tit and tit in "\n".join(lines[it["start"]:it["end"] + 1]):
                it["title"] = tit[:80]
    return used


# ── proof that nothing changed ───────────────────────────────────────
def _nows(s: str) -> str:
    return re.sub(r"\s+", "", s)


def verify(original: str, result: Dict) -> Dict:
    """Every non-space character of the paste is either inside a piece (unchanged) or in a marker / separator line."""
    original = (original or "").replace("\r\n", "\n").replace("\r", "\n")
    olines = original.split("\n")
    problems = []
    covered = 0
    for it in result["items"]:
        seg = "\n".join(olines[it["start_line"] - 1:it["end_line"]]).strip("\n")
        if seg != it["text"]:
            problems.append(f"piece {it['id']} differs from the original")
        covered += len(_nows(it["text"]))
    covered += sum(len(_nows(l)) for l in result.get("label_lines", []))
    total = len(_nows(original))
    if covered != total:
        problems.append(f"{total - covered} character(s) are neither in a piece nor in a marker line")
    return {"ok": not problems, "problems": problems, "characters": total}


# ── saving ───────────────────────────────────────────────────────────
def collection_for(category: str, author: str) -> str:
    if category in POETRY_LIKE:
        return f"{category} - {author}" if author else f"{category} - Unknown Author"
    return {"Quran References": "Quran References", "Hadith References": "Hadith References",
            "Health Tips": "Health Tips", "Dua": "Dua", "Quotes": "Quotes", "Articles": "Articles"}.get(category, "Mixed Other")


def _file_base(title: str, text: str, n: int) -> str:
    t = title or " ".join(text.split()[:6]) or f"piece {n}"
    t = textnorm.to_roman(t) if textnorm.needs_roman(t) else t
    t = re.sub(r"[^A-Za-z0-9 _-]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()[:60]
    return t or f"piece {n}"


def commit(items: List[Dict], original_paste: str = "") -> Dict:
    """Saves the pieces (already reviewed by the user). Each goes through the ledger, so it is permanent."""
    from core import search as S
    from core import catalog
    from core import ledger
    saved, failed = [], []
    stamp = time.strftime("%Y%m%d_%H%M%S")
    if original_paste.strip():                       # the whole original paste is kept too, untouched
        ledger.record("_pastes", f"paste_{stamp}.txt", original_paste, source="smart-paste-original")
    for n, it in enumerate(items, 1):
        text = it.get("text", "")
        if not text.strip():
            continue
        col = (it.get("collection") or collection_for(it.get("category", "Other"), it.get("author", ""))).strip()
        base = _file_base(it.get("title", ""), text, n)
        existing = S.get_document(col, base + ".txt") if os.path.exists(os.path.join(paths.COLLECTIONS_DIR, col, base + ".txt")) else None
        name, k = base, 2
        while existing is not None and existing != text:      # same name, different text: never overwrite
            name = f"{base} {k}"
            k += 1
            p = os.path.join(paths.COLLECTIONS_DIR, col, name + ".txt")
            existing = S.get_document(col, name + ".txt") if os.path.exists(p) else None
        if existing == text:
            saved.append({"collection": col, "filename": name + ".txt", "note": "already saved"})
            continue
        ok = S.add_document(col, name, text, source="smart-paste", author=it.get("author", ""))
        if ok:
            saved.append({"collection": col, "filename": name + ".txt", "category": it.get("category"),
                          "author": it.get("author", "")})
        else:
            failed.append(name)
    log.info(f"SMARTPASTE saved {len(saved)} piece(s), {len(failed)} failed")
    return {"saved": saved, "failed": failed}


import os  # noqa: E402  (used in commit)
