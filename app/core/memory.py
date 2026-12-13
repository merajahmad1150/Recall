"""memory.py -- persistent AI memory: rules, facts, preferences, and
learned corrections (see add_correction / get_relevant_corrections)."""
import os, re, json
from datetime import datetime
from typing import List, Dict

from utils import paths
MEMORY_FILE = paths.MEMORY_FILE
DEFAULT = {"rules": [], "facts": {}, "preferences": {}, "recent_topics": [], "corrections": []}

_STOPWORDS = {
    "the","a","an","is","are","was","were","be","been","being","to","of","in","on","at","for",
    "with","and","or","but","not","this","that","these","those","it","its","i","you","he","she",
    "they","we","what","which","who","whom","how","why","when","where","do","does","did","can",
    "could","would","should","will","shall","about","from","as","by","if","so","no","yes",
}

def _keywords(text: str) -> set:
    words = re.findall(r"[a-zA-Z0-9']+", text.lower())
    return {w for w in words if len(w) > 2 and w not in _STOPWORDS}


def _levenshtein_ratio(a: str, b: str) -> float:
    """Small standalone copy of precise_extract's fuzzy-ratio fallback
    (0-100 scale) -- duplicated rather than imported to avoid a
    memory.py <-> chat_engine.py <-> precise_extract.py import cycle
    (chat_engine imports memory at module load time)."""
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

def _migrate_old_rules(mem: dict) -> dict:
    changed = False
    new_rules = []
    for r in mem.get("rules", []):
        if isinstance(r, str):
            new_rules.append({"text": r, "saved_at": ""}); changed = True
        else:
            new_rules.append(r)
    if changed:
        mem["rules"] = new_rules
        save(mem)
    return mem

def load() -> dict:
    if not os.path.exists(MEMORY_FILE):
        return dict(DEFAULT)
    try:
        with open(MEMORY_FILE, encoding="utf-8") as f:
            mem = json.load(f)
        for key in DEFAULT:
            if key not in mem:
                mem[key] = DEFAULT[key]
        return _migrate_old_rules(mem)
    except Exception:
        return dict(DEFAULT)

def save(mem: dict):
    with open(MEMORY_FILE, "w", encoding="utf-8") as f:
        json.dump(mem, f, ensure_ascii=False, indent=2)

def add_rule(rule: str):
    mem = load()
    rule = rule.strip()
    existing = [r["text"] if isinstance(r, dict) else r for r in mem["rules"]]
    if rule and rule not in existing:
        mem["rules"].append({"text": rule, "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M")})
        save(mem)

def add_fact(key: str, value: str):
    mem = load()
    mem["facts"][key.lower().strip()] = value.strip()
    save(mem)

def set_preference(key: str, value: str):
    mem = load()
    mem["preferences"][key.lower().strip()] = value.strip()
    save(mem)

def remove_rule(index: int) -> bool:
    mem = load()
    if 0 <= index < len(mem["rules"]):
        mem["rules"].pop(index); save(mem); return True
    return False

def clear_all():
    save(dict(DEFAULT))

def add_correction(mistake_context: str, correction_text: str, topic_hint: str = "") -> None:
    """
    Learned from a real mistake: `mistake_context` is (a trimmed
    excerpt of) what Recall said, `correction_text` is what the user
    said to correct it. Retrieved later via keyword overlap so a
    similar future question doesn't repeat the same mistake -- see
    get_relevant_corrections(). Deduplicates near-identical corrections
    so repeatedly correcting the same thing doesn't pile up duplicates.
    """
    mem = load()
    correction_text = correction_text.strip()
    mistake_context = mistake_context.strip()
    if not correction_text:
        return
    for c in mem["corrections"]:
        if c.get("correction", "").strip().lower() == correction_text.lower():
            c["seen_count"] = c.get("seen_count", 1) + 1
            c["last_seen"] = datetime.now().strftime("%Y-%m-%d %H:%M")
            save(mem)
            return
    mem["corrections"].append({
        "mistake_context": mistake_context[:600],
        "correction": correction_text[:600],
        "topic_hint": topic_hint[:200],
        "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "seen_count": 1,
    })
    # Cap the store so it can't grow unbounded -- keep the most recent.
    if len(mem["corrections"]) > 500:
        mem["corrections"] = mem["corrections"][-500:]
    save(mem)

def get_relevant_corrections(query: str, max_n: int = 3) -> List[Dict]:
    """
    Retrieval has two tiers: exact keyword overlap first (fast, and
    fine for normal text), then a fuzzy fallback if that finds nothing
    -- because exact word matching breaks down badly on heavily
    misspelled/phonetic Roman Urdu ("Sample Writerr" vs "Sample Writer"
    share zero exact keywords despite being the same word), which was
    silently preventing a learned correction from ever being recognized
    as relevant to a later, differently-misspelled version of the same
    question.
    """
    mem = load()
    corrections = mem.get("corrections", [])
    if not corrections:
        return []

    q_words = _keywords(query)
    scored = []
    if q_words:
        for c in corrections:
            c_words = _keywords(c.get("correction", "") + " " + c.get("mistake_context", "") + " " + c.get("topic_hint", ""))
            overlap = len(q_words & c_words)
            if overlap > 0:
                scored.append((overlap, c))
    if scored:
        scored.sort(key=lambda x: x[0], reverse=True)
        return [c for _, c in scored[:max_n]]

    # Nothing shared even one exact keyword -- try fuzzy instead of
    # giving up. Threshold is deliberately generous (55) since this is
    # only a memory-retrieval aid (worst case: an irrelevant learned
    # correction gets mentioned, which is low-stakes) rather than
    # something presented as a certain match.
    fuzzy_scored = []
    for c in corrections:
        text = c.get("correction", "") + " " + c.get("mistake_context", "") + " " + c.get("topic_hint", "")
        score = _levenshtein_ratio(query, text[:len(query) * 2])
        if score >= 55:
            fuzzy_scored.append((score, c))
    fuzzy_scored.sort(key=lambda x: x[0], reverse=True)
    return [c for _, c in fuzzy_scored[:max_n]]

def list_corrections() -> List[Dict]:
    return load().get("corrections", [])

def remove_correction(index: int) -> bool:
    mem = load()
    if 0 <= index < len(mem["corrections"]):
        mem["corrections"].pop(index); save(mem); return True
    return False

def to_system_text(mem: dict) -> str:
    parts = []
    if mem.get("rules"):
        parts.append("THINGS I MUST REMEMBER (saved permanently by the user):")
        for r in mem["rules"]:
            text = r["text"] if isinstance(r, dict) else r
            parts.append(f"  - {text}")
    if mem.get("facts"):
        parts.append("FACTS ABOUT THE USER:")
        for k,v in mem["facts"].items():
            parts.append(f"  - {k}: {v}")
    if mem.get("preferences"):
        parts.append("USER PREFERENCES:")
        for k,v in mem["preferences"].items():
            parts.append(f"  - {k}: {v}")
    return "\n".join(parts)

def detect_memory_command(message: str):
    m = message.strip()
    ml = m.lower()
    triggers = [
        ("memorize this: ",         "add_rule"),
        ("memorize: ",               "add_rule"),
        ("memorize that ",           "add_rule"),
        ("save this permanently: ",  "add_rule"),
        ("save permanently: ",       "add_rule"),
        ("save this to memory: ",    "add_rule"),
        ("remember this permanently: ", "add_rule"),
        ("remember that ", "add_rule"),
        ("remember: ",     "add_rule"),
        ("always ",        "add_rule"),
        ("never ",         "add_rule"),
        ("my name is ",    "fact_name"),
        ("i live in ",     "fact_location"),
        ("i am ",          "fact_self"),
        ("forget everything", "clear"),
    ]
    # Soft triggers ("I am ...", "always ...", "never ...", "I live in ...", "my name is ...") only count for SHORT
    # plain statements. A long message that explains a situation ("I am writing a talk and I need ...") or asks for
    # something was being saved as a memory and answered with "Noted", without any search.
    soft = {"always ", "never ", "my name is ", "i live in ", "i am "}
    request_words = re.compile(r"\b(need|want|wanted|looking|look for|find|explain|tell|please|help|search|show|give|"
                               r"how|what|why|who|where|when|which|can you|could you|would you|write|make|talk|"
                               r"about|information|details|understand|know)\b|\?", re.I)
    for prefix, cmd in triggers:
        if ml.startswith(prefix):
            if prefix in soft and (len(m.split()) > 9 or request_words.search(m)):
                return None, None
            return cmd, m[len(prefix):]
    if ml in ("what do you remember?", "what do you know about me?",
              "show memory", "show my memory", "list memories"):
        return "show", None
    return None, None
