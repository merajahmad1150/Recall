"""
util_names.py -- one place that turns ANY name into a safe, English-only
(ASCII) file or folder name.

Why: names containing Urdu/Hindi/Arabic letters crash subprocess calls and
some Windows tools with encoding errors. The old code used the regex
[^\\w...], but in Python 3 the \\w class also lets non-English LETTERS
through, so such names were kept as they were. These helpers drop every
non-ASCII character. If nothing readable is left (a name that was fully in
another script) a short stable code made from the original name is used, so
the same input always gives the same output.
"""

import os
import re
import hashlib
import unicodedata


def _ascii_only(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    return text.encode("ascii", "ignore").decode("ascii")


def _short_code(text: str) -> str:
    return hashlib.sha1((text or "").encode("utf-8", "ignore")).hexdigest()[:8]


def ascii_filename(name: str, default_prefix: str = "file", max_stem: int = 80) -> str:
    """'My Notes.PDF' -> 'My Notes.pdf'. Fully non-English stems -> 'file_1a2b3c4d.pdf'."""
    name = (name or "").replace("\\", "/").split("/")[-1]
    stem, ext = os.path.splitext(name)
    ext = re.sub(r"[^a-z0-9]", "", _ascii_only(ext).lower())
    clean = re.sub(r"[^A-Za-z0-9\-_. ]", "_", _ascii_only(stem))
    clean = re.sub(r"_{2,}", "_", clean).strip(" ._")
    if len(re.sub(r"[^A-Za-z0-9]", "", clean)) < 1:
        clean = f"{default_prefix}_{_short_code(stem or name)}"
    clean = clean[:max_stem].rstrip(" ._") or f"{default_prefix}_{_short_code(name)}"
    return f"{clean}.{ext}" if ext else clean


def ascii_name(name: str, default_prefix: str = "item", max_len: int = 40) -> str:
    """For folder / collection names (no dots, no extension handling)."""
    clean = re.sub(r"[^A-Za-z0-9\- ]", "", _ascii_only(name)).strip()
    if not clean:
        return f"{default_prefix}_{_short_code(name)}" if (name or "").strip() else ""
    return clean[:max_len].strip()
