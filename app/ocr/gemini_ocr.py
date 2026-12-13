"""
gemini_ocr.py -- accurate OCR through Gemini for PDFs, images and Word files,
built for handwritten (cursive) Urdu as well as printed text.

How it avoids Gemini "returning empty / failing" on big inputs
---------------------------------------------------------------
Nothing large is ever sent in one piece. A PDF is read ONE PAGE PER REQUEST
(each page is rendered, shrunk and compressed to a few hundred KB first), a very
tall image is cut into strips at blank rows, and long text (for the punctuation
pass) goes in pieces of ~2500 characters. Pages are joined back in order, so the
document stays whole. Each request has retries with waiting (rate limits,
overloaded servers, timeouts), an empty answer triggers up to two different
re-tries, and a progress file lets an interrupted job continue where it stopped.

Accuracy options
----------------
* mode "handwritten": prompt written for cursive Nastaliq handwriting, higher DPI.
* verify: every page is read a SECOND time with different wording; if the two
  readings differ noticeably Gemini looks at the image again and settles it.
* punctuation: a separate pass that only adds commas, full stops, question and
  exclamation marks and quotation marks. It is rejected for any piece where a
  word would have changed, so punctuation can never alter the text itself.

All Urdu/Arabic below is described in English or written as \\u escapes, so the
source stays free of right-to-left text.
"""

import os
import io
import re
import json
import time
import hashlib
import logging
import threading
import unicodedata
import zipfile
from typing import Callable, Dict, List, Optional, Tuple

from ai import chat_engine
from ai import gemini_pool
from ocr import ocr_sidecar
from core import search as search_engine
from ai.gemini_pool import AllKeysLimited, NoKeysConfigured

log = logging.getLogger("recall")

from utils import paths
WORK_DIR = paths.OCR_WORK_DIR
MAX_PAGES = 1500                     # safety ceiling, not a normal limit
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")

DEFAULT_OPTIONS = {
    "mode": "handwritten",           # handwritten | printed | auto
    "dpi": 0,                        # 0 = pick by mode (handwritten 250, others 200)
    "verify": True,                  # second reading + settle disagreements
    "punctuation": True,             # separate punctuation-only pass
    "use_native_text": True,         # SMART: a page with real, clean text is read directly (no Gemini)
    "polish_quotes": False,          # quote-image record (Original / Roman / English / Author)
    "min_interval": 1.0,             # seconds between requests (free-tier friendly)
}


class OcrCancelled(Exception):
    pass


# ── Prompts (English only) ──────────────────────────────────────────
_COMMON_RULES = (
    "Rules: copy the text exactly as written. Do NOT translate, transliterate, summarise, "
    "correct spelling or modernise anything. Keep every line break; keep each verse of a poem "
    "on its own line and keep stanza gaps. Keep Quranic text with its diacritical marks if they "
    "are present. Ignore ruled lines, margins, stains, ink bleed-through and page borders. "
    "If a word is truly unreadable write [illegible] in its place instead of guessing. "
    "Do not add page numbers, headings or comments that are not on the page. "
    "Output ONLY the transcription."
)

PROMPTS = {
    "handwritten": (
        "This is a scanned page that is probably HANDWRITTEN. The writing is most likely cursive "
        "Urdu in Nastaliq script, read right to left, and may also contain Arabic or Persian "
        "words, Quranic verses, English, Hindi or Roman Urdu. Read the page slowly: line by line, "
        "word by word, from the top right to the bottom left. Pay close attention to dots "
        "(nuqtay), small letters, joined letters and the difference between look-alike letters. "
        + _COMMON_RULES
    ),
    "printed": (
        "This is a scanned or photographed page of PRINTED text, possibly in Urdu (Nastaliq or "
        "Naskh), Arabic, Hindi or English, possibly mixed. Transcribe all of it in reading order. "
        + _COMMON_RULES
    ),
    "auto": (
        "This is a scanned or photographed page. It may be handwritten or printed, in Urdu, "
        "Arabic, Persian, Hindi or English, or a mix. Transcribe all of it in reading order. "
        + _COMMON_RULES
    ),
}

_ALT_PROMPT = (
    "You are checking a document image for its owner. Write out, character for character, every "
    "piece of writing on it (handwritten or printed; Urdu, Arabic, Hindi, English or mixed). "
    "Start from the top of the page. Keep line breaks. Never translate. Never explain. "
    "Use [illegible] for a word that cannot be read. Output only the text."
)

_RECONCILE_PROMPT = (
    "Below are two transcriptions (A and B) of the page image above. They disagree in places. "
    "Look at the image again, line by line, and write the single most accurate transcription of "
    "the page. Where A and B differ, decide by what is really written in the image. Do not "
    "translate or correct spelling. Keep line breaks. Output ONLY the final transcription.\n\n"
    "TRANSCRIPTION A:\n{a}\n\nTRANSCRIPTION B:\n{b}"
)

_PUNCT_SYSTEM = (
    "You add missing punctuation to a transcribed text. Insert ONLY punctuation: commas, "
    "full stops (for Urdu use the Urdu full stop U+06D4), question marks (Urdu U+061F), "
    "exclamation marks, quotation marks and the Arabic comma U+060C where the language "
    "normally uses them. You must NOT change, add, remove, reorder, merge or respell any word. "
    "Keep every line break exactly where it is. Poetry lines stay as separate lines; for poetry "
    "add punctuation only where it clearly belongs. Output ONLY the punctuated text."
)


# ── Small helpers ───────────────────────────────────────────────────
_pace_lock = threading.Lock()
_last_call = [0.0]


def _pace(min_interval: float) -> None:
    with _pace_lock:
        wait = _last_call[0] + min_interval - time.time()
        if wait > 0:
            time.sleep(wait)
        _last_call[0] = time.time()


def _cfg() -> Dict:
    if not gemini_pool.has_slots("ocr"):
        raise NoKeysConfigured("No Gemini key with a model is set up for OCR. Open Settings -> Gemini API keys, "
                               "add a key, press 'Load models', pick one and save.")
    return {}


def _opts(user: Optional[Dict]) -> Dict:
    o = dict(DEFAULT_OPTIONS)
    o.update({k: v for k, v in (user or {}).items() if k in DEFAULT_OPTIONS})
    if o["mode"] not in PROMPTS:
        o["mode"] = "auto"
    if not o["dpi"]:
        o["dpi"] = 250 if o["mode"] == "handwritten" else 200
    o["dpi"] = max(120, min(int(o["dpi"]), 400))
    o["min_interval"] = max(0.0, float(o["min_interval"]))
    return o


def _plain_words(text: str) -> List[str]:
    """Words only, with all punctuation (including Urdu/Arabic marks) removed."""
    out = []
    for group in text.split():
        w = "".join(c for c in group if not unicodedata.category(c).startswith("P")
                    and c not in "\u060c\u061b\u061f\u06d4\u066b\u066c")
        if w:
            out.append(w)
    return out


def _similarity(a: str, b: str) -> float:
    """0..100 how alike two transcriptions are (word level, order aware)."""
    wa, wb = _plain_words(a), _plain_words(b)
    if not wa and not wb:
        return 100.0
    if not wa or not wb:
        return 0.0
    try:
        from rapidfuzz import fuzz
        return float(fuzz.ratio(" ".join(wa), " ".join(wb)))
    except Exception:
        import difflib
        return 100.0 * difflib.SequenceMatcher(None, wa, wb).ratio()


_ARABIC_PUNCT = "\u060c\u061b\u061f\u06d4\u066b\u066c\u066a"


def _is_punct(c: str) -> bool:
    return unicodedata.category(c).startswith("P") or c in _ARABIC_PUNCT


def _norm_token(t: str) -> str:
    """A loose 'skeleton' of a word, used ONLY to decide whether two spellings are the same word.
    Ignores diacritics, joiners, tatweel, the Arabic/Urdu look-alike yeh and kaf, digit style, case."""
    out = []
    for c in unicodedata.normalize("NFKC", t):
        if unicodedata.category(c) in ("Mn", "Cf") or c == "\u0640":
            continue
        if c in "\u064a\u0649\u06cc\u06d2":
            c = "\u06cc"
        elif c in "\u0643\u06a9":
            c = "\u06a9"
        elif c.isdigit():
            c = str(unicodedata.digit(c, 0))
        out.append(c.casefold())
    return "".join(out)


def _split_edges(tok: str) -> Tuple[str, str, str]:
    i, j = 0, len(tok)
    while i < j and _is_punct(tok[i]):
        i += 1
    while j > i and _is_punct(tok[j - 1]):
        j -= 1
    return tok[:i], tok[i:j], tok[j:]


def _glue(tokens: List[str]) -> List[List[str]]:
    """Whitespace tokens -> [lead, core, trail]; a token that is only punctuation joins its neighbour."""
    out: List[List[str]] = []
    pending_lead = ""
    for t in tokens:
        lead, core, trail = _split_edges(t)
        if not core:                                   # pure punctuation
            if out:
                out[-1][2] += t
            else:
                pending_lead += t
            continue
        out.append([pending_lead + lead, core, trail])
        pending_lead = ""
    return out


def _rebuild_with_punct(orig: str, gem: str) -> Tuple[Optional[str], str]:
    """
    Takes ONLY the punctuation marks from Gemini's answer and puts them on the ORIGINAL words.
    Returns (text, "") or (None, reason). Because every word in the result is copied from the
    original, Gemini can never change a word, even if it "corrected" a spelling.
    """
    o_lines = orig.split("\n")
    o_tok = []                                         # (line index, token)
    for li, line in enumerate(o_lines):
        for t in line.split():
            o_tok.append((li, t))
    og = []                                            # [line, lead, core, trail]
    for li, t in o_tok:
        lead, core, trail = _split_edges(t)
        if not core:
            if og:
                og[-1][3] += t
            else:
                og.append([li, t, "", ""])
            continue
        og.append([li, lead, core, trail])
    og = [x for x in og if x[2]] or og
    gg = _glue(gem.split())
    if len(og) != len(gg):
        return None, f"word count differs ({len(og)} original vs {len(gg)} returned)"
    for i, (o, g) in enumerate(zip(og, gg)):
        if _norm_token(o[2]) != _norm_token(g[1]):
            return None, f"word {i + 1} differs: '{o[2][:20]}' vs '{g[1][:20]}'"
    lines_out: List[List[str]] = [[] for _ in o_lines]
    for o, g in zip(og, gg):
        lead = g[0] or o[1]
        trail = g[2] or o[3]
        lines_out[o[0]].append(lead + o[2] + trail)
    return "\n".join(" ".join(parts) for parts in lines_out), ""


def _prep_image(raw: bytes, max_side: int = 2600, quality: int = 90,
                max_bytes: int = 3_500_000) -> Tuple[bytes, str]:
    """Shrinks + compresses so one request stays small (a few hundred KB, 3.5 MB at most)."""
    from PIL import Image
    img = Image.open(io.BytesIO(raw))
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    side = max(img.size)
    if side > max_side:
        k = max_side / side
        img = img.resize((max(1, int(img.width * k)), max(1, int(img.height * k))), Image.LANCZOS)
    q = quality
    while True:
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=q, optimize=True)
        data = buf.getvalue()
        if len(data) <= max_bytes or (q <= 55 and max(img.size) <= 900):
            return data, "image/jpeg"
        if q > 60:
            q -= 10
        else:
            img = img.resize((int(img.width * 0.85), int(img.height * 0.85)), Image.LANCZOS)


def _is_blank(raw: bytes) -> bool:
    """
    True only for a page that is really empty. Deliberately strict: sending a blank page to Gemini
    costs a little quota, but wrongly calling a page with a few thin lines of handwriting "blank"
    would silently lose text. So: look at the real pixels (no blurring) and count dark ones.
    """
    try:
        from PIL import Image, ImageStat
        g = Image.open(io.BytesIO(raw)).convert("L")
        if max(g.size) > 1600:
            k = 1600 / max(g.size)
            g = g.resize((max(1, int(g.width * k)), max(1, int(g.height * k))), Image.NEAREST)
        hist = g.histogram()
        dark = sum(hist[:170])                                  # clearly inked pixels
        frac = dark / float(g.width * g.height)
        return frac < 0.00002 and ImageStat.Stat(g).mean[0] > 235
    except Exception:
        return False


def _split_tall_image(raw: bytes) -> List[bytes]:
    """A very tall image (long screenshot / scroll) is cut into pieces at its emptiest rows."""
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(raw))
        w, h = img.size
        if h <= w * 2.4:
            return [raw]
        piece = int(w * 1.6)
        rows = img.convert("L").resize((1, h), Image.BOX)       # average brightness per row
        brightness = [rows.getpixel((0, y)) for y in range(h)]
        cuts, y = [0], 0
        while h - y > piece * 1.25:
            lo, hi = y + int(piece * 0.8), y + int(piece * 1.2)
            cut = max(range(lo, min(hi, h - 1)), key=lambda r: brightness[r])
            cuts.append(cut)
            y = cut
        cuts.append(h)
        out = []
        for a, b in zip(cuts, cuts[1:]):
            buf = io.BytesIO()
            img.crop((0, a, w, b)).convert("RGB").save(buf, "PNG")
            out.append(buf.getvalue())
        return out
    except Exception as e:
        log.warning(f"Gemini OCR: could not split tall image ({e}); sending it whole.")
        return [raw]


def _split_n(raw: bytes, n: int) -> List[bytes]:
    """Cut an image into n horizontal bands, each cut at the emptiest row near the ideal spot."""
    from PIL import Image
    img = Image.open(io.BytesIO(raw))
    w, h = img.size
    rows = img.convert("L").resize((1, h), Image.BOX)
    bright = [rows.getpixel((0, y)) for y in range(h)]
    cuts = [0]
    for k in range(1, n):
        ideal = int(h * k / n)
        lo, hi = max(cuts[-1] + 10, ideal - int(h * 0.08)), min(h - 10, ideal + int(h * 0.08))
        cuts.append(max(range(lo, max(lo + 1, hi)), key=lambda r: bright[r]) if hi > lo else ideal)
    cuts.append(h)
    out = []
    for a, b in zip(cuts, cuts[1:]):
        buf = io.BytesIO()
        img.crop((0, a, w, b)).convert("RGB").save(buf, "PNG")
        out.append(buf.getvalue())
    return out


# ── Reading one image (one page / one strip) ────────────────────────
def read_image(raw: bytes, opts: Dict, label: str, stats: Dict,
               cancel: Optional[threading.Event] = None) -> Dict:
    """
    Reads one page/strip. Returns {"text", "verified": agree|reconciled|single|failed, "similarity"}.
    Empty or cut-off answers are handled in steps: other wording, then the page is read in 2 or 3
    horizontal bands (Google refuses to "recite" long passages it recognises, and an over-long
    answer is cut off; shorter pieces avoid both).
    """
    _cfg()

    def call(img_bytes: bytes, mime: str, prompt: str, temp: float, why: str):
        if cancel is not None and cancel.is_set():
            raise OcrCancelled()
        _pace(opts["min_interval"])
        stats["api_calls"] += 1
        t0 = time.time()
        try:
            text, finish, _block = chat_engine.call_gemini_vision_ocr(
                img_bytes, mime, prompt=prompt, temperature=temp, cancel=cancel, with_meta=True)
        except gemini_pool.GeminiCancelled:
            raise OcrCancelled()
        log.debug(f"Gemini OCR {label} [{why}]: {len(text)} chars, finish={finish}, {time.time() - t0:.1f}s")
        return text, finish

    img_main, mime = _prep_image(raw)
    primary = PROMPTS[opts["mode"]]

    text, finish = "", None
    for why, prompt, temp in (("primary", primary, 0.0), ("different wording", _ALT_PROMPT, 0.3)):
        try:
            text, finish = call(img_main, mime, prompt, temp, why)
        except (OcrCancelled, AllKeysLimited, NoKeysConfigured):
            raise
        except Exception as e:
            log.warning(f"Gemini OCR {label} [{why}] failed: {e}")
            text, finish = "", "ERROR"
        if text.strip() and finish in (None, "STOP"):
            break
        log.info(f"Gemini OCR {label}: [{why}] gave {'a cut-off' if text.strip() else 'no'} answer "
                 f"(finish={finish}) -- trying another way")

    complete = bool(text.strip()) and finish in (None, "STOP")
    if not complete and finish != "ERROR":
        best = text
        for n in (2, 3):
            try:
                pieces = _split_n(raw, n)
                parts, empty = [], 0
                for k, pc in enumerate(pieces, 1):
                    pb, pm = _prep_image(pc)
                    t, f = call(pb, pm, primary, 0.4, f"band {k}/{n}")
                    if not t.strip():
                        t, f = call(pb, pm, _ALT_PROMPT, 0.8, f"band {k}/{n} again")
                    if t.strip():
                        parts.append(t.strip())
                    else:
                        empty += 1
            except (OcrCancelled, AllKeysLimited, NoKeysConfigured):
                raise
            except Exception as e:
                log.warning(f"Gemini OCR {label}: reading in {n} bands failed: {e}")
                continue
            joined = "\n".join(parts)
            if len(joined) > len(best):
                best = joined
            if not empty:
                stats["split_reads"] = stats.get("split_reads", 0) + 1
                log.info(f"Gemini OCR {label}: read in {n} bands -- {len(joined)} chars")
                text = joined
                complete = True
                break
        if not complete:
            text = best
    if not text.strip():
        return {"text": "", "verified": "failed", "similarity": None}

    if not opts["verify"] or not complete:
        return {"text": text, "verified": "single", "similarity": None}

    try:
        second, _f2 = call(img_main, mime, _ALT_PROMPT, 0.2, "verify read")
    except (OcrCancelled, AllKeysLimited, NoKeysConfigured):
        raise
    except Exception as e:
        log.warning(f"Gemini OCR {label}: verify read failed ({e}); keeping the first reading.")
        return {"text": text, "verified": "single", "similarity": None}
    if not second.strip():
        return {"text": text, "verified": "single", "similarity": None}

    sim = _similarity(text, second)
    if sim >= 93.0:
        stats["verify_agree"] += 1
        return {"text": text, "verified": "agree", "similarity": sim}
    try:
        settled, _f3 = call(img_main, mime, _RECONCILE_PROMPT.format(a=text, b=second), 0.0, "settle disagreement")
    except (OcrCancelled, AllKeysLimited, NoKeysConfigured):
        raise
    except Exception as e:
        log.warning(f"Gemini OCR {label}: settling step failed ({e}); keeping the first reading.")
        settled = ""
    stats["verify_reconciled"] += 1
    log.info(f"Gemini OCR {label}: two readings differed (similarity {sim:.0f}%) -- settled by a third look")
    return {"text": settled.strip() or text, "verified": "reconciled", "similarity": sim}


def _tesseract(raw: bytes) -> str:
    if not search_engine._ocr_available():
        return ""
    try:
        import pytesseract
        from PIL import Image
        img = Image.open(io.BytesIO(raw))
        try:
            return pytesseract.image_to_string(img, lang="urd+eng")
        except Exception:
            return pytesseract.image_to_string(img)
    except Exception:
        return ""


# ── Punctuation pass ────────────────────────────────────────────────
def add_punctuation(text: str, progress: Callable[[str], None], opts: Dict,
                    cancel: Optional[threading.Event] = None) -> Tuple[str, Dict]:
    """
    Adds only punctuation. Gemini's answer is used as a SOURCE OF PUNCTUATION MARKS ONLY: they are
    placed on the original words (_rebuild_with_punct), so no word can change. A piece whose words
    do not line up with the original is left as it was, and the reason is logged.
    """
    info = {"pieces": 0, "accepted": 0, "rejected": 0, "empty": 0}
    if not text.strip():
        return text, info
    paras = text.split("\n\n")
    pieces, cur = [], ""
    for p in paras:
        if cur and len(cur) + len(p) > 2500:
            pieces.append(cur)
            cur = p
        else:
            cur = (cur + "\n\n" + p) if cur else p
    if cur:
        pieces.append(cur)
    final = []
    for pc in pieces:                                   # one very long paragraph: split at line breaks
        if len(pc) <= 3500:
            final.append(pc)
            continue
        buf = ""
        for line in pc.split("\n"):
            if buf and len(buf) + len(line) > 2500:
                final.append(buf)
                buf = line
            else:
                buf = (buf + "\n" + line) if buf else line
        if buf:
            final.append(buf)

    out = []
    for i, piece in enumerate(final, 1):
        if cancel is not None and cancel.is_set():
            raise OcrCancelled()
        info["pieces"] += 1
        _pace(opts["min_interval"])
        try:
            res = chat_engine.call_gemini_text_task(piece, _PUNCT_SYSTEM, raise_on_limit=True, cancel=cancel)
        except gemini_pool.GeminiCancelled:
            raise OcrCancelled()
        except (AllKeysLimited, NoKeysConfigured):
            raise
        except Exception as e:
            res = ""
            log.warning(f"Gemini punctuation part {i}: request failed ({type(e).__name__}: {e})")
        if not res or res.startswith("\u26a0\ufe0f"):
            info["empty"] += 1
            out.append(piece)
            log.info(f"Gemini punctuation part {i}/{len(final)}: no usable answer -- original kept")
            continue
        new, why = _rebuild_with_punct(piece, res)
        if new is None:
            info["rejected"] += 1
            out.append(piece)
            log.info(f"Gemini punctuation part {i}/{len(final)}: not applied ({why}) -- original kept")
        else:
            info["accepted"] += 1
            out.append(new)
    return "\n\n".join(out), info


# ── Smart mode: real text needs no OCR ──────────────────────────────
def _native_ok(text: str, page=None) -> bool:
    """
    True when a PDF page already holds real, readable, copyable text, so it can be read directly
    with no picture-taking and no Gemini. A page is NOT trusted when it is a full-page scan (an
    image covering the page, possibly with a poor hidden text layer from some other program), when
    the text is garbled (private-use symbols, '(cid:' codes, replacement characters from old
    Urdu fonts) or when there is hardly any text.
    """
    t = (text or "").strip()
    if len(t) < 60 or "(cid:" in t:
        return False
    compact = [c for c in t if not c.isspace()]
    if not compact:
        return False
    bad = sum(1 for c in compact if unicodedata.category(c) in ("Co", "Cs", "Cn", "Cc") or c == "\ufffd")
    if bad / len(compact) > 0.03:
        return False
    letters = sum(1 for c in compact if unicodedata.category(c).startswith("L"))
    if letters / len(compact) < 0.55:
        return False
    try:
        if search_engine._looks_low_quality(t):
            return False
    except Exception:
        pass
    if page is not None:
        try:
            area = float(page.rect.width * page.rect.height) or 1.0
            for info in page.get_image_info():
                bb = info.get("bbox")
                if bb and ((bb[2] - bb[0]) * (bb[3] - bb[1])) / area >= 0.85:
                    return False                      # a full-page picture: treat as a scan
        except Exception:
            pass
    return True


_text_state_cache: Dict[str, tuple] = {}


def pdf_text_state(path: str) -> str:
    """'text' = the PDF has real selectable text (no OCR needed), 'scan' = scanned/handwritten
    (OCR useful), '' = could not tell. Looks at up to 6 pages spread through the file; cached."""
    try:
        st = os.stat(path)
        key = (st.st_mtime, st.st_size)
        c = _text_state_cache.get(path)
        if c and c[0] == key:
            return c[1]
        import fitz
        with fitz.open(path) as doc:
            n = len(doc)
            if not n:
                return ""
            picks = sorted({int(i * (n - 1) / 5) for i in range(6)}) if n > 6 else list(range(n))
            ok = sum(1 for i in picks if _native_ok(doc[i].get_text(), doc[i]))
        state = "text" if ok / len(picks) >= 0.8 else "scan"
        _text_state_cache[path] = (key, state)
        return state
    except Exception:
        return ""


# ── Checkpoint (resume after a stop / crash / limit) ────────────────
# One small file per PDF (named by the content fingerprint), updated after EVERY page. Running the
# same PDF again, from any page of Recall, continues where it stopped.
def _ckpt_path(sha: str, opts: Optional[Dict] = None) -> str:
    return os.path.join(WORK_DIR, sha[:24] + ".json")


def _ckpt_read(path: str) -> Dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _ckpt_load(path: str, total: int) -> Dict[int, str]:
    d = _ckpt_read(path)
    if d.get("total") == total:
        return {int(k): v for k, v in d.get("pages", {}).items()}
    return {}


def _ckpt_save(path: str, total: int, pages: Dict[int, str], meta: Optional[Dict] = None) -> None:
    os.makedirs(WORK_DIR, exist_ok=True)
    d = {"total": total, "pages": pages, "updated": time.strftime("%Y-%m-%d %H:%M:%S")}
    d.update(meta or {})
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    os.replace(tmp, path)


def clear_checkpoint(sha: str, opts: Optional[Dict] = None) -> None:
    try:
        os.remove(_ckpt_path(sha))
    except Exception:
        pass


def partial_pages(sha: str) -> Tuple[List[str], int]:
    """(page texts read so far in order, total pages) from the checkpoint; ([], 0) if none."""
    d = _ckpt_read(_ckpt_path(sha))
    total = int(d.get("total") or 0)
    pages = [""] * total
    for k, v in (d.get("pages") or {}).items():
        if int(k) < total:
            pages[int(k)] = v
    return pages, total


def checkpoints_by_path() -> Dict[str, Dict]:
    """abs PDF path -> {"done": pages read, "total": pages} for every unfinished PDF."""
    out: Dict[str, Dict] = {}
    try:
        names = os.listdir(WORK_DIR)
    except Exception:
        return out
    for fn in names:
        if not fn.endswith(".json"):
            continue
        d = _ckpt_read(os.path.join(WORK_DIR, fn))
        if d.get("path") and d.get("total"):
            out[os.path.abspath(paths.translate_legacy(d["path"]))] = {"done": len(d.get("pages") or {}), "total": d["total"],
                                               "updated": d.get("updated", "")}
    return out


def _new_stats() -> Dict:
    return {"api_calls": 0, "pages_total": 0, "pages_gemini": 0, "pages_native": 0,
            "pages_blank": 0, "pages_tesseract": 0, "pages_failed": [], "pages_resumed": 0,
            "verify_agree": 0, "verify_reconciled": 0, "punctuation": None, "seconds": 0.0}


# ── PDF ─────────────────────────────────────────────────────────────
def ocr_pdf(path: str, options: Optional[Dict] = None,
            progress: Optional[Callable[[str], None]] = None,
            cancel: Optional[threading.Event] = None, sha: str = "",
            resume: bool = True) -> Dict:
    """Page by page. Returns {"pages": [...], "text", "stats", "complete", "error"}."""
    opts = _opts(options)
    say = progress or (lambda m: None)
    stats = _new_stats()
    t_start = time.time()
    try:
        import fitz
    except Exception:
        return {"pages": [], "text": "", "stats": stats, "complete": False,
                "error": "PyMuPDF (fitz) is not installed, so PDF pages cannot be rendered."}
    try:
        doc = fitz.open(path)
    except Exception as e:
        return {"pages": [], "text": "", "stats": stats, "complete": False,
                "error": f"Could not open this PDF (damaged, encrypted or not a PDF): {e}"}
    if getattr(doc, "needs_pass", False):
        doc.close()
        return {"pages": [], "text": "", "stats": stats, "complete": False,
                "error": "This PDF is password-protected."}

    total = min(len(doc), MAX_PAGES)
    stats["pages_total"] = total
    if len(doc) > MAX_PAGES:
        say(f"This PDF has {len(doc)} pages; only the first {MAX_PAGES} will be read.")
    if not sha:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(block)
        sha = h.hexdigest()
    ckpt = _ckpt_path(sha)
    ck_meta = {"path": os.path.abspath(path), "name": os.path.basename(path)}
    done = _ckpt_load(ckpt, total) if resume else {}
    if done:
        stats["pages_resumed"] = len(done)
        say(f"Continuing an interrupted run: {len(done)} of {total} pages were already read.")
    say(f"Reading {total} page(s) one at a time ({opts['mode']} mode, {opts['dpi']} DPI, "
        f"{'double-check ON' if opts['verify'] else 'double-check off'}).")

    pages: List[str] = [""] * total
    native_pages: Dict[int, str] = {}
    if opts["use_native_text"]:
        for i in range(total):
            if i in done:
                continue
            try:
                txt = (doc[i].get_text() or "").strip()
                if _native_ok(txt, doc[i]):
                    native_pages[i] = txt
            except Exception:
                pass
        need = total - len(native_pages) - len(done)
        say(f"Text check: {len(native_pages)} of {total} pages already have real text and are read directly "
            f"(no Gemini); {max(need, 0)} page(s) are scans/handwriting and need Gemini.")
    try:
        for i in range(total):
            if cancel is not None and cancel.is_set():
                raise OcrCancelled()
            if i in done:
                pages[i] = done[i]
                continue
            t0 = time.time()
            label = f"{os.path.basename(path)} p{i + 1}/{total}"
            page = doc[i]
            if i in native_pages:
                pages[i] = native_pages[i]
                stats["pages_native"] += 1
                done[i] = native_pages[i]
                if stats["pages_native"] % 25 == 0:
                    _ckpt_save(ckpt, total, done, ck_meta)
                continue
            try:
                raw = page.get_pixmap(dpi=opts["dpi"]).tobytes("png")
            except Exception as e:
                stats["pages_failed"].append(i + 1)
                log.error(f"Gemini OCR {label}: could not render page: {e}", exc_info=True)
                say(f"Page {i + 1}/{total}: could not be drawn ({e}) -- skipped.")
                continue
            if _is_blank(raw):
                stats["pages_blank"] += 1
                done[i] = ""
                _ckpt_save(ckpt, total, done, ck_meta)
                say(f"Page {i + 1}/{total}: blank page, nothing to read.")
                continue
            res = read_image(raw, opts, label, stats, cancel)
            text = res["text"]
            method = "gemini"
            if not text.strip():
                text = _tesseract(raw)
                method = "tesseract" if text.strip() else "none"
            if method == "gemini":
                stats["pages_gemini"] += 1
            elif method == "tesseract":
                stats["pages_tesseract"] += 1
            else:
                stats["pages_failed"].append(i + 1)
            pages[i] = text.strip()
            done[i] = pages[i]
            _ckpt_save(ckpt, total, done, ck_meta)
            extra = ""
            if res["verified"] == "agree":
                extra = f", double-check agreed ({res['similarity']:.0f}%)"
            elif res["verified"] == "reconciled":
                extra = f", readings differed ({res['similarity']:.0f}%) so it was settled"
            say(f"Page {i + 1}/{total}: {len(pages[i])} chars via {method}{extra} ({time.time() - t0:.1f}s).")
    finally:
        doc.close()

    for idx, txt in done.items():
        if idx < total and not pages[idx]:
            pages[idx] = txt

    if opts["punctuation"] and any(p.strip() for p in pages):
        # Punctuate each page on its own so page boundaries (needed for 'which page' search) survive.
        todo = [i for i, p in enumerate(pages) if p.strip() and i not in native_pages]
        say(f"Adding missing punctuation to {len(todo)} page(s) (words are never changed)...")
        punct_total = {"pieces": 0, "accepted": 0, "rejected": 0, "empty": 0}
        for n, i in enumerate(todo, 1):
            newp, info = add_punctuation(pages[i], lambda m: None, opts, cancel)
            pages[i] = newp
            for k in punct_total:
                punct_total[k] += info.get(k, 0)
            if n % 20 == 0:
                say(f"Punctuation: {n}/{len(todo)} pages done.")
        stats["punctuation"] = punct_total

    stats["seconds"] = round(time.time() - t_start, 1)
    complete = not stats["pages_failed"]
    if complete:
        try:
            os.remove(ckpt)
        except Exception:
            pass
    text = "\n\n".join(p for p in pages if p.strip())
    return {"pages": pages, "text": text, "stats": stats, "complete": complete,
            "gemini": stats["pages_gemini"] > 0 and complete, "error": None}


# ── Single image ────────────────────────────────────────────────────
def ocr_image(path: str, options: Optional[Dict] = None,
              progress: Optional[Callable[[str], None]] = None,
              cancel: Optional[threading.Event] = None) -> Dict:
    opts = _opts(options)
    say = progress or (lambda m: None)
    stats = _new_stats()
    t_start = time.time()
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except Exception as e:
        return {"text": "", "stats": stats, "complete": False, "gemini": False, "error": str(e)}
    strips = _split_tall_image(raw)
    stats["pages_total"] = len(strips)
    if len(strips) > 1:
        say(f"Tall image: reading it as {len(strips)} pieces cut at blank rows.")
    parts = []
    for n, piece in enumerate(strips, 1):
        if _is_blank(piece):
            stats["pages_blank"] += 1
            continue
        label = f"{os.path.basename(path)} piece {n}/{len(strips)}"
        res = read_image(piece, opts, label, stats, cancel)
        text, method = res["text"], "gemini"
        if not text.strip():
            text = _tesseract(piece)
            method = "tesseract" if text.strip() else "none"
        if method == "gemini":
            stats["pages_gemini"] += 1
        elif method == "tesseract":
            stats["pages_tesseract"] += 1
        else:
            stats["pages_failed"].append(n)
        parts.append(text.strip())
        say(f"Image piece {n}/{len(strips)}: {len(text.strip())} chars via {method}.")
    text = "\n".join(p for p in parts if p)
    if opts["punctuation"] and text.strip():
        text, info = add_punctuation(text, say, opts, cancel)
        stats["punctuation"] = info
    if opts["polish_quotes"] and text.strip():
        from ocr import smart_ocr
        say("Structuring as a quote record (original / roman / English / author)...")
        text = smart_ocr.polish_ocr_text(text, progress_cb=say)
    stats["seconds"] = round(time.time() - t_start, 1)
    complete = not stats["pages_failed"]
    return {"text": text, "stats": stats, "complete": complete,
            "gemini": stats["pages_gemini"] > 0 and complete, "error": None}


# ── Word documents / plain text ─────────────────────────────────────
_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _docx_text_and_images(path: str) -> Tuple[str, List[Tuple[str, bytes]]]:
    import xml.etree.ElementTree as ET
    with zipfile.ZipFile(path) as z:
        root = ET.fromstring(z.read("word/document.xml"))
        paras = []
        for p in root.iter(_W_NS + "p"):
            buf = []
            for node in p.iter():
                if node.tag == _W_NS + "t" and node.text:
                    buf.append(node.text)
                elif node.tag == _W_NS + "tab":
                    buf.append("\t")
                elif node.tag == _W_NS + "br":
                    buf.append("\n")
            paras.append("".join(buf))
        images = []
        for name in sorted(z.namelist()):
            if name.startswith("word/media/") and name.lower().endswith(IMAGE_EXTS):
                data = z.read(name)
                if len(data) > 5000:
                    images.append((os.path.basename(name), data))
    return "\n".join(paras).strip(), images


def ocr_document(path: str, options: Optional[Dict] = None,
                 progress: Optional[Callable[[str], None]] = None,
                 cancel: Optional[threading.Event] = None) -> Dict:
    """.docx = its own text + the text inside its pictures; .txt/.md = read as is."""
    opts = _opts(options)
    say = progress or (lambda m: None)
    stats = _new_stats()
    t_start = time.time()
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext == ".docx":
            body, images = _docx_text_and_images(path)
        else:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                body, images = f.read(), []
    except Exception as e:
        return {"text": "", "stats": stats, "complete": False, "gemini": False,
                "error": f"Could not read this document: {e}"}
    parts = [body] if body.strip() else []
    stats["pages_total"] = len(images)
    for n, (name, data) in enumerate(images, 1):
        say(f"Picture {n}/{len(images)} inside the document ({name})...")
        res = read_image(data, opts, f"{os.path.basename(path)} picture {n}", stats, cancel)
        if res["text"].strip():
            stats["pages_gemini"] += 1
            parts.append(f"[Text read from picture {n}]\n{res['text'].strip()}")
        else:
            stats["pages_blank"] += 1
    text = "\n\n".join(parts)
    if opts["punctuation"] and text.strip() and ext in (".docx", ".txt", ".md"):
        text, info = add_punctuation(text, say, opts, cancel)
        stats["punctuation"] = info
    stats["seconds"] = round(time.time() - t_start, 1)
    return {"text": text, "stats": stats, "complete": True,
            "gemini": stats["pages_gemini"] > 0, "error": None}


def kind_of(filename: str) -> str:
    ext = os.path.splitext(filename)[1].lower()
    if ext == ".pdf":
        return "pdf"
    if ext in IMAGE_EXTS:
        return "image"
    if ext in (".docx", ".txt", ".md"):
        return "doc"
    return "unsupported"
