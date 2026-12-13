"""
research.py -- how hard Recall works on a question (the "research level" slider in the chat).

  1 Quick      3 passages, no extra steps                           ~ 1 AI request,   seconds
  2 Normal     6 passages; long messages are first understood       ~ 1-2 requests
  3 Deep       12 passages, every spelling, understanding + other-language search   ~ 2-3 requests
  4 Thorough   up to 30 passages, read in parts, notes collected, then a long answer ~ 4-8 requests
  5 Maximum    up to 80 passages, 3 search rewrites, everything read in parts, a long complete answer
               -- takes as long as it needs (minutes) and uses the most requests

Level 4-5 work like a researcher: find -> read every found passage in small batches -> keep exact notes ->
write the answer from the notes. Nothing large is ever sent in one piece.
"""
import re
import json
import logging
from typing import Dict, List, Tuple

from core import catalog
from core import textnorm
from utils import progress

log = logging.getLogger("recall")

LEVELS = {
    1: {"name": "Quick", "passages": 3, "chars": 1800, "understand": False, "expand": False, "extreme": False, "notes": False, "rewrites": 0},
    2: {"name": "Normal", "passages": 6, "chars": 2400, "understand": "long", "expand": "auto", "extreme": False, "notes": False, "rewrites": 0},
    3: {"name": "Deep", "passages": 12, "chars": 3000, "understand": True, "expand": True, "extreme": True, "notes": False, "rewrites": 2},
    4: {"name": "Thorough", "passages": 30, "chars": 3000, "understand": True, "expand": True, "extreme": True, "notes": True,
        "rewrites": 3, "batch_chars": 7000, "max_batches": 5},
    5: {"name": "Maximum", "passages": 80, "chars": 3500, "understand": True, "expand": True, "extreme": True, "notes": True,
        "rewrites": 4, "batch_chars": 7000, "max_batches": 14},
}


def config(level) -> Dict:
    try:
        lv = max(1, min(5, int(level)))
    except Exception:
        lv = 2
    return dict(LEVELS[lv], level=lv)


def estimate_requests(level: int, message_len: int = 100) -> str:
    c = config(level)
    n = 1 + (1 if c["understand"] is True else 0) + (1 if c["expand"] is True else 0)
    if c["notes"]:
        n += c["max_batches"]
    return f"about {n}" if not c["notes"] else f"up to {n}"


# ── understanding a long message ─────────────────────────────────────
_SYS = "You turn a user's message into search instructions for a library of Urdu, Arabic, Hindi and English texts. Output only valid JSON."
_PROMPT = (
    "The user wrote this to a search assistant:\n\"\"\"{m}\"\"\"\n\n"
    "Work out what they actually want to find. Answer ONLY JSON like:\n"
    '{{"intent": "one short sentence", "names": ["people / places / books named"], "keywords": ["up to 8 key words, '
    'including common Roman-Urdu spellings"], "queries": ["{n} short search queries (2-6 words) that would find it"]}}')


def rule_understand(message: str) -> Dict:
    words = catalog.query_words(message)
    quoted = re.findall(r"[\"“'«]([^\"”'»]{3,60})[\"”'»]", message)
    caps = re.findall(r"\b(?:[A-Z][a-zA-Z'’-]+(?:\s+(?:e|o|ul|al|ki|ka|of|bin|ibn)?\s*[A-Z][a-zA-Z'’-]+)+)\b", message)
    queries = []
    for q in quoted + caps:
        if q not in queries:
            queries.append(q.strip())
    if words:
        queries.append(" ".join(words[:8]))
    return {"intent": "", "names": list(dict.fromkeys(caps)), "keywords": words[:10], "queries": queries[:4]}


def understand(message: str, n_queries: int = 3) -> Dict:
    key = "und:" + textnorm.normalize(message)[:300]
    hit = catalog.qcache_get(key)
    if hit is not None:
        return hit
    base = rule_understand(message)
    try:
        from ai import chat_engine
        raw = chat_engine.call_gemini_text_task(_PROMPT.format(m=message[:1500].replace('"""', "'"), n=n_queries), _SYS,
                                                raise_on_limit=True)
        if raw and not raw.startswith("\u26a0"):
            raw = re.sub(r"^```\w*\n|\n```$", "", raw.strip())
            d = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
            out = {"intent": str(d.get("intent", ""))[:200], "names": [str(x) for x in d.get("names", [])][:6],
                   "keywords": [str(x) for x in d.get("keywords", [])][:10],
                   "queries": [str(x) for x in d.get("queries", [])][:5] or base["queries"]}
            catalog.qcache_set(key, out)
            log.info(f"RESEARCH understood {message[:50]!r}: {out['queries']}")
            return out
    except Exception as e:
        log.info(f"RESEARCH understanding fell back to rules ({type(e).__name__})")
    return base


# ── retrieve with the level's strength ───────────────────────────────
def retrieve(message: str, collection: str, cfg: Dict) -> Tuple[List[Dict], Dict]:
    from core import library_chat
    info: Dict = {"stages": {}, "queries": [], "expanded": []}
    long_msg = len(catalog.query_words(message)) >= 9 or len(message) > 140
    use_und = cfg["understand"] is True or (cfg["understand"] == "long" and long_msg)
    queries = []
    if use_und:
        progress.say("Understanding what you are asking ...")
        und = understand(message, n_queries=max(2, cfg["rewrites"] or 2))
        queries = und["queries"][: max(1, cfg["rewrites"] or 2)]
        info["understood"] = und
    first, _ = library_chat.retrieve(message if not use_und or len(catalog.query_words(message)) <= 8 else " ".join(catalog.query_words(message)[:8]),
                                     collection, allow_expand=False, extreme=cfg["extreme"], limit=cfg["passages"] * 2)
    merged: Dict[int, Dict] = {h["unit_id"]: h for h in first}
    info["queries"] = queries
    for q in queries:
        progress.say(f"Searching: {q} ...")
        hs, _ = library_chat.retrieve(q, collection, allow_expand=False, extreme=cfg["extreme"], limit=cfg["passages"] * 2)
        for h in hs:
            if h["unit_id"] in merged:
                merged[h["unit_id"]]["score"] += 4.0               # found by more than one wording
            else:
                h["score"] *= 0.96
                merged[h["unit_id"]] = h
    hits = sorted(merged.values(), key=lambda r: r["score"], reverse=True)
    top = hits[0]["score"] if hits else 0
    # other languages: an English question whose answer is Arabic / Urdu / Hindi text
    if cfg["expand"] is True or (cfg["expand"] == "auto" and top < library_chat.STRONG and (library_chat.is_english_like(message) or top < library_chat.WEAK)):
        progress.say("Looking for the same thing in other languages ...")
        terms = library_chat.expand_query(message)
        if terms:
            info["expanded"] = terms
            hs, _ = library_chat.retrieve(" ".join(terms), collection, allow_expand=False, extreme=cfg["extreme"], limit=cfg["passages"] * 2)
            by = {h["unit_id"]: h for h in hits}
            for h in hs:
                h["score"] *= 0.92
                if h["unit_id"] not in by or by[h["unit_id"]]["score"] < h["score"]:
                    by[h["unit_id"]] = h
            hits = sorted(by.values(), key=lambda r: r["score"], reverse=True)
    return hits[: cfg["passages"] * 2], info


# ── reading everything found (levels 4-5) ────────────────────────────
_NOTE_SYS = "You extract facts from texts for a researcher. You never invent anything and never change quotations."
_NOTE_PROMPT = (
    "QUESTION / TOPIC: {q}\n\nBelow are passages from the user's own library (Urdu, Arabic, Hindi, English, Roman Urdu). "
    "Extract EVERY detail that helps answer the question or relates to the topic: facts, explanations, names, dates, "
    "Quran / Hadith references, poems or lines (copy quotations EXACTLY as written, in their original script), and what "
    "each says. Write short bullet notes. Do not repeat yourself. If nothing is relevant write NONE.\n\n{p}")


def make_notes(message: str, passages: List[str], cfg: Dict) -> str:
    """Reads the passages in small batches and returns the collected notes."""
    from ai import chat_engine
    batches, cur, size = [], [], 0
    for p in passages:
        if size + len(p) > cfg["batch_chars"] and cur:
            batches.append(cur)
            cur, size = [], 0
        cur.append(p)
        size += len(p)
    if cur:
        batches.append(cur)
    batches = batches[: cfg["max_batches"]]
    notes = []
    for i, b in enumerate(batches, 1):
        progress.say(f"Reading part {i} of {len(batches)} ...")
        try:
            out = chat_engine.call_gemini_text_task(_NOTE_PROMPT.format(q=message[:600], p="\n\n---\n\n".join(b)), _NOTE_SYS,
                                                    raise_on_limit=False)
        except Exception as e:
            log.info(f"RESEARCH notes batch {i} failed: {type(e).__name__}")
            continue
        if out and not out.startswith("\u26a0") and out.strip().upper() != "NONE":
            notes.append(out.strip())
    log.info(f"RESEARCH read {len(passages)} passage(s) in {len(batches)} part(s) -> {len(notes)} set(s) of notes")
    return "\n\n".join(notes)
