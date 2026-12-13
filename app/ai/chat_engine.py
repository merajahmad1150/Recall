"""
chat_engine.py -- AI chat with web search, PDF reading, doc search,
memory, and file-delivery intent detection.

Key robustness fix: all size budgets are measured in UTF-8 BYTES, not
characters. Urdu/Arabic/Hindi script encodes to 2-3 bytes per
character in UTF-8, so a "20,000 character" budget of heavily
Urdu/Hindi content could silently be 40,000-60,000+ bytes on the wire
-- which is what actually counts against an API's payload size limit.
Character-counting alone was the hidden reason "payload too large"
errors kept recurring even on seemingly simple/short messages, once
the surrounding conversation had any meaningful amount of Urdu/Hindi
text in it.
"""

import os, re, json, time
from typing import List, Dict, Optional, Tuple
import requests as http

from core import memory as mem_module
from core import search as doc_search

from utils import paths
from core import library_chat
BASE_DIR    = paths.ROOT
CONFIG_FILE = paths.CONFIG_FILE

GROQ_URL          = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODELS_URL   = "https://api.groq.com/openai/v1/models"
ANTHROPIC_URL     = "https://api.anthropic.com/v1/messages"
GEMINI_BASE_URL   = "https://generativelanguage.googleapis.com/v1beta"

WEB_SEARCH_KEYWORDS = [
    "latest","current","today","news","price","weather","who is","what is happening",
    "recent","search","look up","look into","find online","right now","this year","2025","2026",
    "score","result","update","live","stock","rate","dollar","euro",
    "the web","on the web","internet","browse","google it","check online","online source",
    "search the web","search online","look online",
]
DOC_SEARCH_KEYWORDS = [
    "in my book","in my docs","my poetry","my notes","my hadith","find in",
    "search my","from my collection","i wrote","my poem","my recipe",
    "which video","what video","source of this quote","who said this",
    "where did i hear","which link","mentioned in",
]
SEND_FILE_KEYWORDS = [
    "send me the pdf","send the pdf","give me the pdf","download the pdf",
    "send me the file","send the file","give me the file","download the file",
    "send me the book","give me the book","download the book",
    "can i download","can you send me",
]

# Signals the user is correcting something Recall just said -- see
# memory.add_correction() / get_relevant_corrections().
_CORRECTION_PATTERNS = [
    "that's wrong","that is wrong","that's incorrect","that is incorrect",
    "you're wrong","you are wrong","no, actually","no that's not","no, that's not",
    "not correct","that's not right","that is not right","you made a mistake",
    "wrong answer","that's a mistake","you got it wrong","actually it's",
    "actually it is","actually the correct","the correct answer is","incorrect,",
    "that's not true","that is not true","that's inaccurate",
]

def _looks_like_correction(message: str) -> bool:
    ml = message.lower()
    return any(p in ml for p in _CORRECTION_PATTERNS)

def analyze_chat_history_for_corrections(username: Optional[str] = None, progress_cb: Optional[callable] = None) -> int:
    """
    One-time (or occasional) batch pass: scans past chats for
    correction patterns that happened BEFORE this feature existed (or
    that were simply never caught live), so upgrading doesn't mean
    losing everything already taught to Recall in past conversations.
    `username=None` (admin-only in practice, gated in app.py) scans
    EVERY account's chats, not just one -- corrections from anyone
    using this Recall should help the shared AI for everyone, the same
    way a correction made live in chat already does regardless of who
    made it. Returns how many NEW corrections were found. Safe to
    re-run -- add_correction() already deduplicates.
    """
    from ui import chats as chat_store
    from ui import accounts

    def report(msg):
        if progress_cb:
            progress_cb(msg)

    usernames = [username] if username else accounts.list_usernames()
    before = len(mem_module.list_corrections())
    all_sessions = []
    for u in usernames:
        all_sessions.extend((u, s) for s in chat_store.list_sessions(u))
    report(f"Scanning {len(all_sessions)} chat(s) across {len(usernames)} account(s) for corrections...")
    for i, (u, s) in enumerate(all_sessions, 1):
        report(f"Chat {i}/{len(all_sessions)} ({u}): {s['title']}...")
        messages = chat_store.get_messages(s["id"])
        for idx in range(1, len(messages)):
            msg = messages[idx]
            prev = messages[idx - 1]
            if msg["role"] == "user" and prev["role"] == "assistant" and _looks_like_correction(msg["content"]):
                mem_module.add_correction(prev["content"], msg["content"])
    after = len(mem_module.list_corrections())
    report(f"Done -- {after - before} new correction(s) learned from past chats.")
    return after - before


# "OCR this PDF and save it permanently in Poetry" -- an AGENTIC action
# on a file the user just attached in chat, not just a question. See
# _handle_save_action() and smart_ocr.py.
_SAVE_ACTION_RE = re.compile(
    r"\bsave\s+(?:it|this|that)?\s*(?:permanently\s*)?(?:in|to|under|into|as)\s+"
    r"(?:the\s+)?[\"']?([a-zA-Z][a-zA-Z0-9_\- ]{1,40}?)[\"']?"
    r"(?:\s+collection)?\s*(?:permanently)?[\.\!\?]?\s*$",
    re.IGNORECASE,
)
_OCR_INTENT_WORDS = ["ocr", "run ocr", "scan this", "extract the text", "extract text",
                      "read this pdf", "read the text in this", "transcribe this"]

def _extract_save_target_collection(message: str) -> Optional[str]:
    m = _SAVE_ACTION_RE.search(message.strip())
    return m.group(1).strip().lower() if m else None

def _needs_ocr_action(message: str) -> bool:
    ml = message.lower()
    return any(w in ml for w in _OCR_INTENT_WORDS)

def _blank_chat_result() -> Dict:
    return {
        "reply": "", "sources": [], "memory_updated": False,
        "memory_note": "", "pdf_read": False, "pdf_path": "",
        "doc_results": 0, "doc_sources": [], "file_download": None,
        "images": [], "image_zip": None, "direct_match": False,
    }

def _search_text(user_message: str) -> str:
    """The attach button puts the file name on the first line ("<paperclip> My Book.pdf").
    That name is not part of the question and only pollutes the document search, so it is removed
    for searching (the full message is still shown and sent to the AI)."""
    cleaned = re.sub(r"^\s*\U0001F4CE[^\n]*\n?", "", user_message or "").strip()
    return cleaned or user_message


_REDO_WORDS = re.compile(r"\b(re-?ocr|re-?do|redo|again|re-?process|re-?read)\b", re.IGNORECASE)


def _handle_save_action(user_message: str, pending_attachment: Optional[Dict]) -> Optional[Dict]:
    """
    Handles "OCR this PDF and save it permanently in <collection>"
    style requests on a file the user attached earlier in this chat
    session. Returns a complete result dict if this message WAS such
    an action (whether it succeeded or failed), or None if it wasn't
    -- so chat() falls through to its normal question-answering path.
    """
    target_collection = _extract_save_target_collection(user_message)
    if not target_collection:
        return None

    result = _blank_chat_result()

    if not pending_attachment or not pending_attachment.get("tmp_path") or \
       not os.path.exists(pending_attachment["tmp_path"]):
        result["reply"] = (
            f"I don't have a file attached to save into **{target_collection}**. "
            f"Attach the PDF with the **+** button first, then ask me to save it."
        )
        return result

    from ocr import smart_ocr  # lazy: smart_ocr imports this module, avoid a circular import at load time
    from ocr import ocr_registry

    tmp_path = pending_attachment["tmp_path"]
    filename = pending_attachment.get("filename", "document.pdf")

    # Was this exact file already read by Gemini OCR before (even under another name)?
    file_sha = None
    if filename.lower().endswith(".pdf"):
        try:
            file_sha = ocr_registry.sha256_file(tmp_path)
            prior = ocr_registry.lookup(file_sha)
        except Exception:
            prior = None
        if prior:
            pref = ocr_registry.get_choice()
            wants_again = bool(_REDO_WORDS.search(user_message)) or pref == "redo"
            if not wants_again:
                result["reply"] = (
                    f"**{filename}** was already read by Gemini OCR on {prior.get('when')} "
                    f"and saved as **{prior.get('saved_as')}** ({prior.get('destination')}).\n\n"
                    + ("Your saved choice is to skip files like this, so I did not read it again.\n\n"
                       if pref == "skip" else "I did not read it again.\n\n")
                    + f"To read it again, say: **re-OCR this and save it in {target_collection}**. "
                      "(You can also set 'always skip' or 'always re-OCR' in Settings.)"
                )
                result["direct_match"] = True
                return result
    existing_text = pending_attachment.get("text", "") or ""
    wants_ocr = _needs_ocr_action(user_message)
    looks_scanned = doc_search._looks_low_quality(existing_text) if existing_text else True

    final_text = existing_text
    ocr_info = None
    if (wants_ocr or looks_scanned) and filename.lower().endswith(".pdf"):
        ocr_result = smart_ocr.ocr_pdf_smart(tmp_path)
        if ocr_result.get("error"):
            result["reply"] = f"⚠️ Couldn't process that PDF: {ocr_result['error']}"
            return result
        if ocr_result["text"].strip():
            final_text = ocr_result["text"]
            ocr_info = ocr_result

    if not final_text.strip():
        result["reply"] = (
            "⚠️ I couldn't extract any readable text from that PDF, even with OCR. "
            "It may be a very low-quality scan, or password-protected."
        )
        return result

    title = os.path.splitext(filename)[0]
    saved = doc_search.add_document(target_collection, title, final_text)
    if saved and ocr_info and ocr_info.get("used_ai") and file_sha:
        ocr_registry.record(file_sha, filename=filename, kind="pdf", destination=f"collection:{target_collection}",
                            saved_as=title + ".txt", pages=ocr_info.get("pages"), chars=len(final_text),
                            mode="auto", gemini=True, partial=False)
    if not saved:
        result["reply"] = f"⚠️ Couldn't save into **{target_collection}** -- check the collection name and try again."
        return result

    reply_lines = [
        f"Saved **{title}** permanently in **{target_collection}**. "
        f"You can ask me questions about it any time from now on."
    ]
    if ocr_info:
        method_summary = ", ".join(f"{v} page(s) via {k}" for k, v in ocr_info["methods"].items() if v)
        if method_summary:
            reply_lines.append(f"\n_OCR summary: {method_summary}._")
    result["reply"] = "\n".join(reply_lines)
    result["pdf_read"] = True
    result["direct_match"] = True
    result["doc_sources"] = [{"title": title, "url": f"/doc/{target_collection}/{title}.txt"}]
    result["clear_pending_attachment"] = True
    return result

# Signals the user wants an EXHAUSTIVE, pinpoint-accurate lookup (exact
# quote + which file + which page), not just a "good enough" hybrid
# search hit -- routes through precise_extract.py's slower, page-aware,
# exact/fuzzy/AI-verified pipeline instead of search.py's normal index.
PRECISE_EXTRACT_KEYWORDS = [
    "exact quote","exact wording","exact line","exact words","word for word",
    "verbatim","pinpoint","which page","what page","locate this","find this exact",
    "which pdf","which file is this from","which document","search all my pdfs",
    "search all pdfs","across all pdfs","across all my pdfs","deep search",
    "precise search","find the exact",
]

# A SPECIFIC named poem/verse lookup ("find out THIS qasida...", "which
# ghazal is...") should go through precise_extract's exact/fuzzy/AI-
# verified pipeline -- normal semantic search too often surfaces a
# different, merely topically-related poem and presents it as if it
# were the one asked for. An open DISCOVERY request ("find me a few
# good poems about grief") is the opposite: precise_extract wants one
# exact phrase and would wrongly report "not found" for it, so that
# stays on the normal doc-search path.
_POETRY_NOUNS = ["qasida","ghazal","nazm","sher","kalaam","naat","hamd",
                  "manqabat","poem","poetry","quote","passage","verse"]
_DISCOVERY_WORDING = ["a few","some poems","some good","recommend","suggest",
                        "poems about","poems on","poems for","any poems","good poems"]

def _looks_like_specific_poem_lookup(message: str) -> bool:
    ml = message.lower()
    if any(w in ml for w in _DISCOVERY_WORDING):
        return False
    has_specific_noun = any(w in ml for w in _POETRY_NOUNS)
    has_demonstrative = (" this " in f" {ml} " or ml.startswith("this ") or
                          " that " in f" {ml} " or ml.startswith("which ") or
                          " which " in f" {ml} " or '"' in message or "'" in message)
    return has_specific_noun and has_demonstrative

def _needs_precise_extract(message: str) -> bool:
    ml = message.lower()
    if any(kw in ml for kw in PRECISE_EXTRACT_KEYWORDS):
        return True
    return _looks_like_specific_poem_lookup(message)

# Matches "send/show/give [me] [N] images/photos/pictures of <person>"
IMAGE_REQUEST_PATTERN = re.compile(
    r"(?:send|show|give)\s+(?:me\s+)?(?:the\s+)?(?:some\s+)?(\d+\s+)?"
    r"(?:images?|photos?|pictures?)\s+of\s+(.+?)(?:\s+in\s+chat|\s+please|[.?!]|$)",
    re.IGNORECASE,
)

def _detect_image_request(message: str):
    """Returns (person_name, requested_count) or (None, None)."""
    m = IMAGE_REQUEST_PATTERN.search(message)
    if not m:
        return None, None
    count_str, person = m.groups()
    count = int(count_str.strip()) if count_str else None
    return person.strip().rstrip(".,!?"), count

# Words that signal the user wants AI reasoning/discussion ABOUT a
# document, not just the raw document itself -- these route through
# the AI even when a confident exact match exists. Anything else with
# a confident match (a strong phrase hit, an unambiguous image/file
# request) can be answered directly from your library, with no AI
# call at all: instant, free, and impossible to mistranslate,
# summarize, or truncate, since no model ever touches the text.
DISCUSSION_KEYWORDS = [
    "explain", "meaning", "what does", "analyze", "analyse", "compare",
    "summarize", "summarise", "why", "how does", "significance",
    "interpret", "discuss", "opinion", "thoughts on", "what do you think",
    "context of", "background of", "who wrote", "when was", "translate",
]

def _wants_discussion(message: str) -> bool:
    ml = message.lower()
    return any(kw in ml for kw in DISCUSSION_KEYWORDS)

def _direct_mode_enabled() -> bool:
    return load_config().get("direct_mode_enabled", True)

# ── "Who are you / who made you" -- answered from about_recall.txt ──
# The text lives in a plain file next to app.py so it can be edited any time
# without touching code. Matching questions are answered DIRECTLY from that
# file (no AI), so the developer's name can never be replaced by a model's
# guess (e.g. "I was made by Google").
ABOUT_FILE = paths.ABOUT_FILE
_ABOUT_DEFAULT = (
    "I am Recall, a personal AI assistant. I am here to help you retrieve information, "
    "analyze your documents, and answer your questions in a smart, helpful, and concise manner!\n\n"
    "Developer: " + os.environ.get("RECALL_DEVELOPER_NAME", "the Recall developer") + "\n"
    + ("Contact: " + os.environ["RECALL_DEVELOPER_CONTACT"] if os.environ.get("RECALL_DEVELOPER_CONTACT") else "")
)

def get_about_text() -> str:
    try:
        with open(ABOUT_FILE, encoding="utf-8") as f:
            text = f.read().strip()
        if text:
            return text
    except Exception:
        pass
    return _ABOUT_DEFAULT

_ABOUT_PATTERNS = [
    r"\bwho\s+(?:made|created|developed|built|designed|programmed|coded|owns|invented)\s+(?:you|recall|this\s+(?:app|tool|software|assistant|ai))\b",
    r"\bwho\s+(?:is|was)\s+(?:your|recall'?s?)\s+(?:developer|creator|maker|owner|author|builder|programmer)\b",
    r"\b(?:your|recall'?s?)\s+(?:developer|creator|maker|author|programmer)\b",
    r"\bwho\s+(?:are|is)\s+(?:you|recall)\b",
    r"\bwhat\s+(?:are|is)\s+(?:you|recall)\b",
    r"\b(?:tell|say)\s+(?:me\s+)?(?:something\s+)?about\s+(?:your\s*self|yourself|you|recall)\b",
    r"\bintroduce\s+your\s*self\b",
    r"\bdeveloped\s+by\b.*\b(?:you|recall)\b",
    # Roman Urdu
    r"\b(?:tumhe|tumko|tujhe|aapko|apko)\s+kis(?:ne|ne)\s+bana(?:ya|i)\b",
    r"\bkis(?:ne|ne)\s+bana(?:ya|i)\s+(?:hai\s+)?(?:tumhe|aapko|apko|recall)\b",
    r"\b(?:tum|aap)\s+kaun\s+(?:ho|hain|hai)\b",
    r"\b(?:tumhara|aapka|apka)\s+(?:developer|creator|maker)\s+kaun\b",
]
_ABOUT_RES = [re.compile(p, re.IGNORECASE) for p in _ABOUT_PATTERNS]

def _is_about_question(message: str) -> bool:
    ml = message.strip().lower()
    if len(ml.split()) > 14:          # a long pasted text is never a question about Recall itself
        return False
    return any(r.search(ml) for r in _ABOUT_RES)

TRIVIAL_MESSAGES = {
    "hi","hello","hey","yo","hiya","sup","hii","hiii",
    "thanks","thank you","thx","ok","okay","k","kk",
    "bye","goodbye","good morning","good night","good evening",
    "how are you","whats up","what's up","yes","no","sure","cool",
    "nice","great","good","fine","alright",
}

# ── Byte-safe size budgets (the actual 413 fix) ─────────────────────
MAX_PER_DOC_BYTES = 9000            # ~6000 chars of English, less of Urdu -- byte-based now
TOTAL_DOC_CONTEXT_BYTES = 18000
MAX_HISTORY_MSG_BYTES = 1800
HARD_MAX_TOTAL_BYTES = 24000        # final safety net, in real wire bytes


def _byte_len(s: str) -> int:
    return len(s.encode("utf-8", errors="ignore"))


def load_config() -> dict:
    if not os.path.exists(CONFIG_FILE):
        return {}
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def get_ai_config() -> dict:
    ai = load_config().get("ai", {})
    if not ai.get("api_key") and os.environ.get("GROQ_API_KEY"):        # optional .env fallback
        return {"provider": "groq", "api_key": os.environ["GROQ_API_KEY"],
                "model": os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile")}
    return ai


import logging as _logging
from ai import gemini_pool
from ai.gemini_pool import (AllKeysLimited, NoKeysConfigured, GeminiCancelled, GeminiError,
                         GeminiQuotaError, SAFETY_OFF as _GEMINI_SAFETY_OFF)
_gem_log = _logging.getLogger("recall")
gemini_extract_text = gemini_pool.extract_text


def _limited_message(e: Exception) -> str:
    """Plain-English text for chat when every Gemini key is at its limit."""
    return ("\u26a0\ufe0f All your Gemini keys have reached their limit. " + getattr(e, "detail", str(e)) +
            " (Other providers such as Groq keep working: switch in Settings.)")


def get_gemini_ocr_config() -> dict:
    """
    Compatibility view used by older code: the first usable Gemini slot for OCR/translation
    ({"api_key", "model"}), or {} when none is set. The real work now goes through gemini_pool,
    which also switches keys when one reaches its limit.
    """
    s = gemini_pool.primary_slot("ocr")
    return {"api_key": s["api_key"], "model": s["model"]} if s else {}


def call_gemini_vision_ocr(image_bytes: bytes, mime_type: str, api_key: str = "", model: str = "",
                            prompt: Optional[str] = None, temperature: float = 0.0,
                            cancel=None, with_meta: bool = False):
    """
    Sends ONE page/image to Gemini for transcription, through the key pool (a key at its limit
    is skipped automatically). Returns the text -- or (text, finishReason, blockReason) with
    with_meta=True. Empty text is a normal outcome; the reason is written to the log.
    """
    import base64
    prompt = prompt or (
        "Transcribe ALL text visible in this image EXACTLY as written, preserving line "
        "breaks and the original script (do NOT translate or transliterate it). If it's "
        "a poem/qasida/nazm, keep each verse on its own line. Output ONLY the "
        "transcribed text -- no commentary, no headers, no translation."
    )
    body = {
        "contents": [{
            "role": "user",
            "parts": [
                {"inline_data": {"mime_type": mime_type, "data": base64.b64encode(image_bytes).decode("ascii")}},
                {"text": prompt},
            ],
        }],
        "generationConfig": {"temperature": temperature, "maxOutputTokens": 16384},
        "safetySettings": _GEMINI_SAFETY_OFF,
    }
    if gemini_pool.has_slots("ocr"):
        data = gemini_pool.generate(body, "ocr", "vision", timeout=120, cancel=cancel)
    elif api_key and model:                               # nothing set up in the pool: old single-key way
        data = gemini_pool.post_once(model, body, api_key, timeout=120, label="vision")
    else:
        raise NoKeysConfigured("No Gemini key is set up. Open Settings -> Gemini API keys.")
    text, finish, block = gemini_extract_text(data)
    if not text:
        _gem_log.warning(f"Gemini vision returned no text (finishReason={finish}, blockReason={block}, "
                         f"image={len(image_bytes) // 1024} KB)")
    elif finish not in (None, "STOP"):
        _gem_log.warning(f"Gemini vision stopped early (finishReason={finish}); text may be incomplete.")
    return (text, finish, block) if with_meta else text


def call_gemini_text_task(prompt_text: str, system_instruction: str,
                          raise_on_limit: bool = False, cancel=None, background: bool = False) -> str:
    """
    Text-only task (translation / transliteration / script conversion / punctuation) through the
    Gemini key pool. With raise_on_limit=True an "all keys at their limit" situation is raised
    (the OCR jobs pause on it); otherwise a readable warning string is returned.
    """
    if not gemini_pool.has_slots("ocr"):
        return ("\u26a0\ufe0f No Gemini key is set up for OCR/translation. Go to Settings -> "
                "\"Gemini API keys\", add a key, load its models, pick one and save.")
    body = {"contents": [{"role": "user", "parts": [{"text": prompt_text}]}],
            "system_instruction": {"parts": [{"text": system_instruction}]},
            "safetySettings": _GEMINI_SAFETY_OFF}
    try:
        data = gemini_pool.generate(body, "ocr", "text", timeout=90, cancel=cancel,
                                    transient_attempts=1 if background else 3, spread=background,
                                    exclude_first=1 if background else 0)
    except (AllKeysLimited, NoKeysConfigured) as e:
        if raise_on_limit:
            raise
        return _limited_message(e)
    text, finish, block = gemini_extract_text(data)
    if not text:
        return f"\u26a0\ufe0f Gemini returned no response (finishReason={finish}, blockReason={block})."
    return text


def search_web(query: str, max_results: int = 4) -> List[Dict]:
    ddgs_cls = None
    try:
        from ddgs import DDGS as ddgs_cls
    except ImportError:
        try:
            from duckduckgo_search import DDGS as ddgs_cls
        except ImportError:
            return [{"title": "Web search unavailable", "url": "",
                     "snippet": "Install it: pip install ddgs", "_status": "not_installed"}]
    try:
        with ddgs_cls() as engine:
            results = list(engine.text(query, max_results=max_results))
        if not results:
            return [{"title": "No results", "url": "",
                     "snippet": "The web search ran but returned nothing for this query.",
                     "_status": "empty"}]
        return [{"title": r.get("title", ""), "url": r.get("href", ""),
                 "snippet": r.get("body", ""), "_status": "ok"} for r in results]
    except Exception as e:
        return [{"title": "Search error", "url": "", "snippet": str(e), "_status": "error"}]


def read_pdf_from_path(path: str) -> Tuple[str, str]:
    path = path.strip().strip('"').strip("'")
    if not os.path.exists(path):
        return "", f"File not found: {path}"
    try:
        import pdfplumber
        with pdfplumber.open(path) as pdf:
            pages = []
            for i, page in enumerate(pdf.pages):
                t = page.extract_text()
                if t:
                    pages.append(f"[Page {i+1}]\n{t}")
            text = "\n\n".join(pages)
        if _byte_len(text) > 12000:
            # Trim by bytes, not characters, and re-decode safely
            encoded = text.encode("utf-8")[:12000]
            text = encoded.decode("utf-8", errors="ignore") + "\n\n[Truncated — showing first portion]"
        return text, ""
    except ImportError:
        return "", "pdfplumber not installed. Run: pip install pdfplumber"
    except Exception as e:
        return "", str(e)


def extract_pdf_path(message: str) -> Optional[str]:
    m = re.search(r'[A-Za-z]:\\(?:[^\\"\'\s]+\\)*[^\\"\'\s]*\.pdf', message, re.IGNORECASE)
    return m.group() if m else None


def _needs_web_search(message: str) -> bool:
    """Web only when the user clearly asks for it (whole words). Everything else is answered from the
    library first -- the old substring test fired on words like 'generate', 'accurate', 'research',
    'search' and sent poetry questions to the web instead of the user's own books."""
    return bool(library_chat.detect(message)["web"])

def _needs_doc_search(message: str) -> bool:
    ml = message.lower()
    return any(kw in ml for kw in DOC_SEARCH_KEYWORDS)

def _needs_file_delivery(message: str) -> bool:
    ml = message.lower()
    return any(kw in ml for kw in SEND_FILE_KEYWORDS)

def _is_trivial_message(message: str) -> bool:
    cleaned = message.strip().lower().rstrip("!.,?")
    # Deliberately ONLY the explicit greeting/filler list now -- a
    # previous blanket "2 words or fewer and under 12 characters" rule
    # here also caught genuine short search terms ("sabr", "patience")
    # and silently skipped searching for them entirely. The stopword-
    # aware keyword check in _should_auto_search_docs already handles
    # "not enough real content to search for" correctly on its own.
    return cleaned in TRIVIAL_MESSAGES

def _should_auto_search_docs(message: str) -> bool:
    if _is_trivial_message(message):
        return False
    keywords = doc_search._tokenize(message)
    # A single real keyword ("sabr", "patience") is often EXACTLY how
    # someone searches when they can't remember more -- requiring 2+
    # keywords here meant a short, distinctive clue never even
    # triggered a document search at all. doc_search.search() is cheap,
    # and the relevance-floor logic downstream already handles weak
    # matches sensibly, so there's no real downside to trying.
    if len(keywords) < 1:
        return False
    return True


def _extract_context_window(full_text: str, match_start: int, match_end: int, max_bytes: int) -> str:
    """
    Returns text sized to max_bytes (UTF-8 byte-aware). Short documents
    that fit entirely are included in full; long documents get a
    window centered on the actual match.
    """
    full_bytes = full_text.encode("utf-8", errors="ignore")
    if len(full_bytes) <= max_bytes:
        return full_text

    if match_start < 0:
        truncated = full_bytes[:max_bytes].decode("utf-8", errors="ignore")
        return truncated + "\n[...document continues, truncated...]"

    # Work in character space for slicing (simpler), but verify the
    # final result against the byte budget and shrink if needed.
    half_chars = max_bytes // 2  # generous overestimate of char count; refined below
    start = max(0, match_start - half_chars)
    end = min(len(full_text), match_end + half_chars)
    if end - start < half_chars * 2:
        if start == 0:
            end = min(len(full_text), start + half_chars * 2)
        elif end == len(full_text):
            start = max(0, end - half_chars * 2)

    window = full_text[start:end]
    # Shrink until the actual UTF-8 byte size fits, in case the window
    # landed on a lot of multi-byte (Urdu/Hindi/Arabic) characters
    while _byte_len(window) > max_bytes and len(window) > 100:
        trim = max(50, len(window) // 20)
        window = window[trim // 2: len(window) - trim // 2]

    prefix = "[...earlier part of this document omitted...]\n" if start > 0 else ""
    suffix = "\n[...rest of this document omitted...]" if end < len(full_text) else ""
    return prefix + window + suffix


def _enforce_total_budget(messages: list, hard_max_bytes: int) -> list:
    """
    Guarantees the combined UTF-8 byte size of `messages` never exceeds
    hard_max_bytes. Drops the OLDEST conversation history first --
    never the system prompt, never the current question with its
    document context.
    """
    def total_size(msgs):
        return sum(_byte_len(m["content"]) for m in msgs)

    if len(messages) <= 2 or total_size(messages) <= hard_max_bytes:
        return messages

    system_msg = messages[0]
    current_msg = messages[-1]
    history_msgs = messages[1:-1]

    while history_msgs and total_size([system_msg] + history_msgs + [current_msg]) > hard_max_bytes:
        history_msgs.pop(0)

    return [system_msg] + history_msgs + [current_msg]


def _cap_message_bytes(content: str, max_bytes: int) -> str:
    if _byte_len(content) <= max_bytes:
        return content
    encoded = content.encode("utf-8")[:max_bytes]
    return encoded.decode("utf-8", errors="ignore") + "\n[...earlier message truncated...]"


# ── AI providers ──────────────────────────────────────────────────

def fetch_available_models(provider: str, api_key: str) -> Dict:
    """
    Queries the provider's own API for currently valid model names,
    instead of relying on a hardcoded list that goes stale when a
    provider deprecates/renames models (the cause of "HTTP 404 --
    model not found" errors). Returns {"success": bool, "models": [...], "error": str}.
    """
    if provider == "groq":
        try:
            resp = http.get(GROQ_MODELS_URL, headers={"Authorization": f"Bearer {api_key}"}, timeout=15)
            resp.raise_for_status()
            data = resp.json()
            model_ids = sorted([m["id"] for m in data.get("data", [])])
            return {"success": True, "models": model_ids}
        except http.exceptions.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            if status in (401, 403):
                return {"success": False, "error": "API key rejected -- check it's correct."}
            return {"success": False, "error": f"HTTP {status}"}
        except Exception as e:
            return {"success": False, "error": str(e)}
    elif provider == "anthropic":
        # Anthropic doesn't expose a public model-list endpoint the same
        # way; return the known current family names.
        return {"success": True, "models": [
            "claude-haiku-4-5-20251001", "claude-sonnet-4-6", "claude-opus-4-8",
        ]}
    elif provider == "gemini":
        try:
            resp = http.get(f"{GEMINI_BASE_URL}/models", params={"key": api_key}, timeout=15)
            resp.raise_for_status()
            data = resp.json()
            model_ids = sorted([
                m["name"].replace("models/", "") for m in data.get("models", [])
                if "generateContent" in m.get("supportedGenerationMethods", [])
            ])
            return {"success": True, "models": model_ids}
        except http.exceptions.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            if status in (400, 401, 403):
                return {"success": False, "error": "API key rejected -- check it's correct."}
            return {"success": False, "error": f"HTTP {status}"}
        except Exception as e:
            return {"success": False, "error": str(e)}
    return {"success": False, "error": "Unknown provider"}


def _call_groq(messages: list, api_key: str, model: str) -> str:
    model = model or "llama-3.1-8b-instant"
    resp = http.post(
        GROQ_URL,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={"model": model, "messages": messages, "max_tokens": 4096, "temperature": 0.7},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()["choices"][0]["message"]["content"].strip()

def _call_anthropic(messages: list, api_key: str, model: str) -> str:
    model = model or "claude-haiku-4-5-20251001"
    system = ""
    chat_msgs = []
    for m in messages:
        if m["role"] == "system":
            system = m["content"]
        else:
            chat_msgs.append(m)
    resp = http.post(
        ANTHROPIC_URL,
        headers={"x-api-key": api_key, "anthropic-version": "2023-06-01", "Content-Type": "application/json"},
        json={"model": model, "max_tokens": 4096, "system": system, "messages": chat_msgs},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()["content"][0]["text"].strip()

def _call_gemini(messages: list, api_key: str, model: str) -> str:
    """
    Gemini's REST API doesn't use OpenAI/Anthropic-style role lists: it
    wants a separate `system_instruction`, and turns are "user"/"model"
    (never "assistant"). Get a free-tier key at
    https://aistudio.google.com/apikey

    Deliberately no hardcoded fallback model name here: Google renames/
    retires Gemini model names often enough that baking one in just
    becomes the next "model not found" error. If nothing is configured,
    fail with a clear instruction instead of guessing.
    """
    if not model and not gemini_pool.has_slots("chat"):
        return ("⚠️ No Gemini model selected. Go to Settings, click "
                "\"Refresh available models\", pick one, then click "
                "\"Save AI Settings\".")
    system = ""
    contents = []
    for m in messages:
        if m["role"] == "system":
            system = (system + "\n" + m["content"]).strip() if system else m["content"]
        else:
            role = "model" if m["role"] == "assistant" else "user"
            contents.append({"role": role, "parts": [{"text": m["content"]}]})

    body = {"contents": contents}
    if system:
        body["system_instruction"] = {"parts": [{"text": system}]}
    body["safetySettings"] = _GEMINI_SAFETY_OFF

    try:
        if gemini_pool.has_slots("chat"):
            data = gemini_pool.generate(body, "chat", "chat", timeout=60, transient_attempts=1)
        else:
            data = gemini_pool.post_once(model, body, api_key, timeout=60, label="chat")
    except (AllKeysLimited, NoKeysConfigured) as e:
        return _limited_message(e)
    except GeminiQuotaError as e:                          # single key, no pool: no other key to switch to
        return "\u26a0\ufe0f Gemini says the quota is used up right now. " + str(e)[:200]
    text, finish, block = gemini_extract_text(data)
    if not text:
        if block:
            return f"\u26a0\ufe0f Gemini declined to answer (reason: {block})."
        return f"\u26a0\ufe0f Gemini returned no response (finishReason={finish}). Try rephrasing."
    return text

def call_ai(messages: list) -> str:
    cfg = get_ai_config()
    prov = cfg.get("provider", "")
    key = cfg.get("api_key", "")
    model = cfg.get("model", "")
    pool_ok = prov == "gemini" and gemini_pool.has_slots("chat")     # keys set up in Settings -> Gemini API keys
    if not key and not pool_ok:
        return "⚠️ No AI API key set. Go to **Settings** to add a Groq, Anthropic, or Gemini key."

    def _dispatch():
        if prov == "groq":
            return _call_groq(messages, key, model)
        elif prov == "anthropic":
            return _call_anthropic(messages, key, model)
        elif prov == "gemini":
            return _call_gemini(messages, key, model)
        return None

    attempts = 0
    while True:
        attempts += 1
        try:
            result = _dispatch()
            if result is None:
                return "⚠️ No AI provider configured. Go to Settings."
            return result
        except http.exceptions.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            # 503 = the provider's own servers are momentarily overloaded
            # (Google explicitly documents this as transient) -- worth one
            # quiet automatic retry before bothering the user about it.
            if status == 503 and attempts < 2:
                time.sleep(3)
                continue
            body_excerpt = ""
            if e.response is not None:
                try:
                    body_excerpt = e.response.text[:300]
                except Exception:
                    body_excerpt = ""
            if status == 413:
                return ("⚠️ That request was too large for the AI to process in one go. "
                         "Try starting a **New Chat**, or ask a more specific question.")
            if status == 429:
                return ("⚠️ Rate limit reached on your AI provider's free tier. Wait a minute and "
                         "try again.")
            if status in (401, 403):
                return "⚠️ Your API key was rejected. Double-check it in Settings."
            if status == 503:
                return (f"⚠️ {prov.title()}'s servers are overloaded right now (this is on their "
                         f"end, not your key/setup) -- it's usually short-lived. Wait a minute and "
                         f"try again, or temporarily switch to a different provider/model using the "
                         f"switcher at the top of the chat.")
            if status in (400, 404):
                extra = f"\n\nProvider's own message: {body_excerpt}" if body_excerpt else ""
                gemini_note = (
                    "\n\nThis is a known Gemini quirk: a model can show up in the model **list** "
                    "while your specific key still can't actually **call** it -- usually because "
                    "the \"Generative Language API\" isn't fully enabled for that key/project in "
                    "Google Cloud Console, or the key has API restrictions turned on. Try a "
                    "different model from Refresh (a plain, non-preview one like a base "
                    "\"...-flash\" without a date/version suffix tends to be most reliable), and "
                    "double check the key at https://aistudio.google.com/apikey has no restrictions."
                ) if prov == "gemini" else ""
                return (f"⚠️ Model '{model}' was rejected by {prov} (HTTP {status}). Providers "
                         f"occasionally rename or retire models -- go to **Settings** and click "
                         f"**Refresh available models** to pick a currently valid one."
                         f"{gemini_note}{extra}")
            extra = f"\n\nProvider's own message: {body_excerpt}" if body_excerpt else ""
            return f"⚠️ AI provider error (HTTP {status}). Check your API key and try again.{extra}"
        except http.exceptions.Timeout:
            return "⚠️ The AI took too long to respond. Try again, or ask a shorter question."
        except http.exceptions.RequestException as e:
            return f"⚠️ Network error reaching the AI provider: {str(e)}"


def build_system_prompt() -> str:
    memory = mem_module.load()
    mem_text = mem_module.to_system_text(memory)
    base = (
        "You are Recall, a personal AI assistant. You are smart, helpful, and concise.\n"
        "Do NOT introduce yourself, say your name, or describe what you are, unless the user explicitly "
        "asks who you are. Start directly with the answer.\n"
        "NEVER show file paths, folder names or drive letters. Refer to a document only by its title (and "
        "collection, author, page).\n"
        "When you give a list of several items (quotes, poems, points, steps), number them "
        "1, 2, 3, ... in order and NEVER repeat the same number twice.\n"
        "Format your answers to be easy to scan: use markdown headings (##) for distinct "
        "sections in longer answers, bullet or numbered lists for multiple items/steps, and "
        "**bold** for key terms or the single most important takeaway. When quoting a poem, "
        "verse, Hadith, or passage, put it in a markdown blockquote (lines starting with '> ') "
        "so it visually stands out from your own commentary. Don't over-format a short, simple "
        "answer -- a one-line reply doesn't need headings or bullets.\n"
        "You adapt to the user's language for your OWN conversational sentences -- Urdu, Roman Urdu or "
        "English in, same out. When you quote text FROM a document, reproduce it EXACTLY as written; never "
        "alter the original. If the user asked in a different language than the passage (e.g. an English "
        "question whose answer is an Arabic Quran verse or an Urdu poem), still give the passage in its "
        "original script, then the reference (surah:ayah, hadith book/number, poem title, book, author, "
        "page -- whatever the library text shows or you can identify with confidence), then a translation "
        "or meaning in the user's language, marked as 'Translation'. If the user asks for the original, give "
        "the original only. If they ask for Roman, use the Roman copy given to you.\n"
        "When the user asks you to 'find', 'give me', 'show me', or otherwise retrieve a specific "
        "poem, passage, or piece of text, reproduce the COMPLETE matched text in full — every "
        "line, start to finish. Do NOT give a shortened excerpt unless explicitly asked.\n"
        "Some documents are structured quote records from photographed images, labeled with "
        "lines like 'Original Language:', 'Quote (Original):', 'Quote (Roman transliteration):', "
        "'Quote (English translation):', and 'Author:'. When answering from one of these: always "
        "include the Author line if it's present (never drop it). If the question was asked in a "
        "different language than the quote's original, answer in the question's language but "
        "explicitly mention what the original language was (e.g. \"this was originally in "
        "Urdu\") and include the original-script text alongside your answer, not just the "
        "translation.\n"
        "When [WEB SEARCH RESULTS] are provided, that means a real, live web search was just "
        "performed -- base your answer PRIMARILY on those fetched results, not your own training "
        "data, especially for time-sensitive topics. If results don't fully answer the question, "
        "say so rather than filling the gap from memory. Always mention the source.\n"
        "When [WEB SEARCH ATTEMPTED BUT FAILED] appears, you do NOT have current information --  "
        "say so honestly instead of answering from possibly outdated training data.\n"
        "Library passages come as 'From <title> (<collection>) -- author: ... -- page ...:' blocks. Treat each "
        "as a separate source -- NEVER blend text from different documents or different poems together. "
        "When a book has an author in its header, credit that author for what you quote from it.\n"
        "If a match includes a 'Source URL', give it directly when asked where something came from.\n"
        "If a [FILE DOWNLOAD LINK] is provided, mention it clearly to the user.\n"
        "Before saying something 'isn't in your documents', re-read the full text you were given "
        "carefully first.\n"
        "If the user asked for a SPECIFIC named poem/qasida/ghazal/quote and the documents you "
        "were given don't clearly contain that exact one (even if they contain a different, "
        "merely similar-sounding or topically related poem), say plainly that you couldn't find "
        "that specific one in the library -- do NOT present a different passage as if it were the "
        "one asked for, and do NOT blend lines from a different poem into it.\n"
        "Keep conversational answers focused, but never shorten a direct quote/passage/poem the "
        "user asked you to retrieve. Never make up facts — if unsure, say so."
    )
    if mem_text:
        base += f"\n\n{mem_text}"
    return base


def _find_file_for_delivery(user_message: str) -> Optional[Dict]:
    """
    For "send me the PDF of X" style requests -- finds the best-matching
    document that's an actual downloadable file (not a synthesized
    transcript), so it can be offered as a real download link.
    """
    results = doc_search.search(_search_text(user_message), rerank=False)
    for r in results:
        ext = os.path.splitext(r["filename"])[1].lower()
        if ext in (".pdf", ".docx", ".csv"):  # real files, not .txt transcripts
            return r
    return None


def _library_step(user_message: str, flags: Dict, result: Dict, context_blocks: list, direct_mode: bool,
                  level: int = 2) -> Dict:
    """Retrieval + context for one question. Returns {"final": True} when `result` is already complete.
    `level` is the research level (1 quick ... 5 maximum), see research.py."""
    import time as _t
    from core import research
    from utils import progress
    from core import learning
    t0 = _t.time()
    cfg = research.config(level)
    q = _search_text(user_message)
    out: Dict = {}
    progress.say("Searching your library ...")
    try:
        hits, info = research.retrieve(q, "all", cfg)
    except Exception as e:
        _gem_log.warning(f"LIBRARY retrieval failed: {type(e).__name__}: {e}", exc_info=True)
        return out
    top = hits[0]["score"] if hits else 0.0
    kinds = ",".join(hits[0]["kinds"]) if hits else "-"
    _gem_log.info(f"LIBRARY question {q[:70]!r} [level {cfg['level']} {cfg['name']}]: {len(hits)} passage(s), best score "
                  f"{top:.0f} [{kinds}], queries={info.get('queries')} expanded={bool(info.get('expanded'))}, "
                  f"total {int((_t.time()-t0)*1000)} ms")
    doc_targeted = flags["poetry"] or flags["quote_ref"] or _needs_doc_search(user_message)
    # strong match -> keep only passages close to the best one (so a different, merely similar poem is not
    # mixed in); weak match -> keep a few possibly-related ones. Deeper levels keep more.
    ratio = (0.7 if top >= library_chat.STRONG else 0.55) if cfg["level"] <= 3 else 0.45
    relevant = [h for h in hits if h["score"] >= max(45.0, top * ratio)] if hits else []
    relevant = relevant[: cfg["passages"]]

    if relevant and flags["original"] and direct_mode and top >= 60:
        reply, srcs = library_chat.direct_original_reply(relevant)
        result.update(reply=reply, direct_match=True, doc_results=len(srcs), doc_sources=srcs)
        return {"final": True}

    # A poem / verse / quote asked for BY NAME that was not clearly found must never be answered from a different,
    # merely similar passage. A long question that describes a need is different: it gets the best matching answer.
    long_need = len(user_message.split()) >= 9 and not (flags["poetry"] and len(user_message.split()) <= 12)
    if relevant and (flags["poetry"] or flags["quote_ref"]) and top < 72 and not flags["original"] and not long_need:
        relevant = []
    elif relevant and top < library_chat.WEAK and not doc_targeted and not long_need:
        relevant = []

    if relevant:
        per = {1: 2000, 2: 2600, 3: 3200}.get(cfg["level"], 3500)
        total = {1: 6000, 2: 9000, 3: 16000}.get(cfg["level"], 20000)
        ctx, srcs = library_chat.build_context(relevant, per, total, flags, max_passages=cfg["passages"] if cfg["level"] <= 3 else 8)
        note_text = ""
        if cfg["notes"]:
            texts = []
            for n, h in enumerate(relevant, 1):
                p = library_chat.passage(h, max_chars=cfg["chars"], want_roman=False)
                texts.append(f"Passage {n}" + (f" (written by {h['author']})" if h.get("author") else "") + ":\n" + p["text"])
            note_text = research.make_notes(user_message, texts, cfg)
            srcs = []
            seen = set()
            for h in relevant:
                if h["doc_id"] not in seen:
                    seen.add(h["doc_id"])
                    srcs.append(library_chat._source(h))
        strength = ("STRONG match" if top >= library_chat.STRONG else "possible matches")
        head = (f"[LIBRARY PASSAGES -- {strength}. Give the most helpful answer you can from these passages: understand "
                "what the user actually needs, use whatever the passages say about it, and quote the relevant lines exactly "
                "as written. If they cover only part of the question, answer that part and say which part is not covered. "
                "NEVER answer only 'not found' when related passages are given. Do not name books, files, collections or "
                "pages. For poetry give the COMPLETE poem the matching lines belong to.]")
        if cfg["level"] >= 4:
            head += (" This is a deep-research answer: be thorough and complete, organise it with short headings, include "
                     "every relevant detail, name and reference found, and write it at full length.")
        elif cfg["level"] == 1:
            head += " Keep the answer short."
        context_blocks.append(head + "\n\n" + ctx)
        if note_text:
            context_blocks.append("[RESEARCH NOTES -- details collected from reading ALL the found passages in parts; "
                                  "use them to make the answer complete]\n" + note_text)
        result["doc_results"] = len(srcs)
        result["doc_sources"] = srcs
        if top < library_chat.STRONG and (doc_targeted or flags["poetry"]):
            out["closest_after"] = library_chat.closest_list_text(q)
        if top < library_chat.WEAK:
            learning.note_gap(user_message, "weak match")
        return out

    # nothing relevant
    from core import catalog as _cat
    if doc_targeted and _cat.is_indexing():
        st = _cat.status()
        result.update(reply=("Your library is still being read in (" + str(st.get("docs", 0)) + " documents so far"
                             + (f", now: {st['progress']}" if st.get("progress") else "") + "), so I can't say yet whether "
                             "that is in it. Please ask again in a few minutes."), doc_results=0, direct_match=False)
        return {"final": True}
    learning.note_gap(user_message, "nothing found")
    if doc_targeted and not flags["web"]:
        lst = library_chat.closest_list_text(q)
        reply = "I couldn't find that in your library."
        if lst:
            reply += "\n\n**The closest titles / lines I found:**\n" + lst
        else:
            reply += " Nothing even close turned up."
        reply += "\n\nTip: raise the research level (the slider under the chat box) or use Keyword search to look deeper."
        result.update(reply=reply, doc_results=0, direct_match=False)
        return {"final": True}
    return out


def chat(user_message: str, history: List[Dict], max_history: int = 10,
         pending_attachment: Optional[Dict] = None, research_level: int = 2) -> Dict:
    result = _blank_chat_result()

    cmd, content = mem_module.detect_memory_command(user_message)

    if cmd == "show":
        memory = mem_module.load()
        mem_text = mem_module.to_system_text(memory)
        result["reply"] = mem_text if mem_text else "I don't have anything stored in memory yet."
        return result

    if cmd == "clear":
        mem_module.clear_all()
        result["reply"] = "Memory cleared. I've forgotten everything you told me to remember."
        result["memory_updated"] = True
        result["memory_note"] = "Memory cleared"
        return result

    if cmd == "add_rule":
        mem_module.add_rule(content)
        result["reply"] = f"Got it — I'll remember that: **{content}**"
        result["memory_updated"] = True
        result["memory_note"] = f"Remembered: {content}"
        return result

    if cmd and cmd.startswith("fact_"):
        key = cmd.replace("fact_","")
        mem_module.add_fact(key, content)
        result["reply"] = f"Noted — I'll remember that your {key} is **{content}**."
        result["memory_updated"] = True
        result["memory_note"] = f"Remembered {key}: {content}"
        return result

    if _is_about_question(user_message):
        result["reply"] = get_about_text()
        result["direct_match"] = True
        return result

    # "OCR this PDF and save it permanently in <collection>" -- an
    # agentic action on whatever's attached, not a question. Checked
    # before anything else in-chat so it never gets misread as a
    # search/discussion request about the file instead of an instruction.
    save_action_result = _handle_save_action(user_message, pending_attachment)
    if save_action_result is not None:
        return save_action_result

    context_blocks = []
    direct_mode = _direct_mode_enabled()

    # Learn from corrections: if this message looks like the user
    # correcting something Recall just said, remember it (mistake +
    # correction) so a similar future question doesn't repeat the same
    # error. A passive side effect -- doesn't change how this turn
    # itself gets answered.
    if history and _looks_like_correction(user_message):
        last_assistant = next((h["content"] for h in reversed(history) if h["role"] == "assistant"), "")
        if last_assistant:
            mem_module.add_correction(last_assistant, user_message)

    # Surface any past correction relevant to THIS question, so it
    # doesn't get answered the same wrong way twice.
    relevant_corrections = mem_module.get_relevant_corrections(user_message)
    if relevant_corrections:
        lines = ["[LEARNED FROM A PAST CORRECTION -- do not repeat this mistake]"]
        for c in relevant_corrections:
            lines.append(f"- Previously said: \"{c['mistake_context'][:250]}\" -- "
                          f"the user corrected this: \"{c['correction'][:250]}\"")
        context_blocks.append("\n".join(lines))

    # A file attached earlier in THIS chat, still relevant to ordinary
    # questions ("what does this say", "summarize this", "translate
    # this") even when the message isn't a save action. Injected fresh
    # into context for just this turn -- never written into permanent
    # chat history, which is what used to make chat history balloon
    # and eventually crowd out later attachments' content once a few
    # files had been attached in the same conversation.
    if pending_attachment and pending_attachment.get("tmp_path"):
        att_text = pending_attachment.get("text", "") or ""
        att_name = pending_attachment.get("filename", "attached file")
        if att_name.lower().endswith(".pdf") and doc_search._looks_low_quality(att_text):
            from ocr import smart_ocr
            ocr_result = smart_ocr.ocr_pdf_smart(pending_attachment["tmp_path"])
            if ocr_result.get("text", "").strip():
                att_text = ocr_result["text"]
                pending_attachment["text"] = att_text  # cache on the (shared) dict -- avoids re-OCRing on every follow-up question in this chat
        if att_text.strip():
            capped = att_text.encode("utf-8")[:MAX_PER_DOC_BYTES].decode("utf-8", errors="ignore")
            note = " (truncated -- large file)" if len(capped) < len(att_text) else ""
            context_blocks.append(f"[ATTACHED FILE: {att_name}]{note}\n{capped}")

    # File delivery intent -- answered directly, no AI call, when we
    # have a confident match. This is faster, free, and can never
    # mis-format or hallucinate the download link the way routing it
    # through a language model risked.
    if _needs_file_delivery(user_message):
        file_match = _find_file_for_delivery(user_message)
        if file_match:
            download_url = f"/download_doc/{file_match['collection']}/{file_match['filename']}"
            result["file_download"] = {"title": file_match["title"], "url": download_url}
            if direct_mode:
                result["reply"] = f"Found it — here's **{file_match['title']}**, ready to download below."
                result["direct_match"] = True
                return result
            context_blocks.append(
                f"[FILE DOWNLOAD LINK]\nFound: {file_match['title']}\nDownload link: {download_url}"
            )

    # Image request intent -- "send me images of <person>". Answered
    # directly, no AI call: finds tagged images, sends them inline if
    # 10 or fewer, otherwise packages them into a downloadable zip.
    person_name, requested_count = _detect_image_request(user_message)
    if person_name:
        from ingest import images as images_module
        matches = images_module.find_images_for_person(person_name)
        if matches:
            to_send = matches[:requested_count] if requested_count else matches
            if len(to_send) > 10:
                zip_path = images_module.create_zip_of_images(
                    [m["filename"] for m in to_send], person_name
                )
                zip_token = os.path.basename(zip_path)
                result["image_zip"] = {
                    "url": f"/download_images_zip/{zip_token}",
                    "count": len(to_send), "person": person_name,
                }
                if direct_mode:
                    result["reply"] = (
                        f"Found {len(to_send)} image(s) of **{person_name}**. Since there are "
                        f"more than 10, I've packaged them into a zip for you to download below."
                    )
                    result["direct_match"] = True
                    return result
                context_blocks.append(
                    f"[IMAGE REQUEST] Found {len(to_send)} image(s) of {person_name} -- "
                    f"more than 10, so packaged as a downloadable zip. Mention this to the user."
                )
            else:
                result["images"] = [
                    {"url": f"/image/{m['filename']}", "filename": m["filename"]} for m in to_send
                ]
                if direct_mode:
                    result["reply"] = f"Found {len(to_send)} image(s) of **{person_name}**:"
                    result["direct_match"] = True
                    return result
                context_blocks.append(
                    f"[IMAGE REQUEST] Found {len(to_send)} image(s) of {person_name} -- "
                    f"being shown directly in the chat. Mention this to the user."
                )
        else:
            if direct_mode:
                result["reply"] = (
                    f"I don't have any images tagged for **{person_name}** yet. "
                    f"Upload and tag some via the Images page first."
                )
                result["direct_match"] = True
                return result
            context_blocks.append(
                f"[IMAGE REQUEST] No images tagged for '{person_name}' were found. Tell the user "
                f"to upload and tag some photos of this person first, via the Images page."
            )

    pdf_path = extract_pdf_path(user_message)
    if pdf_path:
        pdf_text, err = read_pdf_from_path(pdf_path)
        if pdf_text:
            context_blocks.append(f"[PDF CONTENT from {os.path.basename(pdf_path)}]\n{pdf_text}\n[END PDF]")
            result["pdf_read"] = True
            result["pdf_path"] = pdf_path
        else:
            context_blocks.append(f"[PDF ERROR: {err}]")

    # Library first: every question is answered from the user's own books unless it clearly asks for the web.
    lib_flags = library_chat.detect(user_message)
    closest_after = ""
    if not pdf_path and not _is_trivial_message(user_message):
        step = _library_step(user_message, lib_flags, result, context_blocks, direct_mode, research_level)
        if step.get("final"):
            return result
        closest_after = step.get("closest_after", "")

    if _needs_web_search(user_message):
        web_results = search_web(user_message)
        real_results = [r for r in web_results if r.get("_status") == "ok"]

        if real_results:
            lines = ["[WEB SEARCH RESULTS -- a live search was just performed, this is current]"]
            for r in real_results:
                lines.append(f"• {r['title']}\n  {r['snippet']}\n  Source: {r['url']}")
            context_blocks.append("\n".join(lines))
            result["sources"] = real_results
        else:
            reason = web_results[0].get("snippet", "unknown error") if web_results else "no results"
            context_blocks.append(
                "[WEB SEARCH ATTEMPTED BUT FAILED]\n"
                f"Reason: {reason}\n"
                "You do NOT have current information on this topic from the web right now."
            )

    system_prompt = build_system_prompt()
    messages = [{"role": "system", "content": system_prompt}]

    trimmed = history[-(max_history * 2):]
    for h in trimmed:
        messages.append({"role": h["role"], "content": _cap_message_bytes(h["content"], MAX_HISTORY_MSG_BYTES)})

    final_user_msg = user_message
    if context_blocks:
        final_user_msg = "\n\n".join(context_blocks) + f"\n\nUser question: {user_message}"
    messages.append({"role": "user", "content": final_user_msg})

    messages = _enforce_total_budget(messages, HARD_MAX_TOTAL_BYTES)

    try:
        reply = call_ai(messages)
    except Exception as e:
        reply = f"⚠️ AI error: {str(e)}\n\nCheck your API key in Settings."

    reply = library_chat.scrub_paths(reply)
    reply = library_chat.scrub_sources(reply, result.get("doc_sources") or [])
    if closest_after:
        reply = reply.rstrip() + "\n\n**Closest matches in your library:**\n" + closest_after
    result["reply"] = reply
    return result
