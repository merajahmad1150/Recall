"""
recovery.py -- brings back older text that was replaced or lost.

Where old text still exists
    data\\text_cache\\*.json          every PDF extraction ever made (old ones are never overwritten
                                      by name; a re-OCR writes a newer file but the old one stays)
    data\\ocr_store\\...prev.json     the OCR text before the last re-read
    collections\\images\\*.txt.prev   image text before the last re-read
    data\\versions\\                  everything Recall has replaced since this version

What it does (additive only -- it NEVER deletes or overwrites anything)
    * a document whose file/text is gone      -> restored as a normal text document in its collection
    * a document whose old text differs from the new one -> the OLD text is added next to it as
      '<name> (old text).txt', so both are searchable, and the new extraction is untouched.
    * identical text (same words) is skipped, so nothing is duplicated.
"""
import os
import re
import json
import time
import hashlib
import logging
from typing import Dict, List, Tuple

from utils import paths
from core import textnorm
from utils import util_names

log = logging.getLogger("recall")
import threading
_RUN_LOCK = threading.RLock()
REPORT = os.path.join(paths.RECOVERED_DIR, "_recovery_report.json")


def _fp(text: str) -> str:
    n = re.sub(r"\s+", "", textnorm.normalize(text))
    return hashlib.sha1(n.encode("utf-8")).hexdigest()


def _split_source(src: str) -> Tuple[str, str]:
    s = (src or "").replace("\\", "/")
    m = re.search(r"collections/([^/]+)/([^/]+)$", s)
    return (m.group(1), m.group(2)) if m else ("", os.path.basename(s))


def _similar(a: str, b: str) -> bool:
    """True when b already contains (almost) everything in a -- by sampled word runs."""
    wa = textnorm.words_of(a)
    if len(wa) < 12:
        return True
    wb = " " + " ".join(textnorm.words_of(b)) + " "
    step = max(1, len(wa) // 60)
    hit = tot = 0
    for i in range(0, len(wa) - 4, step):
        tot += 1
        if " " + " ".join(wa[i:i + 4]) + " " in wb:
            hit += 1
    return tot == 0 or hit / tot >= 0.6


def _candidates() -> List[Dict]:
    out = []
    # 1. cached PDF extractions
    if os.path.isdir(paths.TEXT_CACHE_DIR):
        for fn in os.listdir(paths.TEXT_CACHE_DIR):
            if not fn.endswith(".json"):
                continue
            try:
                with open(os.path.join(paths.TEXT_CACHE_DIR, fn), "r", encoding="utf-8") as f:
                    d = json.load(f)
                col, name = _split_source(d.get("source", ""))
                if d.get("text", "").strip() and name:
                    out.append({"col": col, "name": name, "text": d["text"], "from": "text_cache/" + fn})
            except Exception:
                continue
    # 1b. cache folders set aside by "re-read all PDFs"
    if os.path.isdir(paths.VERSIONS_DIR):
        for sub in os.listdir(paths.VERSIONS_DIR):
            sp = os.path.join(paths.VERSIONS_DIR, sub)
            if sub.startswith("_text_cache_") and os.path.isdir(sp):
                for fn in os.listdir(sp):
                    try:
                        with open(os.path.join(sp, fn), "r", encoding="utf-8") as f:
                            d = json.load(f)
                        col, name = _split_source(d.get("source", ""))
                        if d.get("text", "").strip() and name:
                            out.append({"col": col, "name": name, "text": d["text"], "from": f"versions/{sub}/{fn}"})
                    except Exception:
                        continue
    # 2. previous OCR sidecars
    if os.path.isdir(paths.OCR_STORE_DIR):
        for col in os.listdir(paths.OCR_STORE_DIR):
            cp = os.path.join(paths.OCR_STORE_DIR, col)
            if not os.path.isdir(cp):
                continue
            for fn in os.listdir(cp):
                if fn.endswith(".prev.json"):
                    try:
                        with open(os.path.join(cp, fn), "r", encoding="utf-8") as f:
                            d = json.load(f)
                        txt = "\n\n".join((p or "").strip() for p in d.get("pages", []) if (p or "").strip())
                        if txt:
                            out.append({"col": col, "name": fn[:-len(".prev.json")], "text": txt, "from": f"ocr_store/{col}/{fn}"})
                    except Exception:
                        continue
    # 3. image text backups (.txt.prev)
    imgdir = os.path.join(paths.COLLECTIONS_DIR, "images")
    if os.path.isdir(imgdir):
        for fn in os.listdir(imgdir):
            if fn.endswith(".txt.prev"):
                try:
                    with open(os.path.join(imgdir, fn), "r", encoding="utf-8", errors="ignore") as f:
                        out.append({"col": "images", "name": fn[:-5], "text": f.read(), "from": f"images/{fn}"})
                except Exception:
                    continue
    # 3b. the trash (deleted documents) and texts left in the old layout's backup folder
    for base in (os.path.join(paths.DATA, "trash"), os.path.join(paths.ROOT, "_old_layout_backup")):
        if not os.path.isdir(base):
            continue
        for dp, _dn, fns in os.walk(base):
            for fn in fns:
                if not fn.lower().endswith(".txt"):
                    continue
                full = os.path.join(dp, fn)
                rel = os.path.relpath(full, base).replace("\\", "/").split("/")
                col = rel[0] if len(rel) > 1 and not rel[0].startswith(("conflicts_", "20")) else ""
                if "collections" in rel:                     # _old_layout_backup/.../collections/<col>/<file>
                    k = rel.index("collections")
                    col = rel[k + 1] if len(rel) > k + 2 else col
                name = re.sub(r"^\d{8}_\d{6}_", "", fn)
                try:
                    with open(full, "r", encoding="utf-8", errors="ignore") as f:
                        out.append({"col": col or "recovered", "name": name, "text": f.read(),
                                    "from": os.path.relpath(full, paths.ROOT).replace("\\", "/")})
                except Exception:
                    continue
    # 4. versions folder
    if os.path.isdir(paths.VERSIONS_DIR):
        for col in os.listdir(paths.VERSIONS_DIR):
            if col.startswith("_text_cache_") or not os.path.isdir(os.path.join(paths.VERSIONS_DIR, col)):
                continue
            for name in os.listdir(os.path.join(paths.VERSIONS_DIR, col)):
                d = os.path.join(paths.VERSIONS_DIR, col, name)
                if os.path.isdir(d):
                    for v in sorted(os.listdir(d)):
                        try:
                            with open(os.path.join(d, v), "r", encoding="utf-8", errors="ignore") as f:
                                out.append({"col": col, "name": name, "text": f.read(), "from": f"versions/{col}/{name}/{v}"})
                        except Exception:
                            continue
    return out


def _load_report() -> Dict:
    try:
        with open(REPORT, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"handled": {}, "restored": [], "runs": 0}


def run(dry_run: bool = False) -> Dict:
    """Scans every source of old text and restores what is missing. Safe to run any number of times."""
    with _RUN_LOCK:
        return _run(dry_run)


def _run(dry_run: bool) -> Dict:
    from core import catalog
    rep = _load_report()
    handled = rep.setdefault("handled", {})
    c = catalog.conn()
    present = set()
    for r in c.execute("SELECT t.text FROM doc_text t"):
        present.add(_fp(r["text"] or ""))
    docs = {(r["collection"], r["filename"]) for r in c.execute("SELECT collection, filename FROM docs")}
    docs_lower = {(a.lower(), b.lower()) for a, b in docs}
    restored, skipped = [], 0
    for cand in _candidates():
        text = cand["text"]
        if len((text or "").strip()) < 40:
            continue
        fp = _fp(text)
        if fp in present or fp in handled:
            skipped += 1
            continue
        col = cand["col"] or "recovered"
        stem = os.path.splitext(cand["name"])[0]
        base_key = (col.lower(), cand["name"].lower())
        txt_key = (col.lower(), (stem + ".txt").lower())
        exists = base_key in docs_lower or txt_key in docs_lower
        if exists:
            # the document is there: compare with what it holds NOW
            cur = ""
            for fn in (cand["name"], stem + ".txt"):
                rec = catalog.doc_record(col, fn) if (col, fn) in docs else None
                if rec:
                    cur = "\n".join(catalog.doc_lines(rec["id"]))
                    break
            if cur and _similar(text, cur):
                handled[fp] = {"action": "same-as-current", "doc": f"{col}/{cand['name']}"}
                continue
            new_name = f"{stem} (old text).txt"
            action = "added-old-text-beside-new"
        else:
            new_name = stem + ".txt"
            action = "restored-missing-document"
        safe = util_names.ascii_filename(new_name, default_prefix="old_text")
        if not safe.lower().endswith(".txt"):
            safe += ".txt"
        target_dir = os.path.join(paths.COLLECTIONS_DIR, col)
        target = os.path.join(target_dir, safe)
        n = 2
        while os.path.exists(target):
            safe2 = os.path.splitext(safe)[0] + f"_{n}.txt"
            target = os.path.join(target_dir, safe2)
            n += 1
        item = {"action": action, "collection": col, "name": os.path.basename(target), "from": cand["from"],
                "chars": len(text)}
        if not dry_run:
            os.makedirs(target_dir, exist_ok=True)
            with open(target, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
            handled[fp] = item
            present.add(fp)
            docs_lower.add((col.lower(), os.path.basename(target).lower()))
        restored.append(item)
        log.info(f"RECOVERY {action}: '{item['name']}' in '{col}' ({item['chars']} chars) from {cand['from']}")
    if not dry_run:
        rep["restored"] = rep.get("restored", []) + restored
        rep["runs"] = rep.get("runs", 0) + 1
        rep["last_run"] = time.strftime("%Y-%m-%d %H:%M:%S")
        os.makedirs(paths.RECOVERED_DIR, exist_ok=True)
        with open(REPORT, "w", encoding="utf-8") as f:
            json.dump(rep, f, ensure_ascii=False, indent=1)
        if restored:
            catalog.sync()
    return {"restored": restored, "already_present": skipped, "dry_run": dry_run}


def reconcile() -> Dict:
    """Tidy-up after the library was moved: a text that was restored because its document looked missing, but
    the real document (the PDF with its OCR text) is present again and covers the same text, is a duplicate.
    It is MOVED to data\\trash (never deleted) and remembered so it is not restored again."""
    import shutil
    from core import catalog
    with _RUN_LOCK:
        rep = _load_report()
        handled = rep.setdefault("handled", {})
        removed, keep = [], []
        c = catalog.conn()
        for item in rep.get("restored", []):
            if item.get("action") != "restored-missing-document" or item.get("reconciled"):
                keep.append(item)
                continue
            col, name = item.get("collection", ""), item.get("name", "")
            path = os.path.join(paths.COLLECTIONS_DIR, col, name)
            if not os.path.exists(path):
                keep.append(item)
                continue
            src_name = ""
            frm = item.get("from", "")
            if frm.startswith("text_cache/"):
                try:
                    with open(os.path.join(paths.TEXT_CACHE_DIR, frm.split("/", 1)[1]), "r", encoding="utf-8") as f:
                        src_name = _split_source(json.load(f).get("source", ""))[1]
                except Exception:
                    src_name = ""
            stem = os.path.splitext(src_name)[0].lower() if src_name else ""
            if not stem:
                keep.append(item)
                continue
            twin = None
            for d in catalog.list_docs(col):
                if d["filename"] != name and os.path.splitext(d["filename"])[0].lower() == stem and d["chars"] > 0:
                    twin = d
                    break
            if not twin:
                keep.append(item)
                continue
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                old_text = f.read()
            cur_text = "\n".join(catalog.doc_lines(twin["id"]))
            if _similar(old_text, cur_text):
                tdir = os.path.join(paths.DATA, "trash", col)
                os.makedirs(tdir, exist_ok=True)
                shutil.move(path, os.path.join(tdir, time.strftime("%Y%m%d_%H%M%S_") + name))
                catalog.remove_doc(col, name)
                handled[_fp(old_text)] = {"action": "same-as-current", "doc": f"{col}/{twin['filename']}"}
                removed.append(f"{col}/{name}")
                log.info(f"RECOVERY tidy-up: '{name}' duplicates '{twin['filename']}' -> moved to trash")
            else:
                item["reconciled"] = True              # the old text is different: it stays as a separate document
                keep.append(item)
        rep["restored"] = keep
        os.makedirs(paths.RECOVERED_DIR, exist_ok=True)
        with open(REPORT, "w", encoding="utf-8") as f:
            json.dump(rep, f, ensure_ascii=False, indent=1)
        return {"removed": removed}


def last_report() -> Dict:
    r = _load_report()
    return {"runs": r.get("runs", 0), "last_run": r.get("last_run", ""), "restored": r.get("restored", [])[-200:]}
