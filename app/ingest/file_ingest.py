"""file_ingest.py -- puts one file (downloaded from a website, a Google Drive folder or a folder on this PC)
into the Recall library, whatever it is. Nothing is ever deleted from the source.

    PDF                 -> collection (searchable; scanned ones can be read with Gemini OCR later)
    TXT / MD            -> text document (permanent via the ledger)
    DOCX PPTX XLSX CSV HTML RTF -> text is extracted into a text document; the original is kept in
                           data\\imported_files\\<collection>
    images              -> Recall's image library (OCR them later on the Gemini OCR page)
    audio / video       -> original kept in data\\media\\<collection>; transcribed with Whisper if asked
    anything else       -> original kept in data\\imported_files\\<collection>
"""
import os
import re
import shutil
import zipfile
import logging
import html as _html
from typing import Dict, Optional

from utils import paths
from utils import util_names

log = logging.getLogger("recall")
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff")
AUDIO_EXT = (".mp3", ".wav", ".m4a", ".aac", ".ogg", ".opus", ".flac", ".wma")
VIDEO_EXT = (".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".flv", ".wmv", ".3gp")
TEXT_EXT = (".txt", ".md")
DOC_EXT = (".docx", ".pptx", ".xlsx", ".csv", ".html", ".htm", ".rtf")
IMPORTED_DIR = os.path.join(paths.DATA, "imported_files")
MEDIA_DIR = os.path.join(paths.DATA, "media")


def _xml_text(xml: str) -> str:
    xml = re.sub(r"</w:p>|</a:p>|<w:br/>|</row>", "\n", xml)
    xml = re.sub(r"<w:tab/>|</c>", "\t", xml)
    return _html.unescape(re.sub(r"<[^>]+>", "", xml))


def _docx(path: str) -> str:
    with zipfile.ZipFile(path) as z:
        return _xml_text(z.read("word/document.xml").decode("utf-8", "ignore"))


def _pptx(path: str) -> str:
    out = []
    with zipfile.ZipFile(path) as z:
        names = sorted((n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)),
                       key=lambda n: int(re.findall(r"\d+", n)[0]))
        for i, n in enumerate(names, 1):
            out.append(f"--- Slide {i} ---\n" + _xml_text(z.read(n).decode("utf-8", "ignore")))
    return "\n".join(out)


def _xlsx(path: str) -> str:
    with zipfile.ZipFile(path) as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            sx = z.read("xl/sharedStrings.xml").decode("utf-8", "ignore")
            shared = [_html.unescape(re.sub(r"<[^>]+>", "", m)) for m in re.findall(r"<si>(.*?)</si>", sx, re.S)]
        out = []
        for n in sorted(x for x in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", x)):
            out.append(f"--- {os.path.basename(n)} ---")
            sx = z.read(n).decode("utf-8", "ignore")
            for row in re.findall(r"<row[^>]*>(.*?)</row>", sx, re.S):
                cells = []
                for attrs, inner in re.findall(r"<c([^>]*)>(.*?)</c>", row, re.S):
                    v = re.search(r"<v>(.*?)</v>", inner, re.S)
                    if not v:
                        t = re.search(r"<t[^>]*>(.*?)</t>", inner, re.S)
                        cells.append(_html.unescape(t.group(1)) if t else "")
                    elif 't="s"' in attrs and v.group(1).isdigit() and int(v.group(1)) < len(shared):
                        cells.append(shared[int(v.group(1))])
                    else:
                        cells.append(v.group(1))
                out.append(" | ".join(cells))
    return "\n".join(out)


def _html_file(path: str) -> str:
    raw = open(path, "r", encoding="utf-8", errors="ignore").read()
    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(raw, "html.parser")
        for t in soup(["script", "style", "noscript"]):
            t.decompose()
        return re.sub(r"\n{3,}", "\n\n", soup.get_text("\n"))
    except Exception:
        return re.sub(r"<[^>]+>", " ", raw)


def _rtf(path: str) -> str:
    raw = open(path, "r", encoding="utf-8", errors="ignore").read()
    raw = re.sub(r"\\'([0-9a-f]{2})", lambda m: bytes([int(m.group(1), 16)]).decode("cp1252", "ignore"), raw)
    raw = re.sub(r"\\par[d]?", "\n", raw)
    raw = re.sub(r"\\[a-z]+-?\d* ?|[{}]", "", raw)
    return raw


def extract_text(path: str) -> Optional[str]:
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext in TEXT_EXT or ext == ".csv":
            for enc in ("utf-8-sig", "utf-16", "cp1256", "cp1252"):
                try:
                    return open(path, "r", encoding=enc).read()
                except Exception:
                    continue
            return open(path, "r", encoding="utf-8", errors="ignore").read()
        if ext == ".docx":
            return _docx(path)
        if ext == ".pptx":
            return _pptx(path)
        if ext == ".xlsx":
            return _xlsx(path)
        if ext in (".html", ".htm"):
            return _html_file(path)
        if ext == ".rtf":
            return _rtf(path)
    except Exception as e:
        log.warning(f"INGEST could not read text from '{os.path.basename(path)}': {type(e).__name__}: {e}")
    return None


def _unique(dirpath: str, name: str) -> str:
    os.makedirs(dirpath, exist_ok=True)
    base, ext = os.path.splitext(name)
    cand, n = name, 2
    while os.path.exists(os.path.join(dirpath, cand)):
        cand = f"{base}_{n}{ext}"
        n += 1
    return cand


def _same_file(a: str, b: str) -> bool:
    try:
        return os.path.getsize(a) == os.path.getsize(b) and open(a, "rb").read() == open(b, "rb").read()
    except Exception:
        return False


def _write_meta(collection: str, filename: str, title: str, source_url: str, source_type: str) -> None:
    import json
    import time
    base = os.path.splitext(filename)[0]
    p = os.path.join(paths.COLLECTIONS_DIR, collection, f"{base}.meta.json")
    try:
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"title": title, "source_url": source_url, "source_type": source_type,
                       "date_saved": time.strftime("%Y-%m-%d")}, f, ensure_ascii=False)
    except Exception:
        pass


def ingest_file(path: str, collection: str, source_label: str = "", source_url: str = "",
                transcribe: bool = False, language: Optional[str] = None, say=lambda m: None) -> Dict:
    """Returns {"kind": ..., "ok": bool, "name": ..., "note": ...}."""
    from core import search as S
    name = os.path.basename(path)
    ext = os.path.splitext(name)[1].lower()
    safe = util_names.ascii_filename(name, default_prefix="file")
    try:
        if ext in TEXT_EXT or ext in DOC_EXT:
            text = extract_text(path)
            if text and text.strip():
                title = os.path.splitext(name)[0]
                tname = os.path.splitext(safe)[0]
                header = f"Title: {title}\n" + (f"Source: {source_url or source_label}\n" if (source_url or source_label) else "") + "\n"
                body = text if ext in TEXT_EXT else header + text
                col_dir = os.path.join(paths.COLLECTIONS_DIR, collection)
                existing = os.path.join(col_dir, tname + ".txt")
                if os.path.exists(existing) and open(existing, "r", encoding="utf-8", errors="ignore").read() == body:
                    return {"kind": "text", "ok": True, "name": tname + ".txt", "note": "already in the library"}
                k, nm = 2, tname
                while os.path.exists(os.path.join(col_dir, nm + ".txt")) and \
                        open(os.path.join(col_dir, nm + ".txt"), "r", encoding="utf-8", errors="ignore").read() != body:
                    nm = f"{tname}_{k}"
                    k += 1
                if S.add_document(collection, nm, body, source="import"):
                    _write_meta(collection, nm + ".txt", title, source_url or source_label, "imported_file")
                    if ext in DOC_EXT:                                        # keep the original, too
                        d = os.path.join(IMPORTED_DIR, collection)
                        shutil.copy2(path, os.path.join(d, _unique(d, safe)))
                    return {"kind": "text", "ok": True, "name": nm + ".txt", "note": f"{len(text)} characters"}
                return {"kind": "text", "ok": False, "name": name, "note": "save failed"}
            # unreadable / empty: keep the original
            d = os.path.join(IMPORTED_DIR, collection)
            shutil.copy2(path, os.path.join(d, _unique(d, safe)))
            return {"kind": "other", "ok": True, "name": safe, "note": "no text found; original kept"}
        if ext == ".pdf":
            col_dir = os.path.join(paths.COLLECTIONS_DIR, collection)
            os.makedirs(col_dir, exist_ok=True)
            if os.path.exists(os.path.join(col_dir, safe)) and _same_file(path, os.path.join(col_dir, safe)):
                return {"kind": "pdf", "ok": True, "name": safe, "note": "already in the library"}
            nm = _unique(col_dir, safe)
            shutil.copy2(path, os.path.join(col_dir, nm))
            _write_meta(collection, nm, os.path.splitext(name)[0], source_url or source_label, "imported_file")
            return {"kind": "pdf", "ok": True, "name": nm, "note": "PDF saved"}
        if ext in IMAGE_EXT:
            from ingest import images
            dest = util_names.ascii_filename(name, default_prefix="image")
            dst = os.path.join(images.IMAGES_DIR, dest)
            if os.path.exists(dst) and _same_file(path, dst):
                return {"kind": "image", "ok": True, "name": dest, "note": "already in the library"}
            dest = _unique(images.IMAGES_DIR, dest)
            r = images.save_image_from_path(path, dest, note=("From " + (source_url or source_label)).strip())
            return {"kind": "image", "ok": bool(r.get("success")), "name": dest, "note": "image saved (OCR it on the Gemini OCR page)"}
        if ext in AUDIO_EXT + VIDEO_EXT:
            d = os.path.join(MEDIA_DIR, collection)
            nm = _unique(d, safe)
            shutil.copy2(path, os.path.join(d, nm))
            if transcribe:
                from ingest import media_ingest
                say(f"transcribing {name} with Whisper (slow on this PC) ...")
                r = media_ingest.ingest_local_media(os.path.join(d, nm), collection, language=language)
                if r.get("success"):
                    return {"kind": "media", "ok": True, "name": nm, "note": "saved and transcribed"}
                return {"kind": "media", "ok": True, "name": nm, "note": f"saved; not transcribed ({r.get('error')})"}
            return {"kind": "media", "ok": True, "name": nm, "note": "saved (not transcribed)"}
        d = os.path.join(IMPORTED_DIR, collection)
        nm = _unique(d, safe)
        shutil.copy2(path, os.path.join(d, nm))
        return {"kind": "other", "ok": True, "name": nm, "note": "kept as an original file"}
    except Exception as e:
        log.warning(f"INGEST failed for '{name}': {type(e).__name__}: {e}", exc_info=True)
        return {"kind": "error", "ok": False, "name": name, "note": f"{type(e).__name__}: {e}"}


def ingest_tree(root: str, collection: str, job, source_label: str = "", transcribe: bool = False,
                language: Optional[str] = None) -> None:
    """Imports every file below `root` (subfolders included). Never modifies or deletes the source."""
    files = []
    for dp, _dn, fns in os.walk(root):
        for fn in fns:
            files.append(os.path.join(dp, fn))
    job.say(f"{len(files)} file(s) found")
    for i, p in enumerate(sorted(files), 1):
        job.check_cancel()
        r = ingest_file(p, collection, source_label=source_label, transcribe=transcribe, language=language, say=job.say)
        job.count(r["kind"] if r["ok"] else "failed")
        job.say(f"{i}/{len(files)} {os.path.basename(p)} -> {r['kind']}: {r['note']}", "info" if r["ok"] else "warning")
        if r["ok"] and r["kind"] == "media" and "not transcribed" in r["note"]:
            job.extra.setdefault("untranscribed", []).append(r["name"])
    if job.extra.get("untranscribed"):
        from core import search as S
        names = job.extra["untranscribed"]
        S.add_document(collection, "Audio and video files (not yet transcribed)",
                       "Title: Audio and video files saved without a transcript\n"
                       + (f"Source: {source_label}\n" if source_label else "") + "\n" + "\n".join(f"- {n}" for n in names) + "\n",
                       source="import")
        job.say(f"{len(names)} audio/video file(s) were saved without a transcript; they are listed in a document")
