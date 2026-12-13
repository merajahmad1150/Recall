"""
whatsapp_import.py -- turns a WhatsApp "Export chat" file into clean,
SEPARATE, searchable entries inside Recall.

Why it exists: a WhatsApp export is one giant text file where hadith,
poetry, kalaam, notes and rules all follow each other, separated only by
date stamps. If that file were stored as one document, a search for one
poem could pull in the neighbouring hadith. Here EVERY dated message
becomes its OWN small document (own file, own search/embedding entry),
so nothing can blend together.

Accepts: the .zip WhatsApp makes ("with media"), the plain .txt export,
or an .html chat saved by third-party exporters.

No Flask imports here -- app.py calls these functions.
"""
# NOTE: Urdu/Arabic letters used for matching are written as \\uXXXX escapes, so this file
# contains no right-to-left text (avoids editor/RTL problems).

import os
import re
import json
import html
import shutil
import hashlib
import zipfile
import logging
from datetime import datetime
from html.parser import HTMLParser
from typing import Dict, List, Optional, Tuple

log = logging.getLogger("recall")

from utils import paths
BASE_DIR = paths.ROOT
COLLECTIONS_DIR = paths.COLLECTIONS_DIR
RESERVED_COLLECTIONS = ("credentials", "images")

IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")
AUTO_SORT_MAP = {   # category -> collection used by "auto-sort" mode
    "Quran reference": "quran",
    "Hadith": "hadith",
    "Poetry / Kalaam": "poetry",
}
AUTO_SORT_FALLBACK = "notes"

# ── Line parsing ────────────────────────────────────────────────────
# Android: "27/06/2024, 16:20 - Name: text"   | "1/2/24, 5:04 pm - Name: text"
# iOS    : "[27/06/2024, 16:20:33] Name: text"
_STAMP_RE = re.compile(
    r"^[\u200e\u200f\u202a-\u202e]*\[?"
    r"(?P<a>\d{1,2})[/.\-](?P<b>\d{1,2})[/.\-](?P<y>\d{2,4}),?\s+"
    r"(?P<h>\d{1,2}):(?P<m>\d{2})(?::\d{2})?\s*(?P<ap>[APap]\.?[Mm]\.?)?\]?"
    r"\s*(?:-|\u2013)?\s*(?P<rest>.*)$"
)

# Phrases that only appear in WhatsApp's own notices. Used ONLY to stop a
# notice like 'You changed the subject from "A: B"' being mistaken for a
# message from a sender called 'You changed the subject from "A'.
_SYSTEM_HINTS = (
    "created group", "added you", "you were added", "changed the subject",
    "changed this group", "changed the group", "security code changed",
    "joined using", "changed their phone number", "pinned a message",
    "disappearing messages", "now an admin", "end-to-end encrypted",
)
_MEDIA_ONLY = ("<media omitted>", "<attached:", "image omitted", "video omitted",
               "audio omitted", "sticker omitted", "document omitted", "gif omitted",
               "this message was deleted", "you deleted this message", "<this message was edited>")
_ATTACHED_RE = re.compile(r"^(?P<name>.+?)\s*\(file attached\)\s*$", re.IGNORECASE)
_ATTACHED_ALT_RE = re.compile(r"<attached:\s*(?P<name>[^>]+)>", re.IGNORECASE)


class _HTMLToText(HTMLParser):
    """Minimal HTML -> text (stdlib only) for chats saved as .html."""
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article"}

    def __init__(self):
        super().__init__()
        self.parts: List[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(raw_html: str) -> str:
    p = _HTMLToText()
    p.feed(raw_html)
    p.close()
    text = html.unescape("".join(p.parts))
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text)


def decode_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16", "cp1256", "latin-1"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", errors="replace")


# ── Date format detection ───────────────────────────────────────────
def detect_day_first(lines: List[str]) -> Tuple[bool, str]:
    """Returns (day_first, how_decided). Decided from the data itself."""
    first_gt12 = second_gt12 = 0
    for line in lines:
        m = _STAMP_RE.match(line)
        if not m:
            continue
        if int(m.group("a")) > 12:
            first_gt12 += 1
        if int(m.group("b")) > 12:
            second_gt12 += 1
    if first_gt12 and not second_gt12:
        return True, f"day/month (found {first_gt12} stamp(s) with first number above 12)"
    if second_gt12 and not first_gt12:
        return False, f"month/day (found {second_gt12} stamp(s) with second number above 12)"
    if first_gt12 and second_gt12:
        return True, "mixed evidence; assuming day/month"
    return True, "no stamp above 12 to prove it; assuming day/month"


def _to_datetime(m: re.Match, day_first: bool) -> Optional[datetime]:
    a, b, y = int(m.group("a")), int(m.group("b")), int(m.group("y"))
    if y < 100:
        y += 2000
    day, month = (a, b) if day_first else (b, a)
    h, mi = int(m.group("h")), int(m.group("m"))
    ap = (m.group("ap") or "").replace(".", "").lower()
    if ap == "pm" and h < 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    try:
        return datetime(y, month, day, h, mi)
    except ValueError:
        return None


# ── Classification (a GUESS -- always labelled as such) ─────────────
_RE_HASHTAG = re.compile(r"#\w+")
_RE_URL = re.compile(r"https?://\S+")
_RE_QURAN = re.compile(
    r"[\ufd3e\ufd3f]|\b(?:surah|surat|sura|ayah|ayat|ayaat)\b|\u0633\u0648\u0631\u06c1|\u0633\u0648\u0631\u0629|\u0633\u0648\u0631\u0647|\u0622\u06cc\u062a|\u0622\u06cc\u0627\u062a|\u0622\u064a\u0629|"
    r"\bquran(?:ic)?\s*[\(\[]?\d{1,3}\s*[:\-]\s*\d{1,3}|\[\s*\d{1,3}\s*:\s*\d{1,3}\s*\]|"
    r"\(\s*\d{1,3}\s*:\s*\d{1,3}\s*\)", re.IGNORECASE)
_RE_HADITH = re.compile(
    r"\bhadith\b|\bhadees\b|\bahadees\b|\bahadith\b|\u062d\u062f\u06cc\u062b|\u062d\u062f\u064a\u062b|\u0627\u062d\u0627\u062f\u06cc\u062b|"
    r"\b(?:sahih\s+)?(?:bukhari|tirmidhi|abu\s+dawud|abudawud|ibn\s+majah|nasai|musnad)\b|"
    r"\bsahih\s+muslim\b|\bnarrated\s+by\b|(?<!\w)\u0631\u0648\u0627\u06cc\u062a(?!\w)|(?<!\w)\u0628\u062e\u0627\u0631\u06cc(?!\w)|"
    r"\u0635\u062d\u06cc\u062d\s+\u0645\u0633\u0644\u0645|(?<!\w)\u062a\u0631\u0645\u0630\u06cc(?!\w)|\u0631\u0633\u0648\u0644\s*\u0627\u0644\u0644\u06c1\s*(?:\u0635\u0644\u06cc|\ufdfa)|\(pbuh\)|\(saw\)|\ufdfa", re.IGNORECASE)
_RE_POETRY_WORD = re.compile(
    r"\bkalaam\b|\bkalam\b|\u06a9\u0644\u0627\u0645|\bnaat\b|\u0646\u0639\u062a|\bghazal\b|\u063a\u0632\u0644|\bnazm\b|(?<!\w)\u0646\u0638\u0645(?!\w)|"
    r"\bqasida\b|\bqasidah\b|\u0642\u0635\u06cc\u062f\u06c1|\bmanqabat\b|\u0645\u0646\u0642\u0628\u062a|\bhamd\b|(?<!\w)\u062d\u0645\u062f(?!\w)|"
    r"(?<!\w)\u0634\u0639\u0631(?!\w)|(?<!\w)\u0627\u0634\u0639\u0627\u0631(?!\w)|\bsher\b|\bshayari\b|\bshayri\b|\bpoem\b|\bpoetry\b",
    re.IGNORECASE)
_RE_RULES = re.compile(
    r"\brules?\b|\bregulations?\b|\bguidelines?\b|\bpolicy\b|\bterms\s+and\b|"
    r"\bnot\s+allowed\b|\bcompulsory\b|\bmandatory\b|\binstructions?\b|\bdirectives?\b|"
    r"\u0642\u0648\u0627\u0639\u062f|\u0636\u0648\u0627\u0628\u0637|(?<!\w)\u0627\u0635\u0648\u0644(?!\w)|\u0644\u0627\u0632\u0645\u06cc|\u06c1\u062f\u0627\u06cc\u0627\u062a|\u0645\u0645\u0646\u0648\u0639", re.IGNORECASE)
_RE_IMPORTANT = re.compile(
    r"\bimportant\b|\bkey\s+points?\b|\bmain\s+points?\b|\bsummary\b|\breminder\b|"
    r"\u0627\u06c1\u0645|\u0646\u06a9\u0627\u062a|\u0646\u06a9\u062a\u06c1|\u06cc\u0627\u062f\s*\u0631\u06a9\u06be\u06cc\u06ba|\u06cc\u0627\u062f\s*\u062f\u06c1\u0627\u0646\u06cc|\u062e\u0644\u0627\u0635\u06c1", re.IGNORECASE)
_RE_LISTITEM = re.compile(r"^\s*(?:\d{1,2}[\.\)]|[\-\*\u2022])\s+\S", re.MULTILINE)


def classify(body: str) -> List[str]:
    """Up to 3 labels, strongest first. Heuristic only; shown as a guess."""
    t = _RE_HASHTAG.sub(" ", body)          # '#Quran' hashtag is not a Quran reference
    t_nourl = _RE_URL.sub(" ", t)
    labels: List[str] = []
    if _RE_QURAN.search(t_nourl):
        labels.append("Quran reference")
    if _RE_HADITH.search(t_nourl):
        labels.append("Hadith")
    lines = [l.strip() for l in t_nourl.splitlines() if l.strip()]
    short = [l for l in lines if len(l) <= 55]
    sentence_ends = sum(1 for l in lines if l.endswith((".", "\u06d4", "!", "?", "\u061f", ":")))
    # verse-looking = many short lines that do NOT read as full sentences
    poem_shape = (len(lines) >= 6 and len(short) / len(lines) >= 0.8
                  and sentence_ends / len(lines) <= 0.25)
    if _RE_POETRY_WORD.search(t_nourl) or poem_shape:
        labels.append("Poetry / Kalaam")
    if _RE_RULES.search(t_nourl):
        labels.append("Regulations / instructions")
    if _RE_IMPORTANT.search(t_nourl) or len(_RE_LISTITEM.findall(t_nourl)) >= 3:
        labels.append("Important points / summary")
    stripped = _RE_URL.sub("", t).strip()
    if _RE_URL.search(body) and len(stripped) < 200:
        labels.append("Link / video share")
    if not labels:
        remaining = re.sub(r"\s+", "", t_nourl)
        labels.append("Hashtags / caption only" if (not remaining and _RE_HASHTAG.search(body))
                      else "General note")
    return labels[:3]


# ── Parsing ─────────────────────────────────────────────────────────
def parse_chat_text(text: str) -> Dict:
    """
    Splits an export into one dict per DATED message. Continuation lines
    (no stamp) stay inside the message they belong to.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    day_first, how = detect_day_first(lines)

    raw_msgs: List[Dict] = []
    cur = None
    unparsed_before_first = 0
    for line in lines:
        m = _STAMP_RE.match(line)
        if m:
            when = _to_datetime(m, day_first)
            if when is not None:
                cur = {"when": when, "first": m.group("rest"), "extra": []}
                raw_msgs.append(cur)
                continue
        if cur is not None:
            cur["extra"].append(line)
        elif line.strip():
            unparsed_before_first += 1

    entries: List[Dict] = []
    skipped = {"system": 0, "media_only": 0, "empty": 0}
    for rm in raw_msgs:
        first = rm["first"].strip()
        sender, body_first = "", first
        # "Name: text" -- the sender never contains ': ' itself in practice
        if ": " in first:
            cand, rest = first.split(": ", 1)
            if len(cand) <= 60 and not any(h in cand.lower() for h in _SYSTEM_HINTS):
                sender, body_first = cand.strip(), rest
        elif first.endswith(":"):
            sender, body_first = first[:-1].strip(), ""
        body = "\n".join([body_first] + rm["extra"]).strip("\n").rstrip()
        body = body.replace("\u200e", "").replace("\u200f", "")

        attachments: List[str] = []
        kept_lines = []
        for bl in body.split("\n"):
            am = _ATTACHED_RE.match(bl.strip()) or None
            if am:
                attachments.append(am.group("name").strip())
                continue
            for am2 in _ATTACHED_ALT_RE.finditer(bl):
                attachments.append(am2.group("name").strip())
            bl = _ATTACHED_ALT_RE.sub("", bl)
            kept_lines.append(bl)
        body = "\n".join(kept_lines).strip()

        if not sender:                 # WhatsApp's own notice (group created, etc.)
            skipped["system"] += 1
            continue
        low = body.lower().strip()
        if not body and not attachments:
            skipped["empty"] += 1
            continue
        if low in _MEDIA_ONLY and not attachments:
            skipped["media_only"] += 1
            continue
        body = re.sub(r"^<media omitted>\s*$", "", body, flags=re.IGNORECASE | re.MULTILINE).strip()
        if not body and not attachments:
            skipped["media_only"] += 1
            continue
        entries.append({"when": rm["when"], "sender": sender, "body": body, "attachments": attachments})

    return {"entries": entries, "skipped": skipped, "total_stamped": len(raw_msgs),
            "date_format": how, "day_first": day_first,
            "unparsed_before_first": unparsed_before_first}


# ── Input handling ──────────────────────────────────────────────────
def _safe_extract_zip(zip_path: str, dest_dir: str) -> List[str]:
    """Extracts without ever writing outside dest_dir (zip-slip safe)."""
    extracted = []
    root = os.path.realpath(dest_dir)
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            target = os.path.realpath(os.path.join(dest_dir, info.filename))
            if not (target == root or target.startswith(root + os.sep)):
                log.warning(f"WhatsApp import: skipped unsafe path inside zip: {info.filename!r}")
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
            extracted.append(target)
    return extracted


def load_export(upload_path: str, work_dir: str) -> Dict:
    """
    Returns {"text", "chat_file", "attach_dir", "attach_files": {lowername: path}, "source_name"}.
    Raises ValueError with a plain-English message on unusable input.
    """
    os.makedirs(work_dir, exist_ok=True)
    ext = os.path.splitext(upload_path)[1].lower()
    attach_files: Dict[str, str] = {}
    chat_file = None
    if ext == ".zip":
        files = _safe_extract_zip(upload_path, work_dir)
        for f in files:
            attach_files[os.path.basename(f).lower()] = f
        cands = [f for f in files if os.path.splitext(f)[1].lower() in (".txt", ".html", ".htm")]
        if not cands:
            raise ValueError("No chat file (.txt or .html) found inside that zip.")
        chat_file = max(cands, key=os.path.getsize)
    elif ext in (".txt", ".html", ".htm"):
        chat_file = upload_path
    else:
        raise ValueError(f"Unsupported file type '{ext}'. Use the exported .zip, .txt or .html.")

    with open(chat_file, "rb") as fh:
        raw = fh.read()
    text = decode_bytes(raw)
    if os.path.splitext(chat_file)[1].lower() in (".html", ".htm") or "<html" in text[:2000].lower():
        text = html_to_text(text)
    return {"text": text, "chat_file": chat_file, "attach_files": attach_files,
            "source_name": os.path.basename(chat_file)}


def guess_chat_name(source_name: str) -> str:
    base = os.path.splitext(source_name)[0]
    base = re.sub(r"^(whatsapp\s+chat\s+with\s+)", "", base, flags=re.IGNORECASE).strip()
    return base or "WhatsApp chat"


def slugify_ascii(name: str, fallback_seed: str = "") -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_").lower()[:30]
    if len(s) < 3:
        s = "chat_" + hashlib.sha1((fallback_seed or name).encode("utf-8")).hexdigest()[:6]
    return s


# ── Building entries ────────────────────────────────────────────────
_DAYNAME = "%A"


def build_entry_text(e: Dict, chat_name: str, labels: List[str]) -> str:
    w: datetime = e["when"]
    head = [
        "[WhatsApp entry -- this is ONE separate message, not related to other entries]",
        f"Chat: {chat_name}",
        f"Date: {w.day} {w.strftime('%B %Y')} ({w.strftime('%Y-%m-%d')}, {w.strftime('%A')})",
        f"Time: {w.strftime('%H:%M')}",
        f"From: {e['sender']}",
        f"Category (auto-guess): {', '.join(labels)}",
    ]
    if e["attachments"]:
        head.append("Attachments: " + ", ".join(e["attachments"]))
    return "\n".join(head) + "\n\n" + e["body"].strip() + "\n"


def preview(parsed: Dict) -> Dict:
    entries = parsed["entries"]
    cats: Dict[str, int] = {}
    for e in entries:
        c = classify(e["body"])[0]
        cats[c] = cats.get(c, 0) + 1
    dates = {e["when"].date() for e in entries}
    att = [a for e in entries for a in e["attachments"]]
    imgs = [a for a in att if a.lower().endswith(IMAGE_EXTS)]
    pdfs = [a for a in att if a.lower().endswith(".pdf")]
    first = min((e["when"] for e in entries), default=None)
    last = max((e["when"] for e in entries), default=None)
    return {
        "entries": len(entries), "distinct_dates": len(dates),
        "first": first.strftime("%Y-%m-%d") if first else None,
        "last": last.strftime("%Y-%m-%d") if last else None,
        "skipped": parsed["skipped"], "total_stamped": parsed["total_stamped"],
        "date_format": parsed["date_format"], "categories": cats,
        "attached_images": len(imgs), "attached_pdfs": len(pdfs),
        "longest_chars": max((len(e["body"]) for e in entries), default=0),
    }


def _safe_collection(name: str) -> str:
    name = re.sub(r"[^\w\- ]", "", name or "").strip()
    if not name or name.lower() in RESERVED_COLLECTIONS:
        raise ValueError("Pick a valid collection (that name is reserved or empty).")
    return name


def import_entries(parsed: Dict, chat_name: str, collection: str, auto_sort: bool,
                   attach_files: Optional[Dict[str, str]] = None,
                   import_pdfs: bool = False, keep_image_only: bool = False) -> Dict:
    """Writes one .txt (+ .meta.json) per message. Idempotent: re-importing the
    same export overwrites the same files instead of creating duplicates."""
    slug = slugify_ascii(chat_name)
    base_col = None if auto_sort else _safe_collection(collection)
    per_minute: Dict[str, int] = {}
    written, failed = [], []
    by_collection: Dict[str, int] = {}
    attachment_only_skipped = 0

    for e in parsed["entries"]:
        # A message that is only an attachment has no text of its own. Saving it would
        # create a header-only stub that pollutes search -- unless its image text is about
        # to be read (OCR), in which case the entry will get real content.
        if not e["body"].strip():
            has_image = any(a.lower().endswith(IMAGE_EXTS) for a in e["attachments"])
            if not (keep_image_only and has_image):
                attachment_only_skipped += 1
                log.info(f"WhatsApp import: skipped attachment-only message of {e['when']:%Y-%m-%d %H:%M} "
                         f"({', '.join(e['attachments']) or 'no file name'})")
                continue
        labels = classify(e["body"]) if e["body"].strip() else ["Image (text read by OCR)"]
        col = base_col or AUTO_SORT_MAP.get(labels[0], AUTO_SORT_FALLBACK)
        w: datetime = e["when"]
        minute_key = w.strftime("%Y-%m-%d_%H%M")
        per_minute[minute_key] = per_minute.get(minute_key, 0) + 1
        fname = f"wa_{slug}_{minute_key}_{per_minute[minute_key]:02d}.txt"
        col_path = os.path.join(COLLECTIONS_DIR, col)
        try:
            os.makedirs(col_path, exist_ok=True)
            fpath = os.path.join(col_path, fname)
            with open(fpath, "w", encoding="utf-8") as f:
                f.write(build_entry_text(e, chat_name, labels))
            meta = {
                "title": f"{chat_name} -- {w.strftime('%d %b %Y %H:%M')}",
                "source_type": "whatsapp", "source_url": None,
                "chat": chat_name, "date": w.strftime("%Y-%m-%d"), "time": w.strftime("%H:%M"),
                "category_guess": labels, "attachments": e["attachments"],
                "saved_at": datetime.now().isoformat(),
            }
            with open(os.path.join(col_path, fname[:-4] + ".meta.json"), "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, indent=2)
            written.append({"collection": col, "filename": fname, "when": w, "attachments": e["attachments"]})
            by_collection[col] = by_collection.get(col, 0) + 1
            log.info(f"WhatsApp import: wrote {col}/{fname} ({len(e['body'])} chars, {labels[0]})")
        except Exception as ex:
            log.error(f"WhatsApp import: FAILED writing {fname}: {type(ex).__name__}: {ex}", exc_info=True)
            failed.append({"filename": fname, "error": str(ex)})

    pdfs_imported, pdfs_missing = [], []
    if import_pdfs and attach_files:
        pdf_col = base_col or AUTO_SORT_FALLBACK
        os.makedirs(os.path.join(COLLECTIONS_DIR, pdf_col), exist_ok=True)
        seen = set()
        for w_ in written:
            for a in w_["attachments"]:
                if not a.lower().endswith(".pdf") or a.lower() in seen:
                    continue
                seen.add(a.lower())
                src = attach_files.get(a.lower())
                if not src:
                    pdfs_missing.append(a)
                    log.warning(f"WhatsApp import: PDF '{a}' is mentioned in the chat but not inside the zip.")
                    continue
                safe = "wa_" + slug + "_" + re.sub(r"[^\w\-_. ]", "_", a)
                try:
                    shutil.copy2(src, os.path.join(COLLECTIONS_DIR, pdf_col, safe))
                    pdfs_imported.append(safe)
                    log.info(f"WhatsApp import: copied attached PDF -> {pdf_col}/{safe}")
                except Exception as ex:
                    log.error(f"WhatsApp import: could not copy PDF {a}: {ex}", exc_info=True)
                    failed.append({"filename": a, "error": str(ex)})

    return {"written": written, "failed": failed, "by_collection": by_collection,
            "attachment_only_skipped": attachment_only_skipped,
            "pdfs_imported": pdfs_imported, "pdfs_missing": pdfs_missing}


def append_image_text(collection: str, filename: str, image_name: str, text: str) -> None:
    """Adds OCR text of an attached image to the SAME entry file (never a new one)."""
    path = os.path.join(COLLECTIONS_DIR, collection, filename)
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"\n[Text read from attached image {image_name}]\n{text.strip()}\n")
