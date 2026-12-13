"""
smart_ocr.py -- high-accuracy OCR for scanned/image-based PDFs, and
the translation/transliteration helpers that share the same dedicated
Gemini key.

Why a separate pipeline from search.py's built-in OCR fallback:
search.py's OCR (Tesseract only) is a background "make search work at
all" fallback, tuned to be fast enough to run automatically during
normal ingestion. This module is for when the user explicitly asks to
"OCR this PDF" and means it -- accuracy first, slow is fine. It tries
Gemini's vision model PAGE BY PAGE first (noticeably better than
Tesseract on stylized Urdu/Arabic calligraphy, decorative fonts, and
pages that mix an image with printed text), and only falls back to
Tesseract per-page when Gemini isn't configured or fails on that page.
"""

import os
import io
from typing import Optional, Callable, Dict

from ai import chat_engine
from core import search as search_engine

MAX_OCR_PAGES = 400  # safety ceiling, not a normal-use limit


def _render_page_image(path: str, page_index: int):
    """Returns (png_bytes, mime_type) for one PDF page, or None on failure."""
    try:
        import fitz
        doc = fitz.open(path)
        page = doc[page_index]
        pix = page.get_pixmap(dpi=200)  # 200dpi: sharp enough for small script, not excessive
        png_bytes = pix.tobytes("png")
        doc.close()
        return png_bytes, "image/png"
    except Exception:
        return None


def _page_count(path: str) -> int:
    try:
        import fitz
        doc = fitz.open(path)
        n = len(doc)
        doc.close()
        return n
    except Exception:
        return 0


def ocr_pdf_smart(path: str, progress_cb: Optional[Callable[[str], None]] = None) -> Dict:
    """
    Runs the full accuracy-first OCR pass on every page of `path`.

    Returns:
        {
          "text": str,               -- the final, best-available text
          "pages": int,               -- pages processed
          "methods": {"gemini": n, "tesseract": n, "native": n},
          "used_ai": bool,            -- whether Gemini vision contributed at least one page
          "error": str | None,
        }
    """
    def report(msg):
        if progress_cb:
            progress_cb(msg)

    if not os.path.exists(path):
        return {"text": "", "pages": 0, "methods": {}, "used_ai": False, "error": "File not found."}

    methods = {"gemini": 0, "tesseract": 0, "native": 0}
    page_count = min(_page_count(path), MAX_OCR_PAGES)
    if page_count == 0:
        return {"text": "", "pages": 0, "methods": methods, "used_ai": False,
                 "error": "Could not open this PDF (corrupt, encrypted, or not a PDF)."}

    gemini_cfg = chat_engine.get_gemini_ocr_config()
    can_gemini = bool(gemini_cfg.get("api_key") and gemini_cfg.get("model"))
    if not can_gemini:
        report("No Gemini OCR key configured -- using Tesseract only (still accurate for "
               "clean scans, less reliable on decorative/stylized script).")

    # A normal-extraction baseline (search.py's own multi-strategy path,
    # including its own Tesseract fallback) -- guarantees this pass never
    # does WORSE than what the app would already get automatically.
    report("Reading with standard extraction first, as a baseline...")
    native_text = search_engine._extract_pdf_text(path, progress_cb=progress_cb)

    if can_gemini:
        # The robust engine (one page per request, retries, empty-answer handling, handwriting-aware
        # prompt). Chat-triggered runs use quick settings; the Gemini OCR page offers double-checking.
        from ocr import gemini_ocr
        res = gemini_ocr.ocr_pdf(path, {"mode": "auto", "verify": False, "punctuation": False},
                                 progress_cb, resume=False)
        if res.get("error"):
            return {"text": "", "pages": 0, "methods": methods, "used_ai": False, "error": res["error"]}
        st = res["stats"]
        methods["gemini"], methods["tesseract"] = st["pages_gemini"], st["pages_tesseract"]
        ocr_text = res["text"].strip()
        final_text = ocr_text if len(ocr_text) > len(native_text.strip()) else native_text.strip()
        return {"text": final_text, "pages": st["pages_total"], "methods": methods,
                "used_ai": st["pages_gemini"] > 0, "error": None}

    page_results = []
    for i in range(page_count):
        report(f"OCR: page {i + 1}/{page_count}...")
        page_text = ""
        used = "native"

        img = _render_page_image(path, i)
        if img and can_gemini:
            try:
                page_text = chat_engine.call_gemini_vision_ocr(
                    img[0], img[1], gemini_cfg["api_key"], gemini_cfg["model"])
                if page_text.strip():
                    used = "gemini"
            except Exception as e:
                report(f"  Gemini OCR failed on page {i + 1} ({e}); falling back to Tesseract...")
                page_text = ""

        if not page_text.strip() and img and search_engine._ocr_available():
            try:
                import pytesseract
                from PIL import Image
                pil_img = Image.open(io.BytesIO(img[0]))
                try:
                    page_text = pytesseract.image_to_string(pil_img, lang="urd+eng")
                except Exception:
                    page_text = pytesseract.image_to_string(pil_img)
                if page_text.strip():
                    used = "tesseract"
            except Exception:
                page_text = ""

        page_results.append(page_text)
        methods[used] = methods.get(used, 0) + 1

    ocr_text = "\n\n".join(p for p in page_results if p.strip()).strip()
    # Keep whichever is actually more complete -- OCR can legitimately
    # come up shorter than a good native text layer on a mixed PDF.
    final_text = ocr_text if len(ocr_text) > len(native_text.strip()) else native_text.strip()

    return {"text": final_text, "pages": page_count, "methods": methods,
            "used_ai": methods.get("gemini", 0) > 0, "error": None}


def _guess_mime(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    return {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
            ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp"}.get(ext, "image/jpeg")


_IMAGE_QUOTE_OCR_PROMPT = (
    "Transcribe EVERY piece of text visible in this image, exactly as written -- the "
    "main quote/content AND any smaller text too: author name, attribution, source, "
    "watermark, caption, date, or handle/username, wherever it appears on the image "
    "(top, bottom, corners, overlaid on the picture). Do not skip anything, however "
    "small or faint. Preserve line breaks as shown. Do NOT translate or transliterate "
    "anything -- transcribe in the original script exactly. Output ONLY the "
    "transcribed text, no commentary, no labels."
)

_POLISH_SYSTEM_PROMPT = (
    "You are given raw OCR text extracted from a photographed quote/reference image "
    "-- often a Hadith, Quran verse, or poetry quote, sometimes in Urdu, Hindi, or "
    "Arabic script, sometimes with an author or source credited somewhere on the "
    "image. Restructure the raw text into EXACTLY this labeled format, using only "
    "what is actually present -- never invent an author, source, or language that "
    "isn't genuinely there:\n\n"
    "Original Language: <your best judgment from the script/wording -- Urdu, Hindi, "
    "Arabic, English, Roman Urdu, etc>\n"
    "Quote (Original): <the main quote/content, in its original script, exactly as given>\n"
    "Quote (Roman transliteration): <ONLY if the original is in Urdu/Hindi/Arabic "
    "script -- omit this entire line if the original is already in Latin/Roman script>\n"
    "Quote (English translation): <an accurate English translation -- omit this "
    "entire line if the original is already in English>\n"
    "Author: <only if an author/attribution/source is actually visible in the text -- "
    "write 'Not specified' if none is visible anywhere>\n\n"
    "Output ONLY these labeled lines in this exact order, nothing else before or after."
)


def polish_ocr_text(raw_text: str, progress_cb: Optional[Callable[[str], None]] = None) -> str:
    """
    Second pass over the raw OCR dump: restructures it into a labeled
    Quote/Author/Language/Translation/Transliteration record using the
    dedicated Gemini text key, so a photographed Urdu or Hindi quote is
    stored with an explicit English translation alongside the original
    -- which is what actually makes it findable later by an English
    keyword search, and lets Recall answer with the full quote AND its
    author regardless of which language the question was asked in.
    Falls back to the raw text untouched if polishing fails or no
    Gemini key is configured -- OCR'd content is never lost even when
    this optional step can't run.
    """
    def report(msg):
        if progress_cb:
            progress_cb(msg)
    if not raw_text.strip():
        return raw_text
    report("Polishing extracted text (structuring quote, author, language, translation)...")
    try:
        polished = chat_engine.call_gemini_text_task(raw_text, _POLISH_SYSTEM_PROMPT)
    except Exception:
        return raw_text
    if not polished or polished.startswith("⚠️"):
        return raw_text
    return polished.strip()


def ocr_image_file(path: str, progress_cb: Optional[Callable[[str], None]] = None,
                    polish: bool = True) -> Dict:
    """
    High-accuracy OCR for a single STANDALONE image (a photo of a page,
    a screenshot of a quote, etc -- not a PDF page). Same Gemini-vision-
    primary, Tesseract-fallback pipeline as ocr_pdf_smart(), used by the
    bulk image upload feature so hundreds of photographed quotes/Hadith/
    Quran references become searchable text, not just images sitting in
    a gallery. When `polish=True` (the default for bulk upload), the
    raw transcription is restructured into a labeled Quote/Author/
    Language/Translation record -- see polish_ocr_text().
    """
    def report(msg):
        if progress_cb:
            progress_cb(msg)

    if not os.path.exists(path):
        return {"text": "", "method": None, "error": "File not found."}

    try:
        with open(path, "rb") as f:
            image_bytes = f.read()
    except Exception as e:
        return {"text": "", "method": None, "error": str(e)}

    gemini_cfg = chat_engine.get_gemini_ocr_config()
    can_gemini = bool(gemini_cfg.get("api_key") and gemini_cfg.get("model"))
    mime_type = _guess_mime(path)

    text, used = "", "native"
    if can_gemini:
        try:
            text = chat_engine.call_gemini_vision_ocr(
                image_bytes, mime_type, gemini_cfg["api_key"], gemini_cfg["model"],
                prompt=_IMAGE_QUOTE_OCR_PROMPT)
            if text.strip():
                used = "gemini"
        except Exception as e:
            report(f"  Gemini OCR failed on {os.path.basename(path)} ({e}); falling back to Tesseract...")
            text = ""

    if not text.strip() and search_engine._ocr_available():
        try:
            import pytesseract
            from PIL import Image
            pil_img = Image.open(io.BytesIO(image_bytes))
            try:
                text = pytesseract.image_to_string(pil_img, lang="urd+eng")
            except Exception:
                text = pytesseract.image_to_string(pil_img)
            if text.strip():
                used = "tesseract"
        except Exception:
            text = ""

    if not text.strip():
        return {"text": "", "method": None, "error": None}  # legitimately no readable text, not an error

    raw_text = text.strip()
    final_text = raw_text
    if polish and can_gemini:
        final_text = polish_ocr_text(raw_text, progress_cb=progress_cb)

    return {"text": final_text, "raw_text": raw_text, "method": used, "error": None}


# ── Translation / transliteration ───────────────────────────────────

_CONVERSION_PRESETS = {
    "urdu_to_roman": (
        "Transliterate the following Urdu (Perso-Arabic script) text into Roman Urdu "
        "(Latin script), preserving meaning, word order, and line breaks exactly. Do NOT "
        "translate the meaning -- only change the script. Output ONLY the transliterated text."
    ),
    "urdu_to_hindi": (
        "Convert the following Urdu (Perso-Arabic script) text into Hindi (Devanagari "
        "script), preserving meaning and line breaks exactly. Output ONLY the converted text."
    ),
    "hindi_to_roman": (
        "Transliterate the following Hindi (Devanagari script) text into Roman Hindi "
        "(Latin script), preserving meaning and line breaks exactly. Output ONLY the "
        "transliterated text."
    ),
    "roman_to_urdu": (
        "Convert the following Roman Urdu (Latin script) text into proper Urdu script "
        "(Perso-Arabic), preserving meaning and line breaks exactly. Output ONLY the "
        "converted text."
    ),
    "translate_to_english": (
        "Translate the following text into English, preserving meaning, tone, and line "
        "breaks. Output ONLY the translation."
    ),
}


def convert_text(text: str, conversion: str, progress_cb: Optional[Callable[[str], None]] = None) -> str:
    """
    `conversion` is one of the presets above, or any free-form
    instruction string (e.g. "translate to French") -- chat requests
    for this phrase things in many different ways, so this stays
    flexible rather than only supporting a fixed enum.
    """
    def report(msg):
        if progress_cb:
            progress_cb(msg)

    system = _CONVERSION_PRESETS.get(
        conversion,
        f"Do the following to the given text: {conversion}. Preserve line breaks. "
        f"Output ONLY the result, no commentary."
    )
    max_chars = 6000
    chunks = [text[i:i + max_chars] for i in range(0, len(text), max_chars)] or [text]
    out_parts = []
    for idx, chunk in enumerate(chunks, start=1):
        if len(chunks) > 1:
            report(f"Converting chunk {idx}/{len(chunks)}...")
        out_parts.append(chat_engine.call_gemini_text_task(chunk, system))
    return "\n".join(out_parts)


def is_available() -> bool:
    return bool(chat_engine.get_gemini_ocr_config().get("api_key"))
